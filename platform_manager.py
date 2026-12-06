"""Platform integration catalog and startup-only executable detection."""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import platform
import re
import signal
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from paths import INSTALL_ROOT

# Filho de "automanager" para herdar os handlers do manager.log —
# getLogger(__name__) deixava warnings deste módulo invisíveis.
logger = logging.getLogger("automanager.platform")

_IS_WINDOWS = platform.system() == "Windows"


ExecutableResolver = Callable[[str], Optional[str]]
HealthChecker = Callable[[int], bool]
PortChecker = Callable[[int], bool]
PopenFactory = Callable[..., subprocess.Popen]


@dataclass(frozen=True)
class PlatformDefinition:
    backend_id: str
    provider: str
    display_name: str
    command_candidates: tuple[str, ...]
    has_cli: bool = True


@dataclass(frozen=True)
class ExecutableDetection:
    detected: bool
    command: Optional[str] = None
    path: Optional[str] = None
    reason: Optional[str] = None


# ---------------------------------------------------------------------------
# Platforms without a local CLI executable (e.g. Ollama Cloud)
# ---------------------------------------------------------------------------

DEFAULT_GENERIC_OPENAI_DEFINITION = PlatformDefinition(
    backend_id="platform:generic-openai",
    provider="generic-openai",
    display_name="Generic OpenAI",
    command_candidates=(),  # no CLI
    has_cli=False,
)

DEFAULT_OLLAMA_CLOUD_DEFINITION = PlatformDefinition(
    backend_id="platform:ollama-cloud",
    provider="ollama-cloud",
    display_name="Ollama Cloud",
    command_candidates=(),  # no CLI
    has_cli=False,
)

DEFAULT_PLATFORM_DEFINITIONS: tuple[PlatformDefinition, ...] = (
    PlatformDefinition(
        backend_id="platform:codex",
        provider="codex",
        display_name="Codex",
        command_candidates=("codex", "codex.cmd", "codex.exe"),
    ),
    PlatformDefinition(
        backend_id="platform:claude-code",
        provider="claude",
        display_name="Claude Code",
        command_candidates=("claude", "claude.cmd", "claude.exe"),
    ),
    PlatformDefinition(
        backend_id="platform:google-antigravity",
        provider="antigravity",
        display_name="Google Antigravity",
        command_candidates=("agy", "antigravity", "antigravity.cmd", "antigravity.exe"),
    ),
    PlatformDefinition(
        backend_id="platform:cursor",
        provider="cursor",
        display_name="Cursor",
        command_candidates=("agent", "cursor-agent", "agent.exe", "cursor-agent.exe"),
    ),
    DEFAULT_OLLAMA_CLOUD_DEFINITION,
    DEFAULT_GENERIC_OPENAI_DEFINITION,
)

DEFAULT_CLIPROXY_CANDIDATES = (
    "CLIProxyAPI",
    "CLIProxyAPI.exe",
    "cli-proxy-api",
    "cli-proxy-api.exe",
    "cliproxyapi",
    "cliproxyapi.exe",
)

CLIPROXY_DEFAULT_PORT = 8317

# owned_by retornado pelo CLIProxyAPI em GET /v1/models por integração.
PLATFORM_MODEL_LISTING_MARKER = "-custom"
PLATFORM_MODEL_LISTING_SUFFIX = ".gguf"

# Substrings que o Cursor BYOK rejeita mesmo com sufixo -custom (validação server-side).
CURSOR_BLOCKED_MODEL_TOKENS = (
    "gemini",
    "claude",
    "gpt",
    "codex",
    "openai",
    "sonnet",
    "opus",
    "o1",
    "o3",
)

# listing_id exposto na API -> id real do sidecar
_PLATFORM_LISTING_REGISTRY: Dict[str, str] = {}
_PLATFORM_LISTING_PROVIDER_REGISTRY: Dict[str, str] = {}
_PLATFORM_LISTING_REGISTRY_LOCK = threading.RLock()

# Direct provider catalogs are authoritative for their bare model IDs.  The
# shared CLIProxy catalog can contain models from several integrations and
# must never steal an already discovered direct Ollama model.
_PLATFORM_PROVIDER_PRIORITY = {
    "ollama-cloud": 100,
}


def merge_platform_model_metadata(
    model: Dict,
    provider: str,
    catalog: Optional[Dict[str, Dict[str, Dict]]] = None,
) -> Dict:
    """Enrich a sidecar model with the provider catalog metadata.

    CLIProxyAPI's ``/v1/models`` endpoint omits context limits.  Its model
    catalog is therefore passed in by the manager and merged here, keeping
    the provider's model id and runtime fields authoritative.
    """
    if not catalog:
        return dict(model)
    provider_models = catalog.get((provider or "").strip().lower(), {})
    model_id = str(model.get("id") or "")
    catalog_model = provider_models.get(model_id)
    if not isinstance(catalog_model, dict):
        return dict(model)
    merged = dict(catalog_model)
    merged.update(model)
    for key in (
        "context_length",
        "inputTokenLimit",
        "outputTokenLimit",
        "max_completion_tokens",
    ):
        if key not in model and key in catalog_model:
            merged[key] = catalog_model[key]
    if "context_length" not in model:
        context_length = catalog_model.get("context_length")
        if context_length is None:
            context_length = catalog_model.get("inputTokenLimit")
        if context_length is not None:
            merged["context_length"] = context_length
    if "max_completion_tokens" not in model:
        output_limit = catalog_model.get("outputTokenLimit")
        if output_limit is not None:
            merged["max_completion_tokens"] = output_limit
    return merged


def clear_platform_listing_registry() -> None:
    with _PLATFORM_LISTING_REGISTRY_LOCK:
        _PLATFORM_LISTING_REGISTRY.clear()
        _PLATFORM_LISTING_PROVIDER_REGISTRY.clear()


def clear_platform_listings_for_provider(provider: str) -> None:
    """Remove listings owned exclusively by one provider."""
    provider = (provider or "").strip().lower()
    if not provider:
        return
    with _PLATFORM_LISTING_REGISTRY_LOCK:
        listing_ids = [
            listing_id
            for listing_id, owner in _PLATFORM_LISTING_PROVIDER_REGISTRY.items()
            if owner == provider
        ]
        for listing_id in listing_ids:
            _PLATFORM_LISTING_REGISTRY.pop(listing_id, None)
            _PLATFORM_LISTING_PROVIDER_REGISTRY.pop(listing_id, None)


def register_platform_listing(
    listing_id: str, bare_id: str, provider: str = ""
) -> None:
    if listing_id and bare_id:
        with _PLATFORM_LISTING_REGISTRY_LOCK:
            _PLATFORM_LISTING_REGISTRY[listing_id] = bare_id
            if provider:
                current = _PLATFORM_LISTING_PROVIDER_REGISTRY.get(listing_id)
                current_priority = _PLATFORM_PROVIDER_PRIORITY.get(current or "", 0)
                new_priority = _PLATFORM_PROVIDER_PRIORITY.get(provider, 0)
                if current is None or current == provider or new_priority >= current_priority:
                    _PLATFORM_LISTING_PROVIDER_REGISTRY[listing_id] = provider


def lookup_platform_bare_id(listing_id: str) -> Optional[str]:
    with _PLATFORM_LISTING_REGISTRY_LOCK:
        return _PLATFORM_LISTING_REGISTRY.get(listing_id)


def lookup_platform_listing_id(bare_id: str) -> Optional[str]:
    with _PLATFORM_LISTING_REGISTRY_LOCK:
        matches = [
            listing_id
            for listing_id, root in _PLATFORM_LISTING_REGISTRY.items()
            if root == bare_id
        ]
    if not matches:
        return None
    virtual = [listing_id for listing_id in matches if listing_id != bare_id]
    return virtual[0] if virtual else matches[0]


def platform_listing_registry_populated() -> bool:
    with _PLATFORM_LISTING_REGISTRY_LOCK:
        return bool(_PLATFORM_LISTING_REGISTRY)


def _provider_slug(provider: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "", (provider or "cloud").lower())
    return slug[:12] or "cloud"


def _needs_cursor_safe_name(bare: str) -> bool:
    lower = bare.lower()
    return any(token in lower for token in CURSOR_BLOCKED_MODEL_TOKENS)


def _cursor_safe_slug(bare: str, provider: str) -> str:
    """Nome estilo Qwen local — sem tokens bloqueados pelo Cursor."""
    prov = _provider_slug(provider)
    compact = re.sub(r"[^a-z0-9]", "", bare.lower())
    for token in CURSOR_BLOCKED_MODEL_TOKENS:
        compact = compact.replace(token, "")
    if len(compact) >= 4:
        return f"{prov}-{compact[:20]}"
    digest = hashlib.sha256(bare.encode()).hexdigest()[:10]
    return f"{prov}-{digest}"


def _bare_platform_model_id(model_id: str) -> str:
    """ID real do sidecar, sem sufixos virtuais de listagem."""
    bare = str(model_id or "").strip()
    custom_suffix = f"{PLATFORM_MODEL_LISTING_MARKER}{PLATFORM_MODEL_LISTING_SUFFIX}"
    if bare.endswith(custom_suffix):
        bare = bare[: -len(custom_suffix)]
    elif bare.endswith(PLATFORM_MODEL_LISTING_MARKER):
        bare = bare[: -len(PLATFORM_MODEL_LISTING_MARKER)]
    return bare


def platform_model_listing_id(model_id: str, provider: str = "") -> str:
    """ID exposto em /v1/models — .gguf local; slug opaco se o Cursor bloquear o nome."""
    bare = _bare_platform_model_id(model_id)
    if not bare:
        return model_id
    if _needs_cursor_safe_name(bare):
        return f"{_cursor_safe_slug(bare, provider)}{PLATFORM_MODEL_LISTING_SUFFIX}"
    if bare.endswith(PLATFORM_MODEL_LISTING_SUFFIX):
        return bare
    return f"{bare}{PLATFORM_MODEL_LISTING_MARKER}{PLATFORM_MODEL_LISTING_SUFFIX}"


def register_platform_model_listings(bare_id: str, provider: str = "") -> str:
    """Registra o ID real e variantes de listagem; retorna o ID principal.

    O roteador recebe aliases resolvidos para o ID real (por exemplo,
    ``gpt-5.6-sol``), enquanto clientes como o Cursor usam o slug opaco da
    listagem.  Ambos precisam apontar para o mesmo provedor.  ``platform`` e
    apenas o provedor sintetico usado quando o alvo de um alias ainda nao foi
    encontrado no catalogo e, portanto, nao deve reivindicar o ID real.
    """
    bare = _bare_platform_model_id(bare_id)
    if not bare:
        return bare_id
    if provider and provider.strip().lower() != "platform":
        register_platform_listing(bare, bare, provider)
    primary = platform_model_listing_id(bare, provider)
    register_platform_listing(primary, bare, provider)
    legacy = f"{bare}{PLATFORM_MODEL_LISTING_MARKER}{PLATFORM_MODEL_LISTING_SUFFIX}"
    register_platform_listing(legacy, bare, provider)
    if bare.endswith(PLATFORM_MODEL_LISTING_SUFFIX):
        stem = bare[: -len(PLATFORM_MODEL_LISTING_SUFFIX)]
        register_platform_listing(stem, bare, provider)
        register_platform_listing(
            f"{stem}{PLATFORM_MODEL_LISTING_MARKER}{PLATFORM_MODEL_LISTING_SUFFIX}",
            bare,
            provider,
        )
    prov_slug = _provider_slug(provider)
    if prov_slug == "codex":
        opaque = primary[: -len(PLATFORM_MODEL_LISTING_SUFFIX)]
        if opaque.startswith("codex-"):
            openai_listing = (
                f"openai-{opaque[len('codex-'):]}{PLATFORM_MODEL_LISTING_SUFFIX}"
            )
            register_platform_listing(openai_listing, bare, provider)
    return primary


def register_platform_bare_model(bare_id: str, provider: str = "") -> None:
    """Register a provider for a real platform ID without changing listings."""
    bare = _bare_platform_model_id(bare_id)
    if bare:
        register_platform_listing(bare, bare, provider)


def is_platform_listing_id(
    model_name: str, local_model_ids: Optional[set[str]] = None
) -> bool:
    """True quando o ID é virtual de plataforma (não um .gguf local real)."""
    if not model_name:
        return False
    if local_model_ids and model_name in local_model_ids:
        return False
    mapped = lookup_platform_bare_id(model_name)
    if mapped is not None:
        return mapped != model_name
    custom_suffix = f"{PLATFORM_MODEL_LISTING_MARKER}{PLATFORM_MODEL_LISTING_SUFFIX}"
    if model_name.endswith(custom_suffix):
        return True
    if model_name.endswith(PLATFORM_MODEL_LISTING_SUFFIX):
        if platform_listing_provider_prefix(model_name):
            return True
    return False


def platform_model_listing_entry(model: Dict, provider: str = "") -> Dict:
    """Enriquece entrada de plataforma para espelhar /v1/models do llama-server."""
    root_id = str(model.get("id") or "")
    prov = provider or str(model.get("owned_by") or "")
    listing_id = register_platform_model_listings(root_id, prov)
    source_meta = model.get("meta") if isinstance(model.get("meta"), dict) else {}
    # Mesmo shape que llama-server — clientes como Cursor comparam estas chaves.
    context_length = (
        source_meta.get("n_ctx")
        or source_meta.get("context_length")
        or model.get("context_length")
        or model.get("inputTokenLimit")
    )
    try:
        context_length = int(context_length) if context_length is not None else 0
    except (TypeError, ValueError):
        context_length = 0
    meta = {
        "vocab_type": int(source_meta.get("vocab_type", 0)),
        "n_vocab": int(source_meta.get("n_vocab", 0)),
        "n_ctx": context_length,
        "n_ctx_train": int(
            source_meta.get("n_ctx_train")
            or source_meta.get("n_ctx")
            or source_meta.get("context_length")
            or model.get("context_length")
            or model.get("inputTokenLimit")
            or 0
        ),
        "n_embd": int(source_meta.get("n_embd", 0)),
        "n_params": int(source_meta.get("n_params", 0)),
        "size": int(source_meta.get("size", 0)),
        "root_model": root_id,
    }
    entry = {
        **model,
        "id": listing_id,
        "object": model.get("object") or "model",
        "owned_by": "llamacpp",
        "aliases": model.get("aliases") if isinstance(model.get("aliases"), list) else [],
        "tags": model.get("tags") if isinstance(model.get("tags"), list) else [],
        "created": int(model.get("created") or time.time()),
        "meta": meta,
    }
    entry.pop("root_model", None)
    return entry


def platform_client_facing_model(
    requested: str,
    local_model_ids: Optional[set[str]] = None,
    aliases: Optional[Dict[str, str]] = None,
    provider: str = "",
) -> str:
    """ID do campo `model` nas respostas /v1/* — espelha o que o cliente enviou."""
    original = str(requested or "").strip()
    if not original:
        return original
    if aliases and original in aliases:
        return original
    if is_platform_listing_id(original, local_model_ids):
        return original
    listing = lookup_platform_listing_id(original)
    if listing:
        return listing
    return platform_model_listing_id(original, provider)


def platform_listing_provider_prefix(model_name: str) -> Optional[str]:
    """Prefixo do slug opaco (codex-, antigravity-, openai- legado)."""
    if not model_name.endswith(PLATFORM_MODEL_LISTING_SUFFIX):
        return None
    slug = model_name[: -len(PLATFORM_MODEL_LISTING_SUFFIX)]
    if "-" not in slug:
        return None
    prefix = slug.split("-", 1)[0]
    if prefix == "openai":
        return "codex"
    return prefix


def platform_provider_for_listing(model_name: str) -> Optional[str]:
    """Provider da integração para um ID opaco de listagem."""
    with _PLATFORM_LISTING_REGISTRY_LOCK:
        registered = _PLATFORM_LISTING_PROVIDER_REGISTRY.get(model_name)
    if registered:
        return registered
    return platform_listing_provider_prefix(model_name)


def resolve_platform_listing_model(
    model_name: str, local_model_ids: Optional[set[str]] = None
) -> str:
    """Converte ID virtual de plataforma de volta ao ID do sidecar."""
    if not model_name:
        return model_name
    if local_model_ids and model_name in local_model_ids:
        return model_name
    mapped = lookup_platform_bare_id(model_name)
    if mapped:
        return mapped
    custom_suffix = f"{PLATFORM_MODEL_LISTING_MARKER}{PLATFORM_MODEL_LISTING_SUFFIX}"
    if model_name.endswith(custom_suffix):
        candidate = model_name[: -len(custom_suffix)]
        mapped_candidate = lookup_platform_bare_id(candidate)
        if mapped_candidate:
            return mapped_candidate
        mapped_gguf = lookup_platform_bare_id(
            f"{candidate}{PLATFORM_MODEL_LISTING_SUFFIX}"
        )
        if mapped_gguf:
            return mapped_gguf
        return candidate
    if model_name.endswith(PLATFORM_MODEL_LISTING_SUFFIX):
        slug = model_name[: -len(PLATFORM_MODEL_LISTING_SUFFIX)]
        if slug.startswith("openai-"):
            alt = f"codex-{slug[len('openai-'):]}{PLATFORM_MODEL_LISTING_SUFFIX}"
            mapped = lookup_platform_bare_id(alt)
            if mapped:
                return mapped
    if is_platform_listing_id(model_name, local_model_ids):
        mapped = lookup_platform_bare_id(model_name)
        if mapped:
            return mapped
        logger.warning(
            "Listing de plataforma sem mapeamento no registry: %s", model_name
        )
    return model_name


def should_skip_platform_model_listing(
    model_id: str, local_model_ids: Optional[set[str]] = None
) -> bool:
    """Evita listar no sidecar um modelo já exposto por instância local."""
    bare = _bare_platform_model_id(model_id)
    if not bare:
        return True
    local_ids = local_model_ids or set()
    return (
        model_id in local_ids
        or bare in local_ids
        or f"{bare}{PLATFORM_MODEL_LISTING_SUFFIX}" in local_ids
    )


PLATFORM_MODEL_OWNED_BY: Dict[str, tuple[str, ...]] = {
    "codex": ("openai", "codex"),
    "claude": ("claude", "anthropic"),
    "antigravity": ("antigravity",),
    "cursor": ("cursor",),
}

# Nome do canal no catálogo estático do CLIProxyAPI. Gemini/Vertex ficam de
# fora: entram na aba só quando o id está na seção da própria plataforma.
_CATALOG_GROUP_PROVIDER = {
    "claude": "claude",
    "codex-free": "codex",
    "codex-team": "codex",
    "codex-plus": "codex",
    "codex-pro": "codex",
    "antigravity": "antigravity",
    "cursor": "cursor",
}


def catalog_ids_by_provider(payload: Optional[Dict]) -> Dict[str, set]:
    """Ids de modelo por plataforma, a partir das seções do models.json."""
    grouped = {name: set() for name in PLATFORM_MODEL_OWNED_BY}
    if not isinstance(payload, dict):
        return grouped
    for group, models in payload.items():
        provider = _CATALOG_GROUP_PROVIDER.get(str(group or "").strip().lower())
        if not provider or not isinstance(models, list):
            continue
        for model in models:
            if isinstance(model, dict) and model.get("id"):
                grouped[provider].add(str(model["id"]))
    return grouped


def _model_labels(model: Dict) -> set:
    labels = set()
    for key in ("type", "owned_by"):
        value = str(model.get(key) or "").strip().lower()
        if value:
            labels.add(value)
    return labels


def filter_models_for_provider(
    models: List[Dict],
    provider: str,
    *,
    catalog_ids: Optional[Dict[str, set]] = None,
    strict: bool = False,
) -> List[Dict]:
    """Mantém apenas modelos do provedor da plataforma (sidecar agrega todos)."""
    provider = (provider or "").strip().lower()
    owners = PLATFORM_MODEL_OWNED_BY.get(provider)
    if not owners:
        return list(models)
    allowed = {owner.lower() for owner in owners}
    entries = [model for model in models if isinstance(model, dict)]

    if catalog_ids is not None:
        own_ids = {str(model_id) for model_id in catalog_ids.get(provider, set())}
        other_ids: set = set()
        for name, model_ids in catalog_ids.items():
            if name == provider:
                continue
            other_ids.update(str(model_id) for model_id in model_ids)
        selected = []
        for model in entries:
            model_id = str(model.get("id") or "")
            channel = str(model.get("type") or "").strip().lower()
            owner = str(model.get("owned_by") or "").strip().lower()
            # Canal explícito (type ou owned_by igual ao provedor) vence o
            # catálogo. owned_by de fornecedor (anthropic, openai) não vence:
            # o mesmo nome aparece em mais de uma plataforma.
            if channel == provider or owner == provider:
                selected.append(model)
                continue
            if model_id and model_id in own_ids:
                selected.append(model)
                continue
            if model_id and model_id in other_ids:
                continue
            if _model_labels(model) & allowed:
                selected.append(model)
        return selected

    # Alguns gateways omitem ``owned_by``. Sem marca nenhuma, preserve a
    # lista. Se as marcas existem e são de outra plataforma, não despeje o
    # catálogo inteiro nesta aba.
    known_labels = set()
    for model in entries:
        known_labels.update(_model_labels(model))
    if not known_labels.intersection(allowed):
        if strict or known_labels:
            return []
        return list(entries)
    return [
        model
        for model in entries
        if _model_labels(model) & allowed
    ]


def _is_executable(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    if _IS_WINDOWS:
        lower = path.lower()
        if lower.endswith((".exe", ".bat", ".cmd")):
            return True
    return os.access(path, os.X_OK)


def _user_home_dirs() -> List[str]:
    homes: List[str] = []
    home = os.path.expanduser("~")
    if home and home not in homes:
        homes.append(home)
    if not _IS_WINDOWS:
        for pattern in ("/home/*", "/root"):
            for path in glob.glob(pattern):
                if os.path.isdir(path) and path not in homes:
                    homes.append(path)
    return homes


def _search_bin_directories() -> List[str]:
    dirs: List[str] = []
    for home in _user_home_dirs():
        for rel in (".local/bin", "bin"):
            candidate = os.path.join(home, rel)
            if os.path.isdir(candidate) and candidate not in dirs:
                dirs.append(candidate)
    if not _IS_WINDOWS:
        for path in ("/usr/local/bin", "/usr/bin", "/opt/homebrew/bin"):
            if os.path.isdir(path) and path not in dirs:
                dirs.append(path)
    return dirs


def _tool_specific_paths(command: str) -> List[str]:
    paths: List[str] = []
    for home in _user_home_dirs():
        if command in ("codex", "codex.exe"):
            paths.append(
                os.path.join(
                    home, ".codex", "packages", "standalone", "current", "bin", "codex"
                )
            )
        if command in ("agy", "antigravity", "agent", "cursor-agent"):
            paths.append(os.path.join(home, ".local", "bin", command))
    return paths


def default_executable_resolver(command: str) -> Optional[str]:
    """Resolve a platform executable from PATH and known install locations."""
    found = shutil.which(command)
    if found and _is_executable(found):
        return os.path.normpath(found)

    seen: set[str] = set()

    def add(path: Optional[str]) -> Optional[str]:
        if not path:
            return None
        norm = os.path.normpath(path)
        if norm in seen:
            return None
        seen.add(norm)
        if _is_executable(norm):
            return norm
        return None

    for path in _tool_specific_paths(command):
        resolved = add(path)
        if resolved:
            return resolved

    for directory in _search_bin_directories():
        resolved = add(os.path.join(directory, command))
        if resolved:
            return resolved

    return None


class PlatformIntegrationError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class CLIProxySidecarError(Exception):
    pass


class CLIProxySidecarManager:
    """Supervises the shared local CLIProxyAPI HTTP sidecar."""

    def __init__(
        self,
        platform_manager: "PlatformIntegrationManager",
        *,
        log_manager=None,
        runtime_dir: Optional[os.PathLike | str] = None,
        port_start: int = CLIPROXY_DEFAULT_PORT,
        popen_factory: PopenFactory = subprocess.Popen,
        health_checker: Optional[HealthChecker] = None,
        port_available: Optional[PortChecker] = None,
        health_timeout: float = 30.0,
    ) -> None:
        self._platform_manager = platform_manager
        if hasattr(platform_manager, "register_sidecar_manager"):
            platform_manager.register_sidecar_manager(self)
        self._log_manager = log_manager
        self._runtime_dir = Path(runtime_dir or Path(INSTALL_ROOT) / "data" / "cliproxy")
        self._port_start = port_start
        self._popen = popen_factory
        self._health_checker = health_checker or self._default_health_check
        self._port_available = port_available or self._is_port_available
        self._health_timeout = health_timeout
        self._lock = threading.Lock()
        self._process: Optional[subprocess.Popen] = None
        self._port: Optional[int] = None
        self._config_path: Optional[Path] = None
        self._start_time: Optional[float] = None
        self._last_error: Optional[str] = None

    @property
    def port(self) -> Optional[int]:
        return self._port

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def ensure_running(self) -> dict:
        with self._lock:
            if self.is_running():
                return self.status()

            detection = self._platform_manager.cliproxy_detection
            if not detection.detected or not detection.path:
                self._last_error = detection.reason or "CLIProxyAPI executable not found"
                raise CLIProxySidecarError(self._last_error)

            port = self._allocate_port()
            config_path = self._write_config(port)
            cmd = [detection.path, "-config", str(config_path)]

            try:
                proc = self._popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except Exception as exc:
                self._last_error = f"Failed to start CLIProxyAPI: {exc}"
                raise CLIProxySidecarError(self._last_error) from exc

            self._process = proc
            self._port = port
            self._config_path = config_path
            self._start_time = time.time()
            if not self._wait_until_healthy(port):
                self._last_error = "CLIProxyAPI sidecar did not become healthy"
                self._terminate_locked()
                raise CLIProxySidecarError(self._last_error)

            if self._log_manager is not None:
                self._log_manager.start_streaming(port, proc, cmd=cmd)

            self._last_error = None
            if hasattr(self._platform_manager, "update_sidecar_port"):
                self._platform_manager.update_sidecar_port(port)
            return self.status()

    def stop(self) -> dict:
        with self._lock:
            self._terminate_locked()
            return self.status()

    def status(self) -> dict:
        running = self.is_running()
        return {
            "status": "running" if running else "stopped",
            "port": self._port if running else None,
            "config_path": str(self._config_path) if self._config_path else None,
            "start_time": self._start_time if running else None,
            "last_error": self._last_error,
            "executable_path": self._platform_manager.cliproxy_detection.path,
        }

    def _write_config(self, port: int) -> Path:
        from platform_quota import ensure_management_key

        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        auth_dir = self._runtime_dir / "auth"
        auth_dir.mkdir(parents=True, exist_ok=True)
        config_path = self._runtime_dir / "config.yaml"
        auth_dir_value = str(auth_dir).replace("\\", "/")
        # Keep plaintext in management.key; CLIProxyAPI bcrypt-hashes this
        # value into config.yaml on startup. Localhost-only management.
        management_key = ensure_management_key(self._runtime_dir).replace('"', '\\"')
        config = "\n".join(
            [
                f"port: {port}",
                'host: "127.0.0.1"',
                f'auth-dir: "{auth_dir_value}"',
                "api-keys: []",
                "remote-management:",
                f'  secret-key: "{management_key}"',
                "  allow-remote: false",
                "",
            ]
        )
        config_path.write_text(config, encoding="utf-8")
        return config_path

    def _allocate_port(self) -> int:
        port = self._port_start
        while not self._port_available(port):
            port += 1
        return port

    def _wait_until_healthy(self, port: int) -> bool:
        deadline = time.time() + self._health_timeout
        while True:
            if self._process is None or self._process.poll() is not None:
                return False
            if self._health_checker(port):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.1)

    def _terminate_locked(self) -> None:
        proc = self._process
        self._process = None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
        self._port = None
        self._start_time = None
        if hasattr(self._platform_manager, "update_sidecar_port"):
            self._platform_manager.update_sidecar_port(None)

    @staticmethod
    def _is_port_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            return sock.connect_ex(("127.0.0.1", port)) != 0

    @staticmethod
    def _default_health_check(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.25)
            return sock.connect_ex(("127.0.0.1", port)) == 0


class PlatformIntegrationManager:
    """In-memory platform catalog built from startup-time executable detection.

    Supports two kinds of platforms:

    * **CLI platforms** — require a local executable and a CLIProxyAPI sidecar.
    * **Non-CLI platforms** — operate as direct HTTP backends (e.g. Ollama Cloud).
      They have ``has_cli=False`` and skip executable detection entirely.
    """

    def __init__(
        self,
        config_manager,
        *,
        executable_resolver: Optional[ExecutableResolver] = None,
        platform_definitions: Iterable[PlatformDefinition] = DEFAULT_PLATFORM_DEFINITIONS,
        cliproxy_candidates: Iterable[str] = DEFAULT_CLIPROXY_CANDIDATES,
        ollama_cloud_account_manager=None,
        ollama_cloud_catalog=None,
        generic_openai_account_manager=None,
        generic_openai_catalog=None,
    ) -> None:
        self._config = config_manager
        self._resolver = executable_resolver or default_executable_resolver
        definitions_by_id = {}
        for definition in platform_definitions:
            definitions_by_id.setdefault(definition.backend_id, definition)
        self._definitions = tuple(definitions_by_id.values())
        self._cliproxy_candidates = tuple(cliproxy_candidates)
        self._cliproxy = self._detect_executable(
            self._cliproxy_candidates,
            "CLIProxyAPI executable not found",
        )
        self._detections: Dict[str, ExecutableDetection] = {}
        self._non_cli_defs: Dict[str, PlatformDefinition] = {}
        all_defs: list = []
        for definition in self._definitions:
            all_defs.append(definition)
            if definition.has_cli:
                self._detections[definition.backend_id] = self._detect_platform(definition)
            else:
                self._non_cli_defs[definition.backend_id] = definition
        self._definitions = tuple(all_defs)

        # Non-CLI platform managers
        self._ollama_cloud_account_manager = ollama_cloud_account_manager
        self._ollama_cloud_catalog = ollama_cloud_catalog
        self._generic_openai_account_manager = generic_openai_account_manager
        self._generic_openai_catalog = generic_openai_catalog

        self._runtime: Dict[str, dict] = {}
        self._runtime_lock = threading.Lock()
        self._sidecar_manager: Optional[Any] = None

    def register_sidecar_manager(self, sidecar_manager: Any) -> None:
        self._sidecar_manager = sidecar_manager

    def update_sidecar_port(self, port: Optional[int]) -> None:
        with self._runtime_lock:
            for backend_id, rt in self._runtime.items():
                if rt.get("active") and not self._is_non_cli_backend(backend_id):
                    rt["sidecar_port"] = port

    @property
    def cliproxy_detection(self) -> ExecutableDetection:
        return self._cliproxy

    def definitions(self) -> list[PlatformDefinition]:
        return list(self._definitions)

    def catalog(self) -> list[dict]:
        platform_configs = self._config.get_platform_configs()
        entries = [
            self._catalog_entry(definition, platform_configs.get(definition.backend_id, {}))
            for definition in self._definitions
        ]
        if self._generic_openai_account_manager is not None:
            for account in self._generic_openai_account_manager.get_accounts():
                backend_id = f"platform:generic-openai:{account.id}"
                account_config = platform_configs.get(backend_id, {})
                entries.append({
                    "backend_id": backend_id,
                    "backend_type": "platform",
                    "provider": "generic-openai",
                    "name": account.name,
                    "display_name": account.name,
                    "detected": True,
                    "has_cli": False,
                    "status": account.status,
                    "reason": None,
                    "account_id": account.id,
                    "base_url": account.base_url,
                    "api_type": account.api_type,
                    "accounts": [{"id": account.id, "label": account.name,
                                  "base_url": account.base_url, "api_type": account.api_type,
                                  "status": account.status}],
                    "account_count": 1,
                    "proxy_eligible": bool(account_config.get("proxy_eligible", False)),
                    "vision_enabled": bool(account_config.get("vision_enabled", True)),
                    "max_parallel_requests": int(account_config.get("max_parallel_requests", 1) or 1),
                    "auto_start": bool(account_config.get("auto_start", False)),
                })
        return entries

    def get(self, backend_id: str) -> Optional[dict]:
        for item in self.catalog():
            if item["backend_id"] == backend_id:
                return item
        return None

    def runtime_states(self) -> list[dict]:
        return [self.runtime_state(item["backend_id"]) for item in self.catalog()]

    def runtime_state(self, backend_id: str) -> dict:
        item = self.get(backend_id)
        if item is None:
            return {
                "backend_id": backend_id,
                "backend_type": "platform",
                "active": False,
                "status": "missing",
                "last_error": "Platform integration not defined",
            }
        with self._runtime_lock:
            runtime = dict(self._runtime.get(backend_id, {}))

        # Build runtime state merging non-CLI accounts list
        is_non_cli = self._is_non_cli_backend(backend_id)
        sidecar_port = runtime.get("sidecar_port")
        if not is_non_cli and self._sidecar_manager is not None:
            if self._sidecar_manager.is_running() and self._sidecar_manager.port:
                sidecar_port = self._sidecar_manager.port
        base = {
            **item,
            "active": bool(runtime.get("active")),
            "sidecar_port": sidecar_port,
            "start_time": runtime.get("start_time"),
            "last_error": runtime.get("last_error"),
            "status": runtime.get("status") or item.get("status"),
        }
        # Include accounts list for non-CLI platforms
        if "accounts" in item:
            base["accounts"] = item["accounts"]
        return base

    def active_instances(self) -> list[dict]:
        instances = []
        for state in self.runtime_states():
            if not state.get("active") or state.get("status") != "running":
                continue
            port = state.get("sidecar_port")
            if port is None and state.get("provider") == "generic-openai":
                # Direct HTTP backends have no listening localhost port.  The
                # proxy still needs a stable numeric identity for sessions,
                # counters and its administrative cards.
                digest = hashlib.sha256(state["backend_id"].encode("utf-8")).digest()
                port = -(int.from_bytes(digest[:4], "big") % (10**9)) - 1
            instances.append({
                "port": port,
                "status": "running",
                "model": state.get("display_name") or state.get("name"),
                "model_path": None,
                "backend_id": state["backend_id"],
                "backend_type": "platform",
                "provider": state.get("provider"),
                "account_id": state.get("account_id"),
                "base_url": state.get("base_url"),
                "start_time": state.get("start_time"),
                "config": {
                    "backend_id": state["backend_id"],
                    "backend_type": "platform",
                    "provider": state.get("provider"),
                    "proxy_eligible": state.get("proxy_eligible"),
                    "vision_enabled": state.get("vision_enabled", True),
                    "max_parallel_requests": state.get("max_parallel_requests"),
                    "auto_start": state.get("auto_start"),
                },
            })
        return instances

    def _is_non_cli_backend(self, backend_id: str) -> bool:
        """Return True if *backend_id* belongs to a non-CLI platform."""
        if backend_id.startswith("platform:generic-openai:"):
            return True
        for bid in self._non_cli_defs:
            if bid == backend_id:
                return True
        return False

    def start_backend(
        self, backend_id: str, sidecar: CLIProxySidecarManager
    ) -> dict:
        item = self.get(backend_id)
        if item is None:
            raise PlatformIntegrationError(404, "Platform integration not defined")

        # Non-CLI platform: validate via AccountManager (no sidecar)
        if self._is_non_cli_backend(backend_id):
            return self._start_non_cli_backend(backend_id, item)

        if not item.get("detected"):
            error = item.get("reason") or "Platform integration executable not found"
            self._set_runtime_error(backend_id, "missing", error)
            raise PlatformIntegrationError(400, error)
        if item.get("status") == "not_ready":
            error = item.get("reason") or "Platform integration is not ready"
            self._set_runtime_error(backend_id, "not_ready", error)
            raise PlatformIntegrationError(409, error)
        try:
            sidecar_status = sidecar.ensure_running()
        except CLIProxySidecarError as exc:
            error = str(exc)
            self._set_runtime_error(backend_id, "not_ready", error)
            raise PlatformIntegrationError(502, error) from exc
        runtime = {
            "active": True,
            "status": "running",
            "sidecar_port": sidecar_status.get("port"),
            "start_time": time.time(),
            "last_error": None,
        }
        with self._runtime_lock:
            self._runtime[backend_id] = runtime
        return self.runtime_state(backend_id)

    def _start_non_cli_backend(self, backend_id: str, item: dict) -> dict:
        """Start a non-CLI platform by validating connection via AccountManager."""
        if backend_id.startswith("platform:generic-openai") and self._generic_openai_account_manager is not None:
            accounts = self._generic_openai_account_manager.get_accounts()
            account_id = item.get("account_id")
            if account_id:
                accounts = [account for account in accounts if account.id == account_id]
            if not accounts:
                self._set_runtime_error(backend_id, "error", "No accounts configured")
                raise PlatformIntegrationError(502, "Generic OpenAI connection validation failed")
            any_error = True
            for acc in accounts:
                try:
                    import asyncio
                    result = asyncio.run(
                        self._generic_openai_account_manager.validate_connection(acc)
                    )
                    if result:
                        any_error = False
                except Exception as exc:
                    logger.warning(
                        "Generic OpenAI account validation failed id=%s: %s",
                        getattr(acc, "id", "unknown"),
                        exc,
                    )
            if any_error:
                self._set_runtime_error(backend_id, "error", "Connection validation failed for all accounts")
                raise PlatformIntegrationError(502, "Generic OpenAI connection validation failed")
        if backend_id == "platform:ollama-cloud" and self._ollama_cloud_account_manager is not None:
            # Validate connection against each account
            accounts = self._ollama_cloud_account_manager.get_accounts()
            if not accounts:
                self._set_runtime_error(backend_id, "error", "No accounts configured")
                raise PlatformIntegrationError(502, "Ollama Cloud connection validation failed")
            any_error = True
            for acc in accounts:
                try:
                    import asyncio
                    result = asyncio.run(
                        self._ollama_cloud_account_manager.validate_connection(acc)
                    )
                    if result:
                        any_error = False
                except Exception as exc:
                    logger.warning(
                        "Ollama Cloud account validation failed id=%s: %s",
                        getattr(acc, "id", "unknown"),
                        exc,
                    )
            if any_error:
                self._set_runtime_error(backend_id, "error", "Connection validation failed for all accounts")
                raise PlatformIntegrationError(502, "Ollama Cloud connection validation failed")
        runtime = {
            "active": True,
            "status": "running",
            "start_time": time.time(),
            "last_error": None,
        }
        with self._runtime_lock:
            self._runtime[backend_id] = runtime
        return self.runtime_state(backend_id)

    def stop_backend(
        self, backend_id: str, sidecar: CLIProxySidecarManager
    ) -> dict:
        if self.get(backend_id) is None:
            raise PlatformIntegrationError(404, "Platform integration not defined")

        # Non-CLI platform: just update runtime state (no sidecar)
        if self._is_non_cli_backend(backend_id):
            with self._runtime_lock:
                self._runtime[backend_id] = {
                    **self._runtime.get(backend_id, {}),
                    "active": False,
                    "status": "stopped",
                    "sidecar_port": None,
                }
            return self.runtime_state(backend_id)

        with self._runtime_lock:
            self._runtime[backend_id] = {
                **self._runtime.get(backend_id, {}),
                "active": False,
                "status": "stopped",
                "sidecar_port": None,
            }
            any_active = any(
                state.get("active") for state in self._runtime.values()
            )
        if not any_active:
            sidecar.stop()
        return self.runtime_state(backend_id)

    def detection_for(self, backend_id: str) -> ExecutableDetection:
        return self._detections.get(
            backend_id,
            ExecutableDetection(False, reason="Platform integration not defined"),
        )

    def _set_runtime_error(self, backend_id: str, status: str, error: str) -> None:
        with self._runtime_lock:
            self._runtime[backend_id] = {
                **self._runtime.get(backend_id, {}),
                "active": False,
                "status": status,
                "sidecar_port": None,
                "last_error": error,
            }

    def _is_non_cli(self, definition: PlatformDefinition) -> bool:
        return not definition.has_cli

    def _catalog_entry(self, definition: PlatformDefinition, config: Dict) -> dict:
        detection = self._detections.get(definition.backend_id)
        is_non_cli = self._is_non_cli(definition)
        if is_non_cli:
            return self._non_cli_catalog_entry(definition, config)
        if detection is None:
            return {
                "backend_id": definition.backend_id,
                "backend_type": "platform",
                "provider": definition.provider,
                "name": definition.display_name,
                "display_name": definition.display_name,
                "detected": False,
                "status": "missing",
                "reason": "Platform integration not defined",
                "proxy_eligible": bool(config.get("proxy_eligible", False)),
                "vision_enabled": bool(config.get("vision_enabled", True)),
                "max_parallel_requests": int(config.get("max_parallel_requests", 1) or 1),
                "auto_start": bool(config.get("auto_start", False)),
            }
        status, reason = self._status_and_reason(definition, detection)
        return {
            "backend_id": definition.backend_id,
            "backend_type": "platform",
            "provider": definition.provider,
            "name": definition.display_name,
            "display_name": definition.display_name,
            "detected": detection.detected,
            "status": status,
            "reason": reason,
            "executable_path": detection.path,
            "executable_command": detection.command,
            "cliproxy_detected": self._cliproxy.detected,
            "cliproxy_executable_path": self._cliproxy.path,
            "proxy_eligible": bool(config.get("proxy_eligible", False)),
            "vision_enabled": bool(config.get("vision_enabled", True)),
            "max_parallel_requests": int(config.get("max_parallel_requests", 1) or 1),
            "auto_start": bool(config.get("auto_start", False)),
        }

    def _non_cli_catalog_entry(self, definition: PlatformDefinition, config: Dict) -> dict:
        """Build a catalog entry for a non-CLI platform (e.g. Ollama Cloud)."""
        status = "available"
        accounts_status = []
        account_count = 0
        catalog_status_val: str = "stale"
        last_catalog_update: Optional[float] = None

        if self._generic_openai_account_manager is not None and definition.backend_id == "platform:generic-openai":
            accounts = self._generic_openai_account_manager.get_accounts()
            account_count = len(accounts)
            for acc in accounts:
                acc_info = {
                    "id": acc.id,
                    "label": acc.name,
                    "base_url": acc.base_url,
                    "api_type": acc.api_type,
                    "status": acc.status,
                }
                if acc.cooldown_until:
                    acc_info["cooldown_until"] = acc.cooldown_until
                if acc.rate_limited_until:
                    acc_info["rate_limited_until"] = acc.rate_limited_until
                accounts_status.append(acc_info)
            now = time.time()
            any_available = any(
                a.status == "available"
                and not (a.cooldown_until and a.cooldown_until > now)
                and not (a.rate_limited_until and a.rate_limited_until > now)
                for a in accounts
            )
            if accounts:
                status = "available" if any_available else "error"
            else:
                status = "missing"

        if self._generic_openai_catalog is not None and definition.backend_id == "platform:generic-openai":
            catalog_status_val = self._generic_openai_catalog.catalog_status
            last_catalog_update = self._generic_openai_catalog.last_refresh
        if (
            self._ollama_cloud_account_manager is not None
            and definition.backend_id == "platform:ollama-cloud"
        ):
            accounts = self._ollama_cloud_account_manager.get_accounts()
            account_count = len(accounts)
            for acc in accounts:
                acc_info = {
                    "id": acc.id,
                    "label": acc.label,
                    "status": acc.status,
                }
                if acc.cooldown_until:
                    acc_info["cooldown_until"] = acc.cooldown_until
                if acc.rate_limited_until:
                    acc_info["rate_limited_until"] = acc.rate_limited_until
                accounts_status.append(acc_info)
            # Platform status: "available" if at least one account is available,
            # else "error" if any account exists, else "missing"
            now = time.time()
            any_available = any(
                a.status == "available"
                and not (a.cooldown_until and a.cooldown_until > now)
                and not (a.rate_limited_until and a.rate_limited_until > now)
                for a in accounts
            )
            if accounts:
                status = "available" if any_available else "error"
            else:
                status = "missing"

        if (
            self._ollama_cloud_catalog is not None
            and definition.backend_id == "platform:ollama-cloud"
        ):
            catalog_status_val = self._ollama_cloud_catalog.catalog_status
            last_catalog_update = self._ollama_cloud_catalog.last_refresh

        return {
            "backend_id": definition.backend_id,
            "backend_type": "platform",
            "provider": definition.provider,
            "name": definition.display_name,
            "display_name": definition.display_name,
            "detected": True,
            "has_cli": False,
            "status": status,
            "reason": (
                "Nenhuma conta configurada — adicione uma API key pelos endpoints administrativos"
                if status == "missing"
                else None
            ),
            "proxy_eligible": bool(config.get("proxy_eligible", False)),
            "vision_enabled": bool(config.get("vision_enabled", True)),
            "max_parallel_requests": int(config.get("max_parallel_requests", 1) or 1),
            "auto_start": bool(config.get("auto_start", False)),
            "accounts": accounts_status,
            "account_count": account_count,
            "catalog_status": catalog_status_val,
            "last_catalog_update": last_catalog_update,
        }

    def _status_and_reason(
        self, definition: PlatformDefinition, detection: ExecutableDetection
    ) -> tuple[str, Optional[str]]:
        if not detection.detected:
            return "missing", detection.reason or (
                f"{definition.display_name} executable not found"
            )
        if not self._cliproxy.detected:
            return "not_ready", self._cliproxy.reason
        return "detected", None

    def _detect_platform(self, definition: PlatformDefinition) -> ExecutableDetection:
        return self._detect_executable(
            definition.command_candidates,
            f"{definition.display_name} executable not found",
        )

    def _detect_executable(
        self, candidates: Iterable[str], missing_reason: str
    ) -> ExecutableDetection:
        for command in candidates:
            path = self._resolver(command)
            if path:
                return ExecutableDetection(True, command=command, path=path)
        return ExecutableDetection(False, reason=missing_reason)
