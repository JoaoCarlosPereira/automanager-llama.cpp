"""Roteador do Modo Proxy Inteligente.

Mantém a tabela de sessões sticky (afinidade conversa/subagente -> backend),
os contadores de requisições em andamento por porta e a seleção least-busy
de backends. Não importa llama_manager: dependências entram por injeção
(ADR-004). Persistência das sessões em JSON atômico (ADR-005).
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple, Union

import httpx

from config_manager import (
    lookup_model_config,
    lookup_platform_config,
    normalize_backend_id,
    normalize_model_path,
)
from context_optimizer import (
    LimitConfidence,
    ModelLimits,
    RequiredCapabilities,
    derive_required_capabilities,
    derive_target_capabilities,
    resolve_model_limits,
)
from platform_manager import (
    platform_listing_provider_prefix,
    platform_provider_for_listing,
    resolve_platform_listing_model,
)
from schemas import (
    DEFAULT_CONTEXT_SIZE,
    DEFAULT_MAX_PARALLEL_REQUESTS,
    DEFAULT_PARALLEL_SLOTS,
    DEFAULT_PROXY_ELIGIBLE,
)

logger = logging.getLogger("automanager")

AGENT_TAG_RE = re.compile(r"\[AGENT:([A-Za-z0-9_-]+)\]")
CURSOR_SUBAGENT_MARKER = "you are running as a subagent under a parent agent"
CURSOR_SUBAGENT_TAG = "cursor-subagent"
OPENCLAUDE_SUBAGENT_TAG = "openclaude-subagent"

# Margem de segurança sobre a estimativa de tokens (chars//4) — TechSpec.
TOKEN_ESTIMATE_MARGIN = 1.1
# Persistência oportunista dos contadores de sessão (a cada N usos).
PERSIST_EVERY_N_REQUESTS = 20
# Intervalo do polling de espera por slot livre.
BUSY_POLL_SECONDS = 0.25
# A conexao HTTP do proxy nao possui timeout global porque uma geracao pode ser
# longa. O que nao pode ser ilimitado e o tempo *entre* eventos de um stream:
# uma conexao TCP aberta e muda deixava o Cursor esperando para sempre.
DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS = 120.0
# Limite de ramificações de uma sessão hash: (afinidade fraca) sob concorrência.
MAX_HASH_BRANCHES = 8
# Tempo padrao em que um backend que falhou fica fora do roteamento. O chamador
# pode fornecer um intervalo maior (por exemplo, para limite de assinatura).
DEFAULT_BACKEND_COOLDOWN_SECONDS = 60
# Limite sentinela usado apenas internamente quando o provedor nao publicou a
# capacidade do modelo. Nesse caso e mais seguro tentar o upstream do que
# rejeitar localmente um contexto que ele talvez suporte.
UNKNOWN_PLATFORM_CONTEXT_LIMIT = (1 << 63) - 1

MAIN_TAG = "main"


class ProxyError(Exception):
    """Erro de roteamento com resposta no formato de erro OpenAI."""

    def __init__(self, status_code: int, message: str, code: str = "proxy_error"):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code

    def payload(self) -> dict:
        return {
            "error": {
                "message": self.message,
                "type": self.code,
                "code": self.code,
            }
        }


def _model_origin_provider(model: str) -> Optional[str]:
    """Identify the native platform of a requested model."""
    name = resolve_platform_listing_model(model or "").lower().split("/")[-1]
    if name.startswith("claude-"):
        return "claude"
    if name.startswith(("gpt-", "codex-", "o1", "o3", "o4")):
        return "codex"
    if name.startswith(("gemini-", "antigravity-")):
        return "antigravity"
    return None


@dataclass
class StickySession:
    affinity_key: str
    backend_port: int
    backend_model_path: str
    external_model: str
    internal_model: str
    detected_tag: Optional[str]
    created_at: str
    last_used_at: str
    request_count: int = 0
    tokens_processed: int = 0
    backend_id: str = ""
    backend_type: str = "local"
    provider: Optional[str] = None


@dataclass
class RouteDecision:
    backend_port: int
    internal_model: str
    external_model: str
    affinity_key: str
    detected_tag: Optional[str]
    sticky_hit: bool
    reason: str
    rewrite: bool
    prompt_tokens_estimated: int = 0
    required_context_tokens: int = 0
    token_count_source: str = "estimated"
    gpu: str = ""
    backend_id: str = ""
    backend_type: str = "local"
    provider: Optional[str] = None


@dataclass(frozen=True)
class RoutePlan:
    """Plano de roteamento imutável — sem efeitos colaterais.

    Contém um *commit_token* privado para impedir commit duplicado e
    validar revalidação sob lock em ``commit_route()``.
    """

    decision: RouteDecision
    commit_token: str = field(repr=False)
    created_at: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.commit_token:
            raise ValueError("commit_token obrigatorio")


class StaleRoutePlan(ProxyError):
    """Plano expirou ou backend destino nao esta mais disponivel.

    O chamador DEVE replanejar via ``plan_route()``.
    """

    def __init__(self, plan: RoutePlan) -> None:
        super().__init__(
            status_code=503,
            message=(
                f"Plano de roteamento expirou (token={plan.commit_token[:8]}). "
                "Backend destino pode ter mudado — replaneje."
            ),
            code="stale_route_plan",
        )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _content_text(content: Any) -> str:
    """Extrai texto de um campo content (string ou lista de partes)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return ""


def gpu_label(instance: Dict[str, Any]) -> str:
    """Nome amigável da GPU da instância a partir de config.gpu_weights."""
    config = instance.get("config") or {}
    weights = config.get("gpu_weights") or []
    gpus = [
        w for w in weights
        if isinstance(w, dict) and w.get("device", "gpu") == "gpu" and w.get("active", True)
    ]
    if not gpus:
        return "CPU"
    main = next((w for w in gpus if w.get("is_main")), None)
    chosen = main or max(gpus, key=lambda w: w.get("weight", 0))
    name = chosen.get("name") or "GPU"
    index = chosen.get("index")
    return f"{name} #{index}" if index is not None else name


def gpu_primary_index(instance: Dict[str, Any]) -> Optional[int]:
    """Índice da GPU ativa principal (ou None se CPU)."""
    config = instance.get("config") or {}
    weights = config.get("gpu_weights") or []
    gpus = [
        w for w in weights
        if isinstance(w, dict) and w.get("device", "gpu") == "gpu" and w.get("active", True)
    ]
    if not gpus:
        return None
    main = next((w for w in gpus if w.get("is_main")), None)
    chosen = main or max(gpus, key=lambda w: w.get("weight", 0))
    idx = chosen.get("index")
    return int(idx) if idx is not None and idx >= 0 else None


def usage_for_accounting(usage: Any) -> Optional[dict]:
    """Normaliza usage OpenAI ou Anthropic para a contagem da sessão sticky."""
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    if isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0:
        return usage
    pieces = [
        int(usage[key])
        for key in ("input_tokens", "output_tokens")
        if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool)
    ]
    if not pieces:
        return usage
    return {**usage, "total_tokens": sum(pieces)}


def _rewrite_message_model(obj: dict, external_model: str) -> bool:
    """Reescreve o model visível em Chat Completions e em message_start."""
    changed = False
    if "model" in obj:
        obj["model"] = external_model
        changed = True
    message = obj.get("message")
    if (
        obj.get("type") == "message_start"
        and isinstance(message, dict)
        and "model" in message
    ):
        message["model"] = external_model
        changed = True
    return changed


def _rewrite_sse_line(
    line: bytes, external_model: str, usage_holder: Optional[dict] = None
) -> bytes:
    """Reescreve o campo model de uma linha `data: {json}`; fail-open (ADR-006)."""
    has_cr = line.endswith(b"\r")
    stripped = line[:-1] if has_cr else line
    if not stripped.lstrip().startswith(b"data:"):
        return line
    prefix_len = stripped.index(b"data:") + len(b"data:")
    payload = stripped[prefix_len:].strip()
    if not payload or payload == b"[DONE]":
        return line
    try:
        obj = json.loads(payload)
    except ValueError:
        return line
    if not isinstance(obj, dict):
        return line
    if usage_holder is not None:
        raw_usage = obj.get("usage")
        if not isinstance(raw_usage, dict):
            message = obj.get("message")
            if isinstance(message, dict):
                raw_usage = message.get("usage")
        accounted = usage_for_accounting(raw_usage)
        if accounted is not None:
            usage_holder["usage"] = accounted
    if not _rewrite_message_model(obj, external_model):
        return line
    rewritten = b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return rewritten + b"\r" if has_cr else rewritten


async def rewrite_sse_stream(
    byte_iter, external_model: str, usage_holder: Optional[dict] = None
):
    """Buffer incremental por linha: reescreve eventos SSE sem reter o corpo.

    Emite somente linhas completas (delimitadas por \\n); o resíduo final é
    emitido no fechamento do stream para não truncar a resposta (ADR-006).
    """
    buffer = b""
    async for chunk in byte_iter:
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            yield _rewrite_sse_line(line, external_model, usage_holder) + b"\n"
    if buffer:
        yield _rewrite_sse_line(buffer, external_model, usage_holder)


def _sse_payload_is_terminal(payload: bytes) -> bool:
    """Reconhece conclusao real nos formatos Chat Completions e Responses.

    Alguns upstreams omitem ``[DONE]``, mas enviam ``finish_reason``. Isso e
    conclusao valida; EOF sem nenhum dos dois e stream truncado.
    """
    payload = payload.strip()
    if payload == b"[DONE]":
        return True
    if not payload or payload.startswith(b":"):
        return False
    try:
        event = json.loads(payload)
    except (TypeError, ValueError):
        return False
    if not isinstance(event, dict):
        return False
    if event.get("type") in {
        "response.completed",
        "response.failed",
        "response.incomplete",
        "error",
        "message_stop",
    }:
        return True
    delta = event.get("delta")
    if (
        event.get("type") == "message_delta"
        and isinstance(delta, dict)
        and delta.get("stop_reason")
    ):
        return True
    choices = event.get("choices")
    return bool(
        isinstance(choices, list)
        and any(
            isinstance(choice, dict) and choice.get("finish_reason") is not None
            for choice in choices
        )
    )


async def guard_sse_stream(
    byte_iter,
    *,
    idle_timeout: float = DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
):
    """Repassa SSE, mas nunca transforma travamento/truncamento em sucesso.

    ``httpx`` permite streams sem timeout total para geracoes longas. Cada
    leitura, porem, tem um limite de inatividade. Ao receber EOF, exige um
    marcador terminal antes de deixar o cliente interpretar a resposta como
    completa.
    """
    iterator = byte_iter.__aiter__()
    line_buffer = b""
    terminal = False
    received_bytes = 0
    while True:
        try:
            chunk = await asyncio.wait_for(
                iterator.__anext__(), timeout=max(1.0, float(idle_timeout))
            )
        except StopAsyncIteration:
            break
        except asyncio.TimeoutError as exc:
            raise httpx.ReadTimeout(
                f"upstream SSE ficou inativo por {idle_timeout:.0f}s"
            ) from exc
        if not chunk:
            continue
        received_bytes += len(chunk)
        line_buffer += chunk
        while b"\n" in line_buffer:
            line, line_buffer = line_buffer.split(b"\n", 1)
            stripped = line.strip()
            if stripped.startswith(b"data:"):
                terminal = terminal or _sse_payload_is_terminal(
                    stripped[len(b"data:"):]
                )
            elif stripped.startswith(b"event:") and stripped.split(b":", 1)[1].strip() in {
                b"response.completed",
                b"response.failed",
                b"response.incomplete",
                b"error",
                b"message_stop",
            }:
                terminal = True
        yield chunk

    if line_buffer.strip().startswith(b"data:"):
        terminal = terminal or _sse_payload_is_terminal(
            line_buffer.strip()[len(b"data:"):]
        )
    if not terminal:
        raise httpx.ReadError(
            "upstream SSE terminou sem marcador de conclusao "
            f"({received_bytes} bytes recebidos)"
        )


def _json_value_matches_schema(value: Any, schema: Dict[str, Any]) -> bool:
    expected = schema.get("type")
    if expected == "string" and not isinstance(value, str):
        return False
    if expected == "boolean" and not isinstance(value, bool):
        return False
    if expected == "number" and (
        not isinstance(value, (int, float)) or isinstance(value, bool)
    ):
        return False
    if expected == "integer" and (
        not isinstance(value, int) or isinstance(value, bool)
    ):
        return False
    if expected == "array" and not isinstance(value, list):
        return False
    if expected == "object" and not isinstance(value, dict):
        return False
    enum = schema.get("enum")
    return not isinstance(enum, list) or value in enum


def infer_json_tool_call(
    content: str, tools: Any
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Infere tool call somente quando um JSON casa com um unico schema."""
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return None
    explicit_name = None
    arguments = parsed
    if (
        isinstance(parsed, dict)
        and isinstance(parsed.get("name"), str)
        and isinstance(parsed.get("arguments"), dict)
    ):
        explicit_name = parsed["name"]
        arguments = parsed["arguments"]
    if not isinstance(arguments, dict) or not isinstance(tools, list):
        return None

    matches: List[Tuple[str, Dict[str, Any]]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or (explicit_name and name != explicit_name):
            continue
        schema = function.get("parameters") or {}
        properties = schema.get("properties") or {}
        required = schema.get("required") or []
        if not isinstance(properties, dict) or not set(arguments).issubset(properties):
            continue
        if not set(required).issubset(arguments):
            continue
        if not all(
            _json_value_matches_schema(value, properties.get(key) or {})
            for key, value in arguments.items()
        ):
            continue
        matches.append((name, arguments))
    return matches[0] if len(matches) == 1 else None


def _tool_call_sse_bytes(
    template: Dict[str, Any], name: str, arguments: Dict[str, Any]
) -> bytes:
    base = {
        key: value
        for key, value in template.items()
        if key not in {"choices", "usage"}
    }
    call_id = f"call_automanager_{uuid.uuid4().hex[:16]}"
    tool_chunk = {
        **base,
        "choices": [{
            "index": 0,
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(
                            arguments, ensure_ascii=False, separators=(",", ":")
                        ),
                    },
                }]
            },
            "finish_reason": None,
        }],
    }
    finish_chunk = {
        **base,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
    }
    return (
        b"data: " + json.dumps(tool_chunk, ensure_ascii=False).encode() + b"\n\n"
        + b"data: " + json.dumps(finish_chunk, ensure_ascii=False).encode() + b"\n\n"
        + b"data: [DONE]\n\n"
    )


async def repair_plain_json_tool_call_stream(byte_iter, tools: Any):
    """Converte JSON de argumentos emitido como texto em tool call inequívoca.

    Modelos menores ocasionalmente escolhem a ferramenta certa, mas imprimem
    apenas seus argumentos. O conteúdo candidato fica retido ate o evento
    terminal; texto normal continua passando imediatamente.
    """
    line_buffer = b""
    held: List[bytes] = []
    content_parts: List[str] = []
    template: Dict[str, Any] = {}
    candidate = False
    saw_structured_tool_call = False

    async for chunk in byte_iter:
        line_buffer += chunk
        while b"\n" in line_buffer:
            line, line_buffer = line_buffer.split(b"\n", 1)
            framed = line + b"\n"
            stripped = line.strip()
            event = None
            if stripped.startswith(b"data:"):
                payload = stripped[len(b"data:"):].strip()
                if payload != b"[DONE]":
                    try:
                        event = json.loads(payload)
                    except (TypeError, ValueError):
                        event = None
            delta = None
            if isinstance(event, dict):
                template = template or event
                choices = event.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta")
            if isinstance(delta, dict) and delta.get("tool_calls"):
                saw_structured_tool_call = True
            piece = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(piece, str) and piece:
                if not content_parts:
                    candidate = piece.lstrip().startswith(("{", "["))
                if candidate:
                    content_parts.append(piece)

            if candidate:
                held.append(framed)
            else:
                yield framed

    if line_buffer:
        (held if candidate else []).append(line_buffer)
        if not candidate:
            yield line_buffer

    inferred = (
        None
        if saw_structured_tool_call
        else infer_json_tool_call("".join(content_parts), tools)
    )
    if candidate and inferred is not None:
        name, arguments = inferred
        logger.warning(
            "[proxy] repaired plain JSON response as tool_call tool=%s", name
        )
        yield _tool_call_sse_bytes(template, name, arguments)
    elif candidate:
        for item in held:
            yield item


def rewrite_json_model(
    content: bytes, external_model: str
) -> Tuple[bytes, Optional[dict]]:
    """Reescreve o model de uma resposta JSON não-stream; retorna (body, usage)."""
    try:
        obj = json.loads(content)
    except ValueError:
        return content, None
    if not isinstance(obj, dict):
        return content, None
    usage = usage_for_accounting(obj.get("usage"))
    if _rewrite_message_model(obj, external_model):
        return json.dumps(obj, ensure_ascii=False).encode("utf-8"), usage
    return content, usage


class ProxyRouter:
    """Decide o backend de cada requisição ao modelo principal."""

    def __init__(
        self,
        get_status: Callable[[], dict],
        config_manager,
        sessions_path,
        now: Optional[Callable[[], datetime]] = None,
        context_limit_resolver: Optional[
            Callable[[Dict[str, Any], str], Optional[int]]
        ] = None,
        requested_primary_resolver: Optional[
            Callable[[List[Dict[str, Any]], str], Optional[Dict[str, Any]]]
        ] = None,
        ollama_cloud_account_manager=None,
    ) -> None:
        self._get_status = get_status
        self._config = config_manager
        self._sessions_path = Path(sessions_path)
        self._now = now or _utcnow
        self._context_limit_resolver = context_limit_resolver
        self._requested_primary_resolver = requested_primary_resolver
        self._ollama_cloud_account_manager = ollama_cloud_account_manager
        self._lock = asyncio.Lock()
        self._sessions: Dict[str, StickySession] = {}
        self._in_flight: Dict[str, int] = {}
        self._disabled_ports: set = set()
        self._unavailable_until: Dict[str, datetime] = {}
        self._rate_limited_until: Dict[str, datetime] = {}
        self._benchmark_latencies_ms: Dict[str, float] = {}
        self._benchmark_measured_at: Optional[str] = None
        self._unsaved_uses = 0
        self._committed_tokens: Set[str] = set()
        self._load_sessions()

    # ------------------------------------------------------------------
    # Extração de afinidade (PRD F5)
    # ------------------------------------------------------------------

    def extract_affinity(
        self,
        headers: Mapping[str, str],
        body: dict,
        client_ip: str,
        user_agent: str,
    ) -> Tuple[str, Optional[str]]:
        """Retorna (affinity_key, detected_tag) na ordem de precedência do PRD."""
        lower_headers = {str(k).lower(): v for k, v in headers.items()}
        tag = self.detect_tag(body)
        subagent_seed = self._cursor_subagent_seed(body)
        if tag is None and subagent_seed:
            tag = CURSOR_SUBAGENT_TAG
        if tag is None and self._is_openclaude_subagent(body):
            tag = OPENCLAUDE_SUBAGENT_TAG

        session_id = lower_headers.get("x-automanager-session-id")
        if session_id:
            return f"sid:{session_id}", tag
        agent_id = lower_headers.get("x-automanager-agent-id")
        if agent_id:
            return f"aid:{agent_id}", tag

        metadata = body.get("metadata")
        if isinstance(metadata, dict):
            if metadata.get("session_id"):
                return f"sid:{metadata['session_id']}", tag
            if metadata.get("agent_id"):
                return f"aid:{metadata['agent_id']}", tag

        if subagent_seed:
            raw = "\x1f".join(
                [subagent_seed, str(body.get("model") or ""), client_ip or "",
                 user_agent or ""]
            )
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        else:
            digest = self._stable_hash(body, client_ip, user_agent)
        if tag:
            return f"agent:{tag}:{digest[:8]}", tag
        return f"hash:{digest[:16]}", tag

    @staticmethod
    def _cursor_subagent_seed(body: dict) -> str:
        """Return Cursor's stable child-assignment message when present."""
        messages = body.get("messages")
        if not isinstance(messages, list):
            return ""
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            text = _content_text(message.get("content"))
            if CURSOR_SUBAGENT_MARKER in text.lower():
                return text
        return ""

    @staticmethod
    def _is_openclaude_subagent(body: dict) -> bool:
        """OpenClaude children inherit the parent system prompt but lack Agent."""
        messages = body.get("messages")
        if not isinstance(messages, list):
            return False
        system = next(
            (_content_text(m.get("content")) for m in messages
             if isinstance(m, dict) and m.get("role") == "system"),
            "",
        )
        if not system.startswith("You are OpenClaude, built on the Claude Agent SDK."):
            return False
        tools = body.get("tools")
        if not isinstance(tools, list) or not tools:
            return False
        names = {
            str((tool.get("function") or {}).get("name") or tool.get("name") or "")
            for tool in tools if isinstance(tool, dict)
        }
        return "Agent" not in names and {"Bash", "Read", "Write"}.issubset(names)

    @staticmethod
    def detect_tag(body: dict) -> Optional[str]:
        """Primeira tag [AGENT:...] no conteúdo (mensagens system primeiro)."""
        messages = body.get("messages")
        if not isinstance(messages, list):
            return None
        ordered = sorted(
            (m for m in messages if isinstance(m, dict)),
            key=lambda m: 0 if m.get("role") == "system" else 1,
        )
        for message in ordered:
            match = AGENT_TAG_RE.search(_content_text(message.get("content")))
            if match:
                return match.group(1)
        return None

    def _stable_hash(self, body: dict, client_ip: str, user_agent: str) -> str:
        """Hash estável: primeiro system + primeira user + modelo + IP + UA.

        Não usa timestamp/request-id — a mesma conversa gera sempre a
        mesma chave (PRD F5).
        """
        first_system = ""
        first_user = ""
        messages = body.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict):
                    continue
                text = _content_text(message.get("content"))
                if not first_system and message.get("role") == "system":
                    first_system = text
                elif not first_user and message.get("role") == "user":
                    first_user = text
                if first_system and first_user:
                    break
        raw = "\x1f".join(
            [first_system, first_user, str(body.get("model") or ""), client_ip or "",
             user_agent or ""]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def estimate_prompt_tokens(body: dict) -> int:
        """Estimativa chars//4 sobre as mensagens serializadas (TechSpec)."""
        messages = body.get("messages") or []
        try:
            serialized = json.dumps(messages, ensure_ascii=False)
        except (TypeError, ValueError):
            serialized = str(messages)
        return max(0, len(serialized) // 4)

    # ------------------------------------------------------------------
    # Persistência (ADR-005)
    # ------------------------------------------------------------------

    def _load_sessions(self) -> None:
        if not self._sessions_path.exists():
            return
        try:
            with open(self._sessions_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("[proxy] sessions file unreadable, starting empty: %s", exc)
            return
        now = self._now()
        ttl = self._ttl()
        loaded = 0
        for item in raw.get("sessions", []):
            try:
                session = StickySession(**item)
            except TypeError:
                continue
            if self._is_expired(session, now, ttl):
                continue
            if (
                session.backend_type == "platform"
                and (
                    platform_listing_provider_prefix(session.internal_model)
                    or session.internal_model.endswith("-custom.gguf")
                )
            ):
                continue
            self._sessions[session.affinity_key] = session
            loaded += 1
        if loaded:
            logger.info("[proxy] restored %d sticky session(s) from disk", loaded)

    def _save_sessions(self) -> None:
        """Escrita atômica (.tmp + os.replace), mesmo padrão do ConfigManager."""
        tmp_path = str(self._sessions_path) + ".tmp"
        try:
            self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"sessions": [asdict(s) for s in self._sessions.values()]},
                    f,
                    indent=2,
                )
            os.replace(tmp_path, str(self._sessions_path))
            self._unsaved_uses = 0
        except OSError as exc:
            logger.error("[proxy] failed to persist sessions: %s", exc)
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    async def flush(self) -> None:
        """Persistência explícita (shutdown)."""
        async with self._lock:
            self._save_sessions()

    # ------------------------------------------------------------------
    # TTL / sessões
    # ------------------------------------------------------------------

    def _settings(self) -> dict:
        return self._config.get_smart_proxy_settings()

    def _ttl(self) -> timedelta:
        return timedelta(minutes=self._settings().get("ttl_minutes", 180))

    @staticmethod
    def _is_expired(session: StickySession, now: datetime, ttl: timedelta) -> bool:
        try:
            last = datetime.fromisoformat(session.last_used_at)
        except (TypeError, ValueError):
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (now - last) > ttl

    def _expire_locked(self) -> None:
        now = self._now()
        ttl = self._ttl()
        expired = [
            key for key, session in self._sessions.items()
            if self._is_expired(session, now, ttl)
        ]
        for key in expired:
            del self._sessions[key]
        if expired:
            logger.info("[proxy] expired %d sticky session(s) by TTL", len(expired))
            self._save_sessions()

    async def sessions(self) -> List[StickySession]:
        async with self._lock:
            self._expire_locked()
            return list(self._sessions.values())

    async def expire_idle(self) -> int:
        """Remove sessões ociosas além do TTL; retorna quantas foram apagadas."""
        async with self._lock:
            before = len(self._sessions)
            self._expire_locked()
            return before - len(self._sessions)

    async def clear_sessions(self, affinity_key: Optional[str] = None) -> int:
        async with self._lock:
            if affinity_key is None:
                removed = len(self._sessions)
                self._sessions.clear()
            else:
                removed = 1 if self._sessions.pop(affinity_key, None) else 0
            if removed:
                self._save_sessions()
            return removed

    # ------------------------------------------------------------------
    # Contadores in-flight
    # ------------------------------------------------------------------

    def _flight_key(self, instance: Dict[str, Any]) -> str:
        """Chave de contagem in-flight — backend_id (portas podem ser compartilhadas)."""
        return self._backend_id(instance)

    def _resolve_flight_key(self, key: str | int) -> str:
        if isinstance(key, str):
            return key
        for inst in self._routing_instances():
            if inst.get("port") == key:
                return self._backend_id(inst)
        return f"port:{key}"

    def in_flight_for(self, instance: Dict[str, Any]) -> int:
        return self._in_flight.get(self._flight_key(instance), 0)

    def in_flight(self, key: str | int) -> int:
        """Contagem por backend; int (porta) só para instâncias locais únicas."""
        return self._in_flight.get(self._resolve_flight_key(key), 0)

    async def acquire(self, backend_key: str | int) -> None:
        bid = self._resolve_flight_key(backend_key)
        async with self._lock:
            self._in_flight[bid] = self._in_flight.get(bid, 0) + 1

    async def release(
        self,
        backend_key: str | int,
        *,
        affinity_key: Optional[str] = None,
        usage: Optional[dict] = None,
    ) -> None:
        bid = self._resolve_flight_key(backend_key)
        async with self._lock:
            current = self._in_flight.get(bid, 0)
            self._in_flight[bid] = max(0, current - 1)
            if affinity_key and usage:
                session = self._sessions.get(affinity_key)
                if session:
                    total = usage.get("total_tokens")
                    if isinstance(total, (int, float)) and total > 0:
                        session.tokens_processed += int(total)

    def reset_in_flight(self, key: Optional[str | int] = None) -> None:
        """Zera o contador in_flight para um backend ou para todos."""
        if key is None:
            self._in_flight.clear()
        else:
            bid = self._resolve_flight_key(key)
            self._in_flight[bid] = 0

    # ------------------------------------------------------------------
    # Backends / elegibilidade
    # ------------------------------------------------------------------

    def set_backend_enabled(self, port: int, enabled: bool) -> None:
        if enabled:
            self._disabled_ports.discard(port)
            for instance in self._routing_instances():
                if instance.get("port") == port:
                    backend_id = self._backend_id(instance)
                    self._unavailable_until.pop(backend_id, None)
                    self._rate_limited_until.pop(backend_id, None)
                    self._in_flight[backend_id] = 0
        else:
            self._disabled_ports.add(port)
            for instance in self._routing_instances():
                if instance.get("port") == port:
                    backend_id = self._backend_id(instance)
                    self._in_flight[backend_id] = 0
        logger.info(
            "[proxy] backend %s %s by admin", port,
            "enabled" if enabled else "disabled",
        )

    def is_backend_disabled(self, port: int) -> bool:
        return port in self._disabled_ports

    def _backend_cooldown_until(
        self, backend_id: str
    ) -> Optional[datetime]:
        until = self._unavailable_until.get(backend_id)
        if until is not None and until <= self._now():
            self._unavailable_until.pop(backend_id, None)
            return None
        return until

    def _backend_available(self, instance: Dict[str, Any]) -> bool:
        if instance.get("port") in self._disabled_ports:
            return False
        return self._backend_cooldown_until(self._backend_id(instance)) is None

    def _backend_rate_limited_until(self, backend_id: str) -> Optional[datetime]:
        until = self._rate_limited_until.get(backend_id)
        if until is not None and until <= self._now():
            self._rate_limited_until.pop(backend_id, None)
            return None
        return until

    # ------------------------------------------------------------------
    # Ollama Cloud account integration (Task 07)
    # ------------------------------------------------------------------

    def _ollama_cloud_backend_ids(self) -> List[str]:
        """Return backend_ids for all Ollama Cloud accounts."""
        if self._ollama_cloud_account_manager is None:
            return []
        backend_ids = []
        for account in self._ollama_cloud_account_manager.get_accounts():
            backend_ids.append(f"platform:ollama-cloud:{account.id}")
        return backend_ids

    def _ollama_cloud_candidates(
        self,
        exclude_backend_ids: Optional[set] = None,
        include_unavailable: bool = False,
        status: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Build virtual backend dicts for available Ollama Cloud accounts.

        Each account becomes a routing candidate with:
        * backend_id = ``platform:ollama-cloud:<account_id>``
        * ``backend_type = "platform"``
        * ``provider = "ollama-cloud"``
        * ``port`` is a synthetic negative key derived from account id.
        """
        if self._ollama_cloud_account_manager is None:
            return []
        if not self._ollama_cloud_platform_running(status):
            return []

        candidates = []
        ollama_config = self._config.get_platform_settings(
            "platform:ollama-cloud"
        )
        for account in self._ollama_cloud_account_manager.get_accounts():
            bid = f"platform:ollama-cloud:{account.id}"
            if exclude_backend_ids and bid in exclude_backend_ids:
                continue

            # Skip accounts in cooldown for routing, but retain them in the
            # administrative snapshot so the UI can explain the real state.
            if account.cooldown_until is not None:
                if time.time() < account.cooldown_until:
                    if not include_unavailable:
                        continue
                # Cooldown expired — clear it
                else:
                    account.cooldown_until = None
                    account.status = "available"

            # Skip accounts in rate limit (quota exhausted)
            if getattr(account, "rate_limited_until", None) is not None:
                if time.time() < account.rate_limited_until:
                    if not include_unavailable:
                        continue
                # Rate limit expired — clear it
                else:
                    account.rate_limited_until = None
                    if account.status == "rate_limited":
                        account.status = "available"

            if account.status != "available" and not include_unavailable:
                continue

            # Check cooldown expiry on status
            if account.cooldown_until is not None and time.time() < account.cooldown_until:
                continue

            synthetic_port = -(abs(hash(account.id)) % (10**9)) + 40000
            candidates.append({
                "backend_id": bid,
                "backend_type": "platform",
                "provider": "ollama-cloud",
                "status": "running",
                "port": synthetic_port,
                "model": account.label or "Ollama Cloud",
                "model_path": "",
                "config": {
                    "vision_enabled": ollama_config.get("vision_enabled", True),
                },
                "account_id": account.id,
                "account_label": account.label,
                "ollama_cloud_account": account,
            })
        return candidates

    def _ollama_cloud_platform_running(
        self, status: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Return whether the Ollama Cloud integration is enabled at runtime.

        Older/custom ``get_status`` providers may not expose platform states;
        in that case keep the historical behaviour.  Once the states are
        present, however, they are authoritative so stopping the integration
        also removes its per-account virtual backends from proxy routing.
        """
        current = status if status is not None else (self._get_status() or {})
        platforms = current.get("platforms")
        if not isinstance(platforms, list):
            return True
        state = next(
            (
                item
                for item in platforms
                if item.get("backend_id") == "platform:ollama-cloud"
            ),
            None,
        )
        return bool(
            state
            and state.get("active")
            and state.get("status") == "running"
        )

    def _pick_ollama_cloud_least_busy(
        self,
        candidates: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Pick the least-busy Ollama Cloud account.

        Prioritizes accounts NOT in cooldown. Among accounts at the same
        cooldown state, picks the one with the lowest in-flight count
        (synthetic accounts always have 0 in-flight).
        """
        if not candidates:
            return None

        def cooldown_priority(inst: Dict[str, Any]) -> int:
            """0 = not in cooldown (best), 1 = in cooldown (worst)."""
            acc = inst.get("ollama_cloud_account")
            if acc is not None and acc.cooldown_until is not None:
                return 1
            return 0

        return min(
            candidates,
            key=lambda i: (
                cooldown_priority(i),
                self.in_flight_for(i),
                i["port"],
                id(i),
            ),
        )

    async def handle_http_error(
        self,
        status_code: int,
        account: Any,
        *,
        retry_after: Optional[float] = None,
        reason: str = "upstream_error",
    ) -> bool:
        """Handle an HTTP error from the Ollama Cloud provider.

        Applies cooldown to the account and marks the backend unavailable.

        Returns ``True`` if cooldown was applied (failover may be needed).
        """
        if self._ollama_cloud_account_manager is None:
            return False

        # Determine cooldown duration based on status code
        if status_code == 429:
            # 429 Too Many Requests — quota exhausted (rate limit); apply 1h
            # rate-limit instead of regular cooldown (Task 09)
            rate_limit_seconds = retry_after or 3600  # 1 hour default
            self._ollama_cloud_account_manager.apply_rate_limit(
                account, rate_limit_seconds
            )
            backend_id = f"platform:ollama-cloud:{account.id}"
            await self._mark_backend_unavailable_locked(
                backend_id,
                cooldown_seconds=rate_limit_seconds,
                reason="rate_limit_quota_exhausted",
            )
            return True
        if 400 <= status_code < 500:
            # Other 4xx — likely client error; use retry_after or default
            cooldown_seconds = retry_after or DEFAULT_BACKEND_COOLDOWN_SECONDS
        elif status_code >= 500:
            # 5xx — server error; shorter cooldown
            cooldown_seconds = (retry_after or 30) if retry_after else 30
        else:
            # Other errors — default cooldown
            cooldown_seconds = DEFAULT_BACKEND_COOLDOWN_SECONDS

        # Apply cooldown to the account
        self._ollama_cloud_account_manager.apply_cooldown(account, cooldown_seconds)

        # Mark the backend unavailable in proxy_router
        backend_id = f"platform:ollama-cloud:{account.id}"
        await self._mark_backend_unavailable_locked(
            backend_id,
            cooldown_seconds=cooldown_seconds,
            reason=reason,
        )
        return True

    async def _mark_backend_unavailable_locked(
        self,
        backend_id: str,
        cooldown_seconds: float,
        *,
        reason: str,
    ) -> datetime:
        """Internal: mark backend unavailable without re-checking normalization.

        Used by ``handle_http_error`` to avoid calling ``mark_backend_unavailable``
        directly (which would re-normalize and re-validate the backend_id).
        """
        if backend_id.startswith("platform:generic-openai"):
            logger.info(
                "[proxy] skipping cooldown for generic-openai backend_id=%s reason=%s",
                backend_id, reason,
            )
            return self._now()
        seconds = max(1.0, float(cooldown_seconds))
        async with self._lock:
            until = self._now() + timedelta(seconds=seconds)
            previous = self._backend_cooldown_until(backend_id)
            if previous is not None and previous > until:
                until = previous
            self._unavailable_until[backend_id] = until
        logger.warning(
            "[proxy] backend_id=%s in cooldown until=%s reason=%s",
            backend_id, _iso(until), reason,
        )
        return until

    async def mark_backend_unavailable(
        self,
        backend_id: str,
        cooldown_seconds: float = DEFAULT_BACKEND_COOLDOWN_SECONDS,
        *,
        reason: str = "upstream_error",
    ) -> datetime:
        """Abre o circuito de um backend sem afetar integrações na mesma porta."""
        normalized = normalize_backend_id(backend_id)
        if not normalized:
            raise ValueError("backend_id obrigatorio")
        if normalized.startswith("platform:generic-openai"):
            logger.info(
                "[proxy] skipping cooldown for generic-openai backend_id=%s reason=%s",
                normalized, reason,
            )
            return self._now()
        seconds = max(1.0, float(cooldown_seconds))
        async with self._lock:
            until = self._now() + timedelta(seconds=seconds)
            previous = self._backend_cooldown_until(normalized)
            if previous is not None and previous > until:
                until = previous
            self._unavailable_until[normalized] = until
        logger.warning(
            "[proxy] backend_id=%s in cooldown until=%s reason=%s",
            normalized, _iso(until), reason,
        )
        return until

    async def mark_backend_rate_limited(
        self,
        backend_id: str,
        retry_after: float = 3600,
    ) -> datetime:
        """Mark a platform quota as exhausted until its advertised reset."""
        normalized = normalize_backend_id(backend_id)
        if not normalized:
            raise ValueError("backend_id obrigatorio")
        if normalized.startswith("platform:generic-openai"):
            logger.info(
                "[proxy] skipping rate limit cooldown for generic-openai backend_id=%s",
                normalized,
            )
            return self._now()
        seconds = max(1.0, float(retry_after))
        async with self._lock:
            until = self._now() + timedelta(seconds=seconds)
            previous = self._backend_rate_limited_until(normalized)
            if previous is not None and previous > until:
                until = previous
            self._rate_limited_until[normalized] = until
            self._unavailable_until[normalized] = until
        logger.warning(
            "[proxy] backend_id=%s rate limited until=%s",
            normalized,
            _iso(until),
        )
        return until

    def _running_instances(self) -> List[Dict[str, Any]]:
        status = self._get_status() or {}
        return [
            inst for inst in status.get("instances", [])
            if inst.get("status") == "running" and inst.get("port") is not None
        ]

    def _routing_instances(
        self,
        *,
        include_unavailable_ollama: bool = False,
        include_starting: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return local/sidecar instances plus direct Ollama Cloud accounts."""
        status = self._get_status() or {}
        allowed_statuses = ("running", "starting") if include_starting else ("running",)
        instances = [
            inst for inst in status.get("instances", [])
            if inst.get("status") in allowed_statuses and inst.get("port") is not None
        ]
        known_ids = {self._backend_id(inst) for inst in instances}
        instances.extend(
            inst for inst in self._ollama_cloud_candidates(
                include_unavailable=include_unavailable_ollama,
                status=status,
            )
            if self._backend_id(inst) not in known_ids
        )
        return instances

    def _model_flags(self, model_configs: dict, model_path: str) -> Tuple[bool, int]:
        cfg = lookup_model_config(model_configs, model_path or "")
        eligible = cfg.get("proxy_eligible", DEFAULT_PROXY_ELIGIBLE)
        max_parallel = cfg.get("max_parallel_requests", DEFAULT_MAX_PARALLEL_REQUESTS)
        if not isinstance(max_parallel, int) or max_parallel < 1:
            max_parallel = DEFAULT_MAX_PARALLEL_REQUESTS
        return bool(eligible), max_parallel

    @staticmethod
    def _backend_type(instance: Dict[str, Any]) -> str:
        backend_type = instance.get("backend_type")
        if backend_type:
            return str(backend_type)
        backend_id = normalize_backend_id(instance.get("backend_id"))
        return "platform" if backend_id.startswith("platform:") else "local"

    def _backend_id(self, instance: Dict[str, Any]) -> str:
        backend_id = normalize_backend_id(instance.get("backend_id"))
        if backend_id:
            return backend_id
        if self._backend_type(instance) == "platform":
            return f"platform:{instance.get('port')}"
        card_id = str(instance.get("card_id") or "").strip()
        if card_id:
            return f"local-card:{card_id}"
        model_path = instance.get("model_path") or ""
        if model_path:
            return f"local:{normalize_model_path(model_path)}"
        return f"local:{instance.get('port')}"

    def _config_backend_id(self, instance: Dict[str, Any]) -> str:
        """Map per-account cloud backends to their shared platform config."""
        backend_id = self._backend_id(instance)
        if instance.get("provider") == "ollama-cloud":
            return "platform:ollama-cloud"
        return backend_id

    def benchmark_key(self, instance: Dict[str, Any]) -> str:
        """Identidade estavel usada pelo ranking entre reinicializacoes."""
        if self._backend_type(instance) == "platform":
            return self._backend_id(instance)
        card_id = str(instance.get("card_id") or "").strip()
        if card_id:
            return f"local-card:{card_id}"
        model_path = instance.get("model_path") or ""
        if model_path:
            return f"local:{normalize_model_path(model_path)}"
        return self._backend_id(instance)

    def set_benchmark_results(
        self,
        latencies_ms: Mapping[str, float],
        *,
        measured_at: Optional[str] = None,
    ) -> None:
        """Substitui atomicamente o ranking medido no startup."""
        clean: Dict[str, float] = {}
        for key, value in latencies_ms.items():
            try:
                latency = float(value)
            except (TypeError, ValueError):
                continue
            if key and latency > 0:
                clean[str(key)] = latency
        self._benchmark_latencies_ms = clean
        self._benchmark_measured_at = measured_at or _iso(self._now())
        logger.info(
            "[proxy] startup speed ranking loaded backends=%s",
            ", ".join(
                f"{key}={value:.0f}ms"
                for key, value in sorted(clean.items(), key=lambda item: item[1])
            ) or "none",
        )

    def _benchmark_latency(self, instance: Dict[str, Any]) -> Optional[float]:
        return self._benchmark_latencies_ms.get(self.benchmark_key(instance))

    def _backend_flags(
        self, config: dict, instance: Dict[str, Any]
    ) -> Tuple[bool, int]:
        if self._backend_type(instance) == "platform":
            cfg = lookup_platform_config(
                config.get("platform_configs", {}), self._config_backend_id(instance)
            )
            eligible = cfg.get("proxy_eligible", False)
            max_parallel = cfg.get(
                "max_parallel_requests", DEFAULT_MAX_PARALLEL_REQUESTS
            )
            if not isinstance(max_parallel, int) or max_parallel < 1:
                max_parallel = DEFAULT_MAX_PARALLEL_REQUESTS
            return bool(eligible), max_parallel
        card_id = str(instance.get("card_id") or "").strip()
        if card_id and card_id in config.get("model_card_configs", {}):
            cfg = config["model_card_configs"][card_id]
            return (
                bool(cfg.get("proxy_eligible", True)),
                max(1, int(cfg.get("max_parallel_requests", 1) or 1)),
            )
        return self._model_flags(config.get("model_configs", {}), instance.get("model_path") or "")

    def _routing_priority(
        self, instance: Dict[str, Any], primary_backend_id: Optional[str] = None
    ) -> int:
        backend_id = self._backend_id(instance)
        config_id = self._config_backend_id(instance)

        # Uma ordem definida pelo usuário é soberana, inclusive sobre o papel
        # de principal. O principal só é o primeiro fallback quando ainda não
        # existe uma ordem personalizada para este backend.
        custom_priority = self._settings().get("custom_priority") or []
        if backend_id in custom_priority:
            return custom_priority.index(backend_id)
        if config_id in custom_priority:
            return custom_priority.index(config_id)

        is_primary = bool(
            primary_backend_id
            and (
                backend_id == primary_backend_id
                or config_id == primary_backend_id
            )
        )
        if is_primary:
            return len(custom_priority)

        offset = len(custom_priority) + 1
        if self._backend_type(instance) != "platform":
            return offset + 1
        return offset + 2

    def _required_capability_set(
        self,
        required_capabilities: Any = None,
        body: Optional[dict] = None,
    ) -> FrozenSet[str]:
        """Normaliza capacidades exigidas pela requisição.

        A seleção precisa conhecer a capacidade antes de escolher um backend;
        a validação posterior no proxy continua existindo como segunda barreira.
        """
        if required_capabilities is None:
            return (
                derive_required_capabilities(body or {}).as_set()
                if body is not None else frozenset()
            )
        if hasattr(required_capabilities, "as_set"):
            return frozenset(required_capabilities.as_set())
        if isinstance(required_capabilities, (set, frozenset, list, tuple)):
            return frozenset(str(value) for value in required_capabilities)
        return frozenset()

    def _supports_required_capabilities(
        self,
        instance: Dict[str, Any],
        required_capabilities: Any = None,
    ) -> bool:
        required = self._required_capability_set(required_capabilities)
        if not required:
            return True
        # Vision is the capability that must be proven before an image is
        # forwarded. Platform catalogs do not consistently publish tools and
        # structured-output flags, so those optional fields must not become a
        # false-negative routing gate.
        if "vision" not in required:
            return True
        return "vision" in derive_target_capabilities(instance)

    def _platform_default_model(self, instance: Dict[str, Any]) -> Optional[str]:
        """Modelo padrão configurado para a plataforma (usado quando secundária)."""
        if self._backend_type(instance) != "platform":
            return None
        config = self._config.get_config()
        cfg = lookup_platform_config(
            config.get("platform_configs", {}), self._config_backend_id(instance)
        )
        value = cfg.get("default_model")
        return value or None

    def _internal_model(
        self,
        instance: Dict[str, Any],
        external_model: str,
        is_primary: bool = True,
    ) -> str:
        if self._backend_type(instance) == "platform":
            inst_provider = str(instance.get("provider") or "").strip().lower()
            origin_provider = (_model_origin_provider(external_model) or "").strip().lower()
            # Secundária ou plataforma com provedor diferente do modelo solicitado:
            # encaminha para o modelo padrão configurado para a plataforma.
            if not is_primary or (inst_provider and origin_provider and inst_provider != origin_provider):
                default = self._platform_default_model(instance)
                if default:
                    return default
            resolved = resolve_platform_listing_model(external_model) if external_model else ""
            return resolved or external_model or instance.get("model") or ""
        return instance.get("model") or ""

    def _ctx_per_slot(
        self, instance: Dict[str, Any], model_name: str = ""
    ) -> int:
        config = instance.get("config") or {}
        if (
            self._backend_type(instance) == "platform"
            and self._context_limit_resolver is not None
            and model_name
        ):
            try:
                platform_limit = self._context_limit_resolver(
                    instance, model_name
                )
            except Exception as exc:
                logger.warning(
                    "[proxy] failed to resolve context limit backend=%s model=%s: %s",
                    self._backend_id(instance), model_name, exc,
                )
            else:
                if isinstance(platform_limit, int) and platform_limit > 0:
                    return platform_limit
                if platform_limit == 0:
                    # O catalogo do provedor existe, mas este modelo concreto
                    # nao pertence a ele: backend incompativel, nao "desconhecido".
                    return 0
                return UNKNOWN_PLATFORM_CONTEXT_LIMIT
        ctx = config.get("context_size") or DEFAULT_CONTEXT_SIZE
        slots = config.get("parallel_slots") or DEFAULT_PARALLEL_SLOTS
        return int(ctx) // max(1, int(slots))

    def _find_primary(
        self, instances: List[Dict[str, Any]], settings: dict
    ) -> Optional[Dict[str, Any]]:
        primary_backend_id = normalize_backend_id(settings.get("primary_backend_id"))
        if primary_backend_id:
            matches = [
                inst for inst in instances
                if self._backend_id(inst) == primary_backend_id
                or self._config_backend_id(inst) == primary_backend_id
            ]
            if not matches:
                return None
            return min(matches, key=lambda i: i["port"])
        primary_model_path = settings.get("primary_model_path")
        if not primary_model_path:
            return None
        norm = normalize_model_path(primary_model_path)
        matches = [
            inst for inst in instances
            if normalize_model_path(inst.get("model_path") or "") == norm
        ]
        if not matches:
            return None
        # Duas instâncias do mesmo model_path: resolve para a de menor porta (ADR-005)
        return min(matches, key=lambda i: i["port"])

    def _find_requested_primary(
        self, instances: List[Dict[str, Any]], requested_model: str,
        alias_target: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Resolve o principal dinamico indicado pelo campo ``model``."""
        if not requested_model:
            return None
        if alias_target:
            if self._requested_primary_resolver is not None:
                resolved = self._requested_primary_resolver(instances, requested_model)
                if resolved is not None:
                    return resolved
            provider = platform_provider_for_listing(requested_model)
            matches = [instance for instance in instances if (
                instance.get("model") == requested_model
                or instance.get("model_path") == requested_model
                or (provider and instance.get("provider") == provider)
            )]
            if matches:
                return min(matches, key=lambda instance: instance["port"])
        origin = _model_origin_provider(requested_model)
        if origin:
            native = [instance for instance in instances
                      if self._backend_type(instance) == "platform"
                      and instance.get("provider") == origin
                      and self._backend_available(instance)
                      and self._backend_flags(self._config.get_config(), instance)[0]]
            if native:
                return min(native, key=lambda instance: instance["port"])
            alternatives = [instance for instance in instances
                            if self._backend_type(instance) == "platform"
                            and self._backend_available(instance)
                            and self._backend_flags(self._config.get_config(), instance)[0]]
            if alternatives:
                return min(alternatives, key=lambda instance: instance["port"])
        if self._requested_primary_resolver is not None:
            resolved = self._requested_primary_resolver(instances, requested_model)
            if resolved is not None:
                return resolved
        requested_norm = normalize_model_path(requested_model)
        matches = [
            instance for instance in instances
            if instance.get("model") == requested_model
            or instance.get("model_path") == requested_model
            or (
                self._backend_type(instance) != "platform"
                and normalize_model_path(instance.get("model_path") or "")
                == requested_norm
            )
        ]
        platform_provider = platform_provider_for_listing(requested_model)
        if platform_provider:
            platform_matches = [
                instance
                for instance in instances
                if self._backend_type(instance) == "platform"
                and str(instance.get("provider") or "") == platform_provider
            ]
            if platform_matches:
                return min(platform_matches, key=lambda item: item["port"])
        return min(matches, key=lambda item: item["port"]) if matches else None

    def backends_snapshot(self) -> List[Dict[str, Any]]:
        """Visão administrativa dos backends (estados PRD F3)."""
        settings = self._settings()
        primary_backend_id = normalize_backend_id(settings.get("primary_backend_id"))
        primary_norm = (
            normalize_model_path(settings["primary_model_path"])
            if not primary_backend_id and settings.get("primary_model_path") else None
        )
        config = self._config.get_config()
        snapshot = []
        for inst in self._routing_instances(
            include_unavailable_ollama=True, include_starting=True
        ):
            port = inst["port"]
            model_path = inst.get("model_path")
            backend_id = self._backend_id(inst)
            backend_type = self._backend_type(inst)
            eligible, max_parallel = self._backend_flags(config, inst)
            if primary_backend_id:
                is_primary = (
                    backend_id == primary_backend_id
                    or self._config_backend_id(inst) == primary_backend_id
                )
            else:
                is_primary = (
                    primary_norm is not None
                    and normalize_model_path(model_path or "") == primary_norm
                )
            in_flight = self.in_flight_for(inst)
            cooldown_until = self._backend_cooldown_until(backend_id)
            # Check account-level rate limit for platform backends
            rate_limited_until = self._backend_rate_limited_until(backend_id)
            is_rate_limited = rate_limited_until is not None
            if backend_type == "platform":
                acc = inst.get("ollama_cloud_account")
                if acc is not None and hasattr(acc, "rate_limited_until"):
                    rlu = acc.rate_limited_until
                    if rlu is not None and time.time() < rlu:
                        is_rate_limited = True
                        account_until = datetime.fromtimestamp(rlu, timezone.utc)
                        if (
                            rate_limited_until is None
                            or account_until > rate_limited_until
                        ):
                            rate_limited_until = account_until
            if port in self._disabled_ports:
                state = "disabled"
            elif inst.get("status") == "starting":
                state = "starting"
            elif is_rate_limited:
                state = "rate_limited"
            elif cooldown_until is not None:
                state = "cooldown"
            elif not eligible and (backend_type == "platform" or not is_primary):
                state = "not_eligible"
            elif in_flight > 0:
                # Qualquer requisição ativa = OCUPADO na UI (roteamento
                # continua usando max_parallel em _candidates).
                state = "busy"
            else:
                state = "online"
            latency_ms = self._benchmark_latency(inst)
            gpu_name = gpu_label(inst)
            gpu_idx = inst.get("gpu_index")
            if gpu_idx is None:
                gpu_idx = gpu_primary_index(inst)
            snapshot.append({
                "port": port,
                "model": inst.get("model"),
                "model_path": model_path,
                "card_id": inst.get("card_id"),
                "backend_id": backend_id,
                "backend_type": backend_type,
                "config_backend_id": self._config_backend_id(inst),
                "provider": inst.get("provider"),
                "gpu": gpu_name,
                "gpu_index": gpu_idx,
                "gpu_util": inst.get("gpu_util"),
                "gpu_temp": inst.get("gpu_temp"),
                "role": "primary" if is_primary else "secondary",
                "state": state,
                "in_flight": in_flight,
                "max_parallel": max_parallel,
                # O limite configurado é a capacidade inicial. Sob pressão o
                # roteador admite mais trabalho; exponha a capacidade efetiva
                # para a UI não mostrar um contador enganoso (ex.: 3/1).
                "effective_parallel": max(max_parallel, in_flight),
                "capacity_mode": "dynamic",
                "ctx_per_slot": self._ctx_per_slot(inst),
                "startup_latency_ms": (
                    round(latency_ms, 1) if latency_ms is not None else None
                ),
                "benchmark_measured_at": self._benchmark_measured_at,
                "cooldown_until": (
                    _iso(cooldown_until) if cooldown_until is not None else None
                ),
                "rate_limited_until": (
                    _iso(rate_limited_until)
                    if rate_limited_until is not None else None
                ),
                "is_rate_limited": is_rate_limited,
            })
        snapshot.sort(
            key=lambda backend: (
                self._routing_priority(backend, primary_backend_id),
                0 if backend["role"] == "primary" else 1,
                backend["startup_latency_ms"] is None,
                backend["startup_latency_ms"] or float("inf"),
                backend["port"],
            )
        )
        rank = 1
        for backend in snapshot:
            if backend["role"] == "primary":
                backend["speed_rank"] = 0
            elif backend["startup_latency_ms"] is not None:
                backend["speed_rank"] = rank
                rank += 1
            else:
                backend["speed_rank"] = None
        return snapshot

    # ------------------------------------------------------------------
    # Seleção (ADR-001)
    # ------------------------------------------------------------------

    def _candidates(
        self,
        instances: List[Dict[str, Any]],
        config: dict,
        primary_port: Optional[int],
        needed_ctx: int,
        ignore_capacity: bool,
        exclude_ports: Optional[set] = None,
        exclude_backend_ids: Optional[set] = None,
        external_model: str = "",
        configured_primary_backend_id: str = "",
        required_capabilities: Any = None,
        allow_cross_provider: bool = False,
    ) -> List[Dict[str, Any]]:
        """Backends elegíveis para NOVA sessão (PRD F6)."""
        result = []
        all_instances = list(instances)
        requested_provider = platform_provider_for_listing(external_model)
        native_available = not requested_provider or any(
            self._backend_type(inst) == "platform"
            and str(inst.get("provider") or "") == requested_provider
            and self._backend_available(inst)
            and not (
                exclude_backend_ids
                and (
                    self._backend_id(inst) in exclude_backend_ids
                    or self._config_backend_id(inst) in exclude_backend_ids
                )
            )
            for inst in all_instances
        )
        known_ids = {self._backend_id(inst) for inst in all_instances}
        all_instances.extend(
            inst for inst in self._ollama_cloud_candidates(
                exclude_backend_ids=exclude_backend_ids
            )
            if self._backend_id(inst) not in known_ids
        )
        for inst in all_instances:
            port = inst["port"]
            backend_id = self._backend_id(inst)
            config_backend_id = self._config_backend_id(inst)
            if exclude_backend_ids and (
                backend_id in exclude_backend_ids
                or config_backend_id in exclude_backend_ids
            ):
                continue
            if exclude_ports and port in exclude_ports:
                continue
            if (
                requested_provider
                and native_available
                and not allow_cross_provider
                and self._backend_type(inst) == "platform"
                and str(inst.get("provider") or "") != requested_provider
            ):
                # Provider-qualified models (including aliases registered to
                # OpenCode Go) cannot be retried against another platform's
                # sidecar merely because several providers share its port.
                continue
            if not self._backend_available(inst):
                continue
            if not self._supports_required_capabilities(
                inst, required_capabilities
            ):
                continue
            eligible, max_parallel = self._backend_flags(config, inst)
            if configured_primary_backend_id:
                is_primary = (
                    backend_id == configured_primary_backend_id
                    or config_backend_id == configured_primary_backend_id
                )
            elif requested_provider and self._backend_type(inst) == "platform":
                # Codex and Antigravity use the same sidecar port. A port-only
                # comparison would mark both as primary and make the
                # secondary receive the wrong model/context metadata, removing
                # it from the candidate pool exactly when the primary is busy.
                is_primary = str(inst.get("provider") or "") == requested_provider
            else:
                is_primary = port == primary_port
            if not eligible and not is_primary:
                continue
            internal_model = self._internal_model(
                inst,
                external_model,
                is_primary,
            )
            if needed_ctx > self._ctx_per_slot(inst, internal_model):
                continue
            if not ignore_capacity and self.in_flight_for(inst) >= max_parallel:
                continue
            result.append(inst)
        return result

    def _pick_least_busy(
        self,
        candidates: List[Dict[str, Any]],
        primary_port: Optional[int] = None,
        primary_backend_id: Optional[str] = None,
        preferred_provider: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Escolhe sem enfileirar enquanto houver algum backend livre.

        A ordem de custo é: locais primeiro (principal local antes dos demais),
        depois o principal de plataforma, Ollama Cloud e outras plataformas.
        Isso mantém clouds como fallback quando houver capacidade local elegível.
        Ocupação, benchmark e afinidade desempatarão candidatos da mesma classe.
        """
        if not candidates:
            return None
        session_counts: Dict[str, int] = {}
        for session in self._sessions.values():
            sid = session.backend_id or f"port:{session.backend_port}"
            session_counts[sid] = session_counts.get(sid, 0) + 1

        def routing_priority(instance: Dict[str, Any]) -> int:
            return self._routing_priority(instance, primary_backend_id)

        return min(
            candidates,
            key=lambda i: (
                routing_priority(i),
                0 if self.in_flight_for(i) == 0 else 1,
                self.in_flight_for(i),
                session_counts.get(self._backend_id(i), 0),
                self._benchmark_latency(i) is None,
                self._benchmark_latency(i) or float("inf"),
                1 if (primary_port is not None and i["port"] == primary_port) else 0,
                # (Task 07) Priorize Ollama Cloud accounts NOT in cooldown
                (
                    0 if (
                        i.get("backend_type") == "platform"
                        and i.get("provider") == "ollama-cloud"
                        and i.get("ollama_cloud_account") is not None
                        and i["ollama_cloud_account"].cooldown_until is None
                    ) else 1
                ),
                i["port"],
            ),
        )

    def _pick_for_dynamic_growth(
        self,
        candidates: List[Dict[str, Any]],
        config: dict,
        primary_backend_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Escolhe onde abrir capacidade adicional quando todos estão cheios.

        ``max_parallel_requests`` é a capacidade inicial (soft limit), não um
        teto. A classe do backend vem primeiro para manter a preferência por
        modelos locais; a carga relativa desempata dentro da mesma classe.
        """
        if not candidates:
            return None

        def load_key(instance: Dict[str, Any]) -> tuple:
            _, initial_capacity = self._backend_flags(config, instance)
            in_flight = self.in_flight_for(instance)
            custom_priority = self._settings().get("custom_priority") or []
            if custom_priority:
                routing_priority = self._routing_priority(
                    instance, primary_backend_id
                )
            else:
                backend_id = self._backend_id(instance)
                is_primary = bool(
                    primary_backend_id
                    and (
                        backend_id == primary_backend_id
                        or self._config_backend_id(instance)
                        == primary_backend_id
                    )
                )
                routing_priority = (
                    0
                    if self._backend_type(instance) != "platform"
                    else 1
                    if is_primary
                    else 2
                    if instance.get("provider") == "ollama-cloud"
                    else 3
                )
            return (
                routing_priority,
                in_flight / max(1, initial_capacity),
                self._benchmark_latency(instance) is None,
                self._benchmark_latency(instance) or float("inf"),
                in_flight,
                instance["port"],
            )

        return min(candidates, key=load_key)

    def _register_session_locked(
        self,
        affinity_key: str,
        instance: Dict[str, Any],
        external_model: str,
        tag: Optional[str],
        is_primary: bool = True,
    ) -> StickySession:
        now_iso = _iso(self._now())
        session = StickySession(
            affinity_key=affinity_key,
            backend_port=instance["port"],
            backend_model_path=instance.get("model_path") or "",
            external_model=external_model,
            internal_model=self._internal_model(
                instance, external_model, is_primary
            ),
            detected_tag=tag,
            created_at=now_iso,
            last_used_at=now_iso,
            backend_id=self._backend_id(instance),
            backend_type=self._backend_type(instance),
            provider=instance.get("provider"),
        )
        self._sessions[affinity_key] = session
        self._save_sessions()
        return session

    def _touch_session_locked(self, session: StickySession) -> None:
        session.last_used_at = _iso(self._now())
        session.request_count += 1
        self._unsaved_uses += 1
        if self._unsaved_uses >= PERSIST_EVERY_N_REQUESTS:
            self._save_sessions()

    def _busy_affinity_branch_locked(
        self,
        affinity_key: str,
        by_port: Dict[int, Dict[str, Any]],
        instances: List[Dict[str, Any]],
        config: dict,
        primary_port: int,
        primary_backend_id: str,
        needed_ctx: int,
        external_model: str,
        configured_primary_backend_id: str,
        required_capabilities: Any,
        _decision,
        _commit,
    ) -> Optional[RouteDecision]:
        """Ramifica uma afinidade ocupada para um backend livre.

        Sob concorrência, cada fluxo extra vira um ramo sticky próprio
        (chave-base#2, #3, ...) no backend menos ocupado. Isso vale também
        para afinidades explícitas: sticky preserva continuidade enquanto há
        capacidade, mas não deve concentrar chamadas num backend já cheio.
        Retorna None quando não há backend livre; o chamador então usa a
        capacidade dinâmica do sticky atual como fila de último recurso.
        """
        for n in range(2, MAX_HASH_BRANCHES + 1):
            branch_key = f"{affinity_key}#{n}"
            branch = self._sessions.get(branch_key)
            if branch is not None:
                b_inst = None
                if branch.backend_id:
                    b_inst = next(
                        (
                            i for i in instances
                            if self._backend_id(i) == branch.backend_id
                        ),
                        None,
                    )
                if b_inst is None:
                    b_inst = by_port.get(branch.backend_port)
                if b_inst is None or not self._backend_available(b_inst):
                    continue  # ramo órfão: deixa o TTL limpar
                b_internal_model = self._internal_model(
                    b_inst,
                    external_model,
                    self._backend_id(b_inst) == configured_primary_backend_id,
                )
                if needed_ctx > self._ctx_per_slot(b_inst, b_internal_model):
                    continue
                _, b_max = self._backend_flags(config, b_inst)
                if self.in_flight_for(b_inst) < b_max:
                    # Ramos persistidos podem ter sido criados no cloud quando
                    # nenhum local cabia ou estava livre. Reavalie a camada de
                    # custo antes de reutilizá-los: sticky preserva a conversa,
                    # mas não deve perpetuar gasto de cloud depois que um local
                    # compatível voltou a ficar disponível.
                    if self._backend_type(b_inst) == "platform":
                        local_candidates = [
                            candidate
                            for candidate in self._candidates(
                                instances,
                                config,
                                primary_port,
                                needed_ctx,
                                ignore_capacity=False,
                                external_model=external_model,
                                configured_primary_backend_id=(
                                    configured_primary_backend_id
                                ),
                                required_capabilities=required_capabilities,
                            )
                            if self._backend_type(candidate) != "platform"
                        ]
                        local_choice = self._pick_least_busy(
                            local_candidates,
                            primary_port,
                            primary_backend_id,
                        )
                        if local_choice is not None:
                            logger.info(
                                "[proxy] migrating sticky cloud branch to local "
                                "affinity_key=%s old_backend=%s new_backend=%s",
                                branch_key,
                                self._backend_id(b_inst),
                                self._backend_id(local_choice),
                            )
                            return _commit(
                                local_choice,
                                False,
                                "sticky_branch_local_preference",
                                branch,
                                key=branch_key,
                            )
                    return _commit(
                        b_inst, True, "sticky_branch", branch, key=branch_key
                    )
                continue  # ramo também ocupado: tenta o próximo
            candidates = self._candidates(
                instances, config, primary_port, needed_ctx,
                ignore_capacity=False,
                external_model=external_model,
                configured_primary_backend_id=configured_primary_backend_id,
                required_capabilities=required_capabilities,
            )
            chosen = self._pick_least_busy(
                candidates,
                primary_port,
                primary_backend_id,
                preferred_provider=next(
                    (
                        inst.get("provider")
                        for inst in instances
                        if self._backend_id(inst) == primary_backend_id
                    ),
                    None,
                ),
            )
            if chosen is None:
                return None
            reason = (
                "hash_branch"
                if affinity_key.startswith("hash:")
                else "sticky_busy_overflow"
            )
            logger.info(
                "[proxy] busy affinity branched affinity_key=%s "
                "branch=%s selected_backend=%s reason=%s",
                affinity_key, branch_key, chosen["port"], reason,
            )
            return _commit(chosen, False, reason, None, key=branch_key)
        return None

    async def plan_route(
        self,
        *,
        headers: Mapping[str, str],
        body: dict,
        client_ip: str,
        user_agent: str,
        prompt_tokens: Optional[int] = None,
        required_context: Optional[int] = None,
        token_count_source: str = "estimated",
        required_capabilities: Any = None,
        alias_target: bool = False,
    ) -> RoutePlan:
        """Planeja o roteamento de forma livre de efeitos colaterais.

        Não altera sessões sticky, não afeta contadores in_flight nem salva em disco.
        """
        settings = self._settings()
        max_wait = settings.get("max_wait_seconds", 30)
        deadline = asyncio.get_event_loop().time() + max_wait

        while True:
            async with self._lock:
                decision, wait_reason = self._resolve_locked(
                    settings=settings,
                    headers=headers,
                    body=body,
                    client_ip=client_ip,
                    user_agent=user_agent,
                    apply_side_effects=False,
                    ignore_capacity=False,
                    prompt_tokens=prompt_tokens,
                    required_context=required_context,
                    token_count_source=token_count_source,
                    required_capabilities=required_capabilities,
                    alias_target=alias_target,
                )
                if decision is not None:
                    return RoutePlan(
                        decision=decision,
                        commit_token=str(uuid.uuid4()),
                        created_at=_iso(self._now()),
                    )
            if asyncio.get_event_loop().time() >= deadline:
                raise ProxyError(
                    503,
                    wait_reason or "Todos os backends ocupados; tente novamente",
                    code="backend_busy",
                )
            await asyncio.sleep(BUSY_POLL_SECONDS)

    async def plan_larger_window(
        self,
        *,
        headers: Mapping[str, str],
        body: dict,
        client_ip: str,
        user_agent: str,
        current_limit: int,
        required_capabilities: Any,
        prompt_tokens: Optional[int] = None,
        required_context: Optional[int] = None,
        token_count_source: str = "estimated",
        candidate_evaluator: Optional[
            Callable[[Dict[str, Any]], Tuple[ModelLimits, FrozenSet[str]]]
        ] = None,
        fits_checker: Optional[
            Callable[[Dict[str, Any], int], bool]
        ] = None,
    ) -> Optional[RoutePlan]:
        """Planeja um desvio para backend de janela maior livre de efeitos colaterais.

        Procura um candidato elegível com janela estritamente maior que `current_limit`,
        com limite de contexto conhecido e que possua superset das `required_capabilities`.
        Não altera sticky sessions, in_flight nem salva em disco.
        """
        async with self._lock:
            self._expire_locked()
            affinity_key, tag = self.extract_affinity(headers, body, client_ip, user_agent)
            instances = self._routing_instances()
            config = self._config.get_config()
            settings = self._settings()

            requested_model = str(body.get("model") or "")
            requested_primary = self._find_requested_primary(instances, requested_model)
            configured_primary = self._find_primary(instances, settings)
            configured_backend_id = normalize_backend_id(
                settings.get("primary_backend_id")
            )
            if not configured_backend_id and settings.get("primary_model_path"):
                configured_backend_id = (
                    f"local:{normalize_model_path(settings['primary_model_path'])}"
                )

            primary = requested_primary or configured_primary
            primary_backend_id = (
                self._backend_id(primary) if primary else configured_backend_id
            )

            configured_primary_is_platform = configured_backend_id.startswith("platform:")
            if requested_primary is not None:
                external_model = requested_model or primary.get("model") or ""
            elif configured_primary_is_platform and requested_model:
                external_model = requested_model
            elif configured_primary is not None:
                external_model = configured_primary.get("model") or requested_model
            elif settings.get("primary_model_path"):
                external_model = Path(settings["primary_model_path"]).name
            else:
                external_model = requested_model

            if not external_model and primary:
                external_model = primary.get("model") or ""

            req_set: FrozenSet[str]
            if hasattr(required_capabilities, "as_set"):
                req_set = required_capabilities.as_set()
            elif isinstance(required_capabilities, (set, frozenset)):
                req_set = frozenset(required_capabilities)
            else:
                req_set = derive_required_capabilities(body).as_set()

            candidates_available = []
            candidates_all_capacity = []

            for inst in instances:
                if not self._backend_available(inst):
                    continue
                eligible, max_parallel = self._backend_flags(config, inst)
                is_primary = (
                    configured_primary is not None
                    and self._backend_id(inst) == configured_backend_id
                )
                if not eligible and not is_primary:
                    continue

                if candidate_evaluator is not None:
                    limits, caps = candidate_evaluator(inst)
                else:
                    limits = resolve_model_limits(inst)
                    caps = derive_target_capabilities(inst)

                # Requisito 2: Limite conhecido e estritamente maior que a janela atual
                if not limits.is_known or limits.context_tokens is None or limits.context_tokens <= current_limit:
                    continue

                # Requisito 3: Superset confirmado de capacidades
                if not req_set.issubset(caps):
                    continue

                # Requisito 4: Reavaliação no candidato
                if fits_checker is not None:
                    if not fits_checker(inst, limits.context_tokens):
                        continue
                else:
                    needed_ctx = (
                        int(required_context)
                        if required_context is not None
                        else int(self.estimate_prompt_tokens(body) * TOKEN_ESTIMATE_MARGIN)
                    )
                    if needed_ctx > limits.context_tokens:
                        continue

                candidates_all_capacity.append(inst)
                if self.in_flight_for(inst) < max_parallel:
                    candidates_available.append(inst)

            if not candidates_all_capacity:
                return None

            # Requisito 5: Escolha utilizando regras do roteador
            chosen = self._pick_least_busy(
                candidates_available or candidates_all_capacity,
                primary_backend_id=primary_backend_id or None,
                preferred_provider=(primary.get("provider") if primary else None),
            )
            if chosen is None:
                chosen = self._pick_for_dynamic_growth(
                    candidates_all_capacity, config, primary_backend_id
                )
            if chosen is None:
                return None

            chosen_is_primary = (
                configured_primary is not None
                and self._backend_id(chosen) == configured_backend_id
            )

            decision = RouteDecision(
                backend_port=chosen["port"],
                internal_model=self._internal_model(
                    chosen, external_model, chosen_is_primary
                ),
                external_model=external_model,
                affinity_key=affinity_key,
                detected_tag=tag,
                sticky_hit=False,
                reason="fallback_larger_window",
                rewrite=(
                    not chosen_is_primary
                    and self._backend_type(chosen) != "platform"
                ),
                prompt_tokens_estimated=(
                    int(prompt_tokens)
                    if prompt_tokens is not None
                    else self.estimate_prompt_tokens(body)
                ),
                required_context_tokens=(
                    int(required_context) if required_context is not None else 0
                ),
                token_count_source=token_count_source,
                gpu=gpu_label(chosen),
                backend_id=self._backend_id(chosen),
                backend_type=self._backend_type(chosen),
                provider=chosen.get("provider"),
            )

            return RoutePlan(
                decision=decision,
                commit_token=str(uuid.uuid4()),
                created_at=_iso(self._now()),
            )

    async def commit_route(self, plan: RoutePlan) -> RouteDecision:
        """Efetiva um RoutePlan sob lock após revalidação.

        Rejeita commits duplicados do mesmo plano e valida se o backend
        destino continua disponível. Em caso de plano obsoleto, levanta StaleRoutePlan.
        """
        async with self._lock:
            if plan.commit_token in self._committed_tokens:
                raise ProxyError(
                    400,
                    f"Plano com token {plan.commit_token[:8]} ja foi commitado.",
                    code="duplicate_commit",
                )

            decision = plan.decision
            instances = self._routing_instances()
            target_inst = None
            if decision.backend_id:
                target_inst = next(
                    (inst for inst in instances if self._backend_id(inst) == decision.backend_id),
                    None,
                )
            if target_inst is None:
                target_inst = next(
                    (inst for inst in instances if inst["port"] == decision.backend_port),
                    None,
                )

            if target_inst is None or not self._backend_available(target_inst):
                raise StaleRoutePlan(plan)

            # Revalidar capacidade de contexto do modelo
            needed_ctx = (
                decision.required_context_tokens
                if decision.required_context_tokens > 0
                else int(decision.prompt_tokens_estimated * TOKEN_ESTIMATE_MARGIN)
            )
            # O planejamento ja resolveu se a plataforma e primaria dinamica ou
            # secundaria e escolheu o modelo concreto. Recalcular isso apenas
            # contra o principal global pode trocar, no commit, Sol pelo modelo
            # padrao Luna sem alterar a decisao encaminhada.
            internal_model = decision.internal_model
            is_primary = internal_model == self._internal_model(
                target_inst, decision.external_model, True
            )
            if needed_ctx > self._ctx_per_slot(target_inst, internal_model):
                raise StaleRoutePlan(plan)

            # Efetivar a sessão sticky
            existing = self._sessions.get(decision.affinity_key)
            if existing is None:
                existing = self._register_session_locked(
                    decision.affinity_key,
                    target_inst,
                    decision.external_model,
                    decision.detected_tag,
                    is_primary,
                )
                logger.info(
                    "[proxy] new sticky session affinity_key=%s "
                    "selected_backend=%s reason=%s",
                    decision.affinity_key, target_inst["port"], decision.reason,
                )
            else:
                old_port = existing.backend_port
                old_routing_state = (
                    existing.backend_port,
                    existing.backend_model_path,
                    existing.external_model,
                    existing.internal_model,
                    existing.backend_id,
                    existing.backend_type,
                    existing.provider,
                )
                existing.backend_port = target_inst["port"]
                existing.backend_model_path = target_inst.get("model_path") or ""
                existing.external_model = decision.external_model
                existing.internal_model = internal_model
                existing.backend_id = self._backend_id(target_inst)
                existing.backend_type = self._backend_type(target_inst)
                existing.provider = target_inst.get("provider")
                if decision.detected_tag is not None:
                    existing.detected_tag = decision.detected_tag
                self._touch_session_locked(existing)
                new_routing_state = (
                    existing.backend_port,
                    existing.backend_model_path,
                    existing.external_model,
                    existing.internal_model,
                    existing.backend_id,
                    existing.backend_type,
                    existing.provider,
                )
                if new_routing_state != old_routing_state:
                    self._save_sessions()
                if old_port != target_inst["port"] and decision.reason.startswith("reassign"):
                    reason_name = (
                        "backend_down"
                        if "backend_down" in decision.reason
                        else ("context_limit" if "context_limit" in decision.reason else decision.reason)
                    )
                    logger.warning(
                        "[proxy] reassigned affinity_key=%s old_backend=%s "
                        "new_backend=%s reason=%s",
                        decision.affinity_key, old_port, target_inst["port"], reason_name,
                    )

            # Incrementar in_flight
            fk = self._flight_key(target_inst)
            self._in_flight[fk] = self._in_flight.get(fk, 0) + 1

            self._committed_tokens.add(plan.commit_token)

            return decision

    async def resolve(
        self,
        *,
        headers: Mapping[str, str],
        body: dict,
        client_ip: str,
        user_agent: str,
        dry_run: bool = False,
        required_capabilities: Any = None,
    ) -> RouteDecision:
        """Decide o backend para a requisição ao modelo principal (wrapper retrocompatível).

        Quando dry_run=False a decisão é commitada e reserva o slot (in-flight +1);
        o chamador DEVE chamar release(port, ...) ao concluir.
        """
        if dry_run:
            async with self._lock:
                settings = self._settings()
                decision, wait_reason = self._resolve_locked(
                    settings=settings,
                    headers=headers,
                    body=body,
                    client_ip=client_ip,
                    user_agent=user_agent,
                    apply_side_effects=False,
                    ignore_capacity=True,
                    required_capabilities=required_capabilities,
                )
                if decision is not None:
                    return decision
                raise ProxyError(503, wait_reason or "Nenhum backend disponivel")

        while True:
            plan = await self.plan_route(
                headers=headers,
                body=body,
                client_ip=client_ip,
                user_agent=user_agent,
                required_capabilities=required_capabilities,
            )
            try:
                return await self.commit_route(plan)
            except StaleRoutePlan:
                continue

    def _resolve_locked(
        self,
        *,
        settings: dict,
        headers: Mapping[str, str],
        body: dict,
        client_ip: str,
        user_agent: str,
        apply_side_effects: bool = True,
        ignore_capacity: bool = False,
        prompt_tokens: Optional[int] = None,
        required_context: Optional[int] = None,
        token_count_source: str = "estimated",
        required_capabilities: Any = None,
        alias_target: bool = False,
    ) -> Tuple[Optional[RouteDecision], Optional[str]]:
        """Uma tentativa de decisão sob o lock.

        Retorna (decision, None) em sucesso, (None, motivo) quando deve
        aguardar slot livre. Levanta ProxyError para falhas definitivas.
        """
        self._expire_locked()
        affinity_key, tag = self.extract_affinity(headers, body, client_ip, user_agent)
        est_tokens = (
            int(prompt_tokens)
            if prompt_tokens is not None
            else self.estimate_prompt_tokens(body)
        )
        needed_ctx = (
            int(required_context)
            if required_context is not None
            else int(est_tokens * TOKEN_ESTIMATE_MARGIN)
        )

        instances = self._routing_instances()
        config = self._config.get_config()
        requested_model = str(body.get("model") or "")
        requested_primary = self._find_requested_primary(
            instances, requested_model, alias_target=alias_target
        )
        configured_primary = self._find_primary(instances, settings)
        required_capability_set = self._required_capability_set(
            required_capabilities, body
        )
        configured_backend_id = normalize_backend_id(
            settings.get("primary_backend_id")
        )
        if not configured_backend_id and settings.get("primary_model_path"):
            configured_backend_id = (
                f"local:{normalize_model_path(settings['primary_model_path'])}"
            )

        if required_capability_set:
            capable_backend_exists = any(
                self._backend_available(inst)
                and self._supports_required_capabilities(
                    inst, required_capability_set
                )
                and (
                    self._backend_flags(config, inst)[0]
                    or self._backend_id(inst) == configured_backend_id
                    or self._config_backend_id(inst) == configured_backend_id
                )
                for inst in instances
            )
            if not capable_backend_exists:
                any_eligible_backend = any(
                    self._backend_available(inst)
                    and (
                        self._backend_flags(config, inst)[0]
                        or self._backend_id(inst) == configured_backend_id
                        or self._config_backend_id(inst) == configured_backend_id
                    )
                    for inst in instances
                )
                if any_eligible_backend and "vision" in required_capability_set:
                    raise ProxyError(
                        422,
                        "A requisicao contem imagem, mas nenhum modelo com "
                        "Vision ativo esta disponivel",
                        code="vision_backend_unavailable",
                    )
        # O modelo explicitamente invocado passa a ser o principal apenas
        # desta requisicao. A configuracao fixa e o fallback quando ``model``
        # nao identifica uma instancia online.
        primary = requested_primary or configured_primary
        dynamic_primary = requested_primary is not None
        if dynamic_primary:
            configured_backend_id = self._backend_id(primary)

        if configured_primary is not None and not dynamic_primary:
            primary_eligible, _ = self._backend_flags(config, configured_primary)
            if (
                self._backend_type(configured_primary) == "platform"
                and not primary_eligible
            ):
                raise ProxyError(
                    503,
                    "Backend de plataforma principal nao esta habilitado para o proxy.",
                    code="backend_not_eligible",
                )

        configured_primary_is_platform = configured_backend_id.startswith("platform:")
        if dynamic_primary:
            external_model = requested_model or primary.get("model") or ""
        elif configured_primary_is_platform and requested_model:
            external_model = requested_model
        elif configured_primary is not None:
            external_model = configured_primary.get("model") or requested_model
        elif settings.get("primary_model_path"):
            external_model = Path(settings["primary_model_path"]).name
        else:
            external_model = requested_model

        configured_primary_active = (
            primary is not None
            and self._backend_available(primary)
            and self._supports_required_capabilities(
                primary, required_capability_set
            )
        )
        if not configured_primary_active:
            fallback = self._candidates(
                instances,
                config,
                None,
                needed_ctx,
                ignore_capacity=ignore_capacity,
                exclude_backend_ids=(
                    {configured_backend_id} if configured_backend_id else None
                ),
                external_model=external_model,
                configured_primary_backend_id=configured_backend_id,
                required_capabilities=required_capability_set,
            )
            local_fallback = [
                instance for instance in fallback
                if self._backend_type(instance) != "platform"
            ]
            primary = self._pick_least_busy(
                local_fallback or fallback,
                primary_backend_id=configured_backend_id or None,
                preferred_provider=(
                    configured_primary.get("provider")
                    if configured_primary is not None else None
                ),
            )
            if primary is None:
                raise ProxyError(
                    503,
                    "Backend principal indisponivel e nenhum redundante esta online.",
                    code="no_backend",
                )

        primary_port = primary["port"]
        primary_backend_id = self._backend_id(primary)

        def _is_primary_backend(instance: Dict[str, Any]) -> bool:
            return bool(
                configured_primary_active
                and self._backend_id(instance) == configured_backend_id
            )

        if not external_model:
            external_model = primary.get("model") or ""

        def _context_limit(instance: Dict[str, Any]) -> int:
            return self._ctx_per_slot(
                instance,
                self._internal_model(
                    instance, external_model, _is_primary_backend(instance)
                ),
            )

        # Faz a validacao uma unica vez, usando o modelo concreto que cada
        # backend executaria. O limite do Antigravity pode habilitar failover
        # para ele, mas nunca altera o limite do Luna no catalogo publico.
        eligible_context_limits = []
        for instance in instances:
            if not self._backend_available(instance):
                continue
            eligible, _ = self._backend_flags(config, instance)
            if not eligible and self._backend_id(instance) != configured_backend_id:
                continue
            eligible_context_limits.append(_context_limit(instance))
        if (
            eligible_context_limits
            and needed_ctx > max(eligible_context_limits)
        ):
            max_context = max(eligible_context_limits)
            raise ProxyError(
                413,
                "O contexto desta conversa excede o limite dos modelos "
                f"disponiveis (estimado: {est_tokens} tokens; "
                f"limite seguro: {max_context}).",
                code="context_too_large",
            )

        def _decision(
            instance: Dict[str, Any], sticky_hit: bool, reason: str,
            key: Optional[str] = None,
        ) -> RouteDecision:
            return RouteDecision(
                backend_port=instance["port"],
                internal_model=self._internal_model(
                    instance, external_model, _is_primary_backend(instance)
                ),
                external_model=external_model,
                affinity_key=key or affinity_key,
                detected_tag=tag,
                sticky_hit=sticky_hit,
                reason=reason,
                rewrite=(
                    not _is_primary_backend(instance)
                    and self._backend_type(instance) != "platform"
                ),
                prompt_tokens_estimated=est_tokens,
                required_context_tokens=needed_ctx,
                token_count_source=token_count_source,
                gpu=gpu_label(instance),
                backend_id=self._backend_id(instance),
                backend_type=self._backend_type(instance),
                provider=instance.get("provider"),
            )

        def _commit(
            instance: Dict[str, Any],
            sticky_hit: bool,
            reason: str,
            session: Optional[StickySession],
            key: Optional[str] = None,
        ) -> RouteDecision:
            key = key or affinity_key
            if apply_side_effects:
                created = session is None
                if session is None:
                    session = self._register_session_locked(
                        key, instance, external_model, tag,
                        _is_primary_backend(instance),
                    )
                    logger.info(
                        "[proxy] new sticky session affinity_key=%s "
                        "selected_backend=%s reason=%s",
                        key, instance["port"], reason,
                    )
                current_internal_model = self._internal_model(
                    instance, external_model, _is_primary_backend(instance)
                )
                routing_state = {
                    "backend_port": instance["port"],
                    "backend_model_path": instance.get("model_path") or "",
                    "external_model": external_model,
                    "internal_model": current_internal_model,
                    "backend_id": self._backend_id(instance),
                    "backend_type": self._backend_type(instance),
                    "provider": instance.get("provider"),
                }
                changed = any(
                    getattr(session, field) != value
                    for field, value in routing_state.items()
                )
                for field, value in routing_state.items():
                    setattr(session, field, value)
                if tag is not None:
                    session.detected_tag = tag
                self._touch_session_locked(session)
                if changed and not created:
                    # Mudancas de modelo/backend precisam aparecer de imediato
                    # no painel e sobreviver a um restart, sem aguardar o lote
                    # periodico de persistencia dos contadores.
                    self._save_sessions()
                fk = self._flight_key(instance)
                self._in_flight[fk] = self._in_flight.get(fk, 0) + 1
            return _decision(instance, sticky_hit, reason, key=key)

        by_port = {inst["port"]: inst for inst in instances}
        by_backend_id = {self._backend_id(inst): inst for inst in instances}
        existing = self._sessions.get(affinity_key)
        # Apenas a conversa principal fica vinculada ao modelo explicitamente
        # pedido pelo cliente. Filhos/subagentes repetem esse campo por heranca
        # do payload, mas devem voltar a entrar na politica normal de roteamento.
        is_main = tag is None or tag == MAIN_TAG

        if existing is not None:
            # Uma sessão persistida não pode atravessar famílias/provedores.
            # Isso evita reutilizar estado criado pelo bug antigo que misturava
            # Codex e Antigravity no mesmo sidecar (ou uma sessão de plataforma
            # quando o principal atual é local).
            stored_inst = None
            if existing.backend_id:
                stored_inst = by_backend_id.get(existing.backend_id)
            if stored_inst is None:
                stored_inst = by_port.get(existing.backend_port)
            session_type = self._backend_type(stored_inst) if stored_inst else (
                existing.backend_type or "local"
            )
            session_provider = (
                stored_inst.get("provider")
                if stored_inst is not None
                else existing.provider
            )
            primary_type = self._backend_type(primary)
            incompatible_session = (
                (session_type == "platform" and primary_type != "platform")
                or (session_type != "platform" and primary_type == "platform"
                    and bool(_model_origin_provider(requested_model)))
                or (
                    session_type == "platform"
                    and primary_type == "platform"
                    and session_provider != primary.get("provider")
                )
            )
            _, primary_max_parallel = self._backend_flags(config, primary)
            primary_has_capacity = (
                self._backend_available(primary)
                and (
                    ignore_capacity
                    or self.in_flight_for(primary) < primary_max_parallel
                )
                and self._supports_required_capabilities(
                    primary, required_capability_set
                )
                and needed_ctx <= _context_limit(primary)
            )
            # Durante failover ou saturação, mantenha a sessão no secundário enquanto o
            # principal estiver em cooldown ou sem vagas. A incompatibilidade invalida
            # sessões antigas quando o principal tem capacidade livre para atender.
            if (
                incompatible_session
                and primary_has_capacity
            ):
                logger.warning(
                    "[proxy] dropping incompatible sticky session "
                    "affinity_key=%s session=%s/%s primary=%s/%s",
                    affinity_key,
                    session_type,
                    session_provider,
                    primary_type,
                    primary.get("provider"),
                )
                if apply_side_effects:
                    self._sessions.pop(affinity_key, None)
                    self._save_sessions()
                existing = None

        if (
            existing is not None
            and existing.external_model != external_model
            and is_main
            and self._backend_available(primary)
            and needed_ctx <= _context_limit(primary)
        ):
            # Uma troca explícita do campo model é uma nova origem solicitada
            # pelo cliente, não um retorno automático provocado por capacidade.
            return _commit(
                primary, False, "requested_model_changed", existing
            ), None

        if (
            existing is not None
            and dynamic_primary
            and is_main
            and existing.backend_id != primary_backend_id
            and self._backend_available(primary)
            and self._supports_required_capabilities(
                primary, required_capability_set
            )
            and needed_ctx <= _context_limit(primary)
        ):
            _, primary_max_parallel = self._backend_flags(config, primary)
            if (
                ignore_capacity
                or self.in_flight_for(primary) < primary_max_parallel
            ):
                # Uma escolha explicita sempre volta ao modelo pedido quando
                # ele esta saudavel e livre. O sticky alternativo so persiste
                # enquanto o modelo solicitado estiver ocupado ou em falha.
                return _commit(
                    primary, False, "requested_model_available", existing
                ), None

        if (
            existing is not None
            and tag == CURSOR_SUBAGENT_TAG
            and existing.backend_id == primary_backend_id
        ):
            _, primary_max_parallel = self._backend_flags(config, primary)
            primary_has_capacity = (
                self._backend_available(primary)
                and (
                    ignore_capacity
                    or self.in_flight_for(primary) < primary_max_parallel
                )
                and self._supports_required_capabilities(
                    primary, required_capability_set
                )
                and needed_ctx <= _context_limit(primary)
            )
            if not primary_has_capacity:
                # Sessões de subagente no modelo principal só devem migrar para um
                # secundário se o principal estiver saturado (todas as vagas ocupadas)
                # ou indisponível.
                secondary_candidates = self._candidates(
                    instances,
                    config,
                    primary_port,
                    needed_ctx,
                    ignore_capacity=ignore_capacity,
                    exclude_backend_ids={primary_backend_id},
                    external_model=external_model,
                    configured_primary_backend_id=configured_backend_id,
                    required_capabilities=required_capability_set,
                )
                secondary_choice = self._pick_least_busy(
                    secondary_candidates,
                    primary_port,
                    primary_backend_id,
                    preferred_provider=primary.get("provider"),
                )
                if secondary_choice is not None:
                    return _commit(
                        secondary_choice,
                        False,
                        "cursor_subagent_primary_avoidance",
                        existing,
                    ), None

        if (
            existing is not None
            and primary is not None
            and self._backend_available(primary)
            and self._supports_required_capabilities(
                primary, required_capability_set
            )
            and needed_ctx <= _context_limit(primary)
            and self._backend_type(primary) != "platform"
            and existing.backend_id != self._backend_id(primary)
            and tag != CURSOR_SUBAGENT_TAG
            and (tag is None or tag == MAIN_TAG)
        ):
            # Uma sessão desviada para uma janela maior deve retornar ao
            # principal assim que a nova requisição voltar a caber nele.
            return _commit(
                primary, False, "sticky_return_primary", existing
            ), None

        if existing is not None:
            inst = None
            context_mismatch = False
            if existing.backend_id:
                inst = by_backend_id.get(existing.backend_id)
            if inst is None:
                inst = by_port.get(existing.backend_port)
            if inst is None:
                # Porta mudou (restart): re-vincula pelo model_path durável
                norm = normalize_model_path(existing.backend_model_path or "")
                inst = next(
                    (
                        i for i in instances
                        if normalize_model_path(i.get("model_path") or "") == norm
                    ),
                    None,
                )
                if inst is not None:
                    existing.backend_port = inst["port"]
            if inst is not None:
                existing.backend_port = inst["port"]
                existing.backend_id = self._backend_id(inst)
            if inst is not None and not self._backend_available(inst):
                inst = None
            if inst is not None and not self._supports_required_capabilities(
                inst, required_capability_set
            ):
                logger.info(
                    "[proxy] sticky backend lacks required capabilities "
                    "affinity_key=%s backend=%s required=%s",
                    affinity_key, self._backend_id(inst),
                    sorted(required_capability_set),
                )
                inst = None
            if inst is not None and needed_ctx > _context_limit(inst):
                context_mismatch = True
                logger.info(
                    "[proxy] sticky backend context insufficient "
                    "affinity_key=%s backend=%s needed=%s limit=%s",
                    affinity_key, self._backend_id(inst), needed_ctx,
                    _context_limit(inst),
                )
                inst = None
            if inst is not None:
                _, max_parallel = self._backend_flags(config, inst)
                if ignore_capacity:
                    return _decision(inst, True, "sticky"), None
                if self.in_flight_for(inst) >= max_parallel:
                    if tag is None or tag == MAIN_TAG:
                        # A continuação principal mantém o backend de origem,
                        # mesmo se a chamada anterior ainda estiver terminando.
                        # Filhos do Cursor possuem afinidades próprias.
                        return _commit(
                            inst, True, "sticky_origin_capacity", existing
                        ), None
                    # Backend sticky cheio: preserve a chave-base no backend
                    # original e direcione a chamada concorrente para um ramo
                    # sticky no próximo backend livre. Se todos estiverem cheios,
                    # a capacidade dinâmica continua sendo o último recurso.
                    branched = self._busy_affinity_branch_locked(
                        affinity_key, by_port, instances, config,
                        primary_port, primary_backend_id, needed_ctx,
                        external_model, configured_backend_id,
                        required_capability_set,
                        _decision, _commit,
                    )
                    if branched is not None:
                        return branched, None
                    return _commit(
                        inst, True, "sticky_dynamic_capacity", existing
                    ), None
                return _commit(inst, True, "sticky", existing), None
            # Backend caiu/desabilitado: reatribui UMA vez (PRD F7)
            old_port = existing.backend_port
            subagent_exclusions = (
                {primary_backend_id}
                if tag == CURSOR_SUBAGENT_TAG and primary_backend_id
                else None
            )
            candidates = self._candidates(
                instances, config, primary_port, needed_ctx,
                ignore_capacity=ignore_capacity,
                external_model=external_model,
                configured_primary_backend_id=configured_backend_id,
                exclude_backend_ids=subagent_exclusions,
                required_capabilities=required_capability_set,
            )
            new_inst = self._pick_least_busy(
                candidates,
                primary_port,
                primary_backend_id,
                preferred_provider=primary.get("provider"),
            )
            if new_inst is None:
                fallback = self._candidates(
                    instances, config, primary_port, needed_ctx,
                    ignore_capacity=True,
                    external_model=external_model,
                    configured_primary_backend_id=configured_backend_id,
                    exclude_backend_ids=subagent_exclusions,
                    required_capabilities=required_capability_set,
                )
                if not fallback and subagent_exclusions:
                    # O primário é o último recurso: um subagente não deve
                    # voltar ao mesmo modelo só porque o secundário esgotou
                    # capacidade momentaneamente.
                    fallback = self._candidates(
                        instances, config, primary_port, needed_ctx,
                        ignore_capacity=True,
                        external_model=external_model,
                        configured_primary_backend_id=configured_backend_id,
                        required_capabilities=required_capability_set,
                    )
                if not fallback:
                    raise ProxyError(
                        503, "Nenhum backend com contexto suficiente disponivel",
                        code="no_backend",
                    )
                new_inst = self._pick_for_dynamic_growth(
                    fallback, config, primary_backend_id
                )
            reassign_reason = (
                "reassign_context_limit"
                if context_mismatch else "reassign_backend_down"
            )
            if not context_mismatch:
                logger.warning("[proxy] backend %s unavailable", old_port)
            if apply_side_effects:
                existing.backend_port = new_inst["port"]
                existing.backend_model_path = new_inst.get("model_path") or ""
                existing.internal_model = self._internal_model(
                    new_inst, existing.external_model,
                    _is_primary_backend(new_inst),
                )
                existing.backend_id = self._backend_id(new_inst)
                existing.backend_type = self._backend_type(new_inst)
                existing.provider = new_inst.get("provider")
                self._save_sessions()
                logger.warning(
                    "[proxy] reassigned affinity_key=%s old_backend=%s "
                    "new_backend=%s reason=%s",
                    affinity_key, old_port, new_inst["port"],
                    "context_limit" if context_mismatch else "backend_down",
                )
            return _commit(new_inst, False, reassign_reason, existing), None

        # ---------------- Nova sessão ----------------
        primary_backend_id = self._backend_id(primary)

        # Quando o administrador ordenou os cards, essa lista passa a ser a
        # política explícita para novas sessões. Requisições que nomeiam um
        # modelo específico continuam fora desta regra e tentam esse modelo.
        custom_priority = self._settings().get("custom_priority") or []
        # O campo ``model`` e uma instrucao explicita da requisicao. Mesmo
        # quando ele aponta para o principal configurado, a ordenacao visual
        # dos cards nao pode redireciona-lo silenciosamente para outro modelo.
        requested_overrides_configured = bool(
            dynamic_primary
            and (
                self._backend_type(primary) == "platform"
                or configured_primary is None
                or self._backend_id(primary)
                != self._backend_id(configured_primary)
            )
        )
        if custom_priority and not requested_overrides_configured:
            ordered_candidates = self._candidates(
                instances,
                config,
                primary_port,
                needed_ctx,
                ignore_capacity=ignore_capacity,
                external_model=external_model,
                configured_primary_backend_id=configured_backend_id,
                required_capabilities=required_capability_set,
            )
            ordered_choice = self._pick_least_busy(
                ordered_candidates,
                primary_port,
                primary_backend_id,
                preferred_provider=primary.get("provider"),
            )
            if ordered_choice is not None:
                return _commit(
                    ordered_choice, False, "custom_priority", None
                ), None

        if is_main:
            # Conversa principal prefere locais; se o principal tambem for
            # local, ele continua sendo a primeira escolha. Um modelo
            # explicitamente pedido, porem, sempre e tentado antes.
            if (
                self._backend_type(primary) == "platform"
                and not dynamic_primary
            ):
                local_candidates = [
                    candidate
                    for candidate in self._candidates(
                        instances,
                        config,
                        primary_port,
                        needed_ctx,
                        ignore_capacity=ignore_capacity,
                        exclude_backend_ids={primary_backend_id},
                        external_model=external_model,
                        configured_primary_backend_id=configured_backend_id,
                        required_capabilities=required_capability_set,
                    )
                    if self._backend_type(candidate) != "platform"
                ]
                local_choice = self._pick_least_busy(
                    local_candidates,
                    primary_port,
                    primary_backend_id,
                    preferred_provider=primary.get("provider"),
                )
                if local_choice is not None:
                    return _commit(
                        local_choice, False, "local_preference", None
                    ), None
            if (
                self._backend_available(primary)
                and self._supports_required_capabilities(
                    primary, required_capability_set
                )
            ):
                _, max_parallel = self._backend_flags(config, primary)
                primary_ctx_ok = needed_ctx <= _context_limit(primary)
                if primary_ctx_ok:
                    if ignore_capacity or self.in_flight_for(primary) < max_parallel:
                        return _commit(primary, False, "main_preference", None), None
                    # PRD F7: sessão NOVA não espera backend ocupado —
                    # transborda para um secundário elegível livre.
                    overflow = self._candidates(
                        instances, config, primary_port, needed_ctx,
                        ignore_capacity=False,
                        exclude_backend_ids={primary_backend_id},
                        external_model=external_model,
                        configured_primary_backend_id=configured_backend_id,
                        required_capabilities=required_capability_set,
                    )
                    chosen = self._pick_least_busy(
                        overflow,
                        primary_port,
                        primary_backend_id,
                        preferred_provider=primary.get("provider"),
                    )
                    if chosen is not None:
                        return _commit(
                            chosen, False, "primary_busy_overflow", None
                        ), None
                    expandable = self._candidates(
                        instances, config, primary_port, needed_ctx,
                        ignore_capacity=True,
                        external_model=external_model,
                        configured_primary_backend_id=configured_backend_id,
                        required_capabilities=required_capability_set,
                    )
                    chosen = self._pick_for_dynamic_growth(
                        expandable, config, primary_backend_id
                    )
                    if chosen is not None:
                        return _commit(
                            chosen, False, "dynamic_capacity", None
                        ), None
                    raise ProxyError(
                        503, "Nenhum backend com contexto suficiente disponivel",
                        code="no_backend",
                    )
            # Principal desabilitado ou sem contexto: least-busy nos demais
            candidates = self._candidates(
                instances, config, primary_port, needed_ctx,
                ignore_capacity=ignore_capacity,
                exclude_backend_ids={primary_backend_id},
                external_model=external_model,
                configured_primary_backend_id=configured_backend_id,
                required_capabilities=required_capability_set,
            )
            chosen = self._pick_least_busy(
                candidates,
                primary_port,
                primary_backend_id,
                preferred_provider=primary.get("provider"),
            )
            if chosen is None:
                raise ProxyError(
                    503, "Nenhum backend disponivel para a conversa principal",
                    code="no_backend",
                )
            return _commit(chosen, False, "least_busy", None), None

        if tag == CURSOR_SUBAGENT_TAG and not (alias_target or _model_origin_provider(requested_model)):
            # Cursor não envia um ID explícito para filhos, mas inclui um
            # marcador estável no prompt. Esses trabalhos delegados devem
            # consumir primeiro a capacidade local e preservar a plataforma
            # solicitada para a continuação do agente pai.
            local_candidates = [
                candidate
                for candidate in self._candidates(
                    instances,
                    config,
                    primary_port,
                    needed_ctx,
                    ignore_capacity=ignore_capacity,
                    external_model=external_model,
                    configured_primary_backend_id=configured_backend_id,
                    required_capabilities=required_capability_set,
                )
                if self._backend_type(candidate) != "platform"
            ]
            local_choice = self._pick_least_busy(
                local_candidates,
                primary_port,
                primary_backend_id,
            )
            if local_choice is not None:
                return _commit(
                    local_choice,
                    False,
                    "cursor_subagent_local_preference",
                    None,
                ), None

            # Se não houver capacidade local disponível, verifica se o backend
            # principal tem vagas paralelas livres (max_parallel_requests > in_flight).
            # Com capacidade livre no principal, atende diretamente nele.
            _, primary_max_parallel = self._backend_flags(config, primary)
            if (
                self._backend_available(primary)
                and self._supports_required_capabilities(
                    primary, required_capability_set
                )
                and needed_ctx <= _context_limit(primary)
                and (
                    ignore_capacity
                    or self.in_flight_for(primary) < primary_max_parallel
                )
            ):
                return _commit(
                    primary,
                    False,
                    "main_preference",
                    None,
                ), None

            # Apenas quando o primário estiver saturado ou indisponível,
            # recorre a provedores secundários compatíveis.
            secondary_candidates = self._candidates(
                instances,
                config,
                primary_port,
                needed_ctx,
                ignore_capacity=ignore_capacity,
                exclude_backend_ids={primary_backend_id},
                external_model=external_model,
                configured_primary_backend_id=configured_backend_id,
                required_capabilities=required_capability_set,
            )
            secondary_choice = self._pick_least_busy(
                secondary_candidates,
                primary_port,
                primary_backend_id,
                preferred_provider=primary.get("provider"),
            )
            if secondary_choice is not None:
                return _commit(
                    secondary_choice,
                    False,
                    "cursor_subagent_secondary_preference",
                    None,
                ), None

        # Subagente segue a mesma prioridade local-first. Se o principal for
        # local, ele ainda e tentado antes dos secundarios locais.
        if (
            self._backend_type(primary) == "platform"
            and not is_main
            and not _model_origin_provider(requested_model)
            and not alias_target
        ):
            local_candidates = [
                candidate
                for candidate in self._candidates(
                    instances,
                    config,
                    primary_port,
                    needed_ctx,
                    ignore_capacity=ignore_capacity,
                    exclude_backend_ids={primary_backend_id},
                    external_model=external_model,
                    configured_primary_backend_id=configured_backend_id,
                    required_capabilities=required_capability_set,
                )
                if self._backend_type(candidate) != "platform"
            ]
            local_choice = self._pick_least_busy(
                local_candidates,
                primary_port,
                primary_backend_id,
                preferred_provider=primary.get("provider"),
            )
            if local_choice is not None:
                return _commit(
                    local_choice, False, "subagent_local_preference", None
                ), None

        if (
            self._backend_available(primary)
            and self._supports_required_capabilities(
                primary, required_capability_set
            )
        ):
            _, max_parallel = self._backend_flags(config, primary)
            primary_ctx_ok = needed_ctx <= _context_limit(primary)
            if primary_ctx_ok:
                if ignore_capacity or self.in_flight_for(primary) < max_parallel:
                    return _commit(primary, False, "subagent_main_preference", None), None

        # Primary ocupado ou desabilitado — least-busy entre secundários
        candidates = self._candidates(
            instances, config, primary_port, needed_ctx,
            ignore_capacity=ignore_capacity,
            exclude_backend_ids={primary_backend_id},
            external_model=external_model,
            configured_primary_backend_id=configured_backend_id,
            required_capabilities=required_capability_set,
        )
        chosen = self._pick_least_busy(
            candidates,
            primary_port,
            primary_backend_id,
            preferred_provider=primary.get("provider"),
        )
        if chosen is None:
            any_eligible = self._candidates(
                instances, config, primary_port, needed_ctx,
                ignore_capacity=True,
                external_model=external_model,
                configured_primary_backend_id=configured_backend_id,
                required_capabilities=required_capability_set,
            )
            if not any_eligible:
                raise ProxyError(
                    503, "Nenhum backend com contexto suficiente disponivel",
                    code="no_backend",
                )
            chosen = self._pick_for_dynamic_growth(
                any_eligible, config, primary_backend_id
            )
            if chosen is None:
                raise ProxyError(
                    503, "Nenhum backend com contexto suficiente disponivel",
                    code="no_backend",
                )
            return _commit(chosen, False, "dynamic_capacity", None), None
        return _commit(chosen, False, "subagent_least_busy", None), None

    # ------------------------------------------------------------------
    # Reassign administrativo
    # ------------------------------------------------------------------

    async def reassign(
        self, affinity_key: str, *, exclude_current: bool = False,
        exclude_backend_ids: Optional[set] = None,
        reason: str = "reassign_admin",
        prompt_tokens: int = 0,
        required_context: int = 0,
        token_count_source: str = "estimated",
        required_capabilities: Any = None,
    ) -> Optional[RouteDecision]:
        """Força a sessão a migrar para o melhor backend disponível.

        `exclude_current=True` / `exclude_backend_ids` evita reescolher backends
        que acabaram de falhar (conexão ou HTTP 429/502/503/504). O botão
        administrativo usa o padrao: o principal tem prioridade mesmo que a
        sessão ja esteja nele.
        """
        async with self._lock:
            session = self._sessions.get(affinity_key)
            if session is None:
                return None
            settings = self._settings()
            instances = self._routing_instances()
            primary = self._find_primary(instances, settings)
            config = self._config.get_config()
            required_capability_set = self._required_capability_set(
                required_capabilities
            )
            primary_backend_id = (
                self._backend_id(primary)
                if primary is not None
                else normalize_backend_id(settings.get("primary_backend_id"))
            )
            if not primary_backend_id and settings.get("primary_model_path"):
                primary_backend_id = (
                    f"local:{normalize_model_path(settings['primary_model_path'])}"
                )
            excluded: set = set(exclude_backend_ids or ())
            if exclude_current and session.backend_id and len(instances) > 1:
                excluded.add(session.backend_id)

            chosen = None
            candidates = self._candidates(
                instances, config, primary["port"] if primary else None,
                max(0, int(required_context)),
                ignore_capacity=True,
                exclude_backend_ids=excluded or None,
                external_model=session.external_model,
                required_capabilities=required_capability_set,
                allow_cross_provider=True,
            )
            if _model_origin_provider(session.external_model):
                platforms = [inst for inst in candidates
                             if self._backend_type(inst) == "platform"]
                if platforms:
                    native = [inst for inst in platforms if inst.get("provider")
                              == _model_origin_provider(session.external_model)]
                    chosen = self._pick_for_dynamic_growth(
                        native or platforms, config, primary_backend_id
                    )
            if primary is not None and self._backend_type(primary) == "platform":
                local_candidates = [
                    inst for inst in candidates
                    if self._backend_type(inst) != "platform"
                ]
                if chosen is None and local_candidates:
                    chosen = self._pick_for_dynamic_growth(
                        local_candidates, config, primary_backend_id,
                    )
            if (
                chosen is None
                and primary is not None
                and self._backend_type(primary) != "platform"
                and self._backend_available(primary)
                and self._supports_required_capabilities(
                    primary, required_capability_set
                )
                and self._backend_id(primary) not in excluded
                and (
                    required_context <= 0
                    or required_context
                    <= self._ctx_per_slot(
                        primary,
                        self._internal_model(
                            primary, session.external_model, True
                        ),
                    )
                )
            ):
                _, primary_max = self._backend_flags(config, primary)
                if self.in_flight_for(primary) < primary_max:
                    chosen = primary

            if chosen is None:
                # Secundários locais primeiro para evitar custo de cloud.
                local_candidates = [
                    inst for inst in candidates
                    if self._backend_type(inst) != "platform"
                ]
                if local_candidates:
                    chosen = self._pick_for_dynamic_growth(
                        local_candidates, config, primary_backend_id,
                    )
            if chosen is None:
                # Sem local elegível, mantenha afinidade de provedor dentro
                # da camada cloud antes de atravessar para outra plataforma.
                preferred_provider = session.provider
                preferred_candidates = [
                    inst for inst in candidates
                    if preferred_provider
                    and inst.get("provider") == preferred_provider
                ]
                chosen = self._pick_for_dynamic_growth(
                    preferred_candidates or candidates,
                    config, primary_backend_id,
                )
            if chosen is None:
                if required_context > 0:
                    capacity_agnostic = self._candidates(
                        instances,
                        config,
                        primary["port"] if primary else None,
                        0,
                        ignore_capacity=True,
                        exclude_backend_ids=excluded or None,
                        external_model=session.external_model,
                        configured_primary_backend_id=primary_backend_id,
                        required_capabilities=required_capability_set,
                        allow_cross_provider=True,
                    )
                    if capacity_agnostic:
                        raise ProxyError(
                            413,
                            "O contexto excede o limite dos backends restantes",
                            code="context_too_large",
                        )
                raise ProxyError(503, "Nenhum backend disponivel para reassign",
                                 code="no_backend")
            old_port = session.backend_port
            chosen_is_primary = (
                primary is not None
                and self._backend_id(chosen) == self._backend_id(primary)
            )
            session.backend_port = chosen["port"]
            session.backend_model_path = chosen.get("model_path") or ""
            session.internal_model = self._internal_model(
                chosen, session.external_model, chosen_is_primary
            )
            session.backend_id = self._backend_id(chosen)
            session.backend_type = self._backend_type(chosen)
            session.provider = chosen.get("provider")
            session.last_used_at = _iso(self._now())
            self._save_sessions()
            logger.warning(
                "[proxy] reassigned affinity_key=%s old_backend=%s "
                "new_backend=%s reason=%s",
                affinity_key, old_port, chosen["port"], reason,
            )
            return RouteDecision(
                backend_port=chosen["port"],
                internal_model=self._internal_model(
                    chosen, session.external_model, chosen_is_primary
                ),
                external_model=session.external_model,
                affinity_key=affinity_key,
                detected_tag=session.detected_tag,
                sticky_hit=False,
                reason=reason,
                rewrite=(
                    not chosen_is_primary
                    and self._backend_type(chosen) != "platform"
                ),
                prompt_tokens_estimated=max(0, int(prompt_tokens)),
                required_context_tokens=max(0, int(required_context)),
                token_count_source=token_count_source,
                gpu=gpu_label(chosen),
                backend_id=self._backend_id(chosen),
                backend_type=self._backend_type(chosen),
                provider=chosen.get("provider"),
            )

    async def reassign_to_local_last_resort(
        self,
        affinity_key: str,
        *,
        prompt_tokens: int = 0,
        required_context: int = 0,
        token_count_source: str = "estimated",
        required_capabilities: Any = None,
    ) -> Optional[RouteDecision]:
        """Enfileira no melhor local saudável quando o failover se esgota.

        Este caminho ignora participação no Smart Proxy e capacidade ocupada,
        mas preserva os requisitos de contexto e capacidades da requisição.
        """
        async with self._lock:
            session = self._sessions.get(affinity_key)
            if session is None:
                return None
            required = self._required_capability_set(required_capabilities)
            needed_ctx = max(0, int(required_context))
            local_candidates = []
            for instance in self._routing_instances():
                if self._backend_type(instance) == "platform":
                    continue
                if not self._backend_available(instance):
                    continue
                if not self._supports_required_capabilities(instance, required):
                    continue
                internal_model = self._internal_model(
                    instance, session.external_model, False
                )
                if needed_ctx > self._ctx_per_slot(instance, internal_model):
                    continue
                local_candidates.append(instance)
            if not local_candidates:
                return None

            config = self._config.get_config()
            settings = self._settings()
            primary_backend_id = normalize_backend_id(
                settings.get("primary_backend_id")
            )
            if not primary_backend_id and settings.get("primary_model_path"):
                primary_backend_id = (
                    f"local:{normalize_model_path(settings['primary_model_path'])}"
                )
            chosen = self._pick_for_dynamic_growth(
                local_candidates, config, primary_backend_id
            )
            if chosen is None:
                return None

            old_port = session.backend_port
            session.backend_port = chosen["port"]
            session.backend_model_path = chosen.get("model_path") or ""
            session.internal_model = self._internal_model(
                chosen, session.external_model, False
            )
            session.backend_id = self._backend_id(chosen)
            session.backend_type = "local"
            session.provider = None
            session.last_used_at = _iso(self._now())
            self._save_sessions()
            logger.warning(
                "[proxy] local last resort affinity_key=%s old_backend=%s "
                "new_backend=%s in_flight=%s",
                affinity_key,
                old_port,
                chosen["port"],
                self.in_flight_for(chosen),
            )
            return RouteDecision(
                backend_port=chosen["port"],
                internal_model=session.internal_model,
                external_model=session.external_model,
                affinity_key=affinity_key,
                detected_tag=session.detected_tag,
                sticky_hit=False,
                reason="local_last_resort_queue",
                rewrite=True,
                prompt_tokens_estimated=max(0, int(prompt_tokens)),
                required_context_tokens=needed_ctx,
                token_count_source=token_count_source,
                gpu=gpu_label(chosen),
                backend_id=self._backend_id(chosen),
                backend_type="local",
                provider=None,
            )
