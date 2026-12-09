import asyncio
import hashlib
import json
import socket
import os
import signal
import threading
import time
import re
import glob
import logging
import html
import statistics
import uuid
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from urllib.parse import unquote
import uvicorn
import httpx
from typing import List, Optional, Tuple, Dict, Any, Literal, Iterable
from fastapi import FastAPI, HTTPException, Request, Depends, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from config_manager import (
    ConfigManager,
    TokenManager,
    AuthManager,
    SESSION_IDLE_SECONDS,
    normalize_model_path,
    CURSOR_COMPATIBLE_ALIAS_NAMES,
)
from proxy_router import (
    ProxyError,
    ProxyRouter,
    StaleRoutePlan,
    DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    guard_sse_stream,
    repair_plain_json_tool_call_stream,
    rewrite_json_model,
    rewrite_sse_stream,
)
from anthropic_safeguards import (
    attach_safeguard_results_to_json,
    attach_safeguard_results_to_sse,
    backend_supports_native_safeguards,
    peek_safeguards,
    strip_safeguards,
)
from context_optimizer import (
    AuditRecorder,
    ConservativeEstimator,
    ContextOptimizer,
    ContextTooLargeError,
    calculate_target_budget,
    derive_required_capabilities,
    derive_target_capabilities,
    resolve_model_limits,
)
from token_counter import HybridTokenCounter, RequestTokenBudget
from request_normalizer import (
    normalize_custom_tools_for_local,
    normalize_opencode_go_payload,
    custom_tool_names,
    restore_custom_tool_response,
    restore_custom_tool_stream,
    normalize_tool_call_arguments,
)
from log_manager import LogManager, logger
from llama_server_bin import get_llama_server_bin, list_llama_server_bins
from process_manager import ProcessManager, OOMWatchdog, SERVER_PORT
from model_manager import ModelScanner, DownloadManager, _is_projector_filename
from schemas import DuplicateModelCardRequest
from cliproxy_auth import CLIProxyAuthManager, _PROVIDER_PREFIXES, auth_dir_for
from platform_quota import PlatformQuotaService
from platform_manager import (
    CLIProxySidecarError,
    CLIProxySidecarManager,
    PlatformIntegrationError,
    PlatformIntegrationManager,
    catalog_ids_by_provider,
    clear_platform_listing_registry,
    clear_platform_listings_for_provider,
    filter_models_for_provider,
    is_platform_listing_id,
    lookup_platform_bare_id,
    platform_client_facing_model,
    platform_listing_registry_populated,
    platform_model_listing_entry,
    platform_model_listing_id,
    platform_prefixed_listing_id,
    register_platform_bare_model,
    register_platform_listing,
    platform_provider_for_listing,
    register_platform_model_listings,
    resolve_platform_listing_model,
    merge_platform_model_metadata,
    should_skip_platform_model_listing,
)
from platform_ollama_cloud import (
    OllamaCloudAccount,
    OllamaCloudAccountManager,
    OllamaCloudCatalog,
    OllamaCloudProvider,
)
from platform_generic_openai import (
    GenericOpenAIAccountManager,
    GenericOpenAICatalog,
    GenericOpenAIProvider,
)
from version_manager import check_for_updates, check_cliproxy_updates
from schemas import (
    BATCH_SIZE_PRESETS,
    CACHE_TYPE_PRESETS,
    DEFAULT_CACHE_TYPE,
    DEFAULT_MTP_DRAFT_TOKENS,
    DEFAULT_FLASH_ATTN_ENABLED,
    GPUWeight,
    StartRequest,
    DeleteRequest,
    DownloadRequest,
    DownloadCancelRequest,
    RenameRequest,
    SetDefaultRequest,
    SetMmprojRequest,
    SetMtpModelRequest,
    SetThinkingRequest,
    SetLlamaBinRequest,
    ProxyConfigRequest,
    SetModelProxyRequest,
    CLIProxyAuthStartRequest,
    CLIProxyAuthCallbackRequest,
    CLIProxyAccountOrderRequest,
    CLIProxyAuthImportRequest,
    ModelAliasRequest,
    GenericOpenAIAddAccountRequest,
    GenericOpenAIUpdateAccountRequest,
    DEFAULT_CONTEXT_SIZE,
    DEFAULT_PARALLEL_SLOTS,
    DEFAULT_BATCH_SIZE,
    TURBOQUANT_PRESETS,
    TURBOQUANT_DEFAULT_CACHE_K,
    TURBOQUANT_DEFAULT_CACHE_V,
    TURBOQUANT_CACHE_K_PRESETS,
    TURBOQUANT_CACHE_V_PRESETS,
)
from gpu_manager import GPUManager, reasoning_cli_args, mtp_cli_args, compute_server_ctx_size
from paths import CONFIG_PATH, INSTALL_ROOT, get_paths, update_models_dir, reload_module_paths
from utils import mask_api_key

# Version tracking
_DASHBOARD_JS_V = "4.2.63"  # Aviso de atualizacao do CLIProxyAPI no canto da interface

MANAGER_PORT = 8000
GRACEFUL_SHUTDOWN_TIMEOUT_SEC = 5

# httpx auto-decompresses bodies; forwarding these headers breaks browsers.
_PROXY_OMIT_HEADERS = frozenset({
    "connection",
    "content-encoding",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})


def _filter_proxy_headers(headers: Dict[str, str]) -> Dict[str, str]:
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in _PROXY_OMIT_HEADERS
    }


_PROXY_MAX_ATTEMPTS = 3
# Hops de failover entre backends distintos (após retries no mesmo).
_PROXY_MAX_FAILOVER_HOPS = 5
_PROXY_BACKEND_COOLDOWN_SECONDS = 60
_PROXY_RATE_LIMIT_COOLDOWN_SECONDS = 300


def _ollama_subscription_denied(response: httpx.Response) -> bool:
    if response.status_code != 403:
        return False
    try:
        payload = response.json()
    except Exception:
        text = response.text
    else:
        text = json.dumps(payload, ensure_ascii=False)
    lowered = str(text or "").lower()
    return "subscription" in lowered and (
        "requires" in lowered or "upgrade" in lowered
    )


def _proxy_retry_delay(attempt: int) -> float:
    return min(0.25 * (2 ** attempt), 2.0)


def _proxy_retry_after(response: httpx.Response, attempt: int) -> float:
    """Use Retry-After when an upstream provider supplies it.

    Provider rate limits often include a cooldown. Retrying immediately was
    multiplying the 429/503 bursts seen in production. Cap the value so one
    malformed or excessively long provider response cannot hold a request
    forever.
    """
    fallback = _proxy_retry_delay(attempt)
    try:
        raw = str(response.headers.get("retry-after", "")).strip()
    except Exception:
        return fallback
    if not raw:
        return fallback
    try:
        return min(max(float(raw), 0.0), 30.0)
    except ValueError:
        try:
            target = parsedate_to_datetime(raw)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            seconds = (target - datetime.now(timezone.utc)).total_seconds()
            return min(max(seconds, 0.0), 30.0)
        except (TypeError, ValueError, OverflowError):
            return fallback


def _proxy_failure_cooldown(
    status_code: Optional[int] = None,
    response: Optional[httpx.Response] = None,
) -> float:
    """Circuit-breaker cooldown after retries on one backend are exhausted."""
    base = (
        _PROXY_RATE_LIMIT_COOLDOWN_SECONDS
        if status_code == 429
        else _PROXY_BACKEND_COOLDOWN_SECONDS
    )
    if response is None:
        return float(base)
    if status_code == 429:
        try:
            txt = getattr(response, "text", "")
            message = txt[:16_384] if isinstance(txt, str) else ""
        except Exception:
            message = ""
        reset_match = re.search(
            r"resets?\s+in\s+(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?",
            message,
            re.IGNORECASE,
        )
        if reset_match:
            days, hours, minutes, seconds = (
                int(value or 0) for value in reset_match.groups()
            )
            provider_reset = days * 86400 + hours * 3600 + minutes * 60 + seconds
            if provider_reset > 0:
                return min(max(float(base), float(provider_reset)), 14 * 86400.0)
    try:
        raw = str(response.headers.get("retry-after", "")).strip()
    except Exception:
        return float(base)
    if not raw:
        return float(base)
    try:
        retry_after = float(raw)
    except ValueError:
        try:
            target = parsedate_to_datetime(raw)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            retry_after = (target - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return float(base)
    return max(float(base), min(max(retry_after, 0.0), 300.0))


def _observe_platform_quota_headers(
    provider: Optional[str], response: Optional[httpx.Response]
) -> None:
    """Update cached quota rings from upstream rate-limit headers when present."""
    if not provider or response is None:
        return
    try:
        platform_quota_service.update_from_headers(provider, dict(response.headers))
    except Exception:
        pass


def _platform_rate_limit_retry_after(response: Optional[httpx.Response]) -> float:
    """Return the platform quota reset delay, defaulting to one hour."""
    default = 3600.0
    if response is None:
        return default
    try:
        retry_after = str(response.headers.get("retry-after", "")).strip()
        reset_at = str(
            response.headers.get("x-ratelimit-reset")
            or response.headers.get("ratelimit-reset")
            or ""
        ).strip()
    except Exception:
        return default
    if retry_after:
        try:
            return max(1.0, float(retry_after))
        except ValueError:
            try:
                target = parsedate_to_datetime(retry_after)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                return max(
                    1.0, (target - datetime.now(timezone.utc)).total_seconds()
                )
            except (TypeError, ValueError, OverflowError):
                pass
    if reset_at:
        try:
            return max(1.0, float(reset_at) - time.time())
        except ValueError:
            pass
    return default


def _is_retryable_upstream_status(status_code: int) -> bool:
    """HTTPs transitórios que podem melhorar com retry imediato."""
    status = int(status_code)
    return status in (408, 425, 429) or status >= 500


def _is_context_overflow_response(response: httpx.Response) -> bool:
    """Recognize explicit provider context errors for post-rejection fallback."""
    if response.status_code not in (400, 413, 422):
        return False
    if response.status_code == 413:
        return True
    try:
        body = response.content[:16_384].decode("utf-8", errors="replace").lower()
    except Exception:
        return False
    markers = (
        "context_length_exceeded",
        "maximum context length",
        "context window",
        "context limit",
        "context size",
        "prompt is too long",
        "too many tokens",
        "input token count",
        "exceeds the model's maximum",
        "exceeds the model maximum",
    )
    return any(marker in body for marker in markers)


def _local_context_limit(instance: Dict[str, Any]) -> Optional[int]:
    """Return the effective context per slot for a local backend."""
    if instance.get("backend_type") == "platform":
        return None
    config = instance.get("config") or {}
    try:
        context_size = int(config.get("context_size") or DEFAULT_CONTEXT_SIZE)
        slots = max(1, int(config.get("parallel_slots") or DEFAULT_PARALLEL_SLOTS))
    except (TypeError, ValueError):
        return None
    return context_size // slots


def _context_too_large_response(
    estimated_tokens: int,
    context_limit: int,
    required_context: Optional[int] = None,
) -> JSONResponse:
    required_detail = (
        f"; necessario com reservas: {required_context}"
        if required_context is not None else ""
    )
    message = (
        "O contexto desta conversa excede o limite do modelo "
        f"(prompt: {estimated_tokens} tokens{required_detail}; "
        f"limite seguro: {context_limit}). "
        "Reduza o historico, anexos ou ferramentas da conversa e tente novamente."
    )
    return JSONResponse(
        ProxyError(413, message, code="context_too_large").payload(),
        status_code=413,
    )


async def _proxy_post_with_retry(
    url: str,
    *,
    content: bytes,
    headers: Dict[str, str],
    backend_label: str = "",
    retry_rate_limits: bool = True,
) -> httpx.Response:
    """Reenvia POST ao backend com backoff em falhas transitórias."""
    last_exc: Optional[Exception] = None
    for attempt in range(_PROXY_MAX_ATTEMPTS):
        try:
            resp = await client.post(url, content=content, headers=headers, timeout=None)
            if (
                _is_retryable_upstream_status(resp.status_code)
                and resp.status_code != 413
                and (resp.status_code != 429 or retry_rate_limits)
                and attempt < _PROXY_MAX_ATTEMPTS - 1
            ):
                logger.warning(
                    "[proxy] %s HTTP %s — retry %d/%d",
                    backend_label or url,
                    resp.status_code,
                    attempt + 1,
                    _PROXY_MAX_ATTEMPTS,
                )
                await asyncio.sleep(_proxy_retry_after(resp, attempt))
                continue
            return resp
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt >= _PROXY_MAX_ATTEMPTS - 1:
                raise
            logger.warning(
                "[proxy] %s indisponivel (%s) — retry %d/%d",
                backend_label or url,
                exc,
                attempt + 1,
                _PROXY_MAX_ATTEMPTS,
            )
            await asyncio.sleep(_proxy_retry_delay(attempt))
    if last_exc:
        raise last_exc
    raise RuntimeError("proxy post retry exhausted")


async def _proxy_open_stream_with_retry(
    url: str,
    *,
    content: bytes,
    headers: Dict[str, str],
    backend_label: str = "",
    retry_rate_limits: bool = True,
    emit_prefill_keepalive: bool = False,
    keepalive_interval: float = 10.0,
) -> Tuple[httpx.Response, Optional[Any]]:
    """Abre SSE e confirma o primeiro byte antes de entregar 200 ao cliente.

    Uma resposta HTTP 200 com corpo vazio ainda e falha. Enquanto nenhum byte
    foi exposto ao Cursor, podemos repetir/fazer failover sem duplicar saida.
    Para backends locais com prefill longo, emit_prefill_keepalive envia
    comentarios SSE ': keepalive' a cada keepalive_interval segundos enquanto
    aguarda o primeiro token sem cancelar a leitura do upstream.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(_PROXY_MAX_ATTEMPTS):
        try:
            upstream = await client.send(
                client.build_request(
                    "POST", url, content=content, headers=headers, timeout=None
                ),
                stream=True,
            )
            if (
                _is_retryable_upstream_status(upstream.status_code)
                and upstream.status_code != 413
                and (upstream.status_code != 429 or retry_rate_limits)
                and attempt < _PROXY_MAX_ATTEMPTS - 1
            ):
                logger.warning(
                    "[proxy] %s stream HTTP %s — retry %d/%d",
                    backend_label or url,
                    upstream.status_code,
                    attempt + 1,
                    _PROXY_MAX_ATTEMPTS,
                )
                await upstream.aread()
                await upstream.aclose()
                await asyncio.sleep(_proxy_retry_after(upstream, attempt))
                continue
            if _is_retryable_upstream_status(upstream.status_code):
                return upstream, None

            iterator = upstream.aiter_bytes().__aiter__()
            if emit_prefill_keepalive and upstream.status_code == 200:
                async def stream_with_prefill_keepalive(it=iterator):
                    next_task = asyncio.create_task(it.__anext__())
                    try:
                        while True:
                            done, _ = await asyncio.wait(
                                {next_task}, timeout=keepalive_interval
                            )
                            if next_task in done:
                                try:
                                    first = next_task.result()
                                except StopAsyncIteration:
                                    return
                                if first:
                                    yield first
                                    break
                                next_task = asyncio.create_task(it.__anext__())
                            else:
                                yield b": keepalive\n\n"
                        async for item in it:
                            yield item
                    finally:
                        if not next_task.done():
                            next_task.cancel()

                return upstream, stream_with_prefill_keepalive()

            try:
                while True:
                    first_chunk = await asyncio.wait_for(
                        iterator.__anext__(),
                        timeout=DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
                    )
                    if first_chunk:
                        break
            except (StopAsyncIteration, asyncio.TimeoutError, httpx.RequestError) as exc:
                await upstream.aclose()
                last_exc = httpx.ReadError(
                    "upstream SSE nao produziu o primeiro evento"
                )
                if attempt >= _PROXY_MAX_ATTEMPTS - 1:
                    raise last_exc from exc
                logger.warning(
                    "[proxy] %s stream sem primeiro evento — retry %d/%d",
                    backend_label or url,
                    attempt + 1,
                    _PROXY_MAX_ATTEMPTS,
                )
                await asyncio.sleep(_proxy_retry_delay(attempt))
                continue

            async def replay_first_chunk(first=first_chunk, remainder=iterator):
                yield first
                async for item in remainder:
                    yield item

            return upstream, replay_first_chunk()
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt >= _PROXY_MAX_ATTEMPTS - 1:
                raise
            logger.warning(
                "[proxy] %s stream indisponivel (%s) — retry %d/%d",
                backend_label or url,
                exc,
                attempt + 1,
                _PROXY_MAX_ATTEMPTS,
            )
            await asyncio.sleep(_proxy_retry_delay(attempt))
    if last_exc:
        raise last_exc
    raise RuntimeError("proxy stream retry exhausted")


def _inject_ui_base_tag(html: str, port: int, api_key: Optional[str] = None) -> str:
    """Rewrite backend index HTML for reverse-proxy under /ui/{port}/."""
    base_tag = f'<base href="/ui/{port}/">'
    prefix = f"ui:{port}:"
    idb_prefix = f"ui_{port}_"
    key_stmt = (
        f'localStorage.setItem("strata.apikey",JSON.stringify({json.dumps(api_key)}));'
        if api_key
        else ""
    )
    isolation_script = (
        "<script>(function(){"
        f"var p={json.dumps(prefix)},ip={json.dumps(idb_prefix)};"
        "try{"
        "var ls=window.localStorage,sp=Storage.prototype;"
        "var g=sp.getItem,s=sp.setItem,r=sp.removeItem,c=sp.clear;"
        "sp.getItem=function(k){return g.call(this,this===ls?p+k:k);};"
        "sp.setItem=function(k,v){return s.call(this,this===ls?p+k:k,v);};"
        "sp.removeItem=function(k){return r.call(this,this===ls?p+k:k);};"
        "sp.clear=function(){if(this!==ls)return c.call(this);"
        "for(var i=ls.length-1;i>=0;i--){var k=ls.key(i);if(k&&k.indexOf(p)===0)r.call(ls,k);}};"
        "}catch(e){}"
        "try{"
        "if(window.IDBFactory&&IDBFactory.prototype){"
        "var idb=IDBFactory.prototype,op=idb.open,dl=idb.deleteDatabase;"
        "idb.open=function(n,v){var nn=ip+n;return arguments.length>1?op.call(this,nn,v):op.call(this,nn);};"
        "if(dl)idb.deleteDatabase=function(n){return dl.call(this,ip+n);};"
        "}"
        "}catch(e){}"
        f"try{{{key_stmt}}}catch(e){{}}"
        "try{"
        "var _convertingPdf=false;"
        "function _isPdf(f){return f&&((f.type||'').toLowerCase()==='application/pdf'||/\\.pdf$/i.test(f.name||''));}"
        "async function _handleMixedFiles(fileList,dispatch){"
        "var files=Array.from(fileList||[]),pdfs=files.filter(_isPdf),others=files.filter(function(f){return !_isPdf(f);});"
        "if(!pdfs.length)return;"
        "var dt=new DataTransfer();"
        "others.forEach(function(f){dt.items.add(f);});"
        "for(var i=0;i<pdfs.length;i++){"
        "var pf=pdfs[i];"
        "try{"
        "var resp=await fetch('/ui/extract-pdf',{method:'POST',headers:{'X-Filename':encodeURIComponent(pf.name||'document.pdf')},body:pf});"
        "if(!resp.ok)throw new Error('HTTP '+resp.status);"
        "var data=await resp.json();"
        "var txtName=(pf.name||'document').replace(/\\.pdf$/i,'')+'.txt';"
        "dt.items.add(new File([data.text||''],txtName,{type:'text/plain'}));"
        "}catch(err){console.error('PDF extract failed:',err);}"
        "}"
        "if(dt.files.length){_convertingPdf=true;try{dispatch(dt);}finally{_convertingPdf=false;}}"
        "}"
        "document.addEventListener('change',function(ev){"
        "if(_convertingPdf)return;"
        "var t=ev.target;"
        "if(!t||t.tagName!=='INPUT'||t.type!=='file'||!t.files||!t.files.length)return;"
        "var hasPdf=Array.from(t.files).some(_isPdf);"
        "if(!hasPdf)return;"
        "ev.stopImmediatePropagation();ev.preventDefault();"
        "var origFiles=Array.from(t.files);"
        "t.value='';"
        "_handleMixedFiles(origFiles,function(dt){"
        "if(typeof window.addFiles==='function'){window.addFiles(dt.files);}else{t.files=dt.files;t.dispatchEvent(new Event('change',{bubbles:true}));}"
        "});"
        "},true);"
        "document.addEventListener('drop',function(ev){"
        "if(_convertingPdf)return;"
        "var fl=ev.dataTransfer&&ev.dataTransfer.files;"
        "if(!fl||!fl.length||!Array.from(fl).some(_isPdf))return;"
        "ev.stopImmediatePropagation();ev.preventDefault();"
        "_handleMixedFiles(fl,function(dt){"
        "if(typeof window.addFiles==='function'){window.addFiles(dt.files);}"
        "});"
        "},true);"
        "}catch(e){}"
        "})();</script>"
    )
    base_tag += isolation_script
    html, count = re.subn(
        r"(<head[^>]*>)",
        rf"\1{base_tag}",
        html,
        count=1,
        flags=re.IGNORECASE,
    )
    if count == 0:
        html = f"<head>{base_tag}</head>{html}"
    return html.replace(
        "base: new URL('.', location).pathname.slice(0, -1)",
        f'base: "/ui/{port}"',
    )


def _cfg_tip(text: str) -> str:
    """Balão explicativo exibido ao passar o mouse sobre um campo de configuração."""
    return (
        f'<div class="cfg-tip pointer-events-none absolute left-0 top-full mt-1.5 w-64 '
        f'max-w-[min(16rem,calc(100vw-2rem))] p-3 rounded-xl text-ui-body leading-relaxed '
        f'text-slate-200 bg-slate-900 border border-slate-600/80 shadow-2xl">'
        f'{html.escape(text)}</div>'
    )


def _escape_js_attr(value: str) -> str:
    """Escape a value for safe embedding inside a single-quoted JavaScript string within an HTML attribute.

    This prevents XSS via model paths containing single quotes, angle brackets, etc.
    """
    return (value
            .replace('\\', '\\\\')
            .replace("'", "\\'")
            .replace('<', '\\u003c')
            .replace('>', '\\u003e')
            .replace('&', '\\u0026')
            .replace('\n', '\\n')
            .replace('\r', '\\r'))


_CFG_FIELD = 'cfg-field group/tip relative space-y-2'

app = FastAPI(title="Automanager Llama.cpp")
app.mount("/static", StaticFiles(directory="static"), name="static")

# Rate limiter for login endpoint
limiter = Limiter(key_func=get_remote_address, storage_uri="memory://")
app.state.limiter = limiter
# Sem o handler registrado, exceder o limite vira 500 em vez de 429.
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Shared HTTP client for proxying
client = httpx.AsyncClient()

_PLATFORM_MODEL_CATALOG_URL = (
    "https://raw.githubusercontent.com/router-for-me/models/refs/heads/main/models.json"
)
_platform_model_catalog_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
_platform_model_catalog_loaded_at = 0.0
_platform_catalog_ids: Optional[Dict[str, set]] = None
_platform_model_catalog_lock = asyncio.Lock()
_ollama_cloud_model_catalog: Dict[str, Dict[str, Any]] = {}
_ollama_cloud_model_catalog_loaded_at = 0.0
_ollama_cloud_model_catalog_lock = asyncio.Lock()

# The shared CLIProxy catalog currently collapses Codex plan entries and can
# expose the lower plan limit for GPT-5.6 Luna. Keep the official model limit
# here so routing does not reject valid long-context requests before Codex.
_PLATFORM_MODEL_CONTEXT_OVERRIDES: Dict[Tuple[str, str], int] = {
    ("codex", "gpt-5.6-luna"): 1_050_000,
}

# Keep provider limit descriptions in the API payload so the web UI and API
# clients consume the same source of truth.
_PLATFORM_LIMITS_INFO: Dict[str, str] = {
    "codex": "Modelos via assinatura OpenAI/Codex. Cotas: janela de sessao (~5h) e semanal (7d) via ChatGPT/Codex.",
    "claude": "Modelos via assinatura Claude. Cotas: janela de sessao (5h) e semanal (7d) da conta Claude.ai.",
    "antigravity": "Modelos via Google Antigravity. Cotas: limite semanal e janela de 5h por grupo de modelos.",
    "cursor": "Modelos via CLI agent do Cursor, em modo somente leitura. Limites de taxa e uso seguem a conta autenticada.",
}

# Ollama Cloud's /v1/models response currently exposes the model ID but not
# the model limits. Keep conservative, provider-published defaults for models
# whose metadata is incomplete so the context optimizer can enforce the real
# target budget instead of treating the model as unknown.
_OLLAMA_CLOUD_MODEL_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "gemma4:31b": {
        "context_length": 262144,
        "capabilities": ["text", "vision", "tools"],
    },
}


def _platform_model_metadata(
    provider: str,
    model_name: str,
) -> Optional[Dict[str, Any]]:
    """Return catalog metadata for a concrete platform model."""
    normalized_provider = str(provider or "").strip().lower()
    bare_model = resolve_platform_listing_model(str(model_name or ""))
    provider_catalog = (
        _ollama_cloud_model_catalog
        if normalized_provider == "ollama-cloud"
        else _platform_model_catalog_cache.get(normalized_provider)
    )
    if not isinstance(provider_catalog, dict):
        return None
    metadata = provider_catalog.get(bare_model)
    if not isinstance(metadata, dict):
        return None
    override = _PLATFORM_MODEL_CONTEXT_OVERRIDES.get(
        (normalized_provider, bare_model)
    )
    if override is None:
        return metadata
    enriched = dict(metadata)
    enriched["context_length"] = override
    return enriched


def _catalog_provider(group: str) -> Optional[str]:
    group = str(group or "").lower()
    if group.startswith("codex"):
        return "codex"
    if group.startswith("antigravity"):
        return "antigravity"
    if group in {"gemini", "vertex"}:
        # Antigravity exposes Gemini models with owned_by=antigravity, while
        # the catalog stores their limits in the Gemini/Vertex sections.
        return "antigravity"
    if group.startswith("claude"):
        return "claude"
    return None


async def _fetch_platform_model_catalog() -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Load the same per-model limits used by CLIProxyAPI.

    The sidecar's /v1/models response intentionally omits these fields. Keep
    a short in-memory cache so a models refresh does not depend on a network
    request every time; if the catalog is unavailable, preserve the last
    successful snapshot and let unknown models report context as 0.
    """
    global _platform_model_catalog_cache, _platform_model_catalog_loaded_at, _platform_catalog_ids
    now = time.monotonic()
    if _platform_model_catalog_cache and now - _platform_model_catalog_loaded_at < 600:
        return _platform_model_catalog_cache
    async with _platform_model_catalog_lock:
        now = time.monotonic()
        if _platform_model_catalog_cache and now - _platform_model_catalog_loaded_at < 600:
            return _platform_model_catalog_cache
        try:
            resp = await client.get(_PLATFORM_MODEL_CATALOG_URL, timeout=5.0)
            resp.raise_for_status()
            payload = resp.json()
            catalog: Dict[str, Dict[str, Dict[str, Any]]] = {}
            if isinstance(payload, dict):
                for group, models in payload.items():
                    provider = _catalog_provider(str(group))
                    if not provider or not isinstance(models, list):
                        continue
                    provider_catalog = catalog.setdefault(provider, {})
                    for model in models:
                        if isinstance(model, dict) and model.get("id"):
                            model_id = str(model["id"])
                            previous = provider_catalog.get(model_id)
                            if isinstance(previous, dict):
                                # The catalog can list the same Gemini model
                                # once under Google (with limits) and again
                                # under Antigravity (without limits). Preserve
                                # the richer metadata instead of overwriting it.
                                merged = dict(previous)
                                merged.update({
                                    key: value
                                    for key, value in model.items()
                                    if value is not None
                                })
                                for key in (
                                    "context_length",
                                    "inputTokenLimit",
                                    "outputTokenLimit",
                                    "max_completion_tokens",
                                ):
                                    if previous.get(key) is not None:
                                        merged[key] = previous[key]
                                provider_catalog[model_id] = merged
                            else:
                                provider_catalog[model_id] = model
            for (provider, model_id), context_length in (
                _PLATFORM_MODEL_CONTEXT_OVERRIDES.items()
            ):
                model_metadata = catalog.get(provider, {}).get(model_id)
                if isinstance(model_metadata, dict):
                    model_metadata["context_length"] = context_length
            if catalog or isinstance(payload, dict):
                _platform_model_catalog_cache = catalog
                _platform_catalog_ids = catalog_ids_by_provider(payload if isinstance(payload, dict) else {})
                _platform_model_catalog_loaded_at = time.monotonic()
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError, TypeError) as exc:
            logger.warning("Falha ao carregar limites dos modelos plataforma: %s", exc)
    return _platform_model_catalog_cache


def _provider_catalog_ids() -> Optional[Dict[str, set]]:
    """Ids por plataforma do models.json, ou None se o catálogo ainda não carregou."""
    if _platform_catalog_ids is None or not any(_platform_catalog_ids.values()):
        return None
    return {name: set(model_ids) for name, model_ids in _platform_catalog_ids.items()}


def _platform_model_context_limit(
    instance: Dict[str, Any], model_name: str
) -> Optional[int]:
    """Do not pre-reject cloud requests using advisory catalog limits.

    Platform catalogs can describe a plan-specific allowance rather than the
    effective limit of the authenticated account.  The upstream response is
    authoritative for this decision, and HTTP failures already participate in
    the normal retry/failover path.
    """
    return None


def _requested_primary_instance(
    instances: List[Dict[str, Any]], requested_model: str
) -> Optional[Dict[str, Any]]:
    """Resolve uma correspondencia real para o principal desta requisicao."""
    requested_norm = normalize_model_path(requested_model)
    local_match = next(
        (
            instance for instance in instances
            if instance.get("status") == "running"
            and instance.get("backend_type") != "platform"
            and (
                instance.get("model") == requested_model
                or instance.get("model_path") == requested_model
                or normalize_model_path(instance.get("model_path") or "")
                == requested_norm
            )
        ),
        None,
    )
    if local_match is not None:
        return local_match
    provider = platform_provider_for_listing(requested_model)
    if provider:
        return next(
            (
                instance for instance in instances
                if instance.get("status") == "running"
                and instance.get("backend_type") == "platform"
                and str(instance.get("provider") or "") == provider
            ),
            None,
        )
    return next(
        (
            instance for instance in instances
            if instance.get("status") == "running"
            and instance.get("backend_type") == "platform"
            and requested_model in {
                instance.get("model"),
                instance.get("backend_id"),
                instance.get("provider"),
            }
        ),
        None,
    )


def _instance_is_proxy_eligible(instance: Dict[str, Any]) -> bool:
    """Indica se um backend explicitamente pedido participa do Smart Proxy."""
    if instance.get("backend_type") == "platform" or str(
        instance.get("backend_id") or ""
    ).startswith("platform:"):
        backend_id = str(
            instance.get("backend_id")
            or f"platform:{instance.get('provider') or ''}"
        )
        if instance.get("provider") == "ollama-cloud":
            backend_id = "platform:ollama-cloud"
        return bool(
            config_manager.get_platform_settings(backend_id).get(
                "proxy_eligible", False
            )
        )

    settings = config_manager.get_model_settings(
        str(instance.get("model_path") or "")
    )
    return bool(settings.get("proxy_eligible", True))

config_manager = ConfigManager()
log_manager = LogManager()
gpu_manager = GPUManager()
process_manager = ProcessManager(
    config_manager, None, gpu_manager, log_manager
)
token_manager = TokenManager(config_manager)
process_manager.token_mgr = token_manager
auth_manager = AuthManager(config_manager, token_manager)

model_scanner = ModelScanner(config_manager, process_manager)

# Ollama Cloud — direct HTTP platform without a local CLI or sidecar.
_ollama_cloud_catalog = OllamaCloudCatalog()
ollama_cloud_manager = OllamaCloudAccountManager(config_manager, _ollama_cloud_catalog)
generic_openai_catalog = GenericOpenAICatalog()
generic_openai_manager = GenericOpenAIAccountManager(
    config_manager, generic_openai_catalog
)
platform_manager = PlatformIntegrationManager(
    config_manager,
    ollama_cloud_account_manager=ollama_cloud_manager,
    ollama_cloud_catalog=_ollama_cloud_catalog,
    generic_openai_account_manager=generic_openai_manager,
    generic_openai_catalog=generic_openai_catalog,
)
cliproxy_sidecar = CLIProxySidecarManager(platform_manager, log_manager=log_manager)
cliproxy_auth_manager = CLIProxyAuthManager(platform_manager)
platform_quota_service = PlatformQuotaService(
    port_provider=lambda: cliproxy_sidecar.port,
    generic_accounts_provider=generic_openai_manager.get_accounts,
)
download_mgr = DownloadManager()
proxy_router = ProxyRouter(
    get_status=lambda: _hybrid_status(),
    config_manager=config_manager,
    sessions_path=os.path.join(
        os.path.dirname(CONFIG_PATH) or ".", "proxy_sessions.json"
    ),
    context_limit_resolver=_platform_model_context_limit,
    requested_primary_resolver=_requested_primary_instance,
    ollama_cloud_account_manager=ollama_cloud_manager,
)
audit_recorder = AuditRecorder(log_dir=get_paths().audit_logs_dir)
context_optimizer = ContextOptimizer(config_manager=config_manager, audit_recorder=audit_recorder)
token_counter = HybridTokenCounter(client)

oom_watchdog = OOMWatchdog(
    process_manager, config_manager, gpu_manager, log_manager
)

shutdown_event = threading.Event()


def require_auth(request: Request) -> bool:
    """FastAPI dependency wrapper so Request injection works reliably."""
    return auth_manager.check_auth(request)


def require_api_token(request: Request) -> bool:
    """Rotas /v1: Bearer (OpenAI) ou x-api-key (Anthropic), o mesmo token do llama-server."""
    return auth_manager.check_api_token(request)


def _is_anthropic_messages_path(path: str) -> bool:
    norm = path.strip("/")
    while norm.startswith("v1/"):
        norm = norm[3:].strip("/")
    return norm == "messages" or norm.startswith("messages/")


def _ensure_bearer_from_api_key(headers: Dict[str, str]) -> None:
    """llama-server valida Authorization Bearer; clientes Anthropic mandam x-api-key."""
    if any(key.lower() == "authorization" for key in headers):
        return
    api_key = next(
        (value for key, value in headers.items() if key.lower() == "x-api-key"),
        "",
    )
    token = str(api_key or "").strip()
    if token:
        headers["authorization"] = f"Bearer {token}"


def _openai_auth_error() -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={
            "error": {
                "message": "Invalid API Key",
                "type": "authentication_error",
                "code": 401,
            }
        },
    )


def _anthropic_auth_error() -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={
            "type": "error",
            "error": {
                "type": "authentication_error",
                "message": "Invalid API Key",
            },
        },
    )


def _proxy_auth_error(path: str) -> JSONResponse:
    if _is_anthropic_messages_path(path):
        return _anthropic_auth_error()
    return _openai_auth_error()

# Context and Batch presets for the UI
CONTEXT_PRESET_VALUES = [
    4096,
    8192,
    16384,
    32768,
    65536,
    131072,
    262144,
    278528,
    327680,
    393216,
    458752,
    524288,
    1048576,
    "custom",
]
CONTEXT_K_MULTIPLIER = 1024


def _invalidate_models_cache():
    """Helper to force model list refresh on next scan."""
    model_scanner._last_scan_time = 0


def _local_instance_view(instance: Dict[str, Any]) -> Dict[str, Any]:
    view = dict(instance)
    view.setdefault("backend_type", "local")
    port = view.get("port")
    if port is not None:
        view.setdefault("backend_id", f"local:{port}")
    model_path = view.get("model_path")
    if model_path:
        # A local Vision/Proxy toggle may be changed while the process is
        # running. Overlay only the Vision fields so routing sees the new
        # preference immediately without replacing runtime limits/settings.
        saved = config_manager.get_model_settings(model_path)
        runtime_config = dict(view.get("config") or {})
        for key in ("vision_enabled", "mmproj_path", "mmproj_disabled"):
            if key in saved:
                runtime_config[key] = saved[key]
        view["config"] = runtime_config
    return view


def _enrich_backends_gpu_metrics(
    backends: Iterable[Dict[str, Any]], metrics: Optional[Dict[str, Any]] = None
) -> None:
    if not metrics or not isinstance(metrics, dict):
        return
    gpu_list = metrics.get("gpus", [])
    gpu_map = {
        g.get("index"): g
        for g in gpu_list
        if isinstance(g, dict) and g.get("index") is not None
    }
    cpu_util = metrics.get("cpu")
    cpu_temp = metrics.get("cpu_temp")
    for b in backends:
        if b.get("backend_type") == "platform":
            continue
        idx = b.get("gpu_index")
        if idx is None:
            config = b.get("config") or {}
            weights = config.get("gpu_weights") or []
            active = [
                w for w in weights
                if isinstance(w, dict) and w.get("device", "gpu") == "gpu" and w.get("active", True)
            ]
            if active:
                main = next((w for w in active if w.get("is_main")), None) or active[0]
                idx = main.get("index")
            if idx is None:
                gpu_str = str(b.get("gpu") or "")
                m = re.search(r"#(\d+)", gpu_str)
                if m:
                    idx = int(m.group(1))
        if idx is not None and idx in gpu_map:
            b["gpu_index"] = idx
            g = gpu_map[idx]
            try:
                b["gpu_util"] = int(round(float(g.get("util", 0))))
            except (ValueError, TypeError):
                b["gpu_util"] = None
            try:
                b["gpu_temp"] = int(round(float(g.get("temp", 0))))
            except (ValueError, TypeError):
                b["gpu_temp"] = None
        elif str(b.get("gpu") or "").strip().upper() == "CPU":
            b["gpu_index"] = None
            try:
                b["gpu_util"] = int(round(float(cpu_util))) if cpu_util is not None else None
            except (ValueError, TypeError):
                b["gpu_util"] = None
            try:
                b["gpu_temp"] = int(round(float(cpu_temp))) if cpu_temp is not None else None
            except (ValueError, TypeError):
                b["gpu_temp"] = None
        else:
            b.setdefault("gpu_util", None)
            b.setdefault("gpu_temp", None)


def _hybrid_status() -> Dict[str, Any]:
    status = dict(process_manager.get_status() or {})
    local_instances = [
        _local_instance_view(inst) for inst in status.get("instances", []) or []
    ]
    platform_states = platform_manager.runtime_states()
    platform_instances = platform_manager.active_instances()
    status["local_instances"] = local_instances
    status["platforms"] = platform_states
    status["sidecar"] = cliproxy_sidecar.status()
    status["instances"] = local_instances + platform_instances

    # Context Optimizer & Tokenizers metadata
    sp = config_manager.get_smart_proxy_settings()
    co = sp.get("context_optimizer", {})
    tokenizers_cfg = co.get("tokenizers", {})
    models_map = tokenizers_cfg.get("models", {}) if isinstance(tokenizers_cfg, dict) else {}
    families_map = tokenizers_cfg.get("families", {}) if isinstance(tokenizers_cfg, dict) else {}
    status["tokenizers"] = {
        "enabled": True,
        "audit_enabled": co.get("audit_enabled", True),
        "models_count": len(models_map),
        "families_count": len(families_map),
        "total_mappings": len(models_map) + len(families_map),
    }

    # Aggregated metrics
    metrics = gpu_manager.get_metrics()
    _enrich_backends_gpu_metrics(local_instances, metrics)
    audit_total = 0
    try:
        audit_total = context_optimizer.query_audit_logs().get("total", 0)
    except Exception:
        pass
    status["metrics"] = {
        "cpu_percent": metrics.get("cpu_percent"),
        "memory_percent": metrics.get("memory_percent"),
        "gpu_count": len(metrics.get("gpus", [])),
        "gpu_utilization": metrics.get("gpu_utilization"),
        "total_vram": metrics.get("total_vram", 0),
        "used_vram": metrics.get("used_vram", 0),
        "tokenizer_estimates": len(
            getattr(context_optimizer.tokenizer_registry, "_cache", {})
        ),
        "optimizer_audit_entries": audit_total,
    }
    return status


def _ollama_cloud_auth_status() -> Dict[str, Any]:
    accounts = ollama_cloud_manager.get_accounts()
    masked_accounts = {
        account.get("id"): account
        for account in config_manager.get_ollama_cloud_accounts()
    }
    return {
        "provider": "ollama-cloud",
        "authenticated": bool(accounts),
        "accounts": [account.label or account.id for account in accounts],
        "account_details": [
            {
                "id": account.id,
                "label": account.label or account.id,
                "api_key": masked_accounts.get(account.id, {}).get("api_key", ""),
                "status": account.status,
            }
            for account in accounts
        ],
        "default_method": "api-key",
        "available_methods": ["api-key"],
    }


async def _ensure_ollama_cloud_model_registry(
    instances: Optional[List[Dict[str, Any]]] = None,
    force: bool = False,
) -> None:
    """Discover and register Ollama Cloud model IDs before routing.

    Ollama Cloud is a direct HTTP backend, so it does not have a sidecar
    ``/v1/models`` endpoint that the generic platform registry can inspect.
    Populate the same listing registry from the provider catalog, including
    the bare provider ID (for example ``gemma4:31b``) and its virtual API
    listing (``gemma4:31b-custom.gguf``).
    """
    global _ollama_cloud_model_catalog_loaded_at

    accounts = ollama_cloud_manager.get_accounts()
    if not accounts:
        return
    now = time.monotonic()
    if (
        _ollama_cloud_model_catalog
        and not force
        and now - _ollama_cloud_model_catalog_loaded_at < 600
    ):
        return

    async with _ollama_cloud_model_catalog_lock:
        now = time.monotonic()
        if (
            _ollama_cloud_model_catalog
            and not force
            and now - _ollama_cloud_model_catalog_loaded_at < 600
        ):
            return

        discovered: List[Dict[str, Any]] = []
        for account in accounts:
            provider = OllamaCloudProvider(account)
            try:
                discovered = await provider.list_models()
                if discovered:
                    break
            except Exception as exc:
                logger.warning(
                    "Falha ao descobrir modelos Ollama Cloud account=%s: %s",
                    account.id,
                    exc,
                )
            finally:
                await provider.close()

        # A platform can fail its one-time startup validation while networking
        # is still coming up.  Do not cache that transient empty result: the
        # next listing/request must be able to retry discovery and recover the
        # direct HTTP backend without depending on an already-active runtime.
        if not discovered:
            logger.warning(
                "Nenhum modelo Ollama Cloud descoberto; nova tentativa sera "
                "feita na proxima requisicao"
            )
            return

        for model in discovered:
            if not isinstance(model, dict):
                continue
            model_id = str(model.get("id") or "").strip()
            if not model_id:
                continue
            enriched_model = dict(_OLLAMA_CLOUD_MODEL_DEFAULTS.get(model_id, {}))
            enriched_model.update(model)
            _ollama_cloud_model_catalog[model_id] = enriched_model
            register_platform_bare_model(model_id, provider="ollama-cloud")
            register_platform_model_listings(model_id, provider="ollama-cloud")
        _ollama_cloud_model_catalog_loaded_at = time.monotonic()



async def _ensure_generic_openai_model_registry(
    instances: Optional[List[Dict[str, Any]]] = None,
    force: bool = False,
) -> None:
    """Registra modelos da plataforma genérica no registry antes de rotear."""
    if not generic_openai_manager.get_accounts():
        return
    if not generic_openai_catalog.all_models or force:
        await generic_openai_manager.refresh_catalog()
    for model in generic_openai_catalog.all_models:
        model_id = str(model.id or "").strip()
        if not model_id:
            continue
        register_platform_bare_model(model_id, provider="generic-openai")
        register_platform_model_listings(model_id, provider="generic-openai")


async def _generic_openai_models_for_listing(instances: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    runtime_states = getattr(platform_manager, "runtime_states", None)
    if callable(runtime_states):
        state = next(
            (
                item for item in runtime_states()
                if item.get("provider") == "generic-openai" and item.get("active")
            ),
            {},
        )
    else:
        runtime_state = getattr(platform_manager, "runtime_state", None)
        state = (
            runtime_state("platform:generic-openai")
            if callable(runtime_state)
            else {}
        )
    if not state.get("active") or state.get("status") not in ("running", "available"):
        clear_platform_listings_for_provider("generic-openai")
        return []
    if not generic_openai_catalog.all_models:
        await generic_openai_manager.refresh_catalog()
    clear_platform_listings_for_provider("generic-openai")
    entries = []
    local_ids = _local_model_ids(instances)
    for model in generic_openai_catalog.all_models:
        model_id = model.id
        from platform_manager import register_platform_model_listings
        listing_id = register_platform_model_listings(model_id, provider="generic-openai")
        if listing_id in local_ids:
            continue

        ctx_len = int(model.context_length or 0)
        entry = {
            "id": listing_id,
            "object": "model",
            "owned_by": "generic-openai",
            "created": int(time.time()),
            **({"context_length": ctx_len} if ctx_len > 0 else {}),
            **({"max_completion_tokens": int(model.output_token_limit)} if model.output_token_limit else {}),
            "meta": {
                "backend_id": model.backend_id,
                "account_id": model.account_id,
                "account_ids": generic_openai_catalog.get_model_accounts(model.id),
                "n_ctx": ctx_len,
                "n_ctx_train": ctx_len,
                "context_length": model.context_length,
                "max_completion_tokens": model.output_token_limit,
                "api_type": getattr(model, "api_type", "openai"),
            },
        }
        entries.append(entry)
    return entries


def _generic_openai_requested(
    requested_model: Optional[str],
) -> bool:
    if not requested_model:
        return False
    bare = resolve_platform_listing_model(str(requested_model))
    return bool(generic_openai_catalog.get_model_accounts(bare))


async def _forward_generic_openai(
    request: Request,
    path: str,
    payload: Dict[str, Any],
    requested_model: str,
):
    """Forward generic OpenAI/Anthropic requests directly, without a local port."""
    norm_path = path.strip("/")
    while norm_path.startswith("v1/"):
        norm_path = norm_path[3:].strip("/")
    if norm_path not in ("chat/completions", "messages"):
        raise HTTPException(
            status_code=404,
            detail="A plataforma genérica suporta apenas chat/completions e messages",
        )
    bare_model = resolve_platform_listing_model(requested_model)
    account = generic_openai_manager.resolve_for_model(bare_model)
    if account is None:
        return JSONResponse(
            {
                "error": {
                    "message": f"Nenhuma conta disponível para o modelo '{requested_model}'",
                    "type": "upstream_unavailable",
                    "code": "generic_openai_account_unavailable",
                }
            },
            status_code=503,
        )
    provider = GenericOpenAIProvider(account)
    forwarded = dict(payload)
    forwarded["model"] = bare_model
    try:
        if request.method == "POST" and bool(forwarded.get("stream")):
            upstream = provider.stream_chat_completion(forwarded)
            try:
                response = await upstream.__aenter__()
            except BaseException:
                await provider.close()
                raise

            async def stream_body():
                try:
                    async for chunk in response.aiter_bytes():
                        yield chunk
                finally:
                    await upstream.__aexit__(None, None, None)
                    await provider.close()

            return StreamingResponse(
                stream_body(),
                status_code=response.status_code,
                media_type=response.headers.get("content-type")
                or "text/event-stream",
                headers=_filter_proxy_headers(dict(response.headers)),
            )
        response = await provider.chat_completion(forwarded)
        content = await response.aread()
        return Response(
            content=content,
            status_code=response.status_code,
            headers=_filter_proxy_headers(dict(response.headers)),
            media_type=response.headers.get("content-type"),
        )
    except httpx.RequestError as exc:
        logger.warning(
            "[generic-openai] upstream unavailable account=%s: %s",
            account.id,
            exc,
        )
        return JSONResponse(
            {
                "error": {
                    "message": "Erro ao conectar à conta OpenAI genérica",
                    "type": "upstream_error",
                    "code": "generic_openai_upstream_unavailable",
                }
            },
            status_code=502,
        )
    finally:
        if not bool(payload.get("stream")):
            await provider.close()


async def _ollama_cloud_models_for_listing(
    instances: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return Ollama Cloud models in the same public shape as other platforms."""
    if not any(
        str(instance.get("provider") or "").strip().lower() == "ollama-cloud"
        and instance.get("status") == "running"
        for instance in instances
    ):
        return []
    await _ensure_ollama_cloud_model_registry(instances)
    local_ids = _local_model_ids(instances)
    models: List[Dict[str, Any]] = []
    for model in _ollama_cloud_model_catalog.values():
        model_id = str(model.get("id") or "")
        if not model_id or should_skip_platform_model_listing(model_id, local_ids):
            continue
        models.append(platform_model_listing_entry(model, provider="ollama-cloud"))
    return models


_QUOTA_REMAINING_FIELDS = (
    "session_remaining_pct",
    "weekly_remaining_pct",
    "monthly_remaining_pct",
)
_QUOTA_RESET_FIELDS = {
    "session_remaining_pct": "session_reset_at",
    "weekly_remaining_pct": "weekly_reset_at",
    "monthly_remaining_pct": "monthly_reset_at",
}


def _quota_account_remaining_value(
    account: Dict[str, Any], field: str
) -> Optional[float]:
    raw = account.get(field)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float("inf") else None


def _quota_account_remaining_values(account: Dict[str, Any]) -> List[float]:
    return [
        value
        for field in _QUOTA_REMAINING_FIELDS
        if (value := _quota_account_remaining_value(account, field)) is not None
    ]


def _quota_reset_seconds(reset_at: Any) -> Optional[int]:
    if reset_at is None:
        return None
    try:
        value = str(reset_at).strip()
        if not value:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        remaining = (parsed - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(remaining))
    except (TypeError, ValueError, OverflowError):
        return None


def _attach_quota_reset_seconds(quota: Dict[str, Any]) -> Dict[str, Any]:
    reset_fields = {
        "session": "session_reset_at",
        "weekly": "weekly_reset_at",
        "monthly": "monthly_reset_at",
    }
    quota["reset_in_seconds"] = {
        period: _quota_reset_seconds(quota.get(field))
        for period, field in reset_fields.items()
    }
    account_details = quota.get("account_details")
    if isinstance(account_details, list):
        for account in account_details:
            if not isinstance(account, dict):
                continue
            account["reset_in_seconds"] = {
                period: _quota_reset_seconds(account.get(field))
                for period, field in reset_fields.items()
            }
    return quota


def _quota_for_api(quota: Dict[str, Any]) -> Dict[str, Any]:
    """Expose the first account with quota in routing priority order."""
    result = dict(quota)
    account_details = quota.get("account_details")
    rows = [
        dict(row)
        for row in (account_details if isinstance(account_details, list) else [])
        if isinstance(row, dict)
    ]
    if len(rows) < 2:
        result["account_details"] = rows
        return _attach_quota_reset_seconds(result)

    # Preserve routing priority and keep all windows from the same account.
    # A known exhausted window makes an account unusable; unknown windows
    # do not imply exhaustion. Stable sorting preserves the original tie order.
    rows.sort(key=lambda row: -int(row.get("priority") or 0))
    result["account_details"] = rows
    result["accounts"] = len(rows)
    focused = next(
        (row for row in rows
         if (values := _quota_account_remaining_values(row))
         and all(value > 0 for value in values)),
        None,
    )
    if focused is None:
        focused = next((row for row in rows if _quota_account_remaining_values(row)), rows[0])
    result["focused_auth_index"] = focused.get("auth_index")
    for field, reset_field in _QUOTA_RESET_FIELDS.items():
        result[field] = focused.get(field)
        result[reset_field] = focused.get(reset_field) if result[field] is not None else None
    result["available"] = any(
        focused.get(field) is not None
        for field in (
            "session_remaining_pct",
            "weekly_remaining_pct",
            "monthly_remaining_pct",
        )
    )
    return _attach_quota_reset_seconds(result)


def _model_catalog_response() -> Dict[str, Any]:
    result = dict(model_scanner.scan() or {})
    config = config_manager.get_config()
    clones = config.get("model_card_clones", [])
    card_configs = config.get("model_card_configs", {})
    hidden = {normalize_model_path(p) for p in config.get("hidden_model_cards", []) if p}
    physical = result.get("models", [])
    by_path: Dict[str, dict] = {}
    expanded = []
    for raw in physical:
        item = dict(raw)
        path = normalize_model_path(item.get("path", ""))
        item["card_id"] = str(item.get("id") or "")
        item["is_clone"] = False
        by_path[path] = item
        if path not in hidden:
            expanded.append(item)
    sequence: Dict[str, int] = {}
    for stored in clones if isinstance(clones, list) else []:
        if not isinstance(stored, dict):
            continue
        path = normalize_model_path(stored.get("path", ""))
        source = by_path.get(path)
        card_id = str(stored.get("id") or "")
        if not source or not card_id:
            continue
        sequence[path] = sequence.get(path, 1) + 1
        clone = dict(source)
        clone.update({
            "id": card_id,
            "card_id": card_id,
            "is_clone": True,
            "instance_number": sequence[path],
            "name": f'{source.get("name", "Modelo")} (Instância {sequence[path]})',
            "last_config": card_configs.get(card_id) or source.get("last_config"),
        })
        expanded.append(clone)
    result["models"] = expanded
    auth_status = cliproxy_auth_manager.list_status()
    quota_by_provider = {
        provider: _quota_for_api(quota)
        for provider, quota in platform_quota_service.cached_snapshot().items()
    }
    platforms = []
    for item in platform_manager.catalog():
        entry = dict(item)
        provider = entry.get("provider")
        entry["limits_info"] = _PLATFORM_LIMITS_INFO.get(
            str(provider or "").lower(),
            "Limites definidos pela conta autenticada no provedor cloud.",
        )
        if provider == "ollama-cloud":
            entry["cliproxy_auth"] = _ollama_cloud_auth_status()
        elif provider == "generic-openai":
            account_rows = entry.get("accounts") or []
            entry["cliproxy_auth"] = {
                "authenticated": bool(account_rows),
                "accounts": [row.get("label") or row.get("id") for row in account_rows],
                "account_details": account_rows,
            }
        else:
            entry["cliproxy_auth"] = auth_status.get(provider or "", {})
        if provider:
            entry["quota"] = quota_by_provider.get(entry.get("backend_id")) or quota_by_provider.get(provider) or {
                "provider": provider,
                "available": False,
            }
        platforms.append(entry)
    result["platforms"] = platforms
    return result


def _clone_config_id(card_id: Optional[str]) -> Optional[str]:
    """Return card_id only when it identifies a persisted clone."""
    if not card_id:
        return None
    clones = config_manager.get_config().get("model_card_clones", [])
    return card_id if any(
        isinstance(item, dict) and str(item.get("id")) == card_id
        for item in clones
    ) else None


@app.post("/api/auth/login")
@limiter.limit("5/minute")
async def login(request: Request, req: Dict[str, str]):
    username = req.get("username")
    password = req.get("password")
    result = auth_manager.authenticate(username, password)
    if not result:
        raise HTTPException(status_code=401, detail="Credenciais invalidas")
    session_token = result["token"]
    force_change = result.get("force_password_change", False)
    response = JSONResponse({"status": "ok", "force_password_change": force_change})
    response.set_cookie(
        key="session_token",
        value=session_token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_IDLE_SECONDS,
        path="/",
    )
    return response


@app.post("/api/auth/logout")
async def logout(request: Request):
    session_token = request.cookies.get("session_token")
    if session_token:
        auth_manager.logout(session_token)
    response = JSONResponse({"status": "ok"})
    response.delete_cookie(key="session_token", path="/")
    return response


@app.post("/api/auth/change-password")
async def change_password(req: Dict[str, str], authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    current = req.get("current") or req.get("username")
    new_pw = req.get("new") or req.get("password")
    if auth_manager.change_password(current, new_pw):
        return {"status": "ok"}
    raise HTTPException(status_code=400, detail="Senha atual incorreta")


@app.get("/status")
async def get_status(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return await asyncio.to_thread(_hybrid_status)


@app.get("/llama-bins")
async def get_llama_bins(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return list_llama_server_bins()


@app.get("/metrics")
async def get_metrics(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return await asyncio.to_thread(gpu_manager.get_metrics)


@app.get("/models")
async def list_models(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return await asyncio.to_thread(_model_catalog_response)


@app.post("/models/dir")
async def set_models_dir(req: Dict[str, str], authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    new_dir = req.get("models_dir")
    if not new_dir:
        raise HTTPException(status_code=400, detail="Diretorio invalido ou inacessivel")
    try:
        paths = update_models_dir(new_dir)
    except ValueError:
        raise HTTPException(status_code=400, detail="Diretorio invalido ou inacessivel")
    reload_module_paths()
    model_scanner.models_dir = paths.models_dir
    download_mgr.models_dir = paths.models_dir
    _invalidate_models_cache()
    return _model_catalog_response()


@app.post("/start")
async def start_model(req: StartRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)

    # A freshly imported DFlash can be the only compatible external draft but
    # older clients may still submit mtp_model_path=null until their model list
    # is refreshed. Muse Glimmer has no embedded MTP, so resolve that unique
    # companion here instead of incorrectly launching it as draft-mtp.
    if req.mtp_enabled and not req.mtp_model_path:
        normalized_target = os.path.normpath(req.path)
        scanned = model_scanner.scan()
        model_entry = next(
            (
                item for item in scanned.get("models", [])
                if os.path.normpath(item.get("path", "")) == normalized_target
            ),
            None,
        )
        dflash_candidates = [
            path for path in (model_entry or {}).get("mtp_candidates", [])
            if os.path.basename(path).lower().startswith(("dflash-", "dflash_", "dspark-", "dspark_"))
        ]
        if len(dflash_candidates) == 1 and not gpu_manager.detect_model_mtp(req.path):
            req.mtp_model_path = dflash_candidates[0]
            logger.info("Auto-selected unique DFlash draft for %s: %s", req.path, req.mtp_model_path)

    try:
        total_layers = req.total_layers
        if not total_layers:
            total_layers = gpu_manager.detect_model_layers(req.path)
    except Exception:
        total_layers = 0

    base_settings = {
        "context_size": req.context_size,
        "parallel_slots": req.parallel_slots,
        "batch_size": req.batch_size,
        "ubatch_size": req.ubatch_size,
        "cache_type_k": req.cache_type_k,
        "cache_type_v": req.cache_type_v,
        "numa_enabled": req.numa_enabled,
        "flash_attn_enabled": req.flash_attn_enabled,
        "threads": req.threads,
        "threads_batch": req.threads_batch,
        "mmproj_path": req.mmproj_path,
        "mmproj_disabled": req.mmproj_disabled,
        "split_mode": req.split_mode,
        "auto_balance": req.auto_balance,
        "thinking_enabled": req.thinking_enabled,
        "mtp_enabled": req.mtp_enabled,
        "mtp_draft_tokens": req.mtp_draft_tokens,
        "mtp_model_path": req.mtp_model_path,
        "total_layers": total_layers if total_layers else 0,
        "pinned_fields": req.pinned_fields or {},
        "manual_gpu_override": req.manual_gpu_override,
    }
    if req.vision_enabled is not None:
        base_settings["vision_enabled"] = req.vision_enabled
    if req.llama_server_bin:
        base_settings["llama_server_bin"] = req.llama_server_bin
    if req.turboquant_preset:
        base_settings["turboquant_preset"] = req.turboquant_preset
    if req.backend:
        base_settings["backend"] = req.backend

    if req.auto_balance:
        # Smart calibration respeita pins do usuário (GPU e campos); auto-balance clássico não.
        if not req.smart_calibration:
            for weight in req.gpu_weights:
                weight.pinned = False
        return process_manager.start_auto_balance(req)

    config_manager.update_model_settings(
        req.path,
        {
            **base_settings,
            "gpu_weights": [w.model_dump() for w in req.gpu_weights],
            "auto_balance_profile": (
                req.auto_balance_profile
                if req.auto_balance_profile is not None
                else False
            ),
        },
        card_id=_clone_config_id(req.card_id),
    )
    result = process_manager.start(
        model_path=req.path,
        gpu_weights=req.gpu_weights,
        card_id=req.card_id,
        context_size=req.context_size,
        mmproj_path=req.mmproj_path,
        mmproj_disabled=req.mmproj_disabled or req.vision_enabled is False,
        vision_enabled=req.vision_enabled,
        split_mode=req.split_mode,
        parallel_slots=req.parallel_slots,
        batch_size=req.batch_size,
        ubatch_size=req.ubatch_size,
        cache_type_k=req.cache_type_k,
        cache_type_v=req.cache_type_v,
        numa_enabled=req.numa_enabled,
        flash_attn_enabled=req.flash_attn_enabled,
        threads=req.threads,
        threads_batch=req.threads_batch,
        thinking_enabled=req.thinking_enabled,
        mtp_enabled=req.mtp_enabled,
        mtp_draft_tokens=req.mtp_draft_tokens,
        mtp_model_path=req.mtp_model_path,
        total_layers=total_layers,
        cpu_enabled=req.cpu_enabled,
        port=req.port,
        llama_server_bin=req.llama_server_bin,
        manual_gpu_override=req.manual_gpu_override,
        backend=req.backend,
    )
    _invalidate_models_cache()
    return result


@app.post("/stop")
async def stop_model(port: Optional[int] = None, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    # stop() bloqueia até a porta liberar (até ~10s); fora do event loop para
    # não congelar /metrics, /logs e demais requisições concorrentes.
    await asyncio.to_thread(process_manager.stop, port)
    return {"message": "Parado"}


async def _fetch_sidecar_models(port: int) -> List[Dict[str, Any]]:
    """Lista modelos expostos pelo sidecar CLIProxyAPI, se estiver online."""
    try:
        resp = await client.get(
            f"http://127.0.0.1:{port}/v1/models",
            headers={"Accept-Encoding": "identity"},
            timeout=5.0,
        )
        resp.raise_for_status()
        return resp.json().get("data") or []
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
        logger.debug("Falha ao listar modelos do sidecar na porta %s: %s", port, exc)
        return []


def _platform_detail_payload(backend_id: str) -> Dict[str, Any]:
    item = platform_manager.get(backend_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Integracao de plataforma nao encontrada")
    runtime = platform_manager.runtime_state(backend_id) or {}
    provider = item.get("provider") or ""
    auth_status = cliproxy_auth_manager.list_status().get(provider, {})
    if provider == "ollama-cloud":
        auth_status = _ollama_cloud_auth_status()
    elif provider == "generic-openai":
        account_rows = item.get("accounts") or []
        auth_status = {
            "authenticated": bool(account_rows),
            "accounts": [row.get("label") or row.get("id") for row in account_rows],
            "account_details": account_rows,
        }
    platform_configs = config_manager.get_platform_configs()
    p_cfg = platform_configs.get(backend_id, {})
    sidecar = {} if provider == "ollama-cloud" else cliproxy_sidecar.status()
    return {
        **item,
        **runtime,
        "limits_info": _PLATFORM_LIMITS_INFO.get(
            str(provider or "").lower(),
            "Limites definidos pela conta autenticada no provedor cloud.",
        ),
        "cliproxy_auth": auth_status,
        "platform_config": p_cfg,
        "sidecar": sidecar,
        "smart_proxy": config_manager.get_smart_proxy_settings(),
    }


@app.get("/platforms/quota")
async def get_platforms_quota(
    refresh: bool = False,
    authenticated: bool = Depends(require_auth),
):
    """Return session (5h) + weekly quota remaining for CLIProxy platforms."""
    if not authenticated:
        raise HTTPException(status_code=401)

    def _load() -> Dict[str, Any]:
        return platform_quota_service.snapshot(force=refresh)

    try:
        quotas = await asyncio.to_thread(_load)
    except Exception as exc:
        logger.debug("platform quota endpoint failed: %s", exc)
        quotas = platform_quota_service.cached_snapshot()
    return {
        "quotas": {
            provider: _quota_for_api(quota)
            for provider, quota in quotas.items()
        },
        "updated_at": time.time(),
    }


@app.get("/platforms/limits")
async def get_platforms_limits(
    refresh: bool = False,
    authenticated: bool = Depends(require_auth),
):
    """Return limits only for active platforms, with live quotas.

    ``refresh=true`` bypasses the quota cache when the provider supports a live
    usage query. Model availability and model token limits reflect the current
    platform state/catalog at request time.
    """
    if not authenticated:
        raise HTTPException(status_code=401)

    active_backend_ids = {
        str(instance.get("backend_id") or "")
        for instance in platform_manager.active_instances()
        if instance.get("backend_id")
    }
    active_platforms = [
        item for item in platform_manager.catalog()
        if str(item.get("backend_id") or "") in active_backend_ids
    ]
    if not active_platforms:
        return {"platforms": [], "updated_at": time.time()}

    try:
        quotas = await asyncio.to_thread(
            platform_quota_service.snapshot, force=refresh
        )
    except Exception as exc:
        logger.debug("platform limits quota refresh failed: %s", exc)
        quotas = platform_quota_service.cached_snapshot()

    rows = []
    for item in active_platforms:
        backend_id = str(item.get("backend_id") or "")
        provider = str(item.get("provider") or "").lower()
        try:
            detail = await get_platform_detail(backend_id, authenticated=True)
            models = detail.get("available_models") or []
        except Exception as exc:
            logger.debug("platform limits model listing failed for %s: %s", backend_id, exc)
            detail = item
            models = []

        platform_config = detail.get("platform_config") or {}
        quota = quotas.get(backend_id) or quotas.get(provider) or {
            "provider": provider,
            "available": False,
        }
        quota = _quota_for_api(quota)
        rows.append({
            "backend_id": backend_id,
            "provider": provider,
            "name": detail.get("name") or item.get("name"),
            "display_name": detail.get("display_name") or item.get("display_name") or item.get("name"),
            "status": detail.get("status") or item.get("status"),
            "limits_info": detail.get("limits_info") or _PLATFORM_LIMITS_INFO.get(
                provider, "Limites definidos pela conta autenticada no provedor cloud."
            ),
            "max_parallel_requests": int(
                platform_config.get("max_parallel_requests")
                or detail.get("max_parallel_requests")
                or item.get("max_parallel_requests")
                or 1
            ),
            "quota": quota,
            "models": models,
        })

    return {"platforms": rows, "updated_at": time.time()}


@app.get("/platforms/{backend_id}")
async def get_platform_detail(
    backend_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    payload = _platform_detail_payload(backend_id)
    provider = payload.get("provider") or ""
    if provider:
        payload["quota"] = _quota_for_api(
            platform_quota_service.for_provider(provider)
        )
    sidecar_port = payload.get("sidecar", {}).get("port")
    if provider == "ollama-cloud" and payload.get("cliproxy_auth", {}).get("authenticated"):
        cloud_models: List[Dict[str, Any]] = []
        cloud_accounts = ollama_cloud_manager.get_accounts()
        for account in cloud_accounts:
            cloud_provider = OllamaCloudProvider(account)
            try:
                cloud_models = await cloud_provider.list_models()
                break
            except Exception as exc:
                logger.warning(
                    "Falha ao listar modelos Ollama Cloud account=%s: %s",
                    account.id,
                    exc,
                )
            finally:
                await cloud_provider.close()
        account_ids = {account.id for account in cloud_accounts}
        denied = config_manager.get_ollama_cloud_model_denials()
        cloud_models = [
            model for model in cloud_models
            if not account_ids
            or not account_ids.issubset(
                set(denied.get(str(model.get("id") or ""), []))
            )
        ]
        platform_catalog = await _fetch_platform_model_catalog()
        payload["available_models"] = [
            merge_platform_model_metadata(model, provider, platform_catalog)
            for model in cloud_models
        ]
        payload["cursor_model_ids"] = [
            platform_model_listing_entry(model, provider=provider)["id"]
            for model in payload["available_models"]
        ]
    elif provider == "generic-openai" and payload.get("account_id"):
        await generic_openai_manager.refresh_catalog()
        generic_models = generic_openai_catalog.get_models_for_account(payload["account_id"])
        platform_catalog = await _fetch_platform_model_catalog()
        payload["available_models"] = [
            merge_platform_model_metadata({
                "id": model.id,
                "context_length": model.context_length,
                "max_completion_tokens": model.output_token_limit,
            }, provider, platform_catalog)
            for model in generic_models
        ]
        payload["cursor_model_ids"] = [
            platform_model_listing_entry(model, provider=provider)["id"]
            for model in payload["available_models"]
        ]
    elif payload.get("status") == "running" and sidecar_port:
        platform_catalog = await _fetch_platform_model_catalog()
        all_models = await _fetch_sidecar_models(sidecar_port)
        filtered = filter_models_for_provider(
            all_models, provider, catalog_ids=_provider_catalog_ids()
        )
        payload["available_models"] = [
            merge_platform_model_metadata(model, provider, platform_catalog)
            for model in filtered
        ]
        payload["cursor_model_ids"] = [
            platform_model_listing_entry(m, provider=provider)["id"]
            for m in payload["available_models"]
        ]
    else:
        payload["available_models"] = []
    return payload


@app.post("/platforms/{backend_id}/start")
async def start_platform(
    backend_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        state = await asyncio.to_thread(
            platform_manager.start_backend, backend_id, cliproxy_sidecar
        )
    except PlatformIntegrationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    _invalidate_models_cache()

    def _refresh_quota() -> None:
        try:
            platform_quota_service.snapshot(force=True)
        except Exception:
            pass

    asyncio.create_task(asyncio.to_thread(_refresh_quota))
    return {
        "message": "Integracao iniciada",
        "platform": state,
        "sidecar": cliproxy_sidecar.status(),
    }


@app.post("/platforms/{backend_id}/stop")
async def stop_platform(
    backend_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        state = await asyncio.to_thread(
            platform_manager.stop_backend, backend_id, cliproxy_sidecar
        )
    except PlatformIntegrationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    _invalidate_models_cache()
    return {
        "message": "Integracao parada",
        "platform": state,
        "sidecar": cliproxy_sidecar.status(),
    }


# ── Ollama Cloud administrative endpoints ───────────────────────────────────

class OllamaCloudAddAccountRequest(BaseModel):
    api_key: str
    label: str = ""


class OllamaCloudUpdateAccountRequest(BaseModel):
    label: str = ""


@app.get("/platforms/ollama-cloud/accounts")
async def get_ollama_cloud_accounts(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    accounts = ollama_cloud_manager.get_accounts()
    return {
        "accounts": [
            {
                "id": a.id,
                "api_key": mask_api_key(a.api_key),
                "label": a.label,
                "status": a.status,
                "created_at": None,
            }
            for a in accounts
        ],
    }


@app.post("/platforms/ollama-cloud/accounts", status_code=201)
async def add_ollama_cloud_account(
    req: OllamaCloudAddAccountRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        account = ollama_cloud_manager.add_account(req.api_key, req.label)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "id": account.id,
        "api_key": mask_api_key(account.api_key),
        "label": account.label,
        "status": account.status,
    }


@app.delete("/platforms/ollama-cloud/accounts/{account_id}")
async def delete_ollama_cloud_account(
    account_id: str,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        ollama_cloud_manager.remove_account(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"message": "Conta removida"}


@app.patch("/platforms/ollama-cloud/accounts/{account_id}")
async def update_ollama_cloud_account(
    account_id: str,
    req: OllamaCloudUpdateAccountRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    updated = config_manager.update_ollama_cloud_account(account_id, req.model_dump())
    if updated is None:
        raise HTTPException(status_code=404, detail="Account not found")
    return updated


@app.post("/platforms/ollama-cloud/accounts/{account_id}/validate")
async def validate_ollama_cloud_account(
    account_id: str,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    accounts = ollama_cloud_manager.get_accounts()
    target = next((a for a in accounts if a.id == account_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Account not found")

    # Need the real api_key — read directly from config (masked values won't work)
    config = config_manager.load()
    raw_list = config.get("ollama_cloud_accounts", [])
    real_key = None
    for acc in raw_list:
        if acc.get("id") == account_id:
            real_key = acc.get("api_key", "")
            break
    if not real_key:
        raise HTTPException(status_code=404, detail="Account not found")

    full_account = OllamaCloudAccount(
        id=target.id,
        api_key=real_key,
        label=target.label,
        status=target.status,
    )
    try:
        success = await ollama_cloud_manager.validate_connection(full_account)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Validation failed: {exc}")
    return {"valid": success, "status": full_account.status}


@app.post("/platforms/ollama-cloud/catalog/refresh")
async def refresh_ollama_cloud_catalog(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        await _ollama_cloud_catalog.refresh()
        return {
            "message": "Catalog refresh completed",
            "status": _ollama_cloud_catalog.catalog_status,
            "models_count": len(_ollama_cloud_catalog.all_models),
        }
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Catalog refresh failed: {exc}")


@app.get("/platforms/generic-openai/accounts")
async def get_generic_openai_accounts(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return {"accounts": config_manager.get_generic_openai_accounts()}


@app.post("/platforms/generic-openai/accounts", status_code=201)
async def add_generic_openai_account(
    req: GenericOpenAIAddAccountRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        account = generic_openai_manager.add_account(
            req.name, req.base_url, req.api_key, api_type=req.api_type
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "id": account.id,
        "name": account.name,
        "base_url": account.base_url,
        "api_key": mask_api_key(account.api_key),
        "api_type": account.api_type,
        "status": account.status,
    }


@app.delete("/platforms/generic-openai/accounts/{account_id}")
async def delete_generic_openai_account(
    account_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        generic_openai_manager.remove_account(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    config_manager.remove_platform_settings(
        f"platform:generic-openai:{account_id}"
    )
    clear_platform_listings_for_provider("generic-openai")
    for model in generic_openai_catalog.all_models:
        register_platform_model_listings(model.id, provider="generic-openai")
    return {"message": "Conta removida"}


@app.patch("/platforms/generic-openai/accounts/{account_id}")
async def update_generic_openai_account(
    account_id: str,
    req: GenericOpenAIUpdateAccountRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        updated = config_manager.update_generic_openai_account(
            account_id, req.model_dump(exclude_unset=True)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="Account not found")
    return updated


@app.post("/platforms/generic-openai/accounts/{account_id}/validate")
async def validate_generic_openai_account(
    account_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    target = next(
        (account for account in generic_openai_manager.get_accounts()
         if account.id == account_id),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Account not found")
    success = await generic_openai_manager.validate_connection(target)
    return {"valid": success, "status": target.status}


@app.post("/platforms/generic-openai/catalog/refresh")
async def refresh_generic_openai_catalog(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    await generic_openai_manager.refresh_catalog()
    clear_platform_listings_for_provider("generic-openai")
    for model in generic_openai_catalog.all_models:
        register_platform_model_listings(model.id, provider="generic-openai")
    return {
        "message": "Catalog refresh completed",
        "status": generic_openai_catalog.catalog_status,
        "models_count": len(generic_openai_catalog.all_models),
    }


@app.get("/cliproxy/auth")
async def get_cliproxy_auth(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return {
        "providers": cliproxy_auth_manager.list_status(),
        "sidecar": cliproxy_sidecar.status(),
    }


@app.post("/cliproxy/auth/{provider}/start")
async def start_cliproxy_auth(
    provider: str,
    req: CLIProxyAuthStartRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        session = await asyncio.to_thread(
            cliproxy_auth_manager.start_login, provider, req.method
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"session": session}


@app.get("/cliproxy/auth/sessions/{session_id}")
async def get_cliproxy_auth_session(
    session_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    session = cliproxy_auth_manager.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Sessao de autenticacao nao encontrada")
    return {"session": session}


@app.post("/cliproxy/auth/sessions/{session_id}/callback")
async def submit_cliproxy_auth_callback(
    session_id: str,
    req: CLIProxyAuthCallbackRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        session = await asyncio.to_thread(
            cliproxy_auth_manager.submit_callback,
            session_id,
            req.callback_url,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Sessao de autenticacao nao encontrada")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"session": session}


@app.delete("/cliproxy/auth/sessions/{session_id}")
async def cancel_cliproxy_auth_session(
    session_id: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    session = await asyncio.to_thread(
        cliproxy_auth_manager.cancel_session, session_id
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Sessao de autenticacao nao encontrada")
    return {"session": session}


@app.post("/cliproxy/auth/{provider}/priority")
async def set_cliproxy_account_priority(
    provider: str,
    req: CLIProxyAccountOrderRequest,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        status = await asyncio.to_thread(
            cliproxy_auth_manager.set_account_order, provider, req.accounts
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"provider": status}


@app.delete("/cliproxy/auth/{provider}/accounts/{account_name:path}")
async def delete_cliproxy_account(
    provider: str,
    account_name: str,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        status = await asyncio.to_thread(
            cliproxy_auth_manager.remove_account, provider, account_name
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        platform_quota_service.invalidate()
    except Exception as exc:
        logger.debug("Falha ao invalidar cache de cotas: %s", exc)

    active = platform_manager.active_instances()
    if active:
        def _restart() -> None:
            cliproxy_sidecar.stop()
            try:
                cliproxy_sidecar.ensure_running()
            except CLIProxySidecarError:
                pass
        await asyncio.to_thread(_restart)

    clear_platform_listing_registry()
    _invalidate_models_cache()
    return {"provider": status, "message": "Conta removida com sucesso"}


@app.get("/cliproxy/auth/proxy-view")
async def cliproxy_auth_proxy_view(
    session_id: Optional[str] = None,
    url: Optional[str] = None,
    authenticated: bool = Depends(require_auth),
):
    """Renderiza a página de autenticação internamente sem abrir abas ou navegadores externos."""
    if not authenticated:
        raise HTTPException(status_code=401)
    target_url = url
    if not target_url and session_id:
        sess = cliproxy_auth_manager.get_session(session_id)
        if sess and sess.get("auth_url"):
            target_url = sess["auth_url"]
    if not target_url:
        raise HTTPException(status_code=400, detail="URL de autenticação não encontrada")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=3.0) as client:
            resp = await client.get(target_url, headers=headers)
        content_type = resp.headers.get("content-type", "text/html")
        if "text/html" in content_type:
            text = resp.text
            base_tag = f'<base href="{html.escape(str(resp.url), quote=True)}">'
            if "<head>" in text.lower():
                pattern = re.compile(r"<head[^>]*>", re.IGNORECASE)
                text = pattern.sub(lambda m: f"{m.group(0)}\n{base_tag}", text, count=1)
            else:
                text = f"{base_tag}\n{text}"
            response = HTMLResponse(content=text, status_code=resp.status_code)
        else:
            response = Response(content=resp.content, status_code=resp.status_code, media_type=content_type)
        response.headers["X-Frame-Options"] = "ALLOWALL"
        if "Content-Security-Policy" in response.headers:
            del response.headers["Content-Security-Policy"]
        return response
    except Exception as exc:
        return HTMLResponse(
            f"""<!DOCTYPE html><html><body style="background:#0f172a;color:#94a3b8;font-family:sans-serif;padding:1.5rem;text-align:center;">
            <p style="margin-bottom:1rem;color:#f59e0b;font-weight:bold;">Este provedor requer autorização direta no navegador.</p>
            <a href="{html.escape(target_url)}" target="_blank" style="display:inline-block;padding:0.6rem 1.2rem;background:#f59e0b;color:#000;text-decoration:none;font-weight:bold;border-radius:0.5rem;">Abrir Janela de Autorização</a>
            </body></html>""",
            status_code=200,
        )


@app.get("/auth/callback")
@app.get("/oauth/callback")
@app.get("/oauth-callback")
async def handle_oauth_callback(request: Request):
    """Recepção interna de OAuth callback no AutoManager."""
    full_url = str(request.url)
    active = cliproxy_auth_manager.find_active_session()
    if active:
        try:
            await asyncio.to_thread(
                cliproxy_auth_manager.submit_callback, active["id"], full_url
            )
        except Exception as exc:
            logger.debug("Falha ao submeter callback para sessão ativa: %s", exc)

    auth_url = (active.get("parsed", {}).get("auth_url") if active else "") or ""
    CLIProxyAuthManager._forward_http_callback(full_url, auth_url)

    return HTMLResponse(
        """<!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"><title>Autenticado</title></head>
        <body style="background:#0f172a;color:#10b981;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;">
        <div style="text-align:center;">
          <h2 style="margin-bottom:0.5rem;font-size:1.5rem;">Autenticação concluída!</h2>
          <p style="color:#94a3b8;font-size:0.9rem;">Sua conta foi vinculada com sucesso no AutoManager.</p>
        </div>
        <script>
          if (window.parent && window.parent !== window) {
            window.parent.postMessage({ type: 'cliproxy_auth_complete' }, '*');
          }
        </script>
        </body>
        </html>"""
    )


@app.post("/cliproxy/auth/{provider}/import")
async def import_cliproxy_auth(
    provider: str,
    req: CLIProxyAuthImportRequest,
    authenticated: bool = Depends(require_auth),
):
    """Importação direta de credencial JSON ou token para autenticação 100% interna."""
    if not authenticated:
        raise HTTPException(status_code=401)
    provider = provider.strip().lower()
    if provider not in _PROVIDER_PREFIXES:
        raise HTTPException(status_code=400, detail=f"Provedor não suportado: {provider}")
    try:
        data = json.loads(req.json_data.strip())
        if not isinstance(data, dict):
            raise ValueError("O conteúdo deve ser um objeto JSON válido.")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"JSON inválido: {exc}")

    prefix = _PROVIDER_PREFIXES[provider][0]
    email = data.get("email") or data.get("account_uuid") or req.account_name or uuid.uuid4().hex[:8]
    clean_email = re.sub(r"[^a-zA-Z0-9_.@-]", "_", str(email))
    filename = f"{prefix}{clean_email}.json" if not clean_email.startswith(prefix) else f"{clean_email}.json"
    if not filename.endswith(".json"):
        filename += ".json"

    dest_dir = auth_dir_for()
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / filename
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")

    try:
        platform_quota_service.invalidate()
    except Exception:
        pass

    active = platform_manager.active_instances()
    if active:
        def _restart() -> None:
            cliproxy_sidecar.stop()
            try:
                cliproxy_sidecar.ensure_running()
            except CLIProxySidecarError:
                pass
        await asyncio.to_thread(_restart)

    clear_platform_listing_registry()
    _invalidate_models_cache()
    return {"message": "Credencial importada com sucesso", "account": filename}


@app.post("/cliproxy/restart")
async def restart_cliproxy_sidecar(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    active = platform_manager.active_instances()

    def _restart() -> dict:
        cliproxy_sidecar.stop()
        if active:
            try:
                cliproxy_sidecar.ensure_running()
            except CLIProxySidecarError as exc:
                raise RuntimeError(str(exc)) from exc
        return cliproxy_sidecar.status()

    try:
        status = await asyncio.to_thread(_restart)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    clear_platform_listing_registry()
    _invalidate_models_cache()
    return {"sidecar": status, "active_platforms": len(active)}


@app.post("/auto-balance/cancel")
async def cancel_auto_balance(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    process_manager.cancel_auto_balance()
    return {"message": "Cancelado"}


@app.post("/delete")
async def delete_model(req: DeleteRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    if req.card_id:
        config = config_manager.load()
        path = normalize_model_path(req.path)
        clones = config.get("model_card_clones", [])
        clones = clones if isinstance(clones, list) else []
        hidden = [normalize_model_path(p) for p in config.get("hidden_model_cards", []) if p]
        physical_id = hashlib.md5(path.encode("utf-8")).hexdigest()[:12]
        same = [item for item in clones if normalize_model_path(item.get("path", "")) == path]
        is_clone = any(str(item.get("id")) == req.card_id for item in same)
        if not is_clone and req.card_id != physical_id:
            raise HTTPException(status_code=404, detail="Card de modelo não encontrado")
        visible_count = len(same) + (0 if path in hidden else 1)
        if visible_count > 1:
            for inst in process_manager.get_status().get("instances", []):
                if inst.get("card_id") == req.card_id and inst.get("status") == "running":
                    await asyncio.to_thread(process_manager.stop, inst.get("port"))
            if is_clone:
                config["model_card_clones"] = [item for item in clones if str(item.get("id")) != req.card_id]
                config.setdefault("model_card_configs", {}).pop(req.card_id, None)
            elif path not in hidden:
                config["hidden_model_cards"] = hidden + [path]
            config_manager.save(config)
            _invalidate_models_cache()
            return {"message": "Card removido", "file_deleted": False}
        config["model_card_clones"] = [item for item in clones if normalize_model_path(item.get("path", "")) != path]
        for item in same:
            config.setdefault("model_card_configs", {}).pop(str(item.get("id")), None)
        config["hidden_model_cards"] = [item for item in hidden if item != path]
        config_manager.save(config)
    model_scanner.delete_model(req.path)
    config_manager.replace_model_alias_target(req.path, None)
    _invalidate_models_cache()
    return {"message": "Excluido", "file_deleted": True}


@app.post("/models/duplicate")
async def duplicate_model_card(req: DuplicateModelCardRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    path = normalize_model_path(req.path)
    root = os.path.realpath(model_scanner.models_dir)
    real_path = os.path.realpath(path)
    if not real_path.startswith(root + os.sep):
        raise HTTPException(status_code=403, detail="Modelo fora do diretório configurado")
    if not os.path.isfile(real_path) or not real_path.lower().endswith(".gguf"):
        raise HTTPException(status_code=404, detail="Arquivo de modelo não encontrado")
    config = config_manager.load()
    card_id = uuid.uuid4().hex[:12]
    config.setdefault("model_card_clones", []).append({"id": card_id, "path": path})
    source_cfg = config.get("model_card_configs", {}).get(req.card_id or "")
    if source_cfg is None:
        source_cfg = config_manager.get_model_settings(path)
    config.setdefault("model_card_configs", {})[card_id] = dict(source_cfg or {})
    config_manager.save(config)
    _invalidate_models_cache()
    logger.info("Duplicated model card %s for %s", card_id, path)
    return {"message": "Card duplicado", "card_id": card_id, "path": path}


@app.post("/rename")
async def rename_model(req: RenameRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    new_path = model_scanner.rename_model(req.path, req.new_name)
    config_manager.replace_model_alias_target(req.path, new_path)
    config = config_manager.load()
    old_norm = normalize_model_path(req.path)
    changed = False
    for item in config.get("model_card_clones", []):
        if normalize_model_path(item.get("path", "")) == old_norm:
            item["path"] = new_path
            changed = True
    hidden = config.get("hidden_model_cards", [])
    updated_hidden = [
        new_path if normalize_model_path(path) == old_norm else path
        for path in hidden
    ]
    if updated_hidden != hidden:
        config["hidden_model_cards"] = updated_hidden
        changed = True
    if changed:
        config_manager.save(config)
    _invalidate_models_cache()
    return {"message": "Renomeado", "new_path": new_path}


@app.post("/downloads")
async def start_download(req: DownloadRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    download_id = download_mgr.start_download(
        req.url,
        filename=req.filename,
        model_path=req.model_path,
        asset_type=req.asset_type,
    )
    return {"download_id": download_id}


@app.get("/downloads")
async def list_downloads(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return {"downloads": download_mgr.get_progress()}


@app.post("/downloads/cancel")
async def cancel_download(
    req: DownloadCancelRequest, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    if not download_mgr.cancel_download(req.download_id):
        raise HTTPException(status_code=404, detail="Download nao encontrado")
    return {"message": "Download cancelado"}


@app.post("/downloads/clear")
async def clear_downloads(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    download_mgr.clear_completed()
    return {"message": "Limpo"}


@app.get("/logs")
async def stream_logs(request: Request, port: Optional[int] = None):
    """SSE stream of llama-server logs."""
    authenticated = auth_manager.check_auth(request)
    if not authenticated:
        raise HTTPException(status_code=401, detail="Nao autenticado")
    return log_manager.stream_logs(stop_event=shutdown_event, request=request, port=port)


@app.post("/ui/extract-pdf")
async def ui_extract_pdf(request: Request):
    """Extract plain text from an uploaded PDF for the web chat UI."""
    if not require_auth(request):
        raise HTTPException(status_code=401)
    pdf_bytes = await request.body()
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="PDF vazio")
    if len(pdf_bytes) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF excede 25 MB")

    def _run_pdftotext() -> str:
        proc = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", "-", "-"],
            input=pdf_bytes,
            capture_output=True,
            timeout=30,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(err or f"pdftotext retornou código {proc.returncode}")
        text = proc.stdout.decode("utf-8", errors="replace").replace("\x00", "")
        # Strata's web UI caps text attachments at 512 KB
        if len(text.encode("utf-8")) > 500_000:
            text = text[:450_000] + "\n\n[... texto truncado em 450k caracteres ...]"
        return text

    try:
        extracted = await asyncio.to_thread(_run_pdftotext)
    except FileNotFoundError:
        raise HTTPException(status_code=501, detail="pdftotext nao encontrado no sistema")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Falha ao extrair PDF: {exc}")

    return {"text": extracted}


@app.api_route("/ui/{port}/{path:path}", methods=["GET", "POST", "OPTIONS"])
async def ui_proxy(request: Request, port: int, path: str = ""):
    """Proxy llama-server web UI through the manager (fixes relative asset paths)."""
    if not require_auth(request):
        raise HTTPException(status_code=401)
    # Só faz proxy para portas de instâncias conhecidas — evita usar o manager
    # como proxy cego para qualquer serviço em loopback do host.
    known_ports = {
        inst.get("port") for inst in process_manager.get_status().get("instances", [])
    }
    if port not in known_ports:
        raise HTTPException(status_code=404, detail="Instancia inexistente")

    ui_path = path.strip("/")
    if request.method == "POST" and ui_path == "v1/chat/completions":
        try:
            ui_payload = json.loads(await request.body())
        except (json.JSONDecodeError, TypeError):
            ui_payload = None
        ui_instance = next(
            (
                inst
                for inst in process_manager.get_status().get("instances", [])
                if inst.get("port") == port
            ),
            None,
        )
        ui_required = derive_required_capabilities(ui_payload or {})
        ui_capabilities = derive_target_capabilities(ui_instance or {})
        if ui_required.vision and "vision" not in ui_capabilities:
            logger.warning(
                "[proxy] rejecting direct UI image backend=%s: Vision is not active",
                port,
            )
            return JSONResponse(
                ProxyError(
                    422,
                    "A requisicao contem imagem, mas o modelo selecionado "
                    "nao possui Vision ativo",
                    code="vision_backend_unavailable",
                ).payload(),
                status_code=422,
            )

    is_index = not path or path == "index.html"
    if is_index:
        path = ""

    target_url = f"http://127.0.0.1:{port}/{path}"
    query = str(request.query_params)
    if query:
        target_url += f"?{query}"

    headers = dict(request.headers)
    headers.pop("host", None)
    api_token = token_manager.get_or_create()
    if api_token and "authorization" not in {k.lower() for k in headers}:
        headers["authorization"] = f"Bearer {api_token}"

    try:
        if is_index:
            resp = await client.get(target_url, headers=headers, timeout=10.0)
            if resp.status_code == 200:
                html = _inject_ui_base_tag(resp.text, port, api_key=api_token)
                return HTMLResponse(content=html, status_code=200)

        resp = await client.send(
            client.build_request(
                request.method,
                target_url,
                content=await request.body(),
                headers=headers,
                timeout=None,
            ),
            stream=True,
        )

        async def stream_generator(response=resp):
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(
            stream_generator(),
            status_code=resp.status_code,
            headers=_filter_proxy_headers(dict(resp.headers)),
        )
    except httpx.RequestError as exc:
        logger.error("UI proxy error to port %s: %s", port, exc)
        raise HTTPException(status_code=502, detail="Interface do modelo inacessivel")

@app.post("/set_default")
async def set_default_model(req: SetDefaultRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    clone_id = _clone_config_id(req.card_id)
    if clone_id and req.path:
        config_manager.update_model_settings(req.path, {"auto_start": req.add}, card_id=clone_id)
    else:
        config_manager.set_default_model(req.path, req.add)
    return {"message": "Configuracao salva"}


@app.get("/config")
async def get_config(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    config = config_manager.get_config()
    config.pop("admin_password_hash", None)
    return config


@app.get("/config/partial")
@app.get("/admin/config/partial")
async def get_config_partial(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return config_manager.get_partial_config()


@app.get("/model-aliases")
async def list_model_aliases(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return {
        "aliases": config_manager.get_model_aliases(),
        "cursor_compatible_names": list(CURSOR_COMPATIBLE_ALIAS_NAMES),
    }


@app.post("/model-aliases")
async def set_model_alias(
    req: ModelAliasRequest, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        aliases = config_manager.set_model_alias(req.alias, req.target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"message": "Alias salvo", "aliases": aliases}


@app.post("/models/mmproj")
async def set_mmproj(req: SetMmprojRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    # Versões antigas do dashboard autopersistiam o primeiro mmproj durante
    # todo refresh da lista. Ignore essas gravações implícitas para que uma
    # página ainda aberta não reverta a escolha explícita "Sem visão".
    if not req.user_initiated:
        return {"status": "ignored", "reason": "explicit_selection_required"}
    settings = {"mmproj_path": req.mmproj_path}
    if req.mmproj_path == "__no_vision__":
        settings["mmproj_disabled"] = True
    elif req.mmproj_path is None or (req.mmproj_path and req.mmproj_path != "__no_vision__"):
        settings["mmproj_disabled"] = False
    config_manager.update_model_settings(req.model_path, settings, card_id=_clone_config_id(req.card_id))
    return {
        "status": "ok",
        "mmproj_path": req.mmproj_path,
        "mmproj_disabled": settings["mmproj_disabled"],
    }


@app.post("/models/thinking")
async def set_thinking(req: SetThinkingRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    config_manager.update_model_settings(req.model_path, {"thinking_enabled": req.thinking_enabled}, card_id=_clone_config_id(req.card_id))
    return {"message": "Configuracao salva"}


@app.post("/models/mtp")
async def set_mtp_model(req: SetMtpModelRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    if req.mtp_model_path:
        draft_path = os.path.realpath(req.mtp_model_path)
        models_root = os.path.realpath(model_scanner.models_dir)
        if not draft_path.startswith(models_root + os.sep):
            raise HTTPException(status_code=403, detail="Draft fora do diretório de modelos")
        if not os.path.isfile(draft_path):
            raise HTTPException(status_code=404, detail="Arquivo draft não encontrado")
        if not os.path.basename(draft_path).lower().startswith(("mtp-", "mtp_", "dflash-", "dflash_", "dspark-", "dspark_")):
            raise HTTPException(status_code=400, detail="O arquivo selecionado não parece ser um draft MTP, DFlash ou DSpark")
        mtp_path = draft_path.replace("\\", "/")
    else:
        mtp_path = None
    config_manager.update_model_settings(req.model_path, {"mtp_model_path": mtp_path}, card_id=_clone_config_id(req.card_id))
    draft_type = gpu_manager.detect_draft_type(mtp_path) if mtp_path else None
    return {"message": "Draft salvo", "mtp_model_path": mtp_path, "draft_type": draft_type}


@app.post("/models/llama-bin")
async def set_llama_bin(req: SetLlamaBinRequest, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    settings: Dict[str, Any] = {}
    if req.llama_server_bin:
        settings["llama_server_bin"] = req.llama_server_bin
    if req.cache_type_k:
        settings["cache_type_k"] = req.cache_type_k
    if req.cache_type_v:
        settings["cache_type_v"] = req.cache_type_v
    if req.turboquant_preset:
        settings["turboquant_preset"] = req.turboquant_preset
    if not settings:
        raise HTTPException(status_code=400, detail="Nenhuma configuracao informada")
    config_manager.update_model_settings(req.model_path, settings, card_id=_clone_config_id(req.card_id))
    return {"message": "Configuracao salva", **settings}


@app.post("/system/shutdown")
async def system_shutdown(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    logger.info("Desligamento do servidor host solicitado via API")
    shutdown_event.set()
    
    def _shutdown_host():
        time.sleep(1)
        try:
            # Encerra o llama-server gerenciado antes do SO
            process_manager.stop()
            # Chama o shutdown do sistema operacional
            subprocess.run(["sudo", "shutdown", "-h", "now"], check=True)
        except Exception as e:
            logger.error(f"Erro ao tentar desligar o sistema host: {e}")
            # Fallback de seguranca caso o sudo falhe
            os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_shutdown_host).start()
    return {"message": "Servidor desligando..."}


@app.post("/system/update")
async def system_update(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    from version_manager import update_and_restart
    logger.info("Update solicitado via API")
    success, msg = update_and_restart(INSTALL_ROOT)
    if not success:
        raise HTTPException(status_code=500, detail=msg)
    return {"message": msg}


@app.get("/api/key")
async def get_api_key(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return {"key": token_manager.get_or_create()}


@app.post("/api/key/renew")
async def renew_api_key(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    return {"key": token_manager.renew()}


@app.get("/api/system/version-check")
async def system_version_check(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    # check_for_updates faz `git fetch` (até ~30s); em thread para não bloquear
    # o event loop enquanto aguarda a rede.
    return await asyncio.to_thread(check_for_updates, INSTALL_ROOT)


@app.get("/api/cliproxy/version-check")
async def cliproxy_version_check(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    detection = platform_manager.cliproxy_detection
    if not detection.detected or not detection.path:
        return {"status": "unavailable"}
    return await asyncio.to_thread(check_cliproxy_updates, detection.path)


async def _aggregate_models_response(
    instances: List[Dict[str, Any]], headers: Dict[str, str]
) -> JSONResponse:
    """Agrega o /v1/models de todas as instancias llama-server em execucao."""
    # Nao limpar o registry no inicio: POST concorrentes dependem do mapa
    # listing->sidecar durante o refresh assincrono.
    platform_catalog = await _fetch_platform_model_catalog()

    async def fetch_models(
        inst: Dict[str, Any],
    ) -> Tuple[bool, str, List[Dict[str, Any]]]:
        port = inst.get("port")
        is_platform = inst.get("backend_type") == "platform"
        provider = str(inst.get("provider") or "")
        if not port or port <= 0 or provider in ("generic-openai", "ollama-cloud"):
            return is_platform, provider, []
        url = f"http://127.0.0.1:{port}/v1/models"
        try:
            model_headers = {**headers, "Accept-Encoding": "identity"}
            resp = await client.get(url, headers=model_headers)
            resp.raise_for_status()
            models = resp.json().get("data") or []
            if is_platform:
                local_ids = _local_model_ids(instances)
                models = filter_models_for_provider(
                    models, provider, catalog_ids=_provider_catalog_ids()
                )
                models = [
                    platform_model_listing_entry(
                        merge_platform_model_metadata(m, provider, platform_catalog),
                        provider=provider,
                    )
                    for m in models
                    if not should_skip_platform_model_listing(
                        str(m.get("id") or ""), local_ids
                    )
                ]
            return is_platform, provider, models
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            logger.warning(
                "Falha ao listar modelos da instancia na porta %s: %s",
                port, exc,
            )
            return is_platform, provider, []

    results = await asyncio.gather(*(fetch_models(inst) for inst in instances))
    merged: List[Dict[str, Any]] = []
    seen_ids = set()
    platform_entries: List[Tuple[str, Dict[str, Any]]] = []
    for is_platform, provider, models in results:
        if not is_platform:
            for model in models:
                model_id = model.get("id")
                if model_id in seen_ids:
                    continue
                seen_ids.add(model_id)
                merged.append(model)
        else:
            for model in models:
                platform_entries.append((provider, model))
    for model in await _generic_openai_models_for_listing(instances):
        platform_entries.append(("generic-openai", model))
    for model in await _ollama_cloud_models_for_listing(instances):
        platform_entries.append(("ollama-cloud", model))

    deduped_platform: List[Tuple[str, Dict[str, Any]]] = []
    seen_provider_models: set[Tuple[str, str]] = set()
    providers_by_model_id: Dict[str, set[str]] = {}
    for provider, model in platform_entries:
        model_id = str(model.get("id") or "")
        if not model_id:
            continue
        key = (provider, model_id)
        if key in seen_provider_models:
            continue
        seen_provider_models.add(key)
        deduped_platform.append((provider, model))
        providers_by_model_id.setdefault(model_id, set()).add(provider)

    for provider, model in deduped_platform:
        model_id = str(model.get("id") or "")
        if len(providers_by_model_id.get(model_id, ())) > 1 and provider:
            prefixed_id = platform_prefixed_listing_id(model_id, provider)
            if prefixed_id != model_id:
                register_platform_listing(prefixed_id, model_id, provider)
                model = {**model, "id": prefixed_id}
        final_id = model.get("id")
        if final_id in seen_ids:
            continue
        seen_ids.add(final_id)
        merged.append(model)
    return JSONResponse({"object": "list", "data": merged})


def _inject_model_aliases(models: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Injeta aliases no início; alias com mesmo id de um modelo real substitui-o.

    Ex.: alias ``haiku-5.5`` → ``luna-5.5`` remove da listagem o ``haiku-5.5``
    vindo da plataforma e expõe só o alias apontando para o alvo.
    """
    aliases = config_manager.get_model_aliases()
    if not aliases:
        return models
    alias_ids = {
        str(alias or "").strip()
        for alias in aliases.keys()
        if str(alias or "").strip()
    }
    by_id = {str(m.get("id") or ""): m for m in models}
    # Modelos reais cujo id colide com um alias saem da lista — o alias vence.
    remaining = [
        model for model in models
        if str(model.get("id") or "") not in alias_ids
    ]
    alias_entries: List[Dict[str, Any]] = []
    seen_alias_ids: set[str] = set()
    for alias, target in aliases.items():
        alias_key = str(alias or "").strip()
        if not alias_key or alias_key in seen_alias_ids:
            continue
        target_text = str(target or "").strip()
        target_entry = by_id.get(target_text)
        if target_entry is None:
            target_basename = os.path.basename(target_text.replace("\\", "/"))
            target_entry = next(
                (
                    model for model in models
                    if os.path.basename(
                        str(model.get("id") or "").replace("\\", "/")
                    ) == target_basename
                ),
                None,
            )
        if target_entry is None:
            target_entry = next(
                (
                    m for m in models
                    if (m.get("meta") or {}).get("root_model") == target_text
                    or (m.get("meta") or {}).get("alias_target") == target_text
                ),
                None,
            )
        if target_entry is None:
            target_entry = _find_model_in_v1_list(models, target_text)
        if target_entry is not None:
            entry = dict(target_entry)
            entry["owned_by"] = "llamacpp"
            entry["meta"] = {
                **(entry.get("meta") or {}),
                "root_model": target_text,
                "alias_target": target_text,
                "is_alias": True,
            }
            entry["id"] = alias_key
            alias_entries.append(entry)
            seen_alias_ids.add(alias_key)
        else:
            # Não expõe alias cujo modelo alvo não esteja disponível/carregado
            continue
    return alias_entries + remaining


async def _v1_models_payload(
    instances: List[Dict[str, Any]], headers: Dict[str, str]
) -> Dict[str, Any]:
    response = await _aggregate_models_response(instances, headers)
    payload = json.loads(response.body)
    payload["data"] = _inject_model_aliases(payload.get("data") or [])
    return payload


def _find_model_in_v1_list(
    models: List[Dict[str, Any]], model_id: str
) -> Optional[Dict[str, Any]]:
    """Busca modelo na listagem agregada (aceita id com ou sem .gguf)."""
    decoded = unquote(model_id or "").strip()
    if not decoded:
        return None
    candidates = [decoded]
    mapped = lookup_platform_bare_id(decoded)
    if mapped:
        candidates.extend([mapped, platform_model_listing_id(mapped)])
    listing = platform_model_listing_id(decoded)
    if listing not in candidates:
        candidates.append(listing)
    bare = resolve_platform_listing_model(decoded)
    if bare and bare not in candidates:
        candidates.append(bare)
        listing_bare = platform_model_listing_id(bare)
        if listing_bare not in candidates:
            candidates.append(listing_bare)
    by_id = {str(m.get("id") or ""): m for m in models}
    for candidate in candidates:
        if candidate in by_id:
            return by_id[candidate]
    return None


async def _ensure_platform_listing_registry(
    instances: List[Dict[str, Any]],
    headers: Optional[Dict[str, str]] = None,
    force: bool = False,
) -> None:
    """Garante mapa listing->sidecar antes de rotear chat (sem depender de GET /v1/models).

    `force=True` reconstrói mesmo com registry populado — usado quando um
    alias opaco não resolve (ex.: registry montado com catálogo incompleto
    do sidecar logo após o boot, antes do refresh remoto de modelos).
    """
    if platform_listing_registry_populated() and not force:
        return
    await _fetch_platform_model_catalog()
    hdrs = headers or {}
    await _ensure_generic_openai_model_registry(instances, force=force)
    await _ensure_ollama_cloud_model_registry(instances, force=force)
    for inst in instances:
        if inst.get("backend_type") != "platform":
            continue
        port = inst.get("port")
        if not port or port <= 0 or inst.get("provider") in ("generic-openai", "ollama-cloud"):
            continue
        provider = str(inst.get("provider") or "")
        try:
            resp = await client.get(
                f"http://127.0.0.1:{port}/v1/models", headers=hdrs, timeout=5.0
            )
            resp.raise_for_status()
            local_ids = _local_model_ids(instances)
            models = filter_models_for_provider(
                resp.json().get("data") or [],
                provider,
                catalog_ids=_provider_catalog_ids(),
            )
            for m in models:
                root = str(m.get("id") or "")
                if not root or should_skip_platform_model_listing(root, local_ids):
                    continue
                # Keep bare provider IDs resolvable too. Model aliases such as
                # gpt-5.5 -> gpt-5.6-luna must enter Smart Proxy routing with
                # the configured platform as their requested primary.
                register_platform_bare_model(root, provider=provider)
                register_platform_model_listings(root, provider)
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            logger.warning(
                "Falha ao montar registry de modelos plataforma na porta %s: %s",
                port, exc,
            )


def _find_target_instance(
    instances: List[Dict[str, Any]], requested_model: Optional[str]
) -> Dict[str, Any]:
    if requested_model:
        target = next(
            (
                inst
                for inst in instances
                if _instance_matches_model(inst, requested_model, instances)
            ),
            None,
        )
        if not target:
            listing_provider = platform_provider_for_listing(requested_model)
            if listing_provider:
                target = next(
                    (
                        inst for inst in instances
                        if inst.get("backend_type") == "platform"
                        and str(inst.get("provider") or "") == listing_provider
                    ),
                    None,
                )
        if not target:
            target = next(
                (
                    inst for inst in instances
                    if inst.get("backend_type") == "platform"
                ),
                None,
            )
        if not target:
            raise HTTPException(
                status_code=404,
                detail=f"Modelo '{requested_model}' nao esta carregado.",
            )
        return target
    return next(
        (i for i in instances if i.get("port") == SERVER_PORT), instances[0]
    )


def _platform_response_model_name(
    client_requested_model: Optional[str],
    target_instance: Dict[str, Any],
    instances: List[Dict[str, Any]],
) -> Optional[str]:
    if target_instance.get("backend_type") != "platform" or not client_requested_model:
        return None
    return platform_client_facing_model(
        str(client_requested_model),
        _local_model_ids(instances),
        config_manager.get_model_aliases(),
        provider=str(target_instance.get("provider") or ""),
    )


def _local_model_ids(instances: List[Dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for inst in instances:
        if inst.get("backend_type") == "platform":
            continue
        if inst.get("model"):
            ids.add(inst["model"])
        path = inst.get("model_path")
        if path:
            ids.add(path)
            ids.add(os.path.basename(path))
    return ids


def _alias_resolution_keys(
    model_name: str, instances: Optional[List[Dict[str, Any]]] = None
) -> List[str]:
    """Chaves candidatas para casar um pedido com um alias configurado."""
    original = str(model_name or "").strip()
    if not original:
        return []
    keys = [original]
    local_ids = _local_model_ids(instances or [])
    bare = resolve_platform_listing_model(original, local_ids)
    if bare and bare not in keys:
        keys.append(bare)
    mapped = lookup_platform_bare_id(original)
    if mapped and mapped not in keys:
        keys.append(mapped)
    listing = platform_model_listing_id(original)
    if listing and listing not in keys:
        keys.append(listing)
    return keys


def _prepare_request_model(
    data: Dict[str, Any], instances: List[Dict[str, Any]]
) -> tuple[Dict[str, Any], Optional[str]]:
    """Resolve alias no corpo (vence modelo real da plataforma com o mesmo nome)."""
    requested = data.get("model")
    if not requested:
        return data, None
    original = str(requested)
    keys = _alias_resolution_keys(original, instances)
    resolved = config_manager.resolve_model_alias(
        original, extra_keys=keys[1:] if len(keys) > 1 else None
    )
    if resolved == original:
        return data, None
    return {**data, "model": resolved}, original


def _is_real_model(name: str, instances: Optional[List[Dict[str, Any]]] = None) -> bool:
    if not name:
        return False
    inst_list = instances or []
    if name in _local_model_ids(inst_list):
        return True
    if any(_instance_matches_model(inst, name, inst_list) for inst in inst_list):
        return True
    if platform_provider_for_listing(name) or lookup_platform_bare_id(name):
        return True
    catalog_map = _provider_catalog_ids() or {}
    for p_ids in catalog_map.values():
        if name in p_ids:
            return True
    return False


def _reject_removed_model_alias(
    model_name: Optional[str],
    instances: Optional[List[Dict[str, Any]]] = None,
) -> None:
    if not model_name:
        return
    inst_list = instances or []
    if _is_real_model(str(model_name), inst_list):
        return
    for key in _alias_resolution_keys(str(model_name), instances):
        if _is_real_model(key, inst_list):
            continue
        if config_manager.is_removed_model_alias(key):
            raise HTTPException(
                status_code=404,
                detail=f"Alias de modelo '{key}' foi removido.",
            )


def _forward_model_for_backend(
    model_name: str,
    target_instance: Dict[str, Any],
    instances: List[Dict[str, Any]],
) -> str:
    if target_instance.get("backend_type") != "platform":
        return model_name
    return resolve_platform_listing_model(model_name, _local_model_ids(instances))


def _normalize_ollama_cloud_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize OpenAI fields unsupported by Ollama's compatible API."""
    normalized = dict(payload)
    max_completion_tokens = normalized.pop("max_completion_tokens", None)
    if "max_tokens" not in normalized and max_completion_tokens is not None:
        normalized["max_tokens"] = max_completion_tokens
    return normalized


def _normalize_payload_for_backend(
    payload: Dict[str, Any], target_instance: Dict[str, Any]
) -> tuple[Dict[str, Any], int]:
    """Apply only the compatibility transforms required by the destination."""
    if target_instance.get("backend_type") != "platform":
        return normalize_custom_tools_for_local(payload)
    if str(target_instance.get("provider") or "").lower() == "generic-openai":
        account_id = str(target_instance.get("account_id") or str(target_instance.get("backend_id") or "").rsplit(":", 1)[-1])
        account = next((a for a in generic_openai_manager.get_accounts() if a.id == account_id), None)
        if account is not None and account.is_opencode_go:
            return normalize_opencode_go_payload(payload)
    if str(target_instance.get("provider") or "").strip().lower() == "ollama-cloud":
        return _normalize_ollama_cloud_payload(payload), 0
    return payload, 0


async def _resolve_forward_model(
    model_name: str,
    target_instance: Dict[str, Any],
    instances: List[Dict[str, Any]],
    headers: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve o alias para o modelo real do sidecar, com auto-recuperação.

    Se o alias opaco (ex.: codex-56sol.gguf) não tiver mapeamento no
    registry — snapshot incompleto do catálogo do sidecar —, reconstrói o
    registry e resolve de novo, em vez de encaminhar o alias cru (que o
    sidecar rejeita com 502 unknown provider).
    """
    forward = _forward_model_for_backend(model_name, target_instance, instances)
    if (
        target_instance.get("backend_type") == "platform"
        and model_name
        and forward == model_name
        and is_platform_listing_id(model_name, _local_model_ids(instances))
    ):
        logger.warning(
            "[proxy] alias de plataforma sem mapeamento no registry (%s) — "
            "reconstruindo a partir do sidecar",
            model_name,
        )
        await _ensure_platform_listing_registry(instances, headers, force=True)
        forward = _forward_model_for_backend(model_name, target_instance, instances)
    return forward


def _instance_matches_model(
    inst: Dict[str, Any],
    requested_model: str,
    instances: List[Dict[str, Any]],
) -> bool:
    requested = str(requested_model or "")
    model = str(inst.get("model") or "")
    model_path = str(inst.get("model_path") or "")
    if requested in {model, model_path}:
        return True
    if inst.get("backend_type") != "platform":
        requested_basename = os.path.basename(requested.replace("\\", "/"))
        return requested_basename in {
            os.path.basename(model.replace("\\", "/")),
            os.path.basename(model_path.replace("\\", "/")),
        }
    local_ids = _local_model_ids(instances)
    # Alias resolvido para um modelo local (ex.: haiku-5.5 → /models/luna.gguf)
    # não pode ser capturado por uma plataforma só porque o path está no set local.
    if requested in local_ids:
        return False
    requested_basename = os.path.basename(requested.replace("\\", "/"))
    if requested_basename and any(
        os.path.basename(str(local_id).replace("\\", "/")) == requested_basename
        for local_id in local_ids
    ):
        return False
    provider = str(inst.get("provider") or "")
    bare = resolve_platform_listing_model(requested_model, local_ids)
    if bare in local_ids:
        return False
    owned_provider = platform_provider_for_listing(requested_model) or platform_provider_for_listing(bare)
    if owned_provider:
        return owned_provider == provider
    if provider == "generic-openai":
        return bool(
            generic_openai_catalog.get_model_accounts(bare)
            or generic_openai_catalog.get_model_accounts(requested_model)
        )
    if provider == "ollama-cloud":
        return (
            bare in _ollama_cloud_model_catalog
            or requested_model in _ollama_cloud_model_catalog
        )
    listing = platform_model_listing_id(bare, provider)
    if listing != bare and requested_model == listing:
        return True
    catalog_map = _provider_catalog_ids() or {}
    catalog_ids = catalog_map.get(provider, set())
    if catalog_ids and (bare in catalog_ids or requested_model in catalog_ids):
        return True
    return False


def _find_primary_instance(
    instances: List[Dict[str, Any]], proxy_settings: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Instância online do modelo principal (menor porta em caso de réplicas)."""
    primary_backend_id = proxy_settings.get("primary_backend_id")
    if primary_backend_id:
        matches = [
            inst for inst in instances
            if inst.get("backend_id") == primary_backend_id
        ]
        if not matches:
            return None
        return min(matches, key=lambda i: i["port"])
    primary_model_path = proxy_settings.get("primary_model_path")
    if not primary_model_path:
        return None
    norm = normalize_model_path(primary_model_path)
    matches = [
        inst for inst in instances
        if normalize_model_path(inst.get("model_path") or "") == norm
    ]
    if not matches:
        return None
    return min(matches, key=lambda i: i["port"])


def _is_primary_model_request(
    requested_model: str,
    proxy_settings: Dict[str, Any],
    primary_instance: Optional[Dict[str, Any]],
    instances: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """True quando o modelo pedido é o principal exposto (nome ou path)."""
    primary_backend_id = proxy_settings.get("primary_backend_id")
    if primary_backend_id:
        candidates = {primary_backend_id}
        if primary_instance:
            candidates.add(primary_instance.get("model") or "")
            candidates.add(primary_instance.get("backend_id") or "")
            candidates.add(primary_instance.get("provider") or "")
        if requested_model in candidates:
            return True
        local_matches = [
            inst for inst in (instances or [])
            if inst.get("backend_type", "local") != "platform"
            and (
                inst.get("model") == requested_model
                or inst.get("model_path") == requested_model
            )
        ]
        if local_matches:
            return False
        if primary_instance and primary_instance.get("backend_type") == "platform":
            primary_provider = str(primary_instance.get("provider") or "")
            listing_provider = platform_provider_for_listing(requested_model)
            if listing_provider == primary_provider:
                return True
            if listing_provider or lookup_platform_bare_id(requested_model):
                return False
            return False
        # Com o principal de plataforma offline, só trate como modelo dele um
        # listing que carregue o prefixo do provedor configurado. Um nome
        # desconhecido deve seguir o fluxo normal e retornar 404.
        configured_provider = primary_backend_id.split(":", 1)[-1]
        configured_provider = {
            "google-antigravity": "antigravity",
            "claude-code": "claude",
        }.get(configured_provider, configured_provider)
        return platform_provider_for_listing(requested_model) == configured_provider
    primary_model_path = proxy_settings.get("primary_model_path")
    if not primary_model_path:
        return False
    candidates = {primary_model_path, os.path.basename(primary_model_path)}
    if primary_instance:
        candidates.add(primary_instance.get("model") or "")
        candidates.add(primary_instance.get("model_path") or "")
    return requested_model in candidates


async def _primary_only_models_response(
    instances: List[Dict[str, Any]],
    proxy_settings: Dict[str, Any],
    headers: Dict[str, str],
) -> JSONResponse:
    """Com o modo proxy ativo, /v1/models expõe somente o principal (ADR-003)."""
    primary = _find_primary_instance(instances, proxy_settings)
    if primary is None:
        logger.warning(
            "[proxy] modo ativo sem modelo principal online; /v1/models vazio"
        )
        return JSONResponse({"object": "list", "data": []})
    entries: List[Dict[str, Any]] = []
    if (
        primary.get("port")
        and primary.get("port") > 0
        and primary.get("provider") not in ("generic-openai", "ollama-cloud")
    ):
        try:
            resp = await client.get(
                f"http://127.0.0.1:{primary['port']}/v1/models", headers=headers
            )
            resp.raise_for_status()
            entries = resp.json().get("data") or []
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            logger.warning(
                "Falha ao listar modelos da instancia principal na porta %s: %s",
                primary.get("port"), exc,
            )
    if not entries:
        entries = [{
            "id": primary.get("model"),
            "object": "model",
            "owned_by": "automanager",
        }]
    return JSONResponse({"object": "list", "data": entries[:1]})


async def _count_request_tokens(
    data: Dict[str, Any],
    instances: List[Dict[str, Any]],
    headers: Dict[str, str],
) -> RequestTokenBudget:
    """Count once before routing; exact work is reserved for risky prompts."""
    local_limits = [
        limit
        for instance in instances
        if (limit := _local_context_limit(instance)) is not None
    ]
    conservative_required = token_counter.conservative_required_context(data)
    # The conservative counter is a byte-based upper bound.  Whenever that
    # upper bound crosses a local context limit, resolve the ambiguity with the
    # model tokenizer before routing; otherwise the byte count can be mistaken
    # for a token count and valid prompts are rejected with a false 413.
    exact_required = _requires_exact_token_count(
        conservative_required, local_limits
    )
    budget = await token_counter.count(
        data,
        instances,
        headers,
        exact_required=exact_required,
    )
    logger.info(
        "[tokens] source=%s prompt=%s output_reserve=%s media=%s "
        "required=%s exact_backends=%s duration_ms=%.2f",
        budget.source,
        budget.prompt_tokens,
        budget.output_tokens,
        budget.media_tokens,
        budget.required_context,
        budget.exact_backends,
        budget.duration_ms,
    )
    return budget


def _requires_exact_token_count(
    conservative_required: int, local_limits: Iterable[int]
) -> bool:
    """Resolve a byte upper bound with the tokenizer before it can cause 413."""
    limits = list(local_limits)
    return bool(limits and conservative_required > min(limits))


async def _smart_proxy_forward(
    request: Request,
    path: str,
    data: Dict[str, Any],
    client_model: Optional[str] = None,
    received_payload: Optional[Dict[str, Any]] = None,
    alias_target: bool = False,
):
    """Encaminha uma requisição ao modelo principal via ProxyRouter (PRD F4-F8)."""
    request_started = time.perf_counter()
    client_ip = request.client.host if request.client else ""
    user_agent = request.headers.get("user-agent", "")
    is_stream = bool(data.get("stream"))
    # Envelope Claude Code auto mode — preservar para sintetizar safeguard_results.
    safeguards_envelope = (
        peek_safeguards(received_payload or data)
        if _is_anthropic_messages_path(path)
        else None
    )
    route_headers = _filter_proxy_headers(dict(request.headers))
    route_headers.pop("host", None)
    instances = _hybrid_status().get("instances", [])
    await _ensure_platform_listing_registry(instances, route_headers)
    requested_for_routing = str(data.get("model") or "")
    if (
        requested_for_routing
        and platform_provider_for_listing(requested_for_routing) is None
        and not any(
            instance.get("backend_type") != "platform"
            and requested_for_routing in {
                str(instance.get("model") or ""),
                str(instance.get("model_path") or ""),
            }
            for instance in instances
        )
    ):
        # The registry may have been marked populated by another provider
        # before this platform finished starting. Refresh once so an explicit
        # bare model (for example gpt-5.6-sol) cannot be mistaken for a free
        # alias and redirected by custom priority.
        await _ensure_platform_listing_registry(
            instances, route_headers, force=True
        )
    # A resposta /v1/models e separada do catalogo de metadados. O catalogo
    # continua sendo usado para exibicao/capacidades, mas seus limites cloud
    # sao apenas informativos; o provedor decide o contexto efetivo.
    await _fetch_platform_model_catalog()

    # Route first. Token estimates are advisory and must never redirect or
    # reject a request before its selected provider gets a chance to answer.
    token_budget = RequestTokenBudget(
        prompt_tokens=0,
        output_tokens=0,
        overhead_tokens=0,
        media_tokens=0,
        required_context=0,
        source="provider_enforced",
        duration_ms=0.0,
    )

    proxy_settings = config_manager.get_smart_proxy_settings()
    # Context optimization and size-based rerouting happen only after an
    # explicit context overflow response from the selected provider.
    co_enabled = False
    required_capabilities = derive_required_capabilities(data)

    optimized_data = data
    decision = None

    while True:
        try:
            plan = await proxy_router.plan_route(
                headers=request.headers,
                body=data,
                client_ip=client_ip,
                user_agent=user_agent,
                prompt_tokens=token_budget.prompt_tokens,
                required_context=token_budget.required_context,
                token_count_source=token_budget.source,
                required_capabilities=required_capabilities,
                alias_target=alias_target,
            )
        except ProxyError as exc:
            logger.warning(
                "[proxy] route rejected code=%s status=%s message=%s",
                exc.code, exc.status_code, exc.message,
            )
            return JSONResponse(exc.payload(), status_code=exc.status_code)

        planned_decision = plan.decision
        # O otimizador pode rejeitar ou reescrever o prompt por estimativa.
        # Modelos locais recebem o payload original e decidem no backend.
        if planned_decision.backend_type == "local":
            co_enabled = False
        instances = _hybrid_status().get("instances", [])
        decision_instance = next(
            (
                inst for inst in instances
                if inst.get("backend_id") == planned_decision.backend_id
            ),
            None,
        )
        if decision_instance is None:
            decision_instance = next(
                (
                    inst for inst in instances
                    if inst.get("port") == planned_decision.backend_port
                ),
                {"backend_type": planned_decision.backend_type},
            )

        if co_enabled:
            model_metadata = None
            if planned_decision.backend_type == "platform":
                provider = str(decision_instance.get("provider") or planned_decision.provider or "").strip().lower()
                model_metadata = _platform_model_metadata(
                    provider,
                    str(planned_decision.internal_model or data.get("model") or ""),
                )

            # Cloud catalog limits are advisory and may be plan-specific. Do
            # not let them cause local optimization, a 413, or a larger-window
            # reroute before the provider has answered the request.
            optimizer_model_metadata = (
                None
                if planned_decision.backend_type == "platform"
                else model_metadata
            )

            try:
                opt_result = await context_optimizer.optimize(
                    payload=data,
                    backend_info=decision_instance,
                    model_metadata=optimizer_model_metadata,
                    stage_limit="moderate",
                    cost_optimization=True,
                )
                optimized_data = opt_result.safe_payload
            except ContextTooLargeError as exc:
                return JSONResponse(exc.payload(), status_code=exc.status_code)
            except Exception as exc:
                logger.warning("[proxy] context optimizer internal error: %s — failing open", exc)
                optimized_data = data
                opt_result = None

            # Fallback para janela maior se o payload otimizado exceder o orçamento
            # do destino planejado.
            limits = resolve_model_limits(
                decision_instance, optimizer_model_metadata
            )
            if limits.is_known and limits.context_tokens:
                decision_instance.setdefault("config", {})["context_size"] = limits.context_tokens
            req_caps = derive_required_capabilities(data)
            target_caps = derive_target_capabilities(decision_instance, model_metadata)
            budget = calculate_target_budget(data, limits, target_caps)

            opt_cost = opt_result.audit.optimized_cost if opt_result else ConservativeEstimator.estimate_payload(data)

            if limits.is_known and budget.input_budget is not None and opt_cost > budget.input_budget:
                def _eval_cand(cand_inst: Dict[str, Any]):
                    cand_meta = None
                    return resolve_model_limits(cand_inst, cand_meta), derive_target_capabilities(cand_inst, cand_meta)

                def _fits_cand(cand_inst: Dict[str, Any], cand_ctx: int) -> bool:
                    cand_limits, cand_caps = _eval_cand(cand_inst)
                    cand_budget = calculate_target_budget(optimized_data, cand_limits, cand_caps)
                    return cand_budget.input_budget is not None and opt_cost <= cand_budget.input_budget

                larger_plan = await proxy_router.plan_larger_window(
                    headers=request.headers,
                    body=data,
                    client_ip=client_ip,
                    user_agent=user_agent,
                    current_limit=limits.context_tokens or 0,
                    required_capabilities=req_caps,
                    prompt_tokens=token_budget.prompt_tokens,
                    required_context=token_budget.required_context,
                    token_count_source=token_budget.source,
                    candidate_evaluator=_eval_cand,
                    fits_checker=_fits_cand,
                )

                if larger_plan is not None:
                    plan = larger_plan
                    planned_decision = plan.decision
                    decision_instance = next(
                        (inst for inst in instances if inst.get("port") == planned_decision.backend_port or inst.get("backend_id") == planned_decision.backend_id),
                        decision_instance,
                    )
                    if planned_decision.backend_type == "platform":
                        provider = str(decision_instance.get("provider") or planned_decision.provider or "").strip().lower()
                        model_metadata = _platform_model_metadata(
                            provider,
                            str(planned_decision.internal_model or data.get("model") or ""),
                        )
                    optimizer_model_metadata = (
                        None
                        if planned_decision.backend_type == "platform"
                        else model_metadata
                    )
                    limits = resolve_model_limits(
                        decision_instance, optimizer_model_metadata
                    )
                    target_caps = derive_target_capabilities(decision_instance, model_metadata)
                    budget = calculate_target_budget(data, limits, target_caps)
                    logger.info(
                        "[proxy] fallback to larger window backend=%s model=%s",
                        planned_decision.backend_port, planned_decision.internal_model,
                    )

            # Executa estágios adicionais de redução (Moderate -> Aggressive -> 413) se ainda não couber
            opt_cost = opt_result.audit.optimized_cost if opt_result else ConservativeEstimator.estimate_payload(data)
            if limits.is_known and budget.input_budget is not None and opt_cost > budget.input_budget:
                try:
                    opt_result = await context_optimizer.optimize(
                        payload=data,
                        backend_info=decision_instance,
                        model_metadata=optimizer_model_metadata,
                        cost_optimization=True,
                    )
                    optimized_data = opt_result.safe_payload
                except ContextTooLargeError as exc:
                    return JSONResponse(exc.payload(), status_code=exc.status_code)
                except Exception as exc:
                    logger.warning("[proxy] context optimizer internal error on reduction: %s — failing open", exc)
                    optimized_data = data
        else:
            optimized_data = data

        try:
            decision = await proxy_router.commit_route(plan)
            break
        except StaleRoutePlan:
            logger.info("[proxy] stale route plan, replanning")
            continue
        except ProxyError as exc:
            logger.warning(
                "[proxy] commit rejected code=%s status=%s message=%s",
                exc.code, exc.status_code, exc.message,
            )
            return JSONResponse(exc.payload(), status_code=exc.status_code)

    failed_backend_ids: set = set()
    attempted_platform_models: set[tuple[str, str]] = set()
    failover_hops = 0
    local_last_resort_used = False
    prev_backend_key: str = decision.backend_id or f"port:{decision.backend_port}"
    transport_failover = False
    active_slot_backend_id: Optional[str] = decision.backend_id
    active_slot_affinity_key: Optional[str] = decision.affinity_key
    try:
        while True:
            logger.info(
                "[proxy] route external_model=%s internal_model=%s backend=%s gpu=%s "
                "affinity_key=%s sticky_hit=%s reason=%s stream=%s "
                "prompt_tokens_estimated=%s required_context=%s token_count_source=%s",
                decision.external_model, decision.internal_model,
                decision.backend_port, decision.gpu, decision.affinity_key,
                decision.sticky_hit, decision.reason, is_stream,
                decision.prompt_tokens_estimated,
                decision.required_context_tokens,
                decision.token_count_source,
            )
            instances = _hybrid_status().get("instances", [])
            decision_instance = next(
                (
                    inst for inst in instances
                    if inst.get("backend_id") == decision.backend_id
                ),
                None,
            )
            if decision_instance is None:
                decision_instance = next(
                    (
                        inst for inst in instances
                        if inst.get("port") == decision.backend_port
                    ),
                    {"backend_type": decision.backend_type},
                )

            # Capability validation is independent from context optimization.
            # Locals require an active mmproj; platforms use their explicit
            # per-integration Vision checkbox (enabled by default).
            if required_capabilities.vision:
                capability_instance = decision_instance
                capability_metadata = None
                if decision.backend_type == "platform":
                    provider = str(
                        decision_instance.get("provider") or decision.provider or ""
                    ).strip().lower()
                    config_backend_id = str(decision.backend_id or "")
                    if provider == "ollama-cloud":
                        config_backend_id = "platform:ollama-cloud"
                    platform_config = config_manager.get_platform_settings(
                        config_backend_id
                    )
                    capability_instance = {
                        **decision_instance,
                        "config": {
                            **(decision_instance.get("config") or {}),
                            "vision_enabled": platform_config.get(
                                "vision_enabled", True
                            ),
                        },
                    }
                    capability_metadata = _platform_model_metadata(
                        provider,
                        str(decision.internal_model or data.get("model") or ""),
                    )
                target_capabilities = derive_target_capabilities(
                    capability_instance, capability_metadata
                )
                if "vision" not in target_capabilities:
                    rejected_id = decision.backend_id or f"port:{decision.backend_port}"
                    failed_backend_ids.add(rejected_id)
                    logger.warning(
                        "[proxy] rejecting image route backend=%s model=%s: "
                        "Vision is not active",
                        decision.backend_port,
                        decision.internal_model,
                    )
                    await proxy_router.release(
                        decision.backend_id, affinity_key=decision.affinity_key
                    )
                    active_slot_backend_id = None
                    try:
                        replacement = await proxy_router.reassign(
                            decision.affinity_key,
                            exclude_backend_ids=failed_backend_ids,
                            reason="reassign_vision_required",
                            required_capabilities=required_capabilities,
                        )
                    except ProxyError:
                        replacement = None
                    if replacement is None:
                        return JSONResponse(
                            ProxyError(
                                422,
                                "A requisicao contem imagem, mas nenhum modelo com "
                                "Vision ativo esta disponivel",
                                code="vision_backend_unavailable",
                            ).payload(),
                            status_code=422,
                        )
                    await proxy_router.acquire(replacement.backend_id)
                    decision = replacement
                    active_slot_backend_id = decision.backend_id
                    active_slot_affinity_key = decision.affinity_key
                    continue

            forward_model = await _resolve_forward_model(
                decision.internal_model,
                decision_instance,
                instances,
                route_headers,
            )
            attempted_platform_models.add((str(decision.backend_id), forward_model))

            def configured_quota_fallback() -> Optional[str]:
                if decision.backend_type != "platform":
                    return None
                settings = config_manager.get_platform_settings(decision.backend_id)
                candidate = str(settings.get("fallback_model") or "").strip()
                if not candidate or candidate == forward_model:
                    return None
                if (str(decision.backend_id), candidate) in attempted_platform_models:
                    return None
                return candidate
            payload_to_forward, custom_tool_conversions = _normalize_payload_for_backend(
                optimized_data, decision_instance
            )
            opencode_custom_names = custom_tool_names(optimized_data) if decision.provider == "generic-openai" and custom_tool_conversions else set()
            if custom_tool_conversions:
                logger.info(
                    "[proxy] applied %s compatibility conversion(s) for backend=%s",
                    custom_tool_conversions,
                    decision.backend_id,
                )
            forward_provider = (
                decision.provider if decision.backend_type == "platform" else None
            )
            if (
                safeguards_envelope
                and not backend_supports_native_safeguards(forward_provider)
            ):
                payload_to_forward = strip_safeguards(payload_to_forward)
            forward_body = json.dumps(
                {**payload_to_forward, "model": forward_model}, ensure_ascii=False
            ).encode("utf-8")
            headers = dict(request.headers)
            headers.pop("host", None)
            headers.pop("content-length", None)
            _ensure_bearer_from_api_key(headers)
            cloud_account = None
            generic_account = None
            if decision.provider == "ollama-cloud":
                account_id = str(decision.backend_id or "").rsplit(":", 1)[-1]
                cloud_account = next(
                    (
                        account for account in ollama_cloud_manager.get_accounts()
                        if account.id == account_id
                    ),
                    None,
                )
                if cloud_account is None or not cloud_account.api_key:
                    await proxy_router.release(
                        decision.backend_id, affinity_key=decision.affinity_key
                    )
                    active_slot_backend_id = None
                    return JSONResponse(
                        ProxyError(
                            502,
                            "Conta Ollama Cloud selecionada nao esta disponivel",
                            code="backend_unreachable",
                        ).payload(),
                        status_code=502,
                    )
                headers["authorization"] = f"Bearer {cloud_account.api_key}"
                clean_path = path.strip("/")
                while clean_path.startswith("v1/"):
                    clean_path = clean_path[3:].strip("/")
                target_url = f"https://ollama.com/v1/{clean_path}"
            elif decision.provider == "generic-openai":
                account_id = str(decision.backend_id or "").rsplit(":", 1)[-1]
                generic_account = next(
                    (
                        account for account in generic_openai_manager.get_accounts()
                        if account.id == account_id
                    ),
                    None,
                )
                if generic_account is None:
                    await proxy_router.release(
                        decision.backend_id, affinity_key=decision.affinity_key
                    )
                    active_slot_backend_id = None
                    return JSONResponse(
                        ProxyError(
                            502,
                            "Conta OpenAI genérica selecionada não está disponível",
                            code="backend_unreachable",
                        ).payload(),
                        status_code=502,
                    )
                generic_account.add_session_header(headers, decision.affinity_key)
                if generic_account.api_type == "anthropic":
                    if generic_account.api_key:
                        headers["x-api-key"] = generic_account.api_key
                    headers.setdefault("anthropic-version", "2023-06-01")
                    headers.pop("authorization", None)
                else:
                    if generic_account.api_key:
                        headers["authorization"] = f"Bearer {generic_account.api_key}"
                    headers.pop("x-api-key", None)
                clean_path = path.strip("/")
                while clean_path.startswith("v1/"):
                    clean_path = clean_path[3:].strip("/")
                base = generic_account.base_url.rstrip('/')
                if generic_account.api_type == "anthropic":
                    if not base.endswith("/v1") and not clean_path.startswith("v1/"):
                        target_url = f"{base}/v1/{clean_path}"
                    else:
                        target_url = f"{base}/{clean_path}"
                else:
                    target_url = (
                        f"{generic_account.base_url.rstrip('/')}/{clean_path}"
                    )
            else:
                clean_path = path.strip("/")
                while clean_path.startswith("v1/"):
                    clean_path = clean_path[3:].strip("/")
                target_url = f"http://127.0.0.1:{decision.backend_port}/v1/{clean_path}"
            if request.url.query:
                target_url = f"{target_url}?{request.url.query}"
            backend_label = (
                f"platform:{decision.provider or decision.backend_port}"
                if decision.backend_type == "platform"
                else f"local:{decision.backend_port}"
            )
            telemetry = {
                "x-automanager-backend": str(decision.backend_port),
                "x-automanager-backend-model": forward_model,
                "x-automanager-backend-id": decision.backend_id,
                "x-automanager-backend-type": decision.backend_type,
            }
            current_id = decision.backend_id or f"port:{decision.backend_port}"

            async def _failover(
                cause: str,
                *,
                status_code: Optional[int] = None,
                response: Optional[httpx.Response] = None,
                mark_unavailable: bool = True,
            ):
                nonlocal decision, failover_hops, optimized_data, forward_body
                nonlocal prev_backend_key, transport_failover
                nonlocal local_last_resort_used
                nonlocal active_slot_backend_id, active_slot_affinity_key

                # Non-retryable client errors (HTTP 400, 404, 422 without context
                # overflow) must not trigger failover to another backend.
                # Rate limits (429), server errors (5xx), connection/transport
                # errors, and context overflow MUST failover to available backends.
                context_overflow = (
                    response is not None
                    and _is_context_overflow_response(response)
                )
                is_retryable = (
                    status_code is None
                    or _is_retryable_upstream_status(status_code)
                    or status_code in (401, 403)
                    or context_overflow
                )
                if not is_retryable:
                    if response is not None and status_code is not None:
                        return Response(
                            content=response.content,
                            status_code=status_code,
                            headers=_filter_proxy_headers(dict(response.headers)),
                            media_type=response.headers.get("content-type"),
                        )
                    message = (
                        "O destino selecionado não produziu uma resposta válida"
                        if "SSE" in cause or "evento" in cause
                        else "Falha ao conectar ao destino selecionado"
                    )
                    return JSONResponse(
                        ProxyError(502, message, code="upstream_unavailable").payload(),
                        status_code=502,
                    )
                failed_backend_ids.add(current_id)
                failover_hops += 1

                async def use_local_last_resort() -> bool:
                    nonlocal decision, local_last_resort_used
                    nonlocal active_slot_backend_id, active_slot_affinity_key
                    if local_last_resort_used:
                        return False
                    replacement = await proxy_router.reassign_to_local_last_resort(
                        decision.affinity_key,
                        prompt_tokens=decision.prompt_tokens_estimated,
                        required_context=decision.required_context_tokens,
                        token_count_source=decision.token_count_source,
                        required_capabilities=required_capabilities,
                    )
                    if replacement is None:
                        return False
                    local_last_resort_used = True
                    await proxy_router.acquire(replacement.backend_id)
                    decision = replacement
                    active_slot_backend_id = decision.backend_id
                    active_slot_affinity_key = decision.affinity_key
                    return True

                if failover_hops > _PROXY_MAX_FAILOVER_HOPS:
                    if await use_local_last_resort():
                        return None
                    return JSONResponse(
                        ProxyError(
                            502, "Erro ao conectar na instancia do modelo",
                            code="backend_unreachable",
                        ).payload(),
                        status_code=502,
                    )
                logger.warning(
                    "[proxy] backend %s failed (%s) — failover hop %d excluding=%s",
                    decision.backend_port, cause, failover_hops,
                    sorted(failed_backend_ids),
                )
                if mark_unavailable:
                    if status_code == 429 and cloud_account is not None:
                        await proxy_router.handle_http_error(
                            429,
                            cloud_account,
                            retry_after=_platform_rate_limit_retry_after(response),
                            reason=cause,
                        )
                    elif decision.provider == "generic-openai" or current_id.startswith("platform:generic-openai"):
                        logger.info(
                            "[proxy] skipping cooldown for generic api backend=%s cause=%s",
                            current_id, cause,
                        )
                    elif status_code == 429 and decision.backend_type == "platform":
                        await proxy_router.mark_backend_rate_limited(
                            current_id,
                            _proxy_failure_cooldown(status_code, response),
                        )
                    elif status_code is None or status_code in (408, 425) or status_code >= 500:
                        await proxy_router.mark_backend_unavailable(
                            current_id,
                            _proxy_failure_cooldown(status_code, response),
                            reason=cause,
                        )
                    else:
                        logger.info(
                            "[proxy] not cooling backend after definitive HTTP %s: %s",
                            status_code,
                            current_id,
                        )
                try:
                    new_decision = await proxy_router.reassign(
                        decision.affinity_key,
                        exclude_backend_ids=failed_backend_ids,
                        reason="reassign_upstream_error",
                        prompt_tokens=decision.prompt_tokens_estimated,
                        required_context=decision.required_context_tokens,
                        token_count_source=decision.token_count_source,
                        required_capabilities=required_capabilities,
                    )
                except ProxyError as pe:
                    if await use_local_last_resort():
                        return None
                    return JSONResponse(pe.payload(), status_code=pe.status_code)
                if new_decision is None:
                    if await use_local_last_resort():
                        return None
                    return JSONResponse(
                        ProxyError(
                            502, "Erro ao conectar na instancia do modelo",
                            code="backend_unreachable",
                        ).payload(),
                        status_code=502,
                    )
                await proxy_router.acquire(new_decision.backend_id)
                active_slot_backend_id = new_decision.backend_id
                active_slot_affinity_key = new_decision.affinity_key

                # Reavaliar destino diferente: reotimizar payload para novo budget
                new_backend_key = new_decision.backend_id or f"port:{new_decision.backend_port}"
                is_different_backend = new_backend_key != prev_backend_key
                if is_different_backend:
                    transport_failover = True
                    logger.info(
                        "[proxy] failover to different backend %s — "
                        "re-optimizing payload for new target budget",
                        new_decision.backend_port,
                    )
                    # Reavaliação do contexto otimizador para novo destino
                    new_instance = None
                    for inst in _hybrid_status().get("instances", []):
                        if (
                            inst.get("backend_id") == new_decision.backend_id
                            or inst.get("port") == new_decision.backend_port
                        ):
                            new_instance = inst
                            break
                    if new_instance is not None and co_enabled:
                        try:
                            new_opt = await context_optimizer.optimize(
                                payload=data,
                                backend_info=new_instance,
                                # A cloud limit is advisory only.  Let the new
                                # provider answer instead of rejecting during
                                # failover re-optimization.
                                model_metadata=None,
                                cost_optimization=True,
                            )
                            optimized_data = new_opt.safe_payload
                            logger.info(
                                "[proxy] failover re-optimization strategy=%s "
                                "cost=%d",
                                new_opt.audit.strategy,
                                new_opt.audit.optimized_cost,
                            )
                        except ContextTooLargeError:
                            await proxy_router.release(
                                new_decision.backend_id, affinity_key=new_decision.affinity_key
                            )
                            active_slot_backend_id = None
                            return JSONResponse(
                                ProxyError(
                                    413,
                                    "O contexto excede o limite do novo backend",
                                    code="context_too_large",
                                ).payload(),
                                status_code=413,
                            )
                        except Exception as opt_err:
                            logger.warning(
                                "[proxy] failover re-optimization error: %s — "
                                "falling back to cached optimized_data",
                                opt_err,
                            )
                    prev_backend_key = new_backend_key

                new_decision.prompt_tokens_estimated = decision.prompt_tokens_estimated
                new_decision.required_context_tokens = decision.required_context_tokens
                new_decision.token_count_source = decision.token_count_source
                decision = new_decision
                return None

            try:
                if is_stream:
                    # Plataforma e local: SSE ponta a ponta. Retry só na abertura
                    # (antes de entregar bytes ao cliente).
                    upstream, upstream_byte_iter = await _proxy_open_stream_with_retry(
                        target_url,
                        content=forward_body,
                        headers=headers,
                        backend_label=backend_label,
                        retry_rate_limits=decision.backend_type != "platform",
                        emit_prefill_keepalive=(decision.backend_type == "local"),
                    )
                    log_manager.record_proxy_request(
                        path=f"/v1/{path}",
                        received_payload=received_payload or data,
                        forwarded_payload=payload_to_forward | {"model": forward_model},
                        backend={
                            "id": decision.backend_id,
                            "port": decision.backend_port,
                            "type": decision.backend_type,
                            "provider": decision.provider,
                            "model": forward_model,
                        },
                        status_code=upstream.status_code,
                        duration_ms=round(
                            (time.perf_counter() - request_started) * 1000, 2
                        ),
                        stream=True,
                    )
                    if cloud_account is not None and upstream.status_code == 403:
                        await upstream.aread()
                        subscription_denied = _ollama_subscription_denied(upstream)
                        if subscription_denied:
                            config_manager.record_ollama_cloud_model_denial(
                                forward_model, cloud_account.id
                            )
                        await upstream.aclose()
                        await proxy_router.release(
                            decision.backend_id, affinity_key=decision.affinity_key
                        )
                        active_slot_backend_id = None
                        err = await _failover(
                            (
                                "HTTP 403 subscription_required"
                                if subscription_denied
                                else "HTTP 403"
                            ),
                            status_code=403,
                            response=upstream,
                            mark_unavailable=not subscription_denied,
                        )
                        if err is not None:
                            return err
                        continue
                    context_overflow = False
                    if upstream.status_code in (400, 413, 422):
                        await upstream.aread()
                        context_overflow = _is_context_overflow_response(upstream)
                    if context_overflow or _is_retryable_upstream_status(upstream.status_code):
                        status = upstream.status_code
                        failed_response = upstream
                        await upstream.aread()
                        await upstream.aclose()
                        await proxy_router.release(
                            decision.backend_id, affinity_key=decision.affinity_key
                        )
                        active_slot_backend_id = None
                        quota_fallback = (
                            configured_quota_fallback() if status == 429 else None
                        )
                        if quota_fallback:
                            logger.warning(
                                "[proxy] platform model=%s rate limited; retrying "
                                "same backend=%s with configured fallback=%s",
                                forward_model,
                                decision.backend_id,
                                quota_fallback,
                            )
                            attempted_platform_models.add(
                                (str(decision.backend_id), quota_fallback)
                            )
                            decision.internal_model = quota_fallback
                            await proxy_router.acquire(decision.backend_id)
                            active_slot_backend_id = decision.backend_id
                            continue
                        err = await _failover(
                            f"HTTP {status}",
                            status_code=status,
                            response=failed_response,
                        )
                        if err is not None:
                            return err
                        continue

                    async def stream_generator(response=upstream, dec=decision):
                        usage_holder: Dict[str, Any] = {}
                        try:
                            guarded_stream = guard_sse_stream(
                                upstream_byte_iter or response.aiter_bytes()
                            )
                            if not _is_anthropic_messages_path(path):
                                guarded_stream = repair_plain_json_tool_call_stream(
                                    guarded_stream, payload_to_forward.get("tools")
                                )
                            if opencode_custom_names:
                                guarded_stream = restore_custom_tool_stream(guarded_stream, opencode_custom_names)
                            if dec.rewrite:
                                # Reescrita por linha (ADR-006)
                                out_stream = rewrite_sse_stream(
                                    guarded_stream, client_model or dec.external_model,
                                    usage_holder,
                                )
                            else:
                                # Backend principal: repasse bruto, sem parse
                                out_stream = guarded_stream
                            if safeguards_envelope:
                                out_stream = attach_safeguard_results_to_sse(
                                    out_stream, safeguards_envelope
                                )
                            async for chunk in out_stream:
                                yield chunk
                        except (httpx.ReadError, httpx.ReadTimeout) as exc:
                            # Depois que bytes chegaram nao e seguro reiniciar a
                            # chamada escondendo duplicacoes/tool calls. Feche a
                            # resposta como falha de transporte e abra o circuito:
                            # o Cursor refaz a chamada na proxima conta livre.
                            logger.error(
                                "[proxy] stream incompleto backend=%s: %s",
                                dec.backend_id,
                                exc,
                            )
                            if not (
                                dec.provider == "generic-openai"
                                or (dec.backend_id and dec.backend_id.startswith("platform:generic-openai"))
                            ):
                                await proxy_router.mark_backend_unavailable(
                                    dec.backend_id,
                                    _PROXY_BACKEND_COOLDOWN_SECONDS,
                                    reason="incomplete_stream",
                                )
                            raise
                        finally:
                            await response.aclose()
                            await proxy_router.release(
                                dec.backend_id,
                                affinity_key=dec.affinity_key,
                                usage=usage_holder.get("usage"),
                            )

                    response_headers = _filter_proxy_headers(dict(upstream.headers))
                    response_headers.update(telemetry)
                    if decision.backend_type == "platform":
                        _observe_platform_quota_headers(decision.provider, upstream)
                    active_slot_backend_id = None  # Transferred to stream_generator
                    return StreamingResponse(
                        stream_generator(),
                        status_code=upstream.status_code,
                        media_type="text/event-stream",
                        headers=response_headers,
                    )

                usage: Optional[Dict[str, Any]] = None
                failover_cause: Optional[str] = None
                failover_status: Optional[int] = None
                failover_mark_unavailable = True
                quota_fallback: Optional[str] = None
                try:
                    resp = await _proxy_post_with_retry(
                        target_url,
                        content=forward_body,
                        headers=headers,
                        backend_label=backend_label,
                        retry_rate_limits=decision.backend_type != "platform",
                    )
                    log_manager.record_proxy_request(
                        path=f"/v1/{path}",
                        received_payload=received_payload or data,
                        forwarded_payload=payload_to_forward | {"model": forward_model},
                        backend={
                            "id": decision.backend_id,
                            "port": decision.backend_port,
                            "type": decision.backend_type,
                            "provider": decision.provider,
                            "model": forward_model,
                        },
                        status_code=resp.status_code,
                        duration_ms=round(
                            (time.perf_counter() - request_started) * 1000, 2
                        ),
                        stream=False,
                    )
                    if (
                        cloud_account is not None
                        and _ollama_subscription_denied(resp)
                    ):
                        config_manager.record_ollama_cloud_model_denial(
                            forward_model, cloud_account.id
                        )
                        failover_cause = "HTTP 403 subscription_required"
                        failover_status = 403
                        failover_mark_unavailable = False
                    elif _is_context_overflow_response(resp) or _is_retryable_upstream_status(resp.status_code):
                        failover_cause = f"HTTP {resp.status_code}"
                        failover_status = resp.status_code
                    else:
                        content = resp.content
                        if opencode_custom_names:
                            content = restore_custom_tool_response(content, opencode_custom_names)
                        content, usage = rewrite_json_model(
                            content, client_model or decision.external_model
                        )
                        if safeguards_envelope:
                            content = attach_safeguard_results_to_json(
                                content, safeguards_envelope
                            )
                        response_headers = _filter_proxy_headers(dict(resp.headers))
                        response_headers.update(telemetry)
                        if decision.backend_type == "platform":
                            _observe_platform_quota_headers(decision.provider, resp)
                        return Response(
                            content=content,
                            status_code=resp.status_code,
                            headers=response_headers,
                            media_type=resp.headers.get("content-type"),
                        )
                finally:
                    await proxy_router.release(
                        decision.backend_id,
                        affinity_key=decision.affinity_key,
                        usage=usage,
                    )
                    active_slot_backend_id = None
                if failover_cause:
                    quota_fallback = (
                        configured_quota_fallback() if failover_status == 429 else None
                    )
                    if quota_fallback:
                        logger.warning(
                            "[proxy] platform model=%s rate limited; retrying "
                            "same backend=%s with configured fallback=%s",
                            forward_model,
                            decision.backend_id,
                            quota_fallback,
                        )
                        attempted_platform_models.add(
                            (str(decision.backend_id), quota_fallback)
                        )
                        decision.internal_model = quota_fallback
                        await proxy_router.acquire(decision.backend_id)
                        active_slot_backend_id = decision.backend_id
                        continue
                    err = await _failover(
                        failover_cause,
                        status_code=failover_status,
                        response=resp,
                        mark_unavailable=failover_mark_unavailable,
                    )
                    if err is not None:
                        return err
                    continue
            except httpx.RequestError as exc:
                logger.warning(
                    "[proxy] backend %s unavailable: %s", decision.backend_port, exc
                )
                if is_stream and active_slot_backend_id is not None:
                    # Slot ainda reservado (o gerador não chegou a rodar)
                    await proxy_router.release(
                        decision.backend_id, affinity_key=decision.affinity_key
                    )
                    active_slot_backend_id = None
                err = await _failover(str(exc))
                if err is not None:
                    return err
                continue
    finally:
        if active_slot_backend_id is not None:
            try:
                await proxy_router.release(
                    active_slot_backend_id,
                    affinity_key=active_slot_affinity_key,
                )
            except Exception as e:
                logger.warning(
                    "[proxy] error releasing leaked slot in finally for backend %s: %s",
                    active_slot_backend_id, e,
                )


@app.api_route("/messages", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
@app.api_route("/messages/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def anthropic_messages_proxy(
    request: Request,
    path: str = "",
    authenticated: bool = Depends(require_api_token),
):
    subpath = f"messages/{path}".strip("/") if path else "messages"
    return await openai_proxy(request, path=subpath, authenticated=authenticated)


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def openai_proxy(
    request: Request,
    path: str,
    authenticated: bool = Depends(require_api_token),
):
    """Proxy OpenAI (/v1/chat/completions) e Anthropic (/v1/messages) para a
    instância llama-server escolhida pelo campo 'model'.

    Com o Modo Proxy Inteligente ativo, requisições ao modelo principal são
    roteadas pelo ProxyRouter (sticky + least-busy); o restante segue o fluxo
    legado inalterado (ADR-003/ADR-004). O corpo Anthropic segue intacto:
    o llama-server faz a conversão interna."""
    while path.startswith("v1/"):
        path = path[3:]
    path_norm = path.strip("/")
    if not authenticated:
        return _proxy_auth_error(path_norm)
    body = await request.body()
    request_started = time.perf_counter()
    data: Dict[str, Any] = {}
    received_payload: Dict[str, Any] = {}
    requested_model = None

    if body:
        try:
            data = json.loads(body)
            received_payload = json.loads(json.dumps(data, ensure_ascii=False))
            requested_model = data.get("model")
        except json.JSONDecodeError:
            data = {}

    instances = _hybrid_status().get("instances", [])
    has_ollama_cloud = bool(ollama_cloud_manager.get_accounts())
    runtime_states = getattr(platform_manager, "runtime_states", None)
    if callable(runtime_states):
        generic_state = next(
            (
                item for item in runtime_states()
                if item.get("provider") == "generic-openai" and item.get("active")
            ),
            {},
        )
    else:
        runtime_state = getattr(platform_manager, "runtime_state", None)
        generic_state = (
            runtime_state("platform:generic-openai")
            if callable(runtime_state)
            else {}
        )
    if generic_state.get("active"):
        await _ensure_generic_openai_model_registry(instances)
    if has_ollama_cloud:
        # Register bare provider IDs before model aliases and routing are
        # resolved (e.g. ``gemma4:31b`` must select Ollama Cloud, not Codex).
        await _ensure_ollama_cloud_model_registry(instances)
    cloud_model_requested = (
        bool(requested_model)
        and platform_provider_for_listing(str(requested_model)) == "ollama-cloud"
    )
    if not instances and not (has_ollama_cloud and cloud_model_requested):
        raise HTTPException(status_code=503, detail="Nenhum modelo carregado")

    proxy_settings = config_manager.get_smart_proxy_settings()
    proxy_enabled = bool(proxy_settings.get("enabled"))

    # /v1/models agrega todas as instâncias para clientes OpenAI-compatíveis.
    # O proxy inteligente atua no POST de chat/completions e de messages
    # quando o modelo pedido é o principal.
    path_norm = path.strip("/")
    if request.method == "POST" and path_norm == "chat/completions" and data:
        data, repaired_tool_calls = normalize_tool_call_arguments(data)
        if repaired_tool_calls:
            logger.warning(
                "[proxy] repaired malformed historical tool-call arguments "
                "count=%s",
                repaired_tool_calls,
            )
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")

    if request.method == "GET" and path_norm.startswith("models"):
        list_headers = _filter_proxy_headers(dict(request.headers))
        list_headers.pop("host", None)
        payload = await _v1_models_payload(instances, list_headers)
        if path_norm == "models":
            return JSONResponse(payload)
        if path_norm.startswith("models/"):
            model_id = path_norm.split("/", 1)[1]
            match = _find_model_in_v1_list(payload.get("data") or [], model_id)
            if match is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Modelo '{unquote(model_id)}' nao encontrado.",
                )
            return JSONResponse(match)

    route_headers = _filter_proxy_headers(dict(request.headers))
    route_headers.pop("host", None)
    await _ensure_platform_listing_registry(instances, route_headers)

    client_requested_model = requested_model
    external_model_name: Optional[str] = None
    if requested_model:
        _reject_removed_model_alias(str(requested_model), instances)
        data, external_model_name = _prepare_request_model(data, instances)
        requested_model = data.get("model")
        if external_model_name is not None and requested_model:
            # Alias targets backed by OpenCode Go must retain provider
            # ownership even when its model catalog endpoint is unavailable.
            # Otherwise an upstream error can send a GLM ID to Codex.
            if any(account.is_opencode_go for account in generic_openai_manager.get_accounts()):
                register_platform_bare_model(
                    str(requested_model), provider="generic-openai"
                )
        if body and data:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")

    if proxy_enabled and request.method == "POST" and requested_model:
        alias_requested = external_model_name is not None
        # Um backend fora do proxy deve permanecer uma rota direta em toda a
        # cadeia (inclusive subagentes), sem overflow por ocupacao ou erro.
        # Apenas modelos elegiveis entram na politica do Smart Proxy.
        configured_primary = _find_primary_instance(instances, proxy_settings)
        requested_instance = _requested_primary_instance(
            instances, str(requested_model)
        )
        requested_outside_proxy = (
            requested_instance is not None
            and not _instance_is_proxy_eligible(requested_instance)
        )
        requested_provider = platform_provider_for_listing(str(requested_model))
        if (
            not requested_outside_proxy
            and (
                (requested_provider == "ollama-cloud" and has_ollama_cloud)
                or alias_requested
                or requested_instance is not None
                or _is_primary_model_request(
                    str(requested_model), proxy_settings, configured_primary, instances
                )
            )
        ):
            return await _smart_proxy_forward(
                request,
                path_norm,
                data,
                client_model=client_requested_model,
                received_payload=received_payload,
                alias_target=alias_requested,
            )

    target_instance = _find_target_instance(instances, requested_model)
    direct_required_capabilities = derive_required_capabilities(data)
    direct_target_capabilities = derive_target_capabilities(target_instance)
    if (
        direct_required_capabilities.vision
        and "vision" not in direct_target_capabilities
    ):
        logger.warning(
            "[proxy] rejecting direct route backend=%s model=%s required=%s "
            "available=%s",
            target_instance.get("backend_id") or target_instance.get("port"),
            requested_model,
            sorted(direct_required_capabilities.as_set()),
            sorted(direct_target_capabilities),
        )
        return JSONResponse(
            ProxyError(
                422,
                "A requisicao contem imagem, mas o modelo selecionado "
                "nao possui Vision ativo",
                code="vision_backend_unavailable",
            ).payload(),
            status_code=422,
        )
    forward_model = await _resolve_forward_model(
        str(requested_model or ""), target_instance, instances, route_headers
    )
    original_custom_names = custom_tool_names(data)
    data, custom_tool_conversions = _normalize_payload_for_backend(
        data, target_instance
    )
    opencode_custom_names = original_custom_names if target_instance.get("provider") == "generic-openai" and custom_tool_conversions else set()
    if custom_tool_conversions:
        logger.info(
            "[proxy] applied %s compatibility conversion(s) for direct backend=%s",
            custom_tool_conversions,
            target_instance.get("backend_id") or target_instance.get("port"),
        )
    safeguards_envelope = (
        peek_safeguards(received_payload or data)
        if _is_anthropic_messages_path(path_norm)
        else None
    )
    forward_provider = (
        target_instance.get("provider")
        if target_instance.get("backend_type") == "platform"
        else None
    )
    stripped_safeguards = bool(
        safeguards_envelope
        and not backend_supports_native_safeguards(forward_provider)
    )
    if stripped_safeguards:
        data = strip_safeguards(data)
    if (
        custom_tool_conversions
        or (requested_model and forward_model != requested_model)
        or stripped_safeguards
    ):
        data = {**data, "model": forward_model}
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")

    client_facing_model = _platform_response_model_name(
        client_requested_model, target_instance, instances
    )

    headers = dict(request.headers)
    headers.pop("host", None)
    # O corpo pode ter sido re-serializado (alias/forward_model); o
    # content-length original do cliente fica inválido — httpx recalcula.
    headers.pop("content-length", None)
    _ensure_bearer_from_api_key(headers)
    if target_instance.get("provider") == "generic-openai":
        account_id = str(target_instance.get("account_id") or "")
        generic_account = next(
            (
                account for account in generic_openai_manager.get_accounts()
                if account.id == account_id
            ),
            None,
        )
        if generic_account is None:
            return JSONResponse(
                ProxyError(
                    502,
                    "Conta OpenAI genérica selecionada não está disponível",
                    code="backend_unreachable",
                ).payload(),
                status_code=502,
            )
        affinity_key, _ = proxy_router.extract_affinity(
            headers, data or {}, request.client.host if request.client else "",
            request.headers.get("user-agent", ""),
        )
        generic_account.add_session_header(headers, affinity_key)
        if generic_account.api_type == "anthropic":
            if generic_account.api_key:
                headers["x-api-key"] = generic_account.api_key
            headers.setdefault("anthropic-version", "2023-06-01")
            headers.pop("authorization", None)
            base = generic_account.base_url.rstrip('/')
            if not base.endswith("/v1") and not path_norm.startswith("v1/"):
                target_url = f"{base}/v1/{path_norm}"
            else:
                target_url = f"{base}/{path_norm}"
        else:
            if generic_account.api_key:
                headers["authorization"] = f"Bearer {generic_account.api_key}"
            headers.pop("x-api-key", None)
            target_url = f"{generic_account.base_url.rstrip('/')}/{path_norm}"
    else:
        target_url = f"http://127.0.0.1:{target_instance['port']}/v1/{path_norm}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    backend_label = (
        f"platform:{target_instance.get('provider') or target_instance.get('port')}"
        if target_instance.get("backend_type") == "platform"
        else f"local:{target_instance.get('port')}"
    )

    try:
        if request.method == "POST":
            is_stream = bool(data.get("stream"))
            if is_stream:
                # Plataforma e local: SSE ponta a ponta. Retry só na abertura.
                upstream, upstream_byte_iter = await _proxy_open_stream_with_retry(
                    target_url,
                    content=body,
                    headers=headers,
                    backend_label=backend_label,
                    emit_prefill_keepalive=(
                        target_instance.get("backend_type", "local") == "local"
                    ),
                )
                log_manager.record_proxy_request(
                    path=f"/v1/{path}",
                    received_payload=received_payload or data,
                    forwarded_payload=data,
                    backend={
                        "id": target_instance.get("backend_id"),
                        "port": target_instance.get("port"),
                        "type": target_instance.get("backend_type", "local"),
                        "provider": target_instance.get("provider"),
                        "model": forward_model,
                    },
                    status_code=upstream.status_code,
                    duration_ms=round(
                        (time.perf_counter() - request_started) * 1000, 2
                    ),
                    stream=True,
                )

                async def stream_generator(
                    response=upstream, byte_iter=upstream_byte_iter
                ):
                    try:
                        guarded_stream = guard_sse_stream(
                            byte_iter or response.aiter_bytes()
                        )
                        if opencode_custom_names:
                            guarded_stream = restore_custom_tool_stream(guarded_stream, opencode_custom_names)
                        if client_facing_model:
                            out_stream = rewrite_sse_stream(
                                guarded_stream, client_facing_model
                            )
                        else:
                            out_stream = guarded_stream
                        if safeguards_envelope:
                            out_stream = attach_safeguard_results_to_sse(
                                out_stream, safeguards_envelope
                            )
                        async for chunk in out_stream:
                            yield chunk
                    finally:
                        await response.aclose()

                response_headers = _filter_proxy_headers(dict(upstream.headers))
                response_headers.pop("content-length", None)
                return StreamingResponse(
                    stream_generator(),
                    status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type")
                    or "text/event-stream",
                    headers=response_headers,
                )

            resp = await _proxy_post_with_retry(
                target_url,
                content=body,
                headers=headers,
                backend_label=backend_label,
            )
            log_manager.record_proxy_request(
                path=f"/v1/{path}",
                received_payload=received_payload or data,
                forwarded_payload=data,
                backend={
                    "id": target_instance.get("backend_id"),
                    "port": target_instance.get("port"),
                    "type": target_instance.get("backend_type", "local"),
                    "provider": target_instance.get("provider"),
                    "model": forward_model,
                },
                status_code=resp.status_code,
                duration_ms=round(
                    (time.perf_counter() - request_started) * 1000, 2
                ),
                stream=False,
            )
            content = resp.content
            if opencode_custom_names:
                content = restore_custom_tool_response(content, opencode_custom_names)
            if client_facing_model and target_instance.get("backend_type") != "platform":
                content, _ = rewrite_json_model(content, client_facing_model)
            if safeguards_envelope:
                content = attach_safeguard_results_to_json(
                    content, safeguards_envelope
                )
            response_headers = _filter_proxy_headers(dict(resp.headers))
            response_headers.pop("content-length", None)
            return Response(
                content=content,
                status_code=resp.status_code,
                headers=response_headers,
                media_type=resp.headers.get("content-type"),
            )
        elif request.method == "GET":
            resp = await client.get(
                target_url, params=request.query_params, headers=headers
            )
        else:
            resp = await client.request(
                request.method, target_url, content=body, headers=headers
            )

        content = await resp.aread()
        if client_facing_model and target_instance.get("backend_type") != "platform":
            content, _ = rewrite_json_model(content, client_facing_model)
        if safeguards_envelope:
            content = attach_safeguard_results_to_json(
                content, safeguards_envelope
            )
        response_headers = _filter_proxy_headers(dict(resp.headers))
        response_headers.pop("content-length", None)
        return Response(
            content=content,
            status_code=resp.status_code,
            headers=response_headers,
            media_type=resp.headers.get("content-type"),
        )
    except httpx.RequestError as exc:
        logger.error(f"Proxy error to port {target_instance['port']}: {exc}")
        raise HTTPException(
            status_code=502, detail="Erro ao conectar na instancia do modelo"
        )


# ---------------------------------------------------------------------------
# Endpoints administrativos do Modo Proxy Inteligente (PRD F10)
# ---------------------------------------------------------------------------

def _known_model_path(path: str) -> bool:
    """Valida primary_model_path: arquivo existente, instância online ou config."""
    if not path:
        return False
    norm = normalize_model_path(path)
    if os.path.exists(norm):
        return True
    instances = process_manager.get_status().get("instances", [])
    if any(
        normalize_model_path(inst.get("model_path") or "") == norm
        for inst in instances
    ):
        return True
    model_configs = config_manager.get_config().get("model_configs", {})
    return any(normalize_model_path(key) == norm for key in model_configs)


def _known_backend_id(backend_id: str) -> bool:
    if not backend_id:
        return False
    if platform_manager.get(backend_id) is not None:
        return True
    if backend_id.startswith("local-card:"):
        card_id = backend_id.split(":", 1)[1]
        if any(
            str(model.get("card_id") or "") == card_id
            for model in _model_catalog_response().get("models", [])
        ):
            return True
    return any(
        inst.get("backend_id") == backend_id
        for inst in _hybrid_status().get("instances", [])
    )


@app.post("/proxy/config")
async def set_proxy_config(
    req: ProxyConfigRequest, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    partial = req.model_dump(exclude_unset=True)
    primary = partial.get("primary_model_path")
    primary_backend_id = partial.get("primary_backend_id")
    if primary and not _known_model_path(primary):
        raise HTTPException(
            status_code=400,
            detail=f"Modelo principal desconhecido: {primary}",
        )
    if primary_backend_id and not _known_backend_id(primary_backend_id):
        raise HTTPException(
            status_code=400,
            detail=f"Backend principal desconhecido: {primary_backend_id}",
        )
    merged = config_manager.update_smart_proxy_settings(partial)
    logger.info(
        "[proxy] config updated enabled=%s primary=%s primary_backend=%s",
        merged["enabled"], merged["primary_model_path"],
        merged.get("primary_backend_id"),
    )
    return {"message": "Configuracao salva", "smart_proxy": merged}


@app.post("/models/proxy")
async def set_model_proxy(
    req: SetModelProxyRequest, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    if not req.model_path and not req.backend_id:
        raise HTTPException(
            status_code=400, detail="Informe model_path ou backend_id"
        )
    settings: Dict[str, Any] = {}
    if req.proxy_eligible is not None:
        settings["proxy_eligible"] = req.proxy_eligible
    if req.vision_enabled is not None:
        settings["vision_enabled"] = req.vision_enabled
    if req.max_parallel_requests is not None:
        settings["max_parallel_requests"] = req.max_parallel_requests
    if req.auto_start is not None:
        settings["auto_start"] = req.auto_start
    if req.default_model is not None:
        if not req.backend_id:
            raise HTTPException(
                status_code=400,
                detail="default_model so e valido para plataformas (backend_id)",
            )
        settings["default_model"] = req.default_model
    if req.fallback_model is not None:
        if not req.backend_id:
            raise HTTPException(
                status_code=400,
                detail="fallback_model so e valido para plataformas (backend_id)",
            )
        settings["fallback_model"] = req.fallback_model
    if not settings:
        raise HTTPException(status_code=400, detail="Nenhuma configuracao informada")
    if req.backend_id:
        config_manager.update_platform_settings(req.backend_id, settings)
    else:
        config_manager.update_model_settings(req.model_path, settings, card_id=_clone_config_id(req.card_id))
    return {"message": "Configuracao salva"}


@app.get("/proxy/status")
async def proxy_status(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    settings = config_manager.get_smart_proxy_settings()
    backends = proxy_router.backends_snapshot()
    opencode_ids = {f"platform:generic-openai:{a.id}" for a in generic_openai_manager.get_accounts() if a.is_opencode_go}
    for backend in backends:
        backend_id = backend.get("config_backend_id") or backend.get("backend_id")
        if backend_id in opencode_ids:
            backend["quota_key"] = backend_id
    metrics = gpu_manager.get_metrics()
    _enrich_backends_gpu_metrics(backends, metrics)
    primary = next((b for b in backends if b["role"] == "primary"), None)
    if primary:
        _enrich_backends_gpu_metrics([primary], metrics)
    sessions = await proxy_router.sessions()
    # Snapshot em memoria (headers de rate-limit + ultimo /oauth/usage).
    # O painel aplica a cada poll (~3s) sem bater de novo na Anthropic.
    try:
        quotas = {
            provider: _quota_for_api(quota)
            for provider, quota in platform_quota_service.cached_snapshot().items()
        }
    except Exception:
        quotas = {}
    return {
        "enabled": settings["enabled"],
        "primary_model_path": settings["primary_model_path"],
        "primary_backend_id": settings.get("primary_backend_id"),
        "exposed_model": primary["model"] if primary else None,
        "primary": primary,
        "backends": backends,
        "sessions_count": len(sessions),
        "ttl_minutes": settings["ttl_minutes"],
        "max_wait_seconds": settings["max_wait_seconds"],
        "quotas": quotas,
    }


@app.get("/proxy/backends")
async def proxy_backends(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    backends = proxy_router.backends_snapshot()
    metrics = gpu_manager.get_metrics()
    _enrich_backends_gpu_metrics(backends, metrics)
    return backends


@app.post("/proxy/backends/{port}/enable")
async def proxy_backend_enable(
    port: int, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    proxy_router.set_backend_enabled(port, True)
    return {"message": "Backend habilitado", "state": "online"}


@app.post("/proxy/backends/{port}/disable")
async def proxy_backend_disable(
    port: int, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    proxy_router.set_backend_enabled(port, False)
    return {"message": "Backend desabilitado", "state": "disabled"}


def _session_view(session, backends_by_port: Dict[int, Dict[str, Any]]) -> dict:
    backend = backends_by_port.get(session.backend_port, {})
    backend_type = getattr(session, "backend_type", None) or backend.get("backend_type")
    internal_model = session.internal_model
    if backend_type == "platform" and internal_model:
        internal_model = resolve_platform_listing_model(internal_model)
    return {
        "affinity_key": session.affinity_key,
        "backend_port": session.backend_port,
        "external_model": session.external_model,
        "internal_model": internal_model,
        "backend_id": getattr(session, "backend_id", None) or backend.get("backend_id"),
        "backend_type": getattr(session, "backend_type", None) or backend.get("backend_type"),
        "provider": getattr(session, "provider", None) or backend.get("provider"),
        "detected_tag": session.detected_tag,
        "created_at": session.created_at,
        "last_used_at": session.last_used_at,
        "request_count": session.request_count,
        "tokens_processed": session.tokens_processed,
        "gpu": backend.get("gpu"),
        "backend_state": backend.get("state", "offline"),
    }


@app.get("/proxy/sessions")
async def proxy_sessions(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    backends_by_port = {b["port"]: b for b in proxy_router.backends_snapshot()}
    sessions = await proxy_router.sessions()
    return [_session_view(s, backends_by_port) for s in sessions]


@app.delete("/proxy/sessions")
async def proxy_sessions_clear(authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    removed = await proxy_router.clear_sessions()
    logger.info("[proxy] admin cleared %d sticky session(s)", removed)
    return {"removed": removed}


@app.delete("/proxy/sessions/{affinity_key:path}")
async def proxy_session_delete(
    affinity_key: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    removed = await proxy_router.clear_sessions(affinity_key)
    if not removed:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")
    return {"removed": removed}


@app.post("/proxy/sessions/{affinity_key:path}/reassign")
async def proxy_session_reassign(
    affinity_key: str, authenticated: bool = Depends(require_auth)
):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        decision = await proxy_router.reassign(affinity_key)
    except ProxyError as exc:
        return JSONResponse(exc.payload(), status_code=exc.status_code)
    if decision is None:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")
    return decision


@app.post("/proxy/resolve")
async def proxy_resolve(request: Request, authenticated: bool = Depends(require_auth)):
    if not authenticated:
        raise HTTPException(status_code=401)
    try:
        data = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Corpo JSON invalido")
    settings = config_manager.get_smart_proxy_settings()
    if not settings.get("enabled"):
        return {"proxy_enabled": False}
    try:
        decision = await proxy_router.resolve(
            headers=request.headers,
            body=data,
            client_ip=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent", ""),
            dry_run=True,
        )
    except ProxyError as exc:
        return JSONResponse(exc.payload(), status_code=exc.status_code)

    opt_preview = None
    if settings.get("context_optimizer", {}).get("enabled", True) and isinstance(data, dict) and ("messages" in data or "model" in data):
        try:
            preview_opt = ContextOptimizer(config_manager=config_manager, audit_recorder=None)
            decision_inst = next((b for b in proxy_router.backends_snapshot() if b["port"] == decision.backend_port), {})
            res = await preview_opt.optimize(
                payload=data,
                backend_info=decision_inst,
                stage_limit="moderate",
                cost_optimization=True,
            )
            opt_preview = {
                "strategy": res.audit.strategy,
                "original_cost": res.audit.original_cost,
                "optimized_cost": res.audit.optimized_cost,
                "savings_tokens": res.audit.savings_tokens,
                "transformations_applied": res.audit.transformations_applied,
                "duration_ms": res.audit.duration_ms,
            }
        except Exception:
            pass

    response_payload = {
        "proxy_enabled": True,
        "external_model": decision.external_model,
        "detected_tag": decision.detected_tag,
        "affinity_key": decision.affinity_key,
        "selected_backend": decision.backend_port,
        "backend_id": decision.backend_id,
        "backend_type": decision.backend_type,
        "provider": decision.provider,
        "internal_model": decision.internal_model,
        "gpu": decision.gpu,
        "reason": decision.reason,
        "sticky_hit": decision.sticky_hit,
    }
    if opt_preview:
        response_payload["optimization_preview"] = opt_preview
    return response_payload


@app.get("/proxy/context-optimizer/audit")
async def proxy_context_optimizer_audit(
    page: int = 1,
    per_page: int = 50,
    strategy: Optional[str] = None,
    authenticated: bool = Depends(require_auth),
):
    if not authenticated:
        raise HTTPException(status_code=401)
    return context_optimizer.query_audit_logs(
        page=page, per_page=per_page, strategy_filter=strategy
    )


def _resolved_mmproj_path(model: dict, model_cfg: dict) -> Optional[str]:
    candidates = model.get("mmproj_candidates") or []
    if not candidates:
        return None
    saved = model_cfg.get("mmproj_path")
    # Preserve both the current explicit flag and the legacy UI sentinel.
    if model_cfg.get("mmproj_disabled") or saved == "__no_vision__":
        return None
    if saved and saved in candidates:
        return saved
    return candidates[0]


def _build_model_vision_controls(model: dict, model_js: str, model_cfg: dict) -> str:
    candidates = model.get("mmproj_candidates") or []
    vision_enabled = model_cfg.get("vision_enabled", True) is not False
    safe_js = _escape_js_attr(model_js)
    vision_checkbox = (
        '<label class="flex items-center gap-1 cursor-pointer shrink-0" '
        'onclick="event.stopPropagation()" title="Permitir visão neste modelo local">'
        '<span class="text-ui-label font-black text-slate-600 uppercase">Vision</span>'
        f'<input type="checkbox" class="model-vision-checkbox w-3 h-3 bg-slate-900 '
        f'border-slate-700 rounded text-cyan-600" {"checked" if vision_enabled else ""} '
        f'onclick="setLocalVisionEnabled(this, \'{safe_js}\')"></label>'
    )
    import_btn = (
        f'<button type="button" onclick="event.stopPropagation(); '
        f"openVisionImportModal('{model_js}')\" "
        'class="vision-import-btn w-8 h-8 flex items-center justify-center rounded '
        'bg-slate-800/50 text-slate-500 hover:text-violet-400 hover:bg-violet-500/20 '
        'transition-all" title="Importar projetor de visão" '
        'aria-label="Importar projetor de visão">'
        '<i class="fas fa-eye text-ui-label"></i></button>'
    )

    if not candidates:
        return vision_checkbox + import_btn
    selected = _resolved_mmproj_path(model, model_cfg)
    options = '<option value="__no_vision__"{}>Sem visão</option>'.format(
        " selected" if selected is None else ""
    )
    for candidate in candidates:
        name = html.escape(os.path.basename(candidate))
        value = html.escape(candidate, quote=True)
        selected_attr = " selected" if candidate == selected else ""
        options += (
            f'<option value="{value}" class="bg-slate-900"{selected_attr}>'
            f"{name}</option>"
        )
    hidden_attr = " hidden" if not vision_enabled else ""
    return (
        f"{vision_checkbox}{import_btn}"
        f'<span class="model-mmproj-control{hidden_attr}">'
        f'<select data-mmproj-for="{html.escape(model_js, quote=True)}" '
        'class="model-mmproj-select bg-slate-900 border border-slate-700 text-slate-300 '
        'rounded-lg px-2 py-1 text-ui-label font-bold focus:ring-2 focus:ring-violet-500/50 '
        'outline-none transition-all cursor-pointer min-w-[7rem] max-w-[11rem]" '
        f'onmousedown="event.stopPropagation()" onpointerdown="event.stopPropagation()" '
        f'onclick="event.stopPropagation()" '
        f'onchange="onMmprojChange(\'{safe_js}\', this)" '
        'title="Projetor de visão para este modelo" '
        'aria-label="Projetor de visão para este modelo">'
        f"{options}</select></span>"
    )


def _build_model_mtp_controls(model: dict, model_js: str, model_cfg: dict) -> str:
    candidates = model.get("mtp_candidates") or []
    import_btn = (
        f'<button type="button" onclick="event.stopPropagation(); openMtpImportModal(\'{model_js}\')" '
        'class="mtp-import-btn w-8 h-8 flex items-center justify-center rounded '
        'bg-slate-800/50 text-slate-500 hover:text-amber-400 hover:bg-amber-500/20 transition-all" '
        'title="Importar draft MTP ou DFlash" aria-label="Importar draft MTP ou DFlash">'
        '<i class="fas fa-bolt text-ui-label"></i></button>'
    )
    if not candidates:
        return import_btn
    saved = model_cfg.get("mtp_model_path")
    selected = saved if saved in candidates else candidates[0]
    options = '<option value="">Sem draft externo</option>'
    for candidate in candidates:
        name = html.escape(os.path.basename(candidate))
        value = html.escape(candidate, quote=True)
        selected_attr = " selected" if candidate == selected else ""
        options += f'<option value="{value}"{selected_attr}>{name}</option>'
    safe_js = _escape_js_attr(model_js)
    return (
        f"{import_btn}"
        f'<select data-mtp-for="{html.escape(model_js, quote=True)}" '
        'class="model-mtp-select bg-slate-900 border border-slate-700 text-slate-300 '
        'rounded-lg px-2 py-1 text-ui-label font-bold max-w-[11rem]" '
        'onmousedown="event.stopPropagation()" onclick="event.stopPropagation()" '
        f'onchange="onMtpModelChange(\'{safe_js}\', this)" '
        'title="Draft MTP ou DFlash deste modelo" aria-label="Draft MTP ou DFlash deste modelo">'
        f"{options}</select>"
    )


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    is_authenticated = auth_manager.check_auth_cookie(request)
    
    # Pre-render rows for the template (they will be cloned per tab)
    gpus = await asyncio.to_thread(gpu_manager.detect_gpus)
    gpu_rows = ""
    for g in gpus:
        idx = g["index"]
        name = g["name"]
        vram = g["vram"]
        gpu_rows += f"""
            <tr class="gpu-row group/row" data-index="{idx}">
                <td class="px-6 py-4 text-center">
                    <input type="checkbox" checked class="gpu-checkbox w-5 h-5 bg-slate-900 border-slate-700 rounded text-blue-600 cursor-pointer">
                </td>
                <td class="px-4 py-4 text-center">
                    <input type="radio" name="main-gpu-[TABID]" class="gpu-main-radio w-5 h-5 bg-slate-900 border-slate-700 text-blue-600 cursor-pointer" { 'checked' if idx == 0 else '' }>
                </td>
                <td class="px-4 py-4">
                    <div class="flex flex-col">
                        <span class="text-ui-body-sm font-black text-white uppercase tracking-tight">{name}</span>
                        <span class="text-ui-label text-slate-400 font-mono uppercase tracking-tighter">ID: {idx} · {vram} MB VRAM</span>
                    </div>
                </td>
                <td class="px-4 py-4">
                    <div class="flex items-center gap-5">
                        <div class="relative flex items-center group/input shrink-0 cfg-field group/tip">
                            {_cfg_tip("Peso percentual desta GPU no tensor-split. Pin (📌) trava o valor durante o auto-balance manual.")}
                            <input type="number" class="gpu-weight w-20 bg-slate-900 border border-slate-700 text-slate-300 rounded-lg px-2 py-1.5 text-xs font-bold focus:ring-2 focus:ring-blue-500/50 outline-none transition-all pr-6"
                                   value="{100 if idx == 0 else 0}" min="0" max="100">
                            <span class="absolute right-2 text-ui-label font-black text-slate-600">%</span>
                            <label class="ml-3 flex items-center gap-2 cursor-pointer" title="Travar valor no auto-balance">
                                <input type="checkbox" class="gpu-pin hidden">
                                <i class="fas fa-thumbtack text-ui-body-sm text-slate-700 hover:text-blue-500 transition-colors pin-icon"></i>
                            </label>
                        </div>
                        <div class="flex-1 min-w-[100px]">
                            <div class="flex justify-between items-end mb-1">
                                <span class="text-ui-label font-black text-slate-500 uppercase tracking-widest">VRAM</span>
                                <span class="gpu-vram-text text-ui-label font-mono text-blue-400">0 / {vram} MB</span>
                            </div>
                            <div class="w-full h-2 bg-slate-800 rounded-full overflow-hidden">
                                <div class="gpu-vram-bar h-full bg-cyan-500 transition-all duration-1000" style="width: 0%"></div>
                            </div>
                        </div>
                    </div>
                </td>
            </tr>"""

    cpu_checked = "checked" if not gpus else ""
    cpu_weight_val = "100" if not gpus else "0"
    cpu_rows = f"""
        <tr class="cpu-row group/row">
            <td class="px-6 py-4 text-center">
                <input type="checkbox" {cpu_checked} class="cpu-checkbox w-5 h-5 bg-slate-900 border-slate-700 rounded text-emerald-600 cursor-pointer">
            </td>
            <td class="px-4 py-4 text-center opacity-20 pointer-events-none">
                <input type="radio" disabled class="w-4 h-4">
            </td>
            <td class="px-4 py-4">
                <div class="flex flex-col">
                    <span class="text-ui-body-sm font-black text-white uppercase tracking-tight">System RAM / CPU Offload</span>
                    <span class="text-ui-label text-slate-400 font-mono uppercase tracking-tighter">Latencia superior a VRAM</span>
                </div>
            </td>
            <td class="px-4 py-4">
                <div class="relative flex items-center group/input cfg-field group/tip">
                    {_cfg_tip("Offload para RAM/CPU quando a VRAM não comporta o modelo. Mais lento que GPU; o auto-balance usa como último recurso se habilitado.")}
                    <input type="number" class="cpu-weight w-20 bg-slate-900 border border-slate-700 text-slate-300 rounded-lg px-2 py-1.5 text-xs font-bold focus:ring-2 focus:ring-emerald-500/50 outline-none transition-all pr-6" 
                           value="{cpu_weight_val}" min="0" max="100">
                    <span class="absolute right-2 text-ui-label font-black text-slate-600">%</span>
                    <label class="ml-3 flex items-center gap-2 cursor-pointer" title="Travar valor no auto-balance">
                        <input type="checkbox" class="cpu-pin hidden">
                        <i class="fas fa-thumbtack text-ui-body-sm text-slate-700 hover:text-emerald-500 transition-colors pin-icon"></i>
                    </label>
                </div>
            </td>
        </tr>"""

    status = process_manager.get_status()
    scan_result = model_scanner.scan()
    models = scan_result.get("models", [])
    default_model = config_manager.get_config().get("default_model")
    default_models = config_manager.get_config().get("default_models", [])
    model_configs = config_manager.get_config().get("model_configs", {})

    smart_proxy_cfg = config_manager.get_smart_proxy_settings()
    if not isinstance(smart_proxy_cfg, dict):
        smart_proxy_cfg = {}
    proxy_primary_path = smart_proxy_cfg.get("primary_model_path")
    proxy_enabled = bool(smart_proxy_cfg.get("enabled") is True)

    model_items = ""
    for m in models:
        m_path = m["path"]
        m_name = m["name"]
        m_dir = m["dir"]
        m_js = m_path.replace("\\", "/")
        m_cfg = model_configs.get(m_js, {})
        stable_id = hashlib.md5(m_js.encode("utf-8")).hexdigest()[:12]
        m_js_js = _escape_js_attr(m_js)
        
        is_default = "checked" if (m_path in default_models or m_path == default_model) else ""
        has_config = "text-blue-400" if m_cfg and not m_cfg.get("hardware_incapable") else "text-slate-100"
        
        is_proxy_primary = (
            "checked"
            if proxy_primary_path
            and normalize_model_path(m_path) == proxy_primary_path
            else ""
        )
        is_proxy_eligible = (
            "checked" if m_cfg.get("proxy_eligible", True) else ""
        )
        proxy_max_parallel = m_cfg.get("max_parallel_requests") or 1

        hardware_incapable = bool(m_cfg.get("hardware_incapable"))
        incapable_badge = '<span class="shrink-0 text-ui-label font-black uppercase tracking-wider text-red-400 bg-red-500/15 px-2 py-0.5 rounded-lg border border-red-500/30 ml-2">Incapaz</span>' if hardware_incapable else ''
        incapable_row_class = 'border-red-500/40 bg-red-950/20' if hardware_incapable else ''
        incapable_attr = 'true' if hardware_incapable else 'false'

        vision_controls = _build_model_vision_controls(m, m_js_js, m_cfg)
        mtp_controls = _build_model_mtp_controls(m, m_js_js, m_cfg)

        model_items += f"""
        <div id="lib-{stable_id}" class="model-item-container group flex flex-col gap-3 p-3 mb-2 bg-slate-800/40 rounded-xl hover:bg-slate-700/60 transition-all border border-slate-700/50 hover:border-blue-500/50 shadow-sm {incapable_row_class}" data-path="{html.escape(m_js, quote=True)}" data-hardware-incapable="{incapable_attr}">
            <div class="w-full cursor-pointer" title="Clique para abrir · Ctrl+clique para nova aba" onclick="selectModelFromEvent(event, '{m_js_js}', '{stable_id}')" onauxclick="selectModelFromEvent(event, '{m_js_js}', '{stable_id}')">
                <div class="flex items-start justify-between">
                    <div class="flex items-center gap-2 overflow-hidden">
                        <i class="fas fa-cube text-blue-400 text-ui-body-sm shrink-0"></i>
                        <p class="model-name text-ui-body font-bold {has_config} truncate">{html.escape(m_name)}</p>
                    </div>
                    {incapable_badge}
                </div>
                <p class="text-ui-label text-slate-400 truncate font-mono mt-1 uppercase opacity-80">{html.escape(m_dir)}</p>
            </div>
            <div class="flex items-center justify-between gap-2 mt-1">
                <div class="flex items-center gap-1 flex-wrap">
                    <button onclick="event.stopPropagation(); renameModel('{m_js_js}')" title="Renomear modelo" aria-label="Renomear modelo" class="rename-btn w-8 h-8 flex items-center justify-center rounded bg-slate-800 text-slate-500 hover:text-blue-400 transition-all"><i class="fas fa-edit text-ui-label"></i></button>
                    <button onclick="event.stopPropagation(); deleteModel('{m_js_js}')" title="Excluir modelo" aria-label="Excluir modelo" class="w-8 h-8 flex items-center justify-center rounded bg-slate-800 text-slate-500 hover:text-red-400 transition-all"><i class="fas fa-trash-alt text-ui-label"></i></button>
                    {vision_controls}
                    {mtp_controls}
                </div>
                <div class="flex items-center gap-2">
                    <span class="text-ui-label font-black text-slate-600 uppercase">Padrão</span>
                    <input type="checkbox" class="w-3.5 h-3.5 bg-slate-900 border-slate-700 rounded text-blue-600 cursor-pointer" {is_default} onclick="event.stopPropagation(); setDefaultModel(this, '{m_js_js}')">
                </div>
            </div>
            <div class="proxy-model-controls flex flex-wrap items-center gap-x-3 gap-y-1.5 pt-2 border-t border-slate-800/40 min-w-0">
                <label class="flex items-center gap-1 cursor-pointer shrink-0" title="Modelo principal exposto pela API no Modo Proxy Inteligente (apenas um por vez)">
                    <span class="text-ui-label font-black text-violet-400/80 uppercase">Principal</span>
                    <input type="checkbox" class="proxy-primary-checkbox w-3 h-3 bg-slate-900 border-slate-700 rounded text-violet-600 cursor-pointer" data-path="{html.escape(m_js, quote=True)}" {is_proxy_primary} onclick="event.stopPropagation(); setProxyPrimary(this, '{m_js_js}')">
                </label>
                <label class="flex items-center gap-1 cursor-pointer shrink-0" title="Usar como backend secundário no proxy inteligente">
                    <span class="text-ui-label font-black text-slate-600 uppercase">Proxy</span>
                    <input type="checkbox" class="proxy-eligible-checkbox w-3 h-3 bg-slate-900 border-slate-700 rounded text-violet-600 cursor-pointer" {is_proxy_eligible} onclick="event.stopPropagation(); setProxyEligible(this, '{m_js_js}')">
                </label>
                <label class="flex items-center gap-1 shrink-0 ml-auto" title="Capacidade paralela inicial; cresce automaticamente sob pressão">
                    <span class="text-ui-label font-black text-slate-600 uppercase">Paralelo</span>
                    <input type="number" min="1" max="16" value="{proxy_max_parallel}" class="proxy-max-parallel w-9 px-0.5 py-0.5 bg-slate-900 border border-slate-700 rounded text-ui-label text-slate-300 text-center outline-none" onclick="event.stopPropagation()" onchange="setProxyMaxParallel(this, '{m_js_js}')">
                </label>
            </div>
        </div>"""

    # Presets for selects
    ctx_opts = ""
    for val in CONTEXT_PRESET_VALUES:
        if isinstance(val, int):
            label = f"{val // 1048576}M" if val >= 1048576 else f"{val // 1024}K"
        else:
            label = "Personalizado"
        val_attr = val if isinstance(val, int) else "custom"
        selected = 'selected' if val == 65536 else ''
        ctx_opts += f'<option value="{val_attr}" class="bg-slate-900" {selected}>{label}</option>'

    batch_opts = ""
    for val in BATCH_SIZE_PRESETS:
        selected = "selected" if val == DEFAULT_BATCH_SIZE else ""
        batch_opts += f'<option value="{val}" class="bg-slate-900" {selected}>{val}</option>'

    cache_type_k_opts = ""
    for val in CACHE_TYPE_PRESETS:
        selected = "selected" if val == DEFAULT_CACHE_TYPE else ""
        cache_type_k_opts += f'<option value="{val}" class="bg-slate-900" {selected}>{val}</option>'

    cache_type_v_opts = cache_type_k_opts

    ubatch_opts = ""
    for val in [32, 64, 128, 256, 512, 1024, 2048, 4096]:
        selected = "selected" if val == 2048 else ""
        ubatch_opts += f'<option value="{val}" class="bg-slate-900" {selected}>{val}</option>'

    # Só expõe o token da API no HTML quando há sessão válida; GET / é público
    # (serve a tela de login) e não deve vazar o segredo para anônimos.
    api_token = token_manager.get_or_create() if is_authenticated else ""
    local_ip = get_local_ip()

    return HTMLResponse(_build_html(
        gpu_rows=gpu_rows,
        cpu_rows=cpu_rows,
        model_items=model_items,
        ctx_opts=ctx_opts,
        batch_opts=batch_opts,
        ubatch_opts=ubatch_opts,
        cache_type_k_opts=cache_type_k_opts,
        cache_type_v_opts=cache_type_v_opts,
        default_model=default_model,
        local_ip=local_ip,
        api_token=api_token,
        is_authenticated=is_authenticated,
        context_preset_values=CONTEXT_PRESET_VALUES,
        default_context_size=DEFAULT_CONTEXT_SIZE,
        context_k_multiplier=CONTEXT_K_MULTIPLIER,
        default_parallel_slots=DEFAULT_PARALLEL_SLOTS,
        default_batch_size=DEFAULT_BATCH_SIZE,
        default_cache_type=DEFAULT_CACHE_TYPE,
        default_mtp_draft_tokens=DEFAULT_MTP_DRAFT_TOKENS,
        proxy_enabled=proxy_enabled,
    ))


def _build_html(
    gpu_rows: str,
    cpu_rows: str,
    model_items: str,
    ctx_opts: str,
    batch_opts: str,
    ubatch_opts: str,
    cache_type_k_opts: str,
    cache_type_v_opts: str,
    default_model: Optional[str],
    local_ip: str,
    api_token: str,
    is_authenticated: bool,
    context_preset_values: list,
    default_context_size: int,
    context_k_multiplier: int,
    default_parallel_slots: int,
    default_batch_size: int,
    default_cache_type: str,
    default_mtp_draft_tokens: int,
    proxy_enabled: bool = False,
) -> str:
    """Build the full HTML template."""

    proxy_enabled_attr = "checked" if proxy_enabled else ""
    login_overlay_style = "none" if is_authenticated else "flex"
    shell_style = "flex" if is_authenticated else "none"
    login_overlay = f"""
        <div id="login-overlay" class="fixed inset-0 z-50 flex items-center justify-center pointer-events-auto bg-slate-950/95 backdrop-blur-sm" style="display: {login_overlay_style};">
            <div class="glass p-8 md:p-10 rounded-3xl border border-slate-700/50 w-full max-w-md mx-4 shadow-2xl">
                <div class="flex flex-col items-center mb-8">
                    <div class="bg-blue-600 p-4 rounded-2xl shadow-xl shadow-blue-500/20 mb-4">
                        <i class="fas fa-brain text-white text-2xl"></i>
                    </div>
                    <h2 class="text-xl font-bold text-white">Automanager Llama.cpp</h2>
                    <p class="text-xs text-slate-500 mt-1 uppercase tracking-widest font-black">Sistema de Controle Neural</p>
                </div>
                <form id="login-form" onsubmit="handleLogin(event)">
                    <div class="mb-4">
                        <label class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest pl-1">Usuario</label>
                        <input type="text" id="login-username" value="admin" class="w-full mt-2 px-4 py-3 bg-slate-900 border border-slate-700 rounded-xl text-sm text-slate-200 focus:ring-2 focus:ring-blue-500/50 outline-none transition-all" required>
                    </div>
                    <div class="mb-6">
                        <label class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest pl-1">Senha</label>
                        <input type="password" id="login-password" class="w-full mt-2 px-4 py-3 bg-slate-900 border border-slate-700 rounded-xl text-sm text-slate-200 focus:ring-2 focus:ring-blue-500/50 outline-none transition-all" required>
                    </div>
                    <button type="submit" class="w-full py-4 bg-blue-600 hover:bg-blue-500 text-white text-sm font-black rounded-xl transition-all uppercase tracking-widest shadow-xl active:scale-95">
                        AUTENTICAR
                    </button>
                    <p id="login-error" class="text-red-500 text-ui-body-sm mt-4 text-center font-bold uppercase hidden"></p>
                </form>
            </div>
        </div>"""

    vision_import_modal = """
        <div id="vision-import-modal" class="fixed inset-0 z-50 hidden items-center justify-center p-4" role="dialog" aria-modal="true">
            <div class="absolute inset-0 bg-slate-950/70 backdrop-blur-sm" onclick="closeVisionImportModal()"></div>
            <div class="relative glass w-full max-w-lg rounded-3xl border border-violet-500/30 shadow-2xl overflow-hidden">
                <div class="p-6 md:p-8 border-b border-slate-800/60 bg-slate-900/40">
                    <h2 class="text-lg font-bold text-white">Importar Projetor de Visão</h2>
                    <p class="text-xs text-slate-500 mt-1">Vincule um arquivo mmproj ao modelo selecionado</p>
                </div>
                <form id="vision-import-form" class="p-6 md:p-8 space-y-4" onsubmit="submitVisionImport(event)">
                    <input type="hidden" id="vision-import-model-path" value="">
                    <div>
                        <label class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest pl-1">URL mmproj</label>
                        <input type="url" id="vision-import-url" required placeholder="https://..." class="w-full mt-2 px-4 py-3 bg-slate-900 border border-slate-700 rounded-xl text-sm text-slate-200 outline-none focus:ring-2 focus:ring-violet-500/50">
                    </div>
                    <button type="submit" class="w-full py-3 bg-violet-600 hover:bg-violet-500 text-white text-xs font-black rounded-xl transition-all uppercase">BAIXAR E VINCULAR</button>
                </form>
            </div>
        </div>"""

    mtp_import_modal = """
        <div id="mtp-import-modal" class="fixed inset-0 z-50 hidden items-center justify-center p-4" role="dialog" aria-modal="true">
            <div class="absolute inset-0 bg-slate-950/70 backdrop-blur-sm" onclick="closeMtpImportModal()"></div>
            <div class="relative glass w-full max-w-lg rounded-3xl border border-amber-500/30 shadow-2xl overflow-hidden">
                <div class="p-6 md:p-8 border-b border-slate-800/60 bg-slate-900/40">
                    <h2 class="text-lg font-bold text-white">Importar Draft MTP/DFlash</h2>
                    <p class="text-xs text-slate-500 mt-1">Baixe e vincule um GGUF de draft compatível somente ao modelo selecionado</p>
                </div>
                <form id="mtp-import-form" class="p-6 md:p-8 space-y-4" onsubmit="submitMtpImport(event)">
                    <input type="hidden" id="mtp-import-model-path" value="">
                    <div>
                        <label class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest pl-1">URL do GGUF de draft</label>
                        <input type="url" id="mtp-import-url" required placeholder="https://.../dflash-modelo-Q4_K_M.gguf" class="w-full mt-2 px-4 py-3 bg-slate-900 border border-slate-700 rounded-xl text-sm text-slate-200 outline-none focus:ring-2 focus:ring-amber-500/50">
                    </div>
                    <button type="submit" class="w-full py-3 bg-amber-600 hover:bg-amber-500 text-white text-xs font-black rounded-xl transition-all uppercase">BAIXAR E VINCULAR</button>
                </form>
            </div>
        </div>"""

    version_update_modal = """
        <div id="version-update-modal" class="fixed inset-0 z-50 hidden items-center justify-center p-4" role="dialog" aria-modal="true">
            <div id="version-update-backdrop" class="absolute inset-0 bg-slate-950/70 backdrop-blur-sm"></div>
            <div class="relative glass w-full max-w-2xl max-h-[80vh] flex flex-col rounded-3xl border border-blue-500/30 shadow-2xl overflow-hidden">
                <div class="p-6 md:p-8 border-b border-slate-800/60 bg-slate-900/40">
                    <h2 class="text-xl font-bold text-white">Atualização Disponível</h2>
                    <p class="text-xs text-slate-400 mt-2">Novas melhorias e correções prontas para instalação</p>
                </div>
                <div id="version-commits-list" class="custom-scroll flex-1 overflow-y-auto p-6 md:p-8 space-y-4 font-mono text-xs"></div>
                <div class="p-6 md:p-8 border-t border-slate-800/60 bg-slate-900/40">
                    <button onclick="dismissVersionModal()" class="w-full py-3 bg-blue-600 hover:bg-blue-500 text-white text-xs font-black rounded-xl uppercase">ENTENDI</button>
                </div>
            </div>
        </div>"""


    generic_openai_auth_modal = """
        <div id="generic-openai-auth-modal" class="fixed inset-0 z-50 hidden items-center justify-center p-3 sm:p-4 overflow-y-auto" role="dialog" aria-modal="true">
            <div class="absolute inset-0 bg-slate-950/70 backdrop-blur-sm" onclick="closeGenericOpenAIAuthModal()"></div>
            <div class="relative glass w-full max-w-xl max-h-[min(90vh,720px)] flex flex-col rounded-2xl sm:rounded-3xl border border-amber-500/30 shadow-2xl overflow-hidden my-auto">
                <div class="shrink-0 p-4 sm:p-6 border-b border-slate-800/60 bg-slate-900/40">
                    <h2 id="generic-openai-auth-title" class="text-base sm:text-lg font-bold text-white">Plataformas Genéricas</h2>
                    <p class="text-xs text-slate-500 mt-1">Gerencie contas para plataformas compatíveis com OpenAI ou Anthropic</p>
                </div>
                <div class="flex-1 min-h-0 overflow-y-auto custom-scroll p-4 sm:p-6 space-y-4">
                    <!-- List of accounts -->
                    <div id="generic-openai-accounts-list" class="space-y-2">
                        <!-- Populated dynamically via JS -->
                    </div>

                    <!-- Add / Edit Form -->
                    <div id="generic-openai-form-container" class="mt-4 pt-4 border-t border-slate-700/50 hidden">
                        <h3 id="generic-openai-form-title" class="text-sm font-bold text-white mb-3">Adicionar Nova Conta</h3>
                        <form id="generic-openai-form" onsubmit="saveGenericOpenAIAccount(event)" class="space-y-3">
                            <input type="hidden" id="generic-openai-id" value="">

                            <div>
                                <label for="generic-openai-name" class="block text-xs font-bold text-slate-400 uppercase tracking-wider mb-1">Nome</label>
                                <input type="text" id="generic-openai-name" required placeholder="Ex: Minha API Local" class="w-full px-3 py-2 bg-slate-900/80 border border-slate-700 rounded-lg text-sm text-white focus:outline-none focus:border-amber-500/50 focus:ring-1 focus:ring-amber-500/50 placeholder-slate-600 transition-colors">
                            </div>

                            <div>
                                <label for="generic-openai-apitype" class="block text-xs font-bold text-slate-400 uppercase tracking-wider mb-1">Padrão da API</label>
                                <select id="generic-openai-apitype" onchange="onGenericAPITypeChange()" class="w-full px-3 py-2 bg-slate-900/80 border border-slate-700 rounded-lg text-sm text-white focus:outline-none focus:border-amber-500/50 focus:ring-1 focus:ring-amber-500/50 transition-colors">
                                    <option value="openai">OpenAI (v1/chat/completions)</option>
                                    <option value="anthropic">Anthropic (v1/messages)</option>
                                </select>
                            </div>

                            <div>
                                <label for="generic-openai-baseurl" class="block text-xs font-bold text-slate-400 uppercase tracking-wider mb-1">URL Base</label>
                                <input type="url" id="generic-openai-baseurl" placeholder="https://api.openai.com/v1" class="w-full px-3 py-2 bg-slate-900/80 border border-slate-700 rounded-lg text-sm text-white focus:outline-none focus:border-amber-500/50 focus:ring-1 focus:ring-amber-500/50 placeholder-slate-600 transition-colors">
                                <p id="generic-openai-baseurl-hint" class="text-[10px] text-slate-500 mt-1">Vazio para usar o padrão da OpenAI.</p>
                            </div>

                            <div>
                                <label for="generic-openai-apikey" class="block text-xs font-bold text-slate-400 uppercase tracking-wider mb-1">API Key</label>
                                <input type="password" id="generic-openai-apikey" placeholder="sk-..." class="w-full px-3 py-2 bg-slate-900/80 border border-slate-700 rounded-lg text-sm text-white focus:outline-none focus:border-amber-500/50 focus:ring-1 focus:ring-amber-500/50 placeholder-slate-600 transition-colors">
                                <p id="generic-openai-apikey-hint" class="text-[10px] text-slate-500 mt-1 hidden">Deixe em branco para manter a chave existente.</p>
                            </div>

                            <div class="flex justify-end gap-2 pt-2">
                                <button type="button" onclick="cancelGenericOpenAIForm()" class="px-3 py-1.5 rounded-lg border border-slate-700 hover:bg-slate-800 text-xs text-slate-300 font-medium transition-colors">Cancelar</button>
                                <button type="submit" class="px-3 py-1.5 rounded-lg bg-amber-600/20 hover:bg-amber-600/30 border border-amber-500/30 text-xs text-amber-300 font-bold transition-colors">Salvar Conta</button>
                            </div>
                        </form>
                    </div>

                    <div id="generic-openai-add-btn-container" class="mt-2 text-center">
                        <button type="button" onclick="showGenericOpenAIForm()" class="px-4 py-2 rounded-lg border border-dashed border-amber-500/40 text-amber-400 hover:bg-amber-500/10 text-xs font-bold uppercase tracking-wider transition-colors w-full">
                            <i class="fas fa-plus mr-1"></i> Adicionar Nova Conta
                        </button>
                    </div>
                </div>
                <div class="shrink-0 p-4 sm:p-6 border-t border-slate-800/60 bg-slate-900/40 flex">
                    <button type="button" onclick="closeGenericOpenAIAuthModal()" class="flex-1 py-2.5 sm:py-3 bg-slate-800 hover:bg-slate-700 text-white text-xs font-black rounded-xl uppercase transition-colors">Fechar</button>
                </div>
            </div>
        </div>"""

    cliproxy_auth_modal = """
        <div id="cliproxy-auth-modal" class="fixed inset-0 z-50 hidden items-center justify-center p-3 sm:p-4 overflow-y-auto" role="dialog" aria-modal="true">
            <div class="absolute inset-0 bg-slate-950/70 backdrop-blur-sm" onclick="closeCliproxyAuthModal()"></div>
            <div class="relative glass w-full max-w-2xl sm:max-w-3xl max-h-[min(94vh,860px)] flex flex-col rounded-2xl sm:rounded-3xl border border-amber-500/30 shadow-2xl overflow-hidden my-auto">
                <div class="shrink-0 p-4 sm:p-5 border-b border-slate-800/60 bg-slate-900/40 flex items-center justify-between">
                    <div>
                        <h2 id="cliproxy-auth-title" class="text-base sm:text-lg font-bold text-white flex items-center gap-2">
                            <i class="fas fa-key text-amber-400"></i> Autenticar plataforma
                        </h2>
                        <p id="cliproxy-auth-subtitle" class="text-xs text-slate-500 mt-0.5">Autenticação 100% interna no AutoManager</p>
                    </div>
                    <div class="flex items-center gap-1.5">
                        <button type="button" id="cliproxy-tab-interactive-btn" onclick="toggleCliproxyManualImport(false)" class="px-2.5 py-1 rounded-lg text-xs font-semibold bg-amber-500/20 text-amber-300 border border-amber-500/30 transition-all">
                            <i class="fas fa-desktop mr-1"></i> Interativo
                        </button>
                        <button type="button" id="cliproxy-tab-import-btn" onclick="toggleCliproxyManualImport(true)" class="px-2.5 py-1 rounded-lg text-xs font-semibold text-slate-400 hover:text-white hover:bg-slate-800 transition-all">
                            <i class="fas fa-file-code mr-1"></i> Importar JSON
                        </button>
                    </div>
                </div>
                <div class="flex-1 min-h-0 overflow-y-auto custom-scroll p-4 sm:p-6 space-y-4">
                    <!-- Contas Conectadas -->
                    <div id="cliproxy-auth-accounts-container" class="space-y-2 hidden">
                        <div class="flex items-center justify-between">
                            <span class="text-xs font-bold text-slate-400 uppercase tracking-wider">Contas Conectadas</span>
                        </div>
                        <div id="cliproxy-auth-accounts-list" class="space-y-2"></div>
                    </div>

                    <div id="cliproxy-auth-start-btn-container" class="hidden text-center pt-1">
                        <button type="button" onclick="startNewCliproxyLogin()" class="px-4 py-2 rounded-lg border border-dashed border-amber-500/40 text-amber-400 hover:bg-amber-500/10 text-xs font-bold uppercase tracking-wider transition-colors w-full">
                            <i class="fas fa-plus mr-1"></i> Conectar Outra Conta
                        </button>
                    </div>

                    <!-- Fluxo de Login Ativo (Interno) -->
                    <div id="cliproxy-auth-flow-container" class="space-y-3">
                        <div id="cliproxy-auth-status" class="text-sm font-medium text-slate-300 flex items-center gap-2">
                            <i class="fas fa-circle-notch fa-spin text-amber-400 text-xs"></i> Preparando autenticação interna...
                        </div>

                        <!-- Dispositivo (Codex / GitHub Device Flow) -->
                        <div id="cliproxy-auth-device" class="hidden rounded-xl border border-amber-500/30 bg-amber-500/5 p-4 sm:p-5 space-y-4">
                            <div class="flex items-center justify-between flex-wrap gap-2">
                                <div>
                                    <p class="text-ui-label font-black uppercase tracking-widest text-amber-300">Código de Verificação</p>
                                    <p class="text-[11px] text-slate-400">Cole este código na página de login da plataforma:</p>
                                </div>
                                <button type="button" onclick="copyCliproxyDeviceCode()" class="px-3 py-1.5 bg-amber-500/20 hover:bg-amber-500/30 text-amber-300 border border-amber-500/30 rounded-lg text-xs font-black uppercase tracking-wider transition-all flex items-center gap-1.5 active:scale-95 shadow-sm">
                                    <i class="fas fa-copy"></i> Copiar Código
                                </button>
                            </div>
                            <div class="p-4 bg-slate-900/90 rounded-xl border border-slate-800 text-center shadow-inner">
                                <span id="cliproxy-auth-device-code" class="text-3xl sm:text-4xl font-mono font-black text-amber-400 tracking-[0.25em] select-all"></span>
                            </div>
                            <div class="space-y-2 pt-1">
                                <button type="button" onclick="openCliproxyAuthWindow()" class="w-full py-3 px-4 rounded-xl font-bold bg-amber-500 hover:bg-amber-400 text-slate-950 flex items-center justify-center gap-2 text-sm shadow-lg shadow-amber-500/20 active:scale-98 transition-all cursor-pointer">
                                    <i class="fas fa-external-link-alt"></i> Abrir Tela de Login
                                </button>
                                <div class="text-center">
                                    <a id="cliproxy-auth-device-url" href="#" target="_blank" class="text-xs text-slate-400 hover:text-amber-400 underline break-all inline-block"></a>
                                </div>
                            </div>
                            <div class="p-3 rounded-xl bg-slate-900/80 border border-slate-800 text-center text-xs text-amber-300/90 flex items-center justify-center gap-2">
                                <i class="fas fa-circle-notch fa-spin text-amber-400 text-xs"></i> O AutoManager detectará a confirmação automaticamente.
                            </div>
                            <iframe id="cliproxy-auth-device-iframe" class="hidden" src="about:blank"></iframe>
                        </div>

                        <!-- OAuth Interno (Claude, Antigravity, Cursor) -->
                        <div id="cliproxy-auth-oauth" class="hidden rounded-xl border border-blue-500/30 bg-blue-500/5 p-4 sm:p-5 space-y-4">
                            <div class="flex items-center justify-between flex-wrap gap-2">
                                <p class="text-ui-label font-black uppercase tracking-widest text-blue-300 flex items-center gap-2">
                                    <i class="fas fa-shield-alt"></i> Autorização da Plataforma
                                </p>
                                <button type="button" onclick="copyCliproxyAuthUrl()" class="px-2.5 py-1 bg-blue-500/20 hover:bg-blue-500/30 text-blue-300 border border-blue-500/30 rounded-lg text-xs font-medium transition-all flex items-center gap-1">
                                    <i class="fas fa-copy text-[10px]"></i> Copiar Link
                                </button>
                            </div>
                            <div class="space-y-2">
                                <button type="button" onclick="openCliproxyAuthWindow()" class="w-full py-3 px-4 rounded-xl font-bold bg-blue-600 hover:bg-blue-500 text-white flex items-center justify-center gap-2 text-sm shadow-lg shadow-blue-500/20 active:scale-98 transition-all cursor-pointer">
                                    <i class="fas fa-external-link-alt"></i> Abrir Autorização da Plataforma
                                </button>
                                <div class="text-center">
                                    <a id="cliproxy-auth-oauth-url" href="#" target="_blank" class="text-xs text-slate-400 hover:text-blue-400 underline break-all inline-block"></a>
                                </div>
                            </div>
                            <div class="p-3 rounded-xl bg-slate-900/80 border border-slate-800 text-center text-xs text-blue-300 flex items-center justify-center gap-2">
                                <i class="fas fa-circle-notch fa-spin text-blue-400 text-xs"></i> Aguardando autorização no navegador...
                            </div>
                            <pre id="cliproxy-auth-instructions" class="hidden max-h-24 overflow-y-auto custom-scroll text-[11px] text-slate-400 whitespace-pre-wrap font-mono p-3 bg-slate-900 rounded-xl border border-slate-800"></pre>
                            <div id="cliproxy-auth-callback-box" class="space-y-2 pt-2 border-t border-blue-500/20">
                                <p class="text-ui-label font-black uppercase tracking-widest text-blue-300">Conclusão Manual de Callback</p>
                                <p class="text-[11px] sm:text-xs text-slate-400">Se o callback não for detectado automaticamente, cole a URL de callback abaixo:</p>
                                <div class="flex gap-2">
                                    <input type="url" id="cliproxy-auth-callback-input" placeholder="http://localhost:51121/oauth-callback?code=..." class="flex-1 px-3 py-2 bg-slate-900 border border-slate-700 rounded-xl text-xs text-slate-200 outline-none focus:ring-2 focus:ring-blue-500/40">
                                    <button type="button" id="cliproxy-auth-callback-btn" onclick="submitCliproxyAuthCallback()" class="px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white text-xs font-black rounded-xl uppercase">Enviar</button>
                                </div>
                            </div>
                            <iframe id="cliproxy-auth-oauth-iframe" class="hidden" src="about:blank"></iframe>
                        </div>

                        <pre id="cliproxy-auth-log" class="hidden max-h-24 overflow-y-auto custom-scroll text-[11px] text-slate-500 whitespace-pre-wrap font-mono"></pre>
                    </div>

                    <!-- Importação Manual de JSON -->
                    <div id="cliproxy-auth-import-container" class="hidden space-y-3">
                        <div class="p-3 bg-slate-900/80 rounded-xl border border-slate-700">
                            <label class="block text-xs font-bold text-slate-300 uppercase tracking-wider mb-1">Conteúdo JSON da Credencial</label>
                            <p class="text-[11px] text-slate-400 mb-2">Cole o JSON da credencial exportada (ex: claude-*.json, codex-*.json ou token do OAuth):</p>
                            <textarea id="cliproxy-auth-import-json" rows="8" placeholder='{"access_token": "...", "refresh_token": "..."}' class="w-full px-3 py-2 bg-slate-950 border border-slate-700 rounded-xl text-xs text-slate-200 font-mono outline-none focus:ring-2 focus:ring-amber-500/40 custom-scroll"></textarea>
                        </div>
                        <button type="button" onclick="submitCliproxyManualImport()" class="w-full py-2.5 bg-amber-600 hover:bg-amber-500 text-white text-xs font-black rounded-xl uppercase tracking-wider transition-all">
                            <i class="fas fa-file-import mr-1"></i> Salvar Credencial Internamente
                        </button>
                    </div>
                </div>
                <div class="shrink-0 p-4 sm:p-5 border-t border-slate-800/60 bg-slate-900/40 flex gap-3">
                    <button type="button" onclick="closeCliproxyAuthModal()" class="flex-1 py-2.5 sm:py-3 bg-slate-800 hover:bg-slate-700 text-white text-xs font-black rounded-xl uppercase">Fechar</button>
                    <button type="button" id="cliproxy-auth-cancel-btn" onclick="cancelCliproxyAuth()" class="hidden flex-1 py-2.5 sm:py-3 bg-red-600/20 hover:bg-red-600/30 text-red-300 text-xs font-black rounded-xl uppercase">Cancelar</button>
                </div>
            </div>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="pt-BR" class="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Automanager Llama.cpp</title>
    <link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
    <script src="https://cdn.tailwindcss.com"></script>
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
    <style>
        @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;700&display=swap');
        :root {{
            --bg-deep: #020617;
            --card-bg: rgba(15, 23, 42, 0.6);
            --text-caption: 0.6875rem;
            --text-label: 0.75rem;
            --text-body-sm: 0.8125rem;
            --text-body: 0.875rem;
            --text-heading: 0.9375rem;
        }}
        .text-ui-caption {{ font-size: var(--text-caption); }}
        .text-ui-label {{ font-size: var(--text-label); }}
        .text-ui-body-sm {{ font-size: var(--text-body-sm); }}
        .text-ui-body {{ font-size: var(--text-body); }}
        .text-ui-heading {{ font-size: var(--text-heading); }}
        body {{ font-family: 'Space Grotesk', sans-serif; background: radial-gradient(circle at 50% 0%, #1e3a8a 0%, #020617 100%); background-attachment: fixed; }}
        .font-mono {{ font-family: 'JetBrains Mono', monospace; }}
        .glass {{ background: var(--card-bg); backdrop-filter: blur(12px); border: 1px solid rgba(255, 255, 255, 0.05); box-shadow: 0 8px 32px 0 rgba(0, 0, 0, 0.37); }}
        .custom-scroll::-webkit-scrollbar {{ width: 6px; }}
        .custom-scroll::-webkit-scrollbar-thumb {{ background: #334155; border-radius: 10px; }}
        @keyframes pulse-glow {{ 0% {{ box-shadow: 0 0 0 0 rgba(37, 99, 235, 0.4); }} 70% {{ box-shadow: 0 0 0 10px rgba(37, 99, 235, 0); }} 100% {{ box-shadow: 0 0 0 0 rgba(37, 99, 235, 0); }} }}
        .glow-online {{ animation: pulse-glow 2s infinite; }}
        
        #sidebar {{ transition: transform 0.4s cubic-bezier(0.4, 0, 0.2, 1); }}
        #sidebar.collapsed {{ transform: translateX(-100%); }}
        .main-content {{ transition: margin-left 0.4s cubic-bezier(0.4, 0, 0.2, 1); margin-left: 320px; }}
        .main-content.full {{ margin-left: 0; }}
        
        .tab-btn {{ transition: all 0.3s ease; border-bottom: 3px solid transparent; }}
        .tab-btn.active {{ border-bottom-color: #3b82f6; color: #fff; background: rgba(59, 130, 246, 0.1); }}
        .tab-content {{ display: none; }}
        .tab-content.active {{ display: flex; flex-direction: column; width: 100%; }}

        #tabs-container {{
            display: flex;
            flex-direction: column;
            flex: 1 1 auto;
            min-height: 0;
        }}

        .tab-layout-row {{
            display: flex;
            flex-direction: column;
            width: 100%;
            align-items: stretch;
        }}

        @media (min-width: 1280px) {{
            .tab-layout-row {{
                flex-direction: row;
            }}
        }}

        .tab-config-panel {{
            position: relative;
            z-index: 1;
            overflow: visible;
        }}

        .tab-log-panel {{
            position: relative;
            z-index: 5;
            display: flex;
            flex-direction: column;
            min-height: 28rem;
            max-height: var(--tab-config-height, none);
            overflow: hidden;
        }}

        .tab-log-box {{
            flex: 1 1 0;
            min-height: 0;
            overflow-y: auto;
            overflow-x: hidden;
        }}

        .custom-scroll {{
            scrollbar-width: thin;
            scrollbar-color: #334155 transparent;
        }}
        
        @media (max-width: 1024px) {{
            #sidebar {{ transform: translateX(-100%); z-index: 50; width: 300px; }}
            #sidebar.open {{ transform: translateX(0); }}
            .main-content {{ margin-left: 0 !important; }}
        }}

        .hide-scrollbar::-webkit-scrollbar {{ display: none; }}
        .hide-scrollbar {{ -ms-overflow-style: none; scrollbar-width: none; }}
        
        .tab-close-btn {{ opacity: 0; transition: opacity 0.2s; }}
        .tab-btn:hover .tab-close-btn {{ opacity: 1; }}
        
        .model-item-container.active-selection {{ border-color: #3b82f6; background: rgba(59, 130, 246, 0.1); }}

        /* Proxy Inteligente cards: gauges Semanal/Sessão lado a lado */
        .platform-quota-shell {{
            position: relative;
            border-radius: 1rem;
            background: transparent;
        }}
        .platform-quota-shell .proxy-backend-card {{
            margin: 0;
            height: 100%;
        }}
        .proxy-card-v2 {{
            display: flex;
            flex-direction: column;
            gap: 0.75rem;
            padding: 1rem;
            border-radius: 1rem;
            border: 1px solid rgba(51, 65, 85, 0.7);
            background:
                linear-gradient(165deg, rgba(30, 41, 59, 0.92) 0%, rgba(15, 23, 42, 0.96) 55%, rgba(2, 6, 23, 0.98) 100%);
            transition: border-color 0.2s ease, box-shadow 0.2s ease, transform 0.15s ease;
            min-height: 100%;
            height: 100%;
        }}
        .proxy-card-v2 > .proxy-card-footer {{
            margin-top: auto;
        }}
        .proxy-card-v2.accent-claude {{
            border-color: rgba(245, 158, 11, 0.45);
            box-shadow: 0 0 0 1px rgba(245, 158, 11, 0.08), 0 10px 28px rgba(245, 158, 11, 0.08);
        }}
        .proxy-card-v2.accent-codex {{
            border-color: rgba(56, 189, 248, 0.45);
            box-shadow: 0 0 0 1px rgba(56, 189, 248, 0.08), 0 10px 28px rgba(56, 189, 248, 0.08);
        }}
        .proxy-card-v2.accent-antigravity {{
            border-color: rgba(167, 139, 250, 0.45);
            box-shadow: 0 0 0 1px rgba(167, 139, 250, 0.08), 0 10px 28px rgba(167, 139, 250, 0.08);
        }}
        .proxy-card-v2.accent-local {{
            border-color: rgba(52, 211, 153, 0.4);
            box-shadow: 0 0 0 1px rgba(52, 211, 153, 0.08), 0 10px 28px rgba(52, 211, 153, 0.06);
        }}
        .proxy-card-v2.accent-platform {{
            border-color: rgba(148, 163, 184, 0.35);
        }}
        .proxy-card-head {{
            display: flex;
            flex-direction: column;
            gap: 0.35rem;
        }}
        .proxy-card-title-row {{
            display: flex;
            align-items: flex-start;
            gap: 0.7rem;
        }}
        .proxy-card-icon {{
            flex-shrink: 0;
            width: 2.35rem;
            height: 2.35rem;
            border-radius: 0.7rem;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            background: rgba(15, 23, 42, 0.85);
            border: 1px solid rgba(71, 85, 105, 0.55);
            color: #cbd5e1;
        }}
        .accent-claude .proxy-card-icon {{ color: #fbbf24; border-color: rgba(245, 158, 11, 0.35); }}
        .accent-codex .proxy-card-icon {{ color: #38bdf8; border-color: rgba(56, 189, 248, 0.35); }}
        .accent-antigravity .proxy-card-icon {{ color: #c4b5fd; border-color: rgba(167, 139, 250, 0.35); }}
        .accent-local .proxy-card-icon {{ color: #34d399; border-color: rgba(52, 211, 153, 0.35); }}
        .proxy-card-name-row {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.5rem;
        }}
        .proxy-card-name {{
            font-size: var(--text-body-sm);
            font-weight: 800;
            color: #f1f5f9;
            letter-spacing: 0.01em;
        }}
        .proxy-card-status {{
            display: inline-flex;
            align-items: center;
            gap: 0.35rem;
            flex-shrink: 0;
            font-size: 0.65rem;
            font-weight: 900;
            letter-spacing: 0.08em;
            text-transform: uppercase;
        }}
        .proxy-card-status-dot {{
            width: 0.45rem;
            height: 0.45rem;
            border-radius: 999px;
            background: currentColor;
            box-shadow: 0 0 8px currentColor;
        }}
        .proxy-card-subtitle {{
            margin-top: 0.15rem;
            font-size: var(--text-caption);
            color: #64748b;
        }}
        .proxy-card-grip {{
            margin-left: auto;
            color: #475569;
            padding-top: 0.35rem;
        }}
        .proxy-priority-bar {{
            display: flex;
            align-items: center;
            gap: 0.55rem;
            padding: 0.55rem 0.75rem;
            border-radius: 0.7rem;
            background: rgba(2, 6, 23, 0.72);
            border: 1px solid rgba(51, 65, 85, 0.55);
            color: #94a3b8;
            font-size: var(--text-caption);
            font-weight: 700;
        }}
        .proxy-priority-bar i {{
            color: #a78bfa;
        }}
        .accent-claude .proxy-priority-bar i {{ color: #fbbf24; }}
        .accent-codex .proxy-priority-bar i {{ color: #38bdf8; }}
        .accent-antigravity .proxy-priority-bar i {{ color: #c4b5fd; }}
        .accent-local .proxy-priority-bar i {{ color: #34d399; }}
        .quota-gauges-host {{
            padding: 0.15rem 0 0.1rem;
        }}
        .quota-gauges {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.85rem;
            align-items: start;
        }}
        .quota-gauges:has(.quota-gauge[data-kind="monthly"]) {{
            grid-template-columns: repeat(3, minmax(0, 1fr));
            gap: 0.3rem;
        }}
        .quota-gauges:has(.quota-gauge[data-kind="monthly"]) .quota-gauge-ring {{
            width: min(6.6rem, 100%);
            aspect-ratio: 1;
            height: auto;
        }}
        .quota-gauge {{
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 0.35rem;
            text-align: center;
        }}
        .quota-gauge-ring {{
            --quota-pct: 0;
            --quota-color: #475569;
            width: 6.6rem;
            height: 6.6rem;
            border-radius: 999px;
            display: grid;
            place-items: center;
            position: relative;
            background: conic-gradient(
                from -90deg,
                var(--quota-color) calc(var(--quota-pct) * 1%),
                rgba(51, 65, 85, 0.55) 0
            );
            transition: background 0.55s ease, opacity 0.35s ease;
        }}
        .quota-gauge-ring::before {{
            content: '';
            position: absolute;
            inset: 0.72rem;
            border-radius: inherit;
            background: radial-gradient(circle at 35% 30%, rgba(51, 65, 85, 0.35), rgba(2, 6, 23, 0.98) 70%);
            border: 1px solid rgba(30, 41, 59, 0.9);
        }}
        .quota-gauge-center {{
            position: relative;
            z-index: 1;
            display: flex;
            flex-direction: column;
            align-items: center;
            line-height: 1.05;
        }}
        .quota-gauge-pct {{
            font-size: 1.35rem;
            font-weight: 900;
            color: #f8fafc;
            font-variant-numeric: tabular-nums;
        }}
        .quota-gauge-pct-sm {{
            font-size: 1.05rem;
            letter-spacing: -0.02em;
        }}
        .quota-gauge-pct-pending {{
            font-size: 1.5rem;
            font-weight: 700;
            color: #64748b;
            line-height: 1;
        }}
        .quota-gauge-pct-countdown {{
            font-size: 0.98rem;
            font-weight: 800;
            letter-spacing: -0.02em;
            color: #fca5a5;
            font-family: 'JetBrains Mono', ui-monospace, monospace;
        }}
        .quota-gauge-sub-exhausted {{
            color: #ef4444 !important;
            font-weight: 800;
        }}
        .quota-gauge.is-exhausted .quota-gauge-ring {{
            box-shadow: 0 0 10px rgba(239, 68, 68, 0.2);
        }}
        .quota-gauge.is-exhausted .quota-gauge-reset i {{
            color: #f87171;
        }}
        .quota-gauge-sub {{
            margin-top: 0.15rem;
            font-size: 0.62rem;
            font-weight: 700;
            letter-spacing: 0.04em;
            text-transform: uppercase;
            color: #64748b;
        }}
        .local-meta-host {{
            min-height: 1.25rem;
        }}
        .local-meta-host .quota-account-name {{
            font-family: 'JetBrains Mono', ui-monospace, monospace;
            font-size: 0.68rem;
            color: #94a3b8;
        }}
        .quota-gauge-name {{
            font-size: var(--text-caption);
            font-weight: 800;
            color: #e2e8f0;
            letter-spacing: 0.02em;
        }}
        .quota-gauge-reset {{
            display: inline-flex;
            align-items: center;
            gap: 0.3rem;
            font-size: 0.65rem;
            color: #64748b;
        }}
        .quota-gauge-reset i {{
            font-size: 0.6rem;
            opacity: 0.85;
        }}
        .platform-quota-shell.quota-unknown .quota-gauge-ring {{
            opacity: 0.45;
        }}
        .platform-quota-shell.quota-rotating .quota-gauge-ring {{
            opacity: 0.9;
        }}
        .quota-accounts-host {{
            display: flex;
            flex-direction: column;
            gap: 0.35rem;
        }}
        .quota-account-chips {{
            display: flex;
            flex-wrap: wrap;
            gap: 0.35rem;
        }}
        .quota-chip {{
            max-width: 100%;
            border: 1px solid rgba(71, 85, 105, 0.55);
            background: rgba(2, 6, 23, 0.65);
            color: #94a3b8;
            border-radius: 999px;
            padding: 0.2rem 0.65rem;
            font-size: 0.65rem;
            font-weight: 700;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            transition: border-color 0.15s ease, color 0.15s ease, background 0.15s ease;
        }}
        .quota-chip:hover {{
            border-color: rgba(148, 163, 184, 0.55);
            color: #e2e8f0;
        }}
        .quota-chip.is-focused {{
            border-color: rgba(56, 189, 248, 0.7);
            color: #e0f2fe;
            background: rgba(14, 165, 233, 0.12);
        }}
        .platform-quota-shell.quota-multi-account .quota-chip.is-focused {{
            animation: quota-focus-pulse 5s linear;
        }}
        @keyframes quota-focus-pulse {{
            0% {{ border-color: rgba(56, 189, 248, 0.35); }}
            50% {{ border-color: rgba(56, 189, 248, 0.85); }}
            100% {{ border-color: rgba(56, 189, 248, 0.35); }}
        }}
        .quota-account-single {{
            display: flex;
            justify-content: center;
        }}
        .quota-account-name {{
            font-size: var(--text-caption);
            font-weight: 700;
            color: #94a3b8;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }}
        .quota-accounts-empty {{
            margin: 0;
            text-align: center;
            font-size: var(--text-caption);
            color: #64748b;
        }}
        .quota-account-error {{
            margin: 0;
            text-align: center;
            font-size: var(--text-caption);
            color: #fb7185;
            line-height: 1.3;
        }}
        .quota-account-error.is-stale {{
            color: #fbbf24;
        }}
        .proxy-card-footer {{
            display: grid;
            grid-template-columns: repeat(3, minmax(0, 1fr));
            gap: 0.45rem;
            padding-top: 0.55rem;
            border-top: 1px solid rgba(51, 65, 85, 0.45);
        }}
        .proxy-card-stat {{
            display: flex;
            align-items: flex-start;
            gap: 0.4rem;
            min-width: 0;
            color: #64748b;
        }}
        .proxy-card-stat i {{
            margin-top: 0.15rem;
            flex-shrink: 0;
            font-size: 0.7rem;
            color: #94a3b8;
        }}
        .proxy-card-stat-value {{
            font-size: var(--text-caption);
            font-weight: 800;
            color: #e2e8f0;
            font-variant-numeric: tabular-nums;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }}
        .proxy-card-stat-label {{
            font-size: 0.6rem;
            color: #64748b;
            letter-spacing: 0.02em;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }}
        .proxy-backends-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(17rem, 1fr));
            gap: 0.85rem;
            align-items: stretch;
        }}
        .proxy-backends-grid > .platform-quota-shell,
        .proxy-backends-grid > .proxy-backend-card {{
            min-width: 0;
            height: 100%;
        }}

        /* --- Polish: cursor, foco por teclado, transições --- */
        button:not(:disabled), [onclick], label[onclick], a[href] {{ cursor: pointer; }}
        button:disabled {{ cursor: not-allowed; }}
        :focus-visible {{ outline: 2px solid rgba(59, 130, 246, 0.6); outline-offset: 2px; border-radius: 8px; }}
        .model-mmproj-select, input, select, textarea {{ transition: box-shadow 0.15s ease, border-color 0.15s ease; }}

        @keyframes panel-in {{ from {{ opacity: 0; transform: translateY(-6px); }} to {{ opacity: 1; transform: none; }} }}
        .tab-auto-balance-progress:not(.hidden),
        .tab-auto-balance-alert:not(.hidden),
        .tab-proposed-config:not(.hidden),
        .tab-mtp-warning:not(.hidden) {{ animation: panel-in 0.25s ease; }}
        .tab-content.active {{ animation: panel-in 0.2s ease; }}

        /* --- Toasts --- */
        #toast-container {{ position: fixed; bottom: 1.5rem; right: 1.5rem; z-index: 100; display: flex; flex-direction: column; gap: 0.5rem; max-width: min(92vw, 26rem); }}
        .toast {{
            display: flex; align-items: flex-start; gap: 0.65rem;
            padding: 0.85rem 1rem; border-radius: 0.9rem;
            background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(12px);
            border: 1px solid rgba(148, 163, 184, 0.25);
            box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45);
            color: #e2e8f0; font-size: var(--text-body-sm);
            transform: translateY(10px); opacity: 0;
            transition: transform 0.22s ease, opacity 0.22s ease;
        }}
        .toast.show {{ transform: translateY(0); opacity: 1; }}
        .toast.toast-error {{ border-color: rgba(244, 63, 94, 0.5); }}
        .toast.toast-success {{ border-color: rgba(16, 185, 129, 0.5); }}
        .toast.toast-info {{ border-color: rgba(59, 130, 246, 0.5); }}
        .toast .toast-icon {{ margin-top: 0.1rem; }}
        .toast-error .toast-icon {{ color: #fb7185; }}
        .toast-success .toast-icon {{ color: #34d399; }}
        .toast-info .toast-icon {{ color: #60a5fa; }}

        .cfg-field {{
            position: relative;
            overflow: visible;
        }}
        .cfg-field .cfg-tip {{
            font-weight: 400;
            letter-spacing: normal;
            text-transform: none;
            z-index: 99999;
            opacity: 0;
            visibility: hidden;
            transition: opacity 0.15s ease, visibility 0.15s ease;
        }}
        .cfg-field:hover .cfg-tip,
        .cfg-field:focus-within .cfg-tip {{
            opacity: 1;
            visibility: visible;
        }}
        .cfg-field:hover,
        .cfg-field:focus-within {{
            z-index: 9999;
        }}
        .glass:has(.cfg-field:hover),
        .glass:has(.cfg-field:focus-within) {{
            position: relative;
            z-index: 9998;
        }}
        .tab-config-panel:has(.cfg-field:hover),
        .tab-config-panel:has(.cfg-field:focus-within) {{
            z-index: 200;
        }}
        .tab-turboquant-panel .cfg-tip {{
            top: auto;
            bottom: 100%;
            margin-top: 0;
            margin-bottom: 0.375rem;
        }}
        thead .cfg-tip {{
            top: auto;
            bottom: 100%;
            margin-top: 0;
            margin-bottom: 0.375rem;
        }}
    </style>
</head>
<body class="min-h-screen text-slate-200 selection:bg-blue-500/30 flex overflow-x-hidden">
    <script>window.modelConfigs = {{}}; window.activeTabs = [];</script>
    {login_overlay}
        {vision_import_modal}
        {mtp_import_modal}
    {version_update_modal}
    {cliproxy_auth_modal}
    {generic_openai_auth_modal}
    <div id="toast-container" aria-live="polite" aria-atomic="false"></div>

    <!-- SIDEBAR (MENU RETRATIL) -->
    <aside id="sidebar" class="fixed top-0 left-0 h-full w-80 glass border-r border-slate-800 z-40 overflow-y-auto custom-scroll flex flex-col shadow-2xl collapsed" style="display: {shell_style};">
        <div class="p-6 border-b border-slate-800 flex items-center justify-between shrink-0 bg-slate-950/20">
            <h2 class="font-bold text-lg text-white flex items-center gap-3">
                <i class="fas fa-layer-group text-blue-500"></i> Biblioteca
            </h2>
            <button onclick="toggleSidebar(false)" class="text-slate-500 hover:text-white transition-colors">
                <i class="fas fa-chevron-left"></i>
            </button>
        </div>
        
        <div class="flex-1 p-6 space-y-8">
            <!-- Biblioteca de Modelos -->
            <section>
                <div class="flex items-center justify-between mb-4">
                    <p class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest">Modelos Disponíveis</p>
                    <span id="model-count" class="text-ui-label bg-slate-800 px-2 py-0.5 rounded-full border border-slate-700 font-mono">0</span>
                </div>
                <div id="model-list-container" class="space-y-2">
                    {model_items}
                </div>
            </section>

            <!-- Download -->
            <section class="pt-6 border-t border-slate-800/50">
                <div class="flex items-center justify-between mb-3">
                    <p class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest">Download GGUF</p>
                    <button type="button" onclick="clearCompletedDownloads()" title="Remover downloads concluídos, cancelados e com falha da lista" aria-label="Limpar lista de downloads" class="text-ui-label font-black uppercase tracking-widest text-slate-500 hover:text-slate-300 flex items-center gap-1.5 transition-colors">
                        <i class="fas fa-broom text-ui-label"></i> Limpar
                    </button>
                </div>
                <div class="space-y-3">
                    <div class="relative">
                        <input type="text" id="download-url" placeholder="URL HuggingFace..." class="w-full pl-4 pr-10 py-2.5 bg-slate-900 border border-slate-700 rounded-xl text-sm text-slate-300 focus:ring-1 focus:ring-blue-500/50 outline-none">
                        <button onclick="downloadModel()" title="Iniciar download" aria-label="Iniciar download" class="absolute right-2 top-1/2 -translate-y-1/2 text-blue-500 hover:text-blue-400"><i class="fas fa-arrow-down"></i></button>
                    </div>
                </div>
                <div id="download-list" class="mt-4 space-y-2"></div>
            </section>

            <!-- Admin Config -->
            <section class="pt-6 border-t border-slate-800/50 space-y-4 pb-10">
                 <p class="text-ui-body-sm font-black text-slate-500 uppercase tracking-widest mb-3">Configurações Globais</p>
                 <div class="space-y-3">
                    <div class="space-y-1">
                        <label class="text-ui-label font-black text-slate-600 uppercase ml-1">Diretório de Modelos</label>
                        <div class="flex gap-2">
                            <input type="text" id="models-dir-input" class="flex-1 px-3 py-2 bg-slate-900 border border-slate-700 rounded-lg text-sm text-slate-300 font-mono outline-none">
                            <button onclick="saveModelsDir()" class="px-2 py-2 bg-slate-800 hover:bg-blue-600 rounded-lg text-ui-label font-bold transition-all"><i class="fas fa-save"></i></button>
                        </div>
                    </div>
                    <div class="flex justify-between items-center px-1">
                        <span class="text-ui-label text-slate-600 font-mono uppercase tracking-widest">Armazenamento</span>
                        <span class="text-ui-label text-slate-500 font-bold" id="repo-storage">-- GB</span>
                    </div>
                 </div>

                 <div class="space-y-2 pt-4 border-t border-slate-800/30">
                    <label class="text-ui-label font-black text-slate-600 uppercase ml-1">Acesso API</label>
                    <p class="text-ui-label text-slate-500 leading-relaxed">O mesmo token vale para /v1 (OpenAI) e /v1/messages (Anthropic).</p>
                    <div class="bg-slate-900 p-2 rounded-lg border border-slate-800 flex items-center justify-between">
                        <code id="api-token" data-full-token="{html.escape(api_token)}" class="text-ui-label text-amber-500/80 font-mono truncate mr-2">{html.escape(api_token[:11] + '…' + api_token[-8:]) if api_token else ''}</code>
                        <button type="button" onclick="copyApiToken()" title="Copiar token" class="text-slate-600 hover:text-white shrink-0"><i class="far fa-copy text-ui-body-sm"></i></button>
                    </div>
                 </div>

                 <div class="space-y-2 pt-4 border-t border-slate-800/30">
                    <label class="text-ui-label font-black text-slate-600 uppercase ml-1">Proxy Inteligente</label>
                    <div class="bg-slate-900 p-3 rounded-lg border border-slate-800 space-y-2">
                        <label class="flex items-center justify-between cursor-pointer gap-2">
                            <span class="text-ui-body-sm text-slate-300 font-bold">Ativar Modo Proxy Inteligente</span>
                            <input type="checkbox" id="proxy-enabled-toggle" class="w-4 h-4 bg-slate-950 border-slate-700 rounded text-violet-600 cursor-pointer shrink-0" {proxy_enabled_attr} onchange="proxyToggleEnabled(this)">
                        </label>
                        <p id="proxy-primary-hint" class="text-ui-label text-amber-400/90 leading-relaxed hidden">Nenhum modelo principal definido. Marque "Principal" em um modelo da biblioteca para expor a API.</p>
                        <p class="text-ui-label text-slate-500 leading-relaxed">Com o modo ativo, a API /v1 expõe somente o modelo principal e distribui conversas/subagentes entre as instâncias online automaticamente.</p>
                    </div>
                 </div>

                 <div class="space-y-2 pt-4 border-t border-slate-800/30">
                    <label class="text-ui-label font-black text-slate-600 uppercase ml-1">Alterar Senha Admin</label>
                    <input type="password" id="current-password" placeholder="Senha atual" class="w-full px-3 py-2 bg-slate-900 border border-slate-800 rounded-lg text-sm outline-none">
                    <input type="password" id="new-password" placeholder="Nova senha" class="w-full px-3 py-2 bg-slate-900 border border-slate-800 rounded-lg text-sm outline-none">
                    <button onclick="changePassword()" class="w-full py-2 bg-slate-800 hover:bg-slate-700 text-ui-label font-bold rounded-lg transition-all uppercase tracking-widest border border-slate-700">ATUALIZAR SENHA</button>
                    <p id="password-change-status" class="text-ui-label font-bold text-center"></p>
                 </div>
            </section>
        </div>
    </aside>

    <!-- CONTEUDO PRINCIPAL -->
    <main id="main-content" class="main-content full flex-1 min-h-screen flex flex-col relative" style="display: {shell_style};">
        <!-- HEADER -->
        <header class="glass border-b border-slate-800 px-6 py-4 flex items-center justify-between h-16 shrink-0 sticky top-0 z-30 shadow-md">
            <div class="flex items-center gap-4">
                <button id="sidebar-toggle" onclick="toggleSidebar()" class="w-10 h-10 flex items-center justify-center rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 transition-all active:scale-90">
                    <i class="fas fa-bars"></i>
                </button>
                <div>
                    <h1 class="text-base font-bold text-white tracking-tight flex items-center gap-2">
                        Automanager <span class="text-blue-500 font-light">Llama.cpp</span>
                    </h1>
                </div>
            </div>

            <div class="flex items-center gap-6">
                <div id="status-badge" class="px-4 py-1.5 rounded-full text-ui-label font-black tracking-[0.2em] flex items-center gap-2 glass border-slate-700/50 text-slate-500 uppercase">
                    <div class="w-1.5 h-1.5 rounded-full bg-slate-600 status-dot"></div><span class="status-text">OFFLINE</span>
                </div>
                <div class="flex items-center gap-4 border-l border-slate-800 pl-6">
                    <button onclick="handleUpdate()" class="text-amber-500/50 hover:text-amber-500 transition-colors" title="Atualizar"><i class="fas fa-sync-alt"></i></button>
                    <button onclick="handleShutdown()" class="text-red-500/50 hover:text-red-500 transition-colors" title="Desligar"><i class="fas fa-power-off"></i></button>
                    <button onclick="handleLogout()" class="text-slate-500 hover:text-white transition-colors" title="Sair"><i class="fas fa-sign-out-alt"></i></button>
                </div>
            </div>
        </header>

        <div id="dashboard" class="flex-1 flex flex-col" style="display: {'flex' if is_authenticated else 'none'};">
            <!-- METRICAS (FIXAS) -->
            <div id="metrics-panel" class="grid grid-cols-2 md:grid-cols-4 gap-4 p-6 md:p-8 bg-slate-950/20 shrink-0 border-b border-slate-800/30">
                <div class="glass p-4 rounded-2xl border-l-2 border-blue-600">
                    <div class="flex justify-between items-center mb-1">
                        <p class="text-ui-label font-black text-slate-500 uppercase tracking-widest">CPU HOST</p>
                        <i class="fas fa-microchip text-slate-700 text-ui-label"></i>
                    </div>
                    <div class="flex items-end justify-between gap-4">
                        <h3 id="cpu-val" class="text-2xl font-bold text-white tracking-tighter">0%</h3>
                        <div class="flex-1 h-1 bg-slate-800 rounded-full overflow-hidden mb-1.5">
                            <div id="cpu-bar" class="h-full bg-blue-500 transition-all duration-700" style="width: 0%"></div>
                        </div>
                    </div>
                </div>
                <div class="glass p-4 rounded-2xl border-l-2 border-emerald-600">
                    <div class="flex justify-between items-center mb-1">
                        <p class="text-ui-label font-black text-slate-500 uppercase tracking-widest">RAM HOST</p>
                        <i class="fas fa-memory text-slate-700 text-ui-label"></i>
                    </div>
                    <div class="flex items-end justify-between gap-4">
                        <h3 id="ram-val" class="text-2xl font-bold text-white tracking-tighter">0%</h3>
                        <div class="flex-1 h-1 bg-slate-800 rounded-full overflow-hidden mb-1.5">
                            <div id="ram-bar" class="h-full bg-emerald-500 transition-all duration-700" style="width: 0%"></div>
                        </div>
                    </div>
                </div>
                <div id="mini-gpu-metrics" class="col-span-2 flex gap-3 overflow-x-auto custom-scroll hide-scrollbar">
                    <!-- Dinâmico -->
                </div>
            </div>

            <!-- PROXY INTELIGENTE (PRD F9) -->
            <section id="proxy-panel" class="px-6 md:px-8 py-4 bg-slate-950/20 border-b border-slate-800/30 shrink-0">
                <div class="glass p-5 rounded-2xl border-l-2 border-violet-600 space-y-4">
                    <div class="flex items-center flex-wrap gap-3">
                        <div class="flex items-center gap-3">
                            <i class="fas fa-route text-violet-400"></i>
                            <p class="text-ui-body-sm font-black text-slate-400 uppercase tracking-widest">Proxy Inteligente</p>
                            <span id="proxy-mode-badge" class="px-3 py-1 rounded-full text-ui-label font-black tracking-widest uppercase glass border-slate-700/50 text-slate-500">INATIVO</span>
                        </div>
                    </div>
                    <div id="proxy-panel-body" class="space-y-4 hidden">
                        <div id="proxy-backends-list" class="proxy-backends-grid"></div>
                        <div>
                            <div class="flex items-center justify-between gap-3 mb-2 flex-wrap">
                                <p class="text-ui-label font-black text-slate-500 uppercase tracking-widest">
                                    Sessões ativas (sticky) <span id="proxy-sessions-count" class="font-mono text-slate-400"></span>
                                    <span id="proxy-sessions-ttl-hint" class="ml-2 font-normal normal-case tracking-normal text-slate-600"></span>
                                </p>
                                <button type="button" id="proxy-sessions-clear-btn" onclick="proxyClearAllSessions()" class="px-3 py-1.5 rounded-lg bg-slate-800/80 text-ui-label font-bold uppercase tracking-widest text-slate-400 hover:text-red-300 hover:bg-red-950/40 border border-slate-700/60 hover:border-red-800/50 transition-all disabled:opacity-40 disabled:pointer-events-none">
                                    <i class="fas fa-broom mr-1.5"></i>Limpar sessões
                                </button>
                            </div>
                            <div id="proxy-sessions-list" class="space-y-1.5 max-h-56 overflow-y-auto custom-scroll pr-1"></div>
                        </div>

                    </div>
                </div>
            </section>

            <!-- TABS AREA -->
            <div class="flex-1 flex flex-col bg-slate-900/10">
                <!-- BARRA DE ABAS -->
                <nav id="tab-bar" class="bg-slate-950/40 border-b border-slate-800 px-4 flex items-center gap-1 overflow-x-auto hide-scrollbar h-12 shrink-0">
                    <button type="button" onclick="toggleSidebar(true)" title="Abrir biblioteca para adicionar aba" class="tab-new-btn shrink-0 w-8 h-8 flex items-center justify-center rounded-lg border border-slate-800 text-slate-500 hover:text-blue-400 hover:border-blue-500/40 hover:bg-blue-500/10 transition-all">
                        <i class="fas fa-plus text-ui-body-sm"></i>
                    </button>
                    <!-- Tabs injetadas via JS -->
                </nav>

                <!-- CONTAINER DE CONTEUDO -->
                <div id="tabs-container" class="flex-1 flex flex-col">
                    <!-- Tela Vazia -->
                    <div id="no-tab-content" class="flex flex-col items-center justify-center p-6 md:p-10 text-center bg-slate-950/30 min-h-[60vh]">
                         <div class="w-16 h-16 rounded-[1.5rem] bg-slate-900 flex items-center justify-center mb-4 border border-slate-800 shadow-inner">
                             <i class="fas fa-cubes text-2xl text-slate-700"></i>
                         </div>
                         <h3 class="text-lg font-bold text-slate-300 tracking-tight">Arquitetura Multi-Modelo</h3>
                         <p class="text-ui-body-sm text-slate-500 mt-2 max-w-md leading-relaxed uppercase tracking-[0.2em]">
                             Selecione modelos na biblioteca lateral. Mantenha várias abas abertas para comparar configurações.
                         </p>

                         <div id="no-tab-shortcuts" class="w-full max-w-5xl mt-8 space-y-4 hidden">
                             <div class="flex items-center justify-between px-1">
                                 <p class="text-ui-label font-black text-slate-500 uppercase tracking-[0.25em]">Modelos Frequentes</p>
                                 <span id="no-tab-shortcuts-count" class="text-ui-label font-mono text-slate-600"></span>
                             </div>
                             <div id="no-tab-shortcuts-grid" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 text-left"></div>
                         </div>

                         <p id="no-tab-shortcuts-empty" class="text-ui-body-sm text-slate-600 mt-6 max-w-sm hidden">
                             Nenhum modelo configurado ainda. Abra a biblioteca para escolher um modelo e salvar suas preferências.
                         </p>

                         <button onclick="toggleSidebar(true)" class="mt-8 px-10 py-3.5 bg-blue-600 hover:bg-blue-500 text-white text-ui-body-sm font-black rounded-2xl uppercase tracking-[0.25em] transition-all shadow-2xl shadow-blue-600/20 active:scale-95">
                             ABRIR BIBLIOTECA
                         </button>
                    </div>
                    <!-- Conteúdo das tabs será injetado aqui -->
                </div>
            </div>
        </div>
    </main>

    <!-- TEMPLATE PARA ABA DE MODELO -->
    <template id="model-tab-template">
        <div class="tab-content w-full flex-col">
            <div class="tab-layout-row">
                
                <!-- PAINEL DE CONFIG (ESQUERDA) -->
                <div class="tab-config-panel flex-1 p-6 md:p-8 space-y-6 bg-slate-900/10">
                    <!-- Header da Tab -->
                    <div class="flex items-center justify-between gap-6 flex-wrap pb-6 border-b border-slate-800/60">
                        <div class="flex items-center gap-5">
                            <div class="w-14 h-14 rounded-2xl bg-blue-600/10 border border-blue-500/20 flex items-center justify-center shadow-inner">
                                <i class="fas fa-cube text-blue-500 text-xl"></i>
                            </div>
                            <div>
                                <h2 class="model-tab-name text-2xl font-bold text-white tracking-tight leading-none">NOME</h2>
                                <p class="model-tab-path text-ui-body-sm text-slate-500 font-mono mt-2 uppercase tracking-tighter opacity-50 truncate max-w-md"></p>
                            </div>
                        </div>
                        <div class="flex items-center gap-4">
                             <div class="tab-status-badge px-5 py-2.5 rounded-xl text-ui-body-sm font-black tracking-[0.2em] uppercase glass border-slate-700/50 text-slate-500 shadow-sm transition-all">OFFLINE</div>
                             <div class="tab-actions flex items-center gap-3">
                                 <!-- Buttons Start/Stop/Chat -->
                             </div>
                        </div>
                    </div>

                    <div class="local-cursor-alias-panel glass rounded-[2rem] p-6 space-y-4 shadow-sm border border-cyan-500/20">
                        <div>
                            <p class="text-ui-body-sm font-black text-cyan-400 uppercase tracking-[0.25em]">Uso com Alias</p>
                            <p class="text-sm text-slate-400 leading-relaxed mt-2">Use um nome do catálogo BYOK ou digite um alias personalizado. Se o alias coincidir com um modelo de plataforma, o pedido vai para este modelo local.</p>
                        </div>
                        <ul class="local-cursor-aliases-list space-y-2 text-ui-label font-mono text-slate-500"></ul>
                        <div class="flex flex-wrap items-end gap-3 pt-2 border-t border-slate-800/50">
                            <label class="space-y-1 flex-1 min-w-[12rem]">
                                <span class="text-ui-label font-black text-slate-600 uppercase">Nome do alias</span>
                                <input type="text" list="cursor-alias-suggestions" class="local-cursor-alias-input local-cursor-alias-select bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-3 py-2 text-sm font-bold w-full min-w-[10rem]" placeholder="gpt-4o ou nome personalizado" autocomplete="off" spellcheck="false">
                            </label>
                            <button type="button" class="local-cursor-save-alias px-4 py-2 rounded-xl bg-cyan-600/20 border border-cyan-500/30 text-cyan-300 text-ui-label font-black uppercase tracking-widest hover:bg-cyan-600/30 transition-all">Salvar alias</button>
                        </div>
                    </div>

                    <div class="tab-auto-balance-progress hidden p-6 rounded-2xl border-2 border-amber-500/40 bg-amber-500/10 shadow-lg shadow-amber-500/10">
                        <div class="flex gap-4 items-start text-amber-300">
                            <i class="fas fa-sync animate-spin mt-1 shrink-0 text-lg"></i>
                            <div class="flex-1 min-w-0">
                                <p class="text-ui-body font-black uppercase tracking-widest mb-1">Auto-Balance em andamento</p>
                                <p class="tab-auto-balance-progress-msg text-sm leading-relaxed break-words text-amber-100/90"></p>
                                <p class="tab-auto-balance-progress-attempt text-ui-body-sm text-amber-200/60 mt-2 font-mono"></p>
                            </div>
                            <button type="button" class="tab-auto-balance-cancel-btn px-4 py-2 rounded-xl border border-red-500/40 text-ui-label font-black uppercase tracking-widest text-red-300 hover:bg-red-500/10 transition-all shrink-0">
                                Cancelar
                            </button>
                        </div>
                    </div>

                    <!-- Configurações em Grid -->
                    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6 relative overflow-visible">
                        <!-- Configuração do Motor -->
                        <div class="glass rounded-[2rem] p-6 space-y-6 shadow-sm overflow-visible relative">
                             <div class="flex items-center justify-between">
                                <p class="text-ui-body-sm font-black text-blue-500 uppercase tracking-[0.25em]">Parâmetros do Motor</p>
                                <i class="fas fa-sliders-h text-slate-800 text-xs"></i>
                             </div>
                             <div class="grid grid-cols-1 sm:grid-cols-2 gap-6">
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Tokens de contexto por slot (histórico + resposta). Valores maiores consomem mais VRAM/RAM no cache KV. O servidor usa contexto × slots como tamanho total do buffer.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center justify-between">
                                        <span><i class="fas fa-expand-arrows-alt text-ui-label mr-1"></i> Contexto / Slot</span>
                                        <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                            <input type="checkbox" class="tab-pin-context hidden">
                                            <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                        </label>
                                    </label>
                                    <div class="flex gap-2">
                                        <select class="tab-context-size bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-blue-500/50 outline-none transition-all">
                                            {ctx_opts}
                                        </select>
                                        <div class="relative tab-custom-ctx-wrap hidden">
                                            <input type="number" class="tab-context-size-custom w-24 bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold focus:ring-1 focus:ring-blue-500/50 outline-none text-center">
                                            <span class="absolute right-2 top-1/2 -translate-y-1/2 text-ui-label font-black text-slate-600">K</span>
                                        </div>
                                    </div>
                                 </div>
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Conversas independentes atendidas em paralelo. Cada slot duplica o cache KV — mais slots = mais VRAM/RAM e maior o ctx-size total enviado ao llama-server.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center justify-between">
                                        <span><i class="fas fa-clone text-ui-label mr-1"></i> Slots (Simultâneo)</span>
                                        <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                            <input type="checkbox" class="tab-pin-slots hidden">
                                            <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                        </label>
                                    </label>
                                    <input type="number" class="tab-parallel-slots w-full bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold focus:ring-1 focus:ring-blue-500/50 outline-none text-center" value="{DEFAULT_PARALLEL_SLOTS}" min="1" max="64">
                                 </div>
                             </div>
                             <div class="grid grid-cols-1 sm:grid-cols-2 gap-6 pt-4 border-t border-slate-800/30">
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Tamanho do lote no prefill (processamento do prompt). Batch maior acelera prompts longos, mas aumenta picos de VRAM temporária durante a entrada.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center justify-between">
                                        <span>Batch Prefill</span>
                                        <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                            <input type="checkbox" class="tab-pin-batch hidden">
                                            <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                        </label>
                                    </label>
                                    <select class="tab-batch-size bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-violet-500/50 outline-none transition-all">
                                        {batch_opts}
                                    </select>
                                 </div>
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Micro-lote físico (ubatch) usado internamente pelo llama.cpp. Afeta throughput e memória de trabalho; normalmente deve ser menor ou igual ao batch de prefill.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center justify-between">
                                        <span>U-Batch Físico</span>
                                        <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                            <input type="checkbox" class="tab-pin-ubatch hidden">
                                            <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                        </label>
                                    </label>
                                    <select class="tab-ubatch-size bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-cyan-500/50 outline-none transition-all">
                                        {ubatch_opts}
                                    </select>
                                 </div>
                             </div>
                             <div class="pt-4 border-t border-slate-800/30">
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Binário llama.cpp usado para carregar este modelo. Quando há mais de uma instalação detectada no sistema, escolha qual versão usar.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center gap-2">
                                        <span><i class="fas fa-code-branch text-ui-label mr-1"></i> Versão llama.cpp</span>
                                    </label>
                                    <select class="tab-llama-bin bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-blue-500/50 outline-none transition-all">
                                        <option value="" class="bg-slate-900">Detectando...</option>
                                    </select>
                                 </div>
                             </div>
                             <div class="tab-turboquant-panel hidden pt-4 border-t border-amber-500/20 space-y-4">
                                 <div class="flex items-center gap-2">
                                     <i class="fas fa-bolt text-amber-500 text-ui-body-sm"></i>
                                     <p class="text-ui-label font-black text-amber-500 uppercase tracking-[0.25em]">TurboQuant+ KV Cache</p>
                                 </div>
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Presets assimétricos recomendados pelo TurboQuant+: K em alta precisão, V comprimido com turbo2/3/4. Boundary V e sparse dequant ativam automaticamente no binário.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1">Preset TurboQuant</label>
                                    <select class="tab-turboquant-preset bg-slate-950 border border-amber-500/30 text-amber-200 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-amber-500/50 outline-none transition-all">
                                    </select>
                                 </div>
                                 <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                                     <div class="{_CFG_FIELD}">
                                        {_cfg_tip("Precisão do cache K (keys). Mantenha f16 ou q8_0 — comprimir K com turbo degrada qualidade.")}
                                        <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1">Cache K (Keys)</label>
                                        <select class="tab-turbo-cache-k bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-amber-500/50 outline-none"></select>
                                     </div>
                                     <div class="{_CFG_FIELD}">
                                        {_cfg_tip("Precisão do cache V (values). turbo4 = mais leve; turbo2 = mais agressivo (~4.6× compressão em turbo3).")}
                                        <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1">Cache V (Values)</label>
                                        <select class="tab-turbo-cache-v bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-4 py-2.5 text-sm font-bold w-full focus:ring-1 focus:ring-amber-500/50 outline-none"></select>
                                     </div>
                                 </div>
                                 <p class="text-ui-label text-slate-500 leading-relaxed">Valores injetados como <span class="font-mono text-amber-400/80">--cache-type-k</span> e <span class="font-mono text-amber-400/80">--cache-type-v</span> ao iniciar com TurboQuant+.</p>
                             </div>
                        </div>

                        <!-- Otimização & Threads -->
                        <div class="glass rounded-[2rem] p-6 space-y-6 shadow-sm overflow-visible relative">
                             <div class="flex items-center justify-between">
                                <p class="text-ui-body-sm font-black text-emerald-500 uppercase tracking-[0.25em]">Otimização Sistêmica</p>
                                <i class="fas fa-microchip text-slate-800 text-xs"></i>
                             </div>
                             <div class="grid grid-cols-1 sm:grid-cols-2 gap-6">
                                 <div class="{_CFG_FIELD}">
                                    {_cfg_tip("Threads de CPU para geração (token a token) e para prefill. 0 = automático. Mais threads ajudam quando há camadas na CPU; excesso pode reduzir desempenho.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center justify-between">
                                        <span>Threads (Gen / Batch)</span>
                                        <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                            <input type="checkbox" class="tab-pin-threads hidden">
                                            <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                        </label>
                                    </label>
                                    <div class="flex gap-2">
                                        <input type="number" class="tab-threads w-full bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-3 py-2.5 text-sm font-bold focus:ring-1 focus:ring-blue-500/50 outline-none text-center" placeholder="Auto">
                                        <input type="number" class="tab-threads-batch w-full bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-3 py-2.5 text-sm font-bold focus:ring-1 focus:ring-violet-500/50 outline-none text-center" placeholder="Auto">
                                    </div>
                                 </div>
                                 <div class="{_CFG_FIELD} tab-standard-cache-wrap">
                                    {_cfg_tip("Precisão do cache KV (K = keys, V = values). Com TurboQuant+, V aceita turbo2/3/4 além de f16/q8_0/q4_0.")}
                                    <label class="text-ui-label font-black text-slate-500 uppercase tracking-widest pl-1 flex items-center justify-between">
                                        <span>Quantização de Cache</span>
                                        <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                            <input type="checkbox" class="tab-pin-cache hidden">
                                            <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                        </label>
                                    </label>
                                    <div class="flex gap-2">
                                        <select class="tab-cache-type-k bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-2 py-2.5 text-ui-body font-bold w-full focus:ring-1 focus:ring-amber-500/50 outline-none">
                                            {cache_type_k_opts}
                                        </select>
                                        <select class="tab-cache-type-v bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-2 py-2.5 text-ui-body font-bold w-full focus:ring-1 focus:ring-amber-500/50 outline-none">
                                            {cache_type_v_opts}
                                        </select>
                                    </div>
                                 </div>
                             </div>
                             <div class="flex flex-wrap gap-3 pt-4 border-t border-slate-800/30">
                                <div class="{_CFG_FIELD} flex items-center gap-2 bg-slate-950/60 px-4 py-2 rounded-xl border border-slate-800 hover:border-violet-500/30 transition-all">
                                    {_cfg_tip("Ativa blocos de raciocínio interno em modelos compatíveis (ex.: DeepSeek). Aumenta tokens gerados e latência, mas melhora respostas complexas.")}
                                    <label class="flex items-center gap-2 cursor-pointer">
                                        <input type="checkbox" class="tab-thinking-toggle w-5 h-5 bg-slate-950 border-slate-700 rounded text-violet-600">
                                        <span class="text-ui-body-sm font-bold uppercase text-slate-500">Thinking</span>
                                    </label>
                                    <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                        <input type="checkbox" class="tab-pin-thinking hidden">
                                        <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                    </label>
                                </div>
                                <div class="{_CFG_FIELD} flex items-center gap-2 bg-slate-950/60 px-4 py-2 rounded-xl border border-slate-800 hover:border-amber-500/30 transition-all">
                                    {_cfg_tip("Decodificação especulativa com MTP embutido ou draft externo MTP/DFlash. O número define tokens de MTP ou o bloco máximo do DFlash; consome VRAM extra.")}
                                    <label class="flex items-center gap-2 cursor-pointer">
                                        <input type="checkbox" class="tab-mtp-toggle w-5 h-5 bg-slate-950 border-slate-700 rounded text-amber-600">
                                        <span class="text-ui-body-sm font-bold uppercase text-slate-500">Draft</span>
                                    </label>
                                    <input type="number" class="tab-mtp-draft-tokens w-12 bg-slate-950 border border-slate-800 text-slate-300 rounded-lg px-2 py-1 text-ui-body-sm font-bold text-center focus:ring-1 focus:ring-amber-500/50 outline-none disabled:opacity-40 disabled:cursor-not-allowed" value="{default_mtp_draft_tokens}">
                                    <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                        <input type="checkbox" class="tab-pin-mtp hidden">
                                        <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                    </label>
                                </div>
                                <div class="{_CFG_FIELD} flex items-center gap-2 bg-slate-950/60 px-4 py-2 rounded-xl border border-slate-800 hover:border-emerald-500/30 transition-all">
                                    {_cfg_tip("Flash Attention acelera a inferência e reduz uso de VRAM no cache KV. Desative se o modelo/binário apresentar instabilidade ou incompatibilidade.")}
                                    <label class="flex items-center gap-2 cursor-pointer">
                                        <input type="checkbox" class="tab-flash-attn-toggle w-5 h-5 bg-slate-950 border-slate-700 rounded text-emerald-600" checked>
                                        <span class="text-ui-body-sm font-bold uppercase text-slate-500">Flash Attn</span>
                                    </label>
                                    <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                        <input type="checkbox" class="tab-pin-flash-attn hidden">
                                        <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                    </label>
                                </div>
                                <div class="{_CFG_FIELD} flex items-center gap-2 bg-slate-950/60 px-4 py-2 rounded-xl border border-slate-800 hover:border-cyan-500/30 transition-all">
                                    {_cfg_tip("NUMA: com 2+ GPUs usa distribute (threads em todos os nós); com 1 GPU usa isolate (nó da GPU principal). Útil em servidores multi-socket com offload grande para RAM.")}
                                    <label class="flex items-center gap-2 cursor-pointer">
                                        <input type="checkbox" class="tab-numa-toggle w-5 h-5 bg-slate-950 border-slate-700 rounded text-cyan-600">
                                        <span class="text-ui-body-sm font-bold uppercase text-slate-500">NUMA</span>
                                    </label>
                                    <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                        <input type="checkbox" class="tab-pin-numa hidden">
                                        <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                    </label>
                                </div>
                                <div class="{_CFG_FIELD} flex items-center gap-2 bg-slate-950/60 px-4 py-2 rounded-xl border border-slate-800 hover:border-blue-500/30 transition-all">
                                    {_cfg_tip("Como dividir o modelo entre GPUs: Layer split reparte camadas; Row split reparte linhas (exige suporte). Afeta balanceamento multi-GPU e uso de tensor-split.")}
                                    <select class="tab-split-mode bg-slate-950 border border-slate-800 text-slate-400 rounded-xl px-4 py-2 text-ui-body-sm font-bold outline-none focus:ring-1 focus:ring-blue-500/50">
                                        <option value="layer">LAYER SPLIT</option>
                                        <option value="row">ROW SPLIT</option>
                                    </select>
                                    <label class="cursor-pointer group/pin" title="Fixar valor no Auto Balance">
                                        <input type="checkbox" class="tab-pin-split-mode hidden">
                                        <i class="fas fa-thumbtack text-ui-label text-slate-700 group-hover/pin:text-blue-500 transition-colors"></i>
                                    </label>
                                </div>
                             </div>
                        </div>
                    </div>

                    <!-- Proposed Configuration Area (Hidden until results) -->
                    <div class="tab-proposed-config hidden glass rounded-[2rem] border border-blue-500/40 bg-blue-500/5 p-6 space-y-4">
                        <div class="flex items-center justify-between">
                            <h3 class="text-ui-body-sm font-black text-blue-400 uppercase tracking-widest flex items-center gap-2">
                                <i class="fas fa-magic"></i> Configuração Otimizada Sugerida
                            </h3>
                            <div class="flex items-center gap-3">
                                <button class="tab-apply-config-btn px-6 py-2 bg-blue-600 hover:bg-blue-500 text-white text-ui-body-sm font-black rounded-xl uppercase tracking-widest transition-all active:scale-95 shadow-lg shadow-blue-600/20">
                                    EFETIVAR E SALVAR
                                </button>
                                <button class="tab-discard-config-btn text-ui-body-sm font-bold text-slate-500 hover:text-slate-300 uppercase tracking-widest transition-colors">
                                    DESCARTAR
                                </button>
                            </div>
                        </div>
                        <div class="tab-proposed-details grid grid-cols-2 md:grid-cols-4 gap-4 text-ui-label font-mono text-slate-400">
                            <!-- Details injected via JS -->
                        </div>
                    </div>

                    <!-- Alocação de GPU -->
                    <div class="glass rounded-[2rem] overflow-visible border border-slate-800/50 shadow-lg">
                        <table class="w-full text-left">
                            <thead class="text-ui-label font-black text-slate-500 uppercase tracking-[0.25em] bg-slate-950/50">
                                <tr>
                                    <th class="px-8 py-5 text-center w-16"><span class="cfg-field group/tip relative inline-block">{_cfg_tip("Marca se a GPU/CPU participa do carregamento do modelo.")}<span>USO</span></span></th>
                                    <th class="px-4 py-5 text-center w-24"><span class="cfg-field group/tip relative inline-block">{_cfg_tip("GPU principal (--main-gpu): recebe tensores centrais e costuma carregar mais peso no split.")}<span>PRINCIPAL</span></span></th>
                                    <th class="px-4 py-5">DISPOSITIVO</th>
                                    <th class="px-8 py-5 text-right"><span class="cfg-field group/tip relative inline-block ml-auto">{_cfg_tip("Percentual do modelo neste dispositivo (tensor-split). A soma das GPUs/CPU ativas deve totalizar 100%.")}<span>DISTRIBUIÇÃO</span></span></th>
                                </tr>
                            </thead>
                            <tbody class="tab-gpu-table-body divide-y divide-slate-800/40 bg-slate-950/10">
                                {cpu_rows}
                                {gpu_rows}
                            </tbody>
                        </table>
                        <div class="p-6 bg-slate-950/30 border-t border-slate-800/50 flex flex-wrap items-center justify-between gap-6">
                             <div class="flex items-center gap-6">
                                <button type="button" onclick="window.runSmartCalibration(this)" class="tab-smart-calibrate-btn px-6 py-3 bg-blue-600/10 hover:bg-blue-600/20 text-blue-400 border border-blue-500/20 rounded-2xl text-ui-body-sm font-black uppercase tracking-[0.2em] transition-all active:scale-95 flex items-center gap-3">
                                    <i class="fas fa-brain"></i> CALIBRAR SMART (AUTO-BALANCE)
                                </button>
                                <span class="tab-total-percent text-ui-body font-bold tracking-[0.1em] text-slate-500 uppercase">CARGA TOTAL: 100%</span>
                             </div>
                             <button class="tab-reset-defaults-btn px-6 py-2.5 bg-slate-900 hover:bg-slate-800 text-ui-label font-black rounded-xl border border-slate-700 transition-all uppercase tracking-widest text-slate-400 hover:text-white">
                                 <i class="fas fa-undo mr-2 text-ui-label"></i> RESETAR PADRÕES
                             </button>
                        </div>
                    </div>

                    <!-- Alertas Localizados -->
                    <div class="tab-alerts space-y-4">
                        <div class="tab-mtp-warning hidden p-6 rounded-2xl border border-amber-500/20 bg-amber-500/5">
                            <div class="flex gap-4 items-start text-amber-500/80">
                                <i class="fas fa-bolt mt-1"></i>
                                <div class="flex-1">
                                    <p class="text-ui-body-sm font-black uppercase tracking-widest mb-1">Draft indisponível</p>
                                    <p class="tab-mtp-warning-msg text-xs leading-relaxed"></p>
                                </div>
                            </div>
                        </div>
                        <div class="tab-auto-balance-alert hidden p-6 rounded-2xl border border-red-500/20 bg-red-500/5">
                            <div class="flex gap-4 items-start text-red-500/80">
                                <i class="fas fa-microchip mt-1"></i>
                                <div class="flex-1">
                                    <p class="text-ui-body-sm font-black uppercase tracking-widest mb-1">Configuração Atual Não Coube</p>
                                    <p class="tab-auto-balance-msg text-xs leading-relaxed"></p>
                                    <ul class="tab-auto-balance-details mt-3 text-ui-body-sm text-slate-500 space-y-1 font-mono"></ul>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- PAINEL DE LOGS (DIREITA) -->
                <div class="tab-log-panel xl:w-1/3 xl:max-w-[40%] xl:border-l border-t xl:border-t-0 border-slate-800/60 bg-slate-950/40 shadow-2xl relative">
                    <div class="p-6 border-b border-slate-800 bg-slate-900/40 flex items-center justify-between shrink-0">
                        <div class="flex items-center gap-3">
                            <div class="flex gap-1">
                                <div class="w-1.5 h-1.5 rounded-full bg-slate-700"></div>
                                <div class="w-1.5 h-1.5 rounded-full bg-slate-700"></div>
                                <div class="w-1.5 h-1.5 rounded-full bg-slate-700"></div>
                            </div>
                            <p class="text-ui-body-sm font-black uppercase tracking-[0.25em] text-slate-500 ml-2">Console de Instância</p>
                        </div>
                        <button class="tab-clear-logs-btn text-slate-600 hover:text-red-400 transition-colors" title="Limpar logs">
                            <i class="fas fa-trash-alt text-ui-body-sm"></i>
                        </button>
                    </div>
                    <div class="tab-log-box p-8 font-mono text-sm text-slate-400 leading-6 custom-scroll whitespace-pre-wrap break-words selection:bg-blue-500/20 bg-slate-950/20">
                        <!-- Logs in realtime -->
                    </div>
                    <div class="p-4 bg-slate-900/60 border-t border-slate-800/80 flex items-center justify-between shrink-0">
                         <div class="flex items-center gap-3">
                             <div class="w-2 h-2 rounded-full bg-emerald-500/50 animate-pulse"></div>
                             <span class="tab-log-status text-ui-label font-black text-slate-600 uppercase tracking-widest">Aguardando instância</span>
                         </div>
                         <span class="tab-log-size text-ui-label font-mono text-slate-700">0 KB</span>
                    </div>
                </div>
            </div>
        </div>
    </template>

    <!-- TEMPLATE PARA ABA DE PLATAFORMA CLOUD -->
    <template id="platform-tab-template">
        <div class="tab-content platform-tab-content w-full flex-col" data-tab-kind="platform">
            <div class="tab-layout-row">
                <div class="tab-config-panel flex-1 p-6 md:p-8 space-y-6 bg-slate-900/10">
                    <div class="flex items-center justify-between gap-6 flex-wrap pb-6 border-b border-slate-800/60">
                        <div class="flex items-center gap-5">
                            <div class="w-14 h-14 rounded-2xl bg-violet-600/10 border border-violet-500/20 flex items-center justify-center shadow-inner">
                                <i class="fas fa-cloud text-violet-400 text-xl"></i>
                            </div>
                            <div>
                                <h2 class="platform-tab-name text-2xl font-bold text-white tracking-tight leading-none">Plataforma</h2>
                                <p class="platform-tab-provider text-ui-body-sm text-slate-500 font-mono mt-2 uppercase tracking-tighter"></p>
                            </div>
                        </div>
                        <div class="flex items-center gap-4">
                            <div class="tab-status-badge px-5 py-2.5 rounded-xl text-ui-body-sm font-black tracking-[0.2em] uppercase glass border-slate-700/50 text-slate-500 shadow-sm transition-all">OFFLINE</div>
                            <div class="tab-actions flex items-center gap-3 flex-wrap justify-end"></div>
                        </div>
                    </div>

                    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
                        <div class="glass rounded-[2rem] p-6 space-y-4 shadow-sm">
                            <p class="text-ui-body-sm font-black text-violet-400 uppercase tracking-[0.25em]">Integração</p>
                            <dl class="space-y-3 text-sm">
                                <div class="flex justify-between gap-4"><dt class="text-slate-500 uppercase text-ui-label font-black">Backend</dt><dd class="platform-info-backend-id text-slate-300 font-mono text-right break-all">—</dd></div>
                                <div class="flex justify-between gap-4"><dt class="text-slate-500 uppercase text-ui-label font-black">Executável</dt><dd class="platform-info-executable text-slate-400 font-mono text-right text-xs break-all">—</dd></div>
                                <div class="flex justify-between gap-4"><dt class="text-slate-500 uppercase text-ui-label font-black">CLIProxyAPI</dt><dd class="platform-info-cliproxy text-slate-400 font-mono text-right text-xs break-all">—</dd></div>
                                <div class="flex justify-between gap-4"><dt class="text-slate-500 uppercase text-ui-label font-black">Sidecar</dt><dd class="platform-info-sidecar text-slate-300 font-mono">—</dd></div>
                                <div class="flex justify-between gap-4"><dt class="text-slate-500 uppercase text-ui-label font-black">Início</dt><dd class="platform-info-start-time text-slate-400">—</dd></div>
                            </dl>
                            <p class="platform-info-error hidden text-ui-label text-rose-400/90 leading-relaxed border-t border-slate-800/50 pt-3"></p>
                        </div>

                        <div class="glass rounded-[2rem] p-6 space-y-4 shadow-sm">
                            <div class="flex items-center justify-between gap-3">
                                <p class="text-ui-body-sm font-black text-emerald-400 uppercase tracking-[0.25em]">Autenticação</p>
                                <button type="button" class="platform-auth-btn px-3 py-1.5 rounded-lg border border-amber-500/30 text-amber-300 text-ui-label font-black uppercase tracking-widest hover:bg-amber-500/10 transition-all">
                                    <i class="fas fa-key mr-1"></i> Gerenciar
                                </button>
                            </div>
                            <p class="platform-auth-summary text-ui-body-sm text-slate-400">—</p>
                            <ul class="platform-auth-accounts space-y-1.5 text-ui-label font-mono text-slate-500 max-h-40 overflow-y-auto custom-scroll"></ul>
                            <p class="platform-auth-order-hint hidden text-ui-label text-slate-600">A primeira conta é usada primeiro. As seguintes entram quando ela estiver indisponível.</p>
                            <p class="platform-auth-methods text-ui-label text-slate-600">—</p>
                        </div>
                    </div>

                    <div class="glass rounded-[2rem] p-6 space-y-4 shadow-sm">
                        <div class="flex items-center justify-between gap-3">
                            <p class="text-ui-body-sm font-black text-blue-400 uppercase tracking-[0.25em]">Modelos Disponíveis</p>
                            <button type="button" class="platform-refresh-models-btn px-3 py-1.5 rounded-lg border border-slate-700 text-slate-400 text-ui-label font-black uppercase tracking-widest hover:bg-slate-800 transition-all">
                                <i class="fas fa-sync-alt mr-1"></i> Atualizar
                            </button>
                        </div>
                        <div class="platform-models-list space-y-2 min-h-[3rem]">
                            <p class="text-ui-label text-slate-600 italic">Inicie a integração para listar modelos.</p>
                        </div>
                    </div>

                    <div class="glass rounded-[2rem] p-6 space-y-4 shadow-sm border border-cyan-500/20">
                        <p class="text-ui-body-sm font-black text-cyan-400 uppercase tracking-[0.25em]">Uso com Alias</p>
                        <p class="text-sm text-slate-400 leading-relaxed">Use um nome do catálogo (<span class="font-mono">gpt-4o</span>, <span class="font-mono">gpt-4o-mini</span>, …), um alias personalizado, ou o ID opaco da listagem — ex.: <span class="font-mono">antigravity-31prolow.gguf</span>. Se o alias tiver o mesmo nome de um modelo da plataforma, o alias vence e o pedido vai para o alvo. Alguns clientes BYOK bloqueiam nomes de provedor como <span class="font-mono">gemini</span>/<span class="font-mono">claude</span>.</p>
                        <ul class="platform-cursor-aliases-list space-y-2 text-ui-label font-mono text-slate-500"></ul>
                        <div class="flex flex-wrap items-end gap-3 pt-2 border-t border-slate-800/50">
                            <label class="space-y-1 flex-1 min-w-[10rem]">
                                <span class="text-ui-label font-black text-slate-600 uppercase">Nome do alias</span>
                                <input type="text" list="cursor-alias-suggestions" class="platform-cursor-alias-input platform-cursor-alias-select bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-3 py-2 text-sm font-bold w-full min-w-[10rem]" placeholder="gpt-4o ou nome personalizado" autocomplete="off" spellcheck="false">
                            </label>
                            <label class="space-y-1 flex-1 min-w-[12rem]">
                                <span class="text-ui-label font-black text-slate-600 uppercase">Modelo real</span>
                                <select class="platform-cursor-target-select bg-slate-950 border border-slate-800 text-slate-300 rounded-xl px-3 py-2 text-sm font-mono w-full"></select>
                            </label>
                            <button type="button" class="platform-cursor-save-alias px-4 py-2 rounded-xl bg-cyan-600/20 border border-cyan-500/30 text-cyan-300 text-ui-label font-black uppercase tracking-widest hover:bg-cyan-600/30 transition-all">Salvar alias</button>
                        </div>
                    </div>

                    <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
                        <div class="glass rounded-[2rem] p-6 space-y-4 shadow-sm">
                            <p class="text-ui-body-sm font-black text-violet-400/80 uppercase tracking-[0.25em]">Modo Proxy Inteligente</p>
                            <div class="flex flex-wrap items-center gap-x-4 gap-y-2 text-ui-label">
                                <label class="flex items-center gap-2 cursor-pointer">
                                    <span class="font-black text-violet-400/80 uppercase">Principal</span>
                                    <input type="checkbox" class="platform-proxy-primary w-4 h-4 bg-slate-900 border-slate-700 rounded text-violet-600">
                                </label>
                                <label class="flex items-center gap-2 cursor-pointer">
                                    <span class="font-black text-slate-500 uppercase">Proxy</span>
                                    <input type="checkbox" class="platform-proxy-eligible w-4 h-4 bg-slate-900 border-slate-700 rounded text-violet-600">
                                </label>
                                <label class="flex items-center gap-2 cursor-pointer" title="Permitir requisições com imagens nesta plataforma">
                                    <span class="font-black text-slate-500 uppercase">Vision</span>
                                    <input type="checkbox" class="platform-vision-enabled w-4 h-4 bg-slate-900 border-slate-700 rounded text-cyan-600" checked>
                                </label>
                                <label class="flex items-center gap-2" title="Capacidade paralela inicial; cresce automaticamente sob pressão">
                                    <span class="font-black text-slate-500 uppercase">Paralelo</span>
                                    <input type="number" min="1" max="16" class="platform-proxy-parallel w-12 px-1 py-0.5 bg-slate-900 border border-slate-700 rounded text-center text-slate-300">
                                </label>
                                <label class="flex items-center gap-2 cursor-pointer ml-auto">
                                    <span class="font-black text-slate-500 uppercase">Auto-Start</span>
                                    <input type="checkbox" class="platform-autostart w-4 h-4 bg-slate-900 border-slate-700 rounded text-blue-600">
                                </label>
                            </div>
                            <div class="pt-3 border-t border-slate-800/60 space-y-1.5">
                                <label class="block text-ui-label font-black text-slate-500 uppercase tracking-wider">Modelo padrão (proxy secundário)</label>
                                <select class="platform-proxy-default-model w-full px-3 py-2 bg-slate-900 border border-slate-700 rounded-lg text-slate-300 text-ui-label">
                                    <option value="">— Nenhum (não encaminhar) —</option>
                                </select>
                                <p class="text-xs text-slate-600 leading-snug">Usado quando esta plataforma não é a principal: requisições encaminhadas ao proxy são atendidas por este modelo.</p>
                                <label class="block pt-2 text-ui-label font-black text-slate-500 uppercase tracking-wider">Modelo fallback após cota</label>
                                <select class="platform-proxy-fallback-model w-full px-3 py-2 bg-slate-900 border border-slate-700 rounded-lg text-slate-300 text-ui-label">
                                    <option value="">— Nenhum fallback —</option>
                                </select>
                                <p class="text-xs text-slate-600 leading-snug">Tentado uma vez quando o modelo padrão retorna limite de cota, antes de bloquear a plataforma inteira.</p>
                            </div>
                        </div>

                        <div class="glass rounded-[2rem] p-6 space-y-3 shadow-sm">
                            <p class="text-ui-body-sm font-black text-amber-500/80 uppercase tracking-[0.25em]">Limites & Uso</p>
                            <p class="platform-limits-info text-sm text-slate-400 leading-relaxed">—</p>
                            <dl class="space-y-2 text-ui-label">
                                <div class="flex justify-between"><dt class="text-slate-600 uppercase font-black">Req. paralelas (proxy)</dt><dd class="platform-limits-parallel text-slate-400 font-mono">1</dd></div>
                                <div class="flex justify-between"><dt class="text-slate-600 uppercase font-black">API AutoManager</dt><dd class="text-slate-500">Chave obrigatória</dd></div>
                            </dl>
                        </div>
                    </div>
                </div>

                <div class="tab-log-panel xl:w-1/3 xl:max-w-[40%] xl:border-l border-t xl:border-t-0 border-slate-800/60 bg-slate-950/40 shadow-2xl relative">
                    <div class="p-6 border-b border-slate-800 bg-slate-900/40 flex items-center justify-between shrink-0">
                        <div class="flex items-center gap-3">
                            <div class="flex gap-1">
                                <div class="w-1.5 h-1.5 rounded-full bg-slate-700"></div>
                                <div class="w-1.5 h-1.5 rounded-full bg-slate-700"></div>
                                <div class="w-1.5 h-1.5 rounded-full bg-slate-700"></div>
                            </div>
                            <p class="text-ui-body-sm font-black uppercase tracking-[0.25em] text-slate-500 ml-2">Console de Requisições</p>
                        </div>
                        <button class="tab-clear-logs-btn text-slate-600 hover:text-red-400 transition-colors" title="Limpar console">
                            <i class="fas fa-trash-alt text-ui-body-sm"></i>
                        </button>
                    </div>
                    <div class="tab-log-box p-8 font-mono text-sm text-slate-400 leading-6 custom-scroll whitespace-pre-wrap break-words selection:bg-violet-500/20 bg-slate-950/20"></div>
                    <div class="p-4 bg-slate-900/60 border-t border-slate-800/80 flex items-center justify-between shrink-0">
                        <div class="flex items-center gap-3">
                            <div class="w-2 h-2 rounded-full bg-violet-500/50 animate-pulse"></div>
                            <span class="tab-log-status text-ui-label font-black text-slate-600 uppercase tracking-widest">Aguardando instância</span>
                        </div>
                        <span class="tab-log-size text-ui-label font-mono text-slate-700">0 KB</span>
                    </div>
                </div>
            </div>
        </div>
    </template>

    <script>
        window.fixedIp = "{local_ip}";
        window.__constants = {{
            CONTEXT_PRESET_VALUES: {json.dumps(context_preset_values)},
            DEFAULT_CONTEXT_SIZE: {default_context_size},
            CONTEXT_K_MULTIPLIER: {context_k_multiplier},
            DEFAULT_PARALLEL_SLOTS: {default_parallel_slots},
            DEFAULT_BATCH_SIZE: {default_batch_size},
            DEFAULT_CACHE_TYPE: {json.dumps(default_cache_type)},
            DEFAULT_MTP_DRAFT_TOKENS: {default_mtp_draft_tokens},
            DEFAULT_FLASH_ATTN_ENABLED: {json.dumps(DEFAULT_FLASH_ATTN_ENABLED)},
            DEFAULT_MODEL: {json.dumps(default_model)},
            TURBOQUANT_PRESETS: {json.dumps(TURBOQUANT_PRESETS)},
            TURBOQUANT_DEFAULT_CACHE_K: {json.dumps(TURBOQUANT_DEFAULT_CACHE_K)},
            TURBOQUANT_DEFAULT_CACHE_V: {json.dumps(TURBOQUANT_DEFAULT_CACHE_V)},
            TURBOQUANT_CACHE_K_PRESETS: {json.dumps(TURBOQUANT_CACHE_K_PRESETS)},
            TURBOQUANT_CACHE_V_PRESETS: {json.dumps(TURBOQUANT_CACHE_V_PRESETS)},
        }};
    </script>
    <datalist id="cursor-alias-suggestions"></datalist>
    <script type="module" src="/static/js/index.js?v={_DASHBOARD_JS_V}"></script>
</body>
</html>"""


      # ─────────────────────────────────────────────────────────
# Startup event — auto-start default model + OOM watchdog
# ─────────────────────────────────────────────────────────


def _chain_shutdown_signals() -> None:
    """Set shutdown_event on SIGTERM/SIGINT before uvicorn drains SSE streams."""
    if os.name != "posix":
        return

    def _wrap(sig: signal.Signals):
        previous = signal.getsignal(sig)

        def handler(signum, frame):
            shutdown_event.set()
            if callable(previous) and previous not in (
                signal.SIG_IGN,
                signal.SIG_DFL,
            ):
                previous(signum, frame)

        signal.signal(sig, handler)

    _wrap(signal.SIGTERM)
    _wrap(signal.SIGINT)


def _auto_start_default_model() -> None:
    """Load the default models in the background so HTTP starts immediately."""
    default_models = config_manager.get_default_models()
    config = config_manager.get_config()
    card_configs = config.get("model_card_configs", {})
    clone_targets = [
        (normalize_model_path(item.get("path", "")), str(item.get("id")))
        for item in config.get("model_card_clones", [])
        if isinstance(item, dict)
        and item.get("path")
        and item.get("id")
        and card_configs.get(str(item.get("id")), {}).get("auto_start") is True
    ]
    targets = [(path, None) for path in default_models] + clone_targets
    if not targets:
        return

    logger.info("Auto-start requested for: %s", ", ".join(
        f"{path} [{card_id}]" if card_id else path for path, card_id in targets
    ))
    
    # Track assigned ports to avoid collisions during batch start
    assigned_ports = set()

    for model_path, card_id in targets:
        if not os.path.exists(model_path):
            logger.warning(f"Auto-start: model file not found: {model_path}")
            continue

        try:
            saved_cfg = (
                card_configs.get(card_id, {})
                if card_id else config_manager.get_model_settings(model_path)
            )
            if saved_cfg.get("gpu_weights"):
                weights = [
                    GPUWeight(**w) if isinstance(w, dict) else w
                    for w in saved_cfg["gpu_weights"]
                ]
                weights = gpu_manager.normalize_gpu_weights(weights)
                context_size = saved_cfg.get("context_size", DEFAULT_CONTEXT_SIZE)
                parallel_slots = saved_cfg.get("parallel_slots", DEFAULT_PARALLEL_SLOTS)
                batch_size = saved_cfg.get("batch_size", DEFAULT_BATCH_SIZE)
                mmproj_path = saved_cfg.get("mmproj_path")
                mmproj_disabled = saved_cfg.get("mmproj_disabled", False)
                vision_enabled = saved_cfg.get("vision_enabled", True)
                split_mode = saved_cfg.get("split_mode", "layer")
                thinking_enabled = saved_cfg.get("thinking_enabled", True)
                mtp_enabled = saved_cfg.get("mtp_enabled", False)
                mtp_draft_tokens = saved_cfg.get(
                    "mtp_draft_tokens", DEFAULT_MTP_DRAFT_TOKENS
                )
                mtp_model_path = saved_cfg.get("mtp_model_path")
                manual_gpu_override = saved_cfg.get("manual_gpu_override", False)
            else:
                gpus = gpu_manager.detect_gpus()
                weights = []
                max_vram = max((g["vram"] for g in gpus), default=0)
                main_gpu_idx = next(
                    (g["index"] for g in gpus if g["vram"] == max_vram), -1
                )
                for g in gpus:
                    val = 100.0 if g["index"] == main_gpu_idx else 0.0
                    weights.append(
                        GPUWeight(
                            index=g["index"],
                            weight=val,
                            name=g["name"],
                        )
                    )
                if not weights:
                    weights.append(
                        GPUWeight(
                            index=-1,
                            weight=100.0,
                            name="CPU",
                            active=True,
                            device="cpu",
                        )
                    )
                context_size = DEFAULT_CONTEXT_SIZE
                parallel_slots = DEFAULT_PARALLEL_SLOTS
                batch_size = DEFAULT_BATCH_SIZE
                mmproj_path = None
                mmproj_disabled = False
                vision_enabled = True
                split_mode = "layer"
                thinking_enabled = True
                mtp_enabled = False
                mtp_draft_tokens = DEFAULT_MTP_DRAFT_TOKENS
                mtp_model_path = None
                manual_gpu_override = False

            # Auto-allocate port for this model
            port = SERVER_PORT
            while port in assigned_ports or not process_manager._is_port_free(port):
                port += 1
            assigned_ports.add(port)

            # Wait for port to be truly free before starting
            if not process_manager._wait_port_released(port, timeout=5.0):
                logger.warning(f"Auto-start: port {port} may not be fully released")

            start_result = process_manager.start(
                model_path=model_path,
                card_id=card_id,
                gpu_weights=weights,
                context_size=context_size,
                mmproj_path=mmproj_path,
                mmproj_disabled=mmproj_disabled or vision_enabled is False,
                vision_enabled=vision_enabled,
                split_mode=split_mode,
                parallel_slots=parallel_slots,
                batch_size=batch_size,
                ubatch_size=saved_cfg.get("ubatch_size", 512),
                cache_type_k=saved_cfg.get("cache_type_k", DEFAULT_CACHE_TYPE),
                cache_type_v=saved_cfg.get("cache_type_v", DEFAULT_CACHE_TYPE),
                numa_enabled=saved_cfg.get("numa_enabled", False),
                flash_attn_enabled=saved_cfg.get(
                    "flash_attn_enabled", DEFAULT_FLASH_ATTN_ENABLED
                ),
                threads=saved_cfg.get("threads", 0),
                threads_batch=saved_cfg.get("threads_batch", 0),
                thinking_enabled=thinking_enabled,
                mtp_enabled=mtp_enabled,
                mtp_draft_tokens=mtp_draft_tokens,
                mtp_model_path=mtp_model_path,
                total_layers=saved_cfg.get("total_layers", 0),
                port=port,
                manual_gpu_override=manual_gpu_override,
                llama_server_bin=saved_cfg.get("llama_server_bin"),
                backend=saved_cfg.get("backend"),
            )
            logger.info(f"Auto-start: {model_path} started on port {port} (result: {start_result})")
            # Small delay between starts to avoid resource contention peaks
            time.sleep(3)
        except Exception as e:
            logger.error(f"Auto-start error for {model_path}: {e}")


def _auto_start_platforms() -> None:
    """Start platform integrations that are marked for Auto-Start."""
    platform_configs = config_manager.get_platform_configs()
    backend_ids = [
        item["backend_id"]
        for item in platform_manager.catalog()
        if platform_configs.get(item["backend_id"], {}).get("auto_start")
    ]
    if not backend_ids:
        return

    logger.info("Platform auto-start requested for: %s", ", ".join(backend_ids))
    for backend_id in backend_ids:
        _auto_start_platform_with_retry(backend_id)


_OLLAMA_CLOUD_AUTO_START_RETRY_DELAYS = (2.0, 5.0, 10.0, 20.0)


def _auto_start_platform_with_retry(backend_id: str) -> bool:
    """Start one platform, retrying transient Ollama Cloud boot failures."""
    retry_delays = (
        _OLLAMA_CLOUD_AUTO_START_RETRY_DELAYS
        if backend_id == "platform:ollama-cloud"
        else (2.0, 5.0, 10.0)
        if backend_id in {"platform:codex", "platform:claude-code"}
        else ()
    )
    attempts = len(retry_delays) + 1
    for attempt in range(1, attempts + 1):
        try:
            state = platform_manager.start_backend(backend_id, cliproxy_sidecar)
            logger.info(
                "Platform auto-start: %s status=%s port=%s attempt=%s/%s",
                backend_id,
                state.get("status"),
                state.get("sidecar_port"),
                attempt,
                attempts,
            )
            return True
        except Exception as exc:
            if attempt >= attempts or shutdown_event.is_set():
                logger.error(
                    "Platform auto-start error for %s after %s attempt(s): %s",
                    backend_id,
                    attempt,
                    exc,
                )
                return False
            delay = retry_delays[attempt - 1]
            logger.warning(
                "Platform auto-start attempt %s/%s failed for %s: %s; "
                "retrying in %.0fs",
                attempt,
                attempts,
                backend_id,
                exc,
                delay,
            )
            if shutdown_event.wait(delay):
                return False
    return False


_PROXY_BENCHMARK_SCHEMA = 1
_PROXY_BENCHMARK_SAMPLES = 3
_PROXY_BENCHMARK_TIMEOUT_SECONDS = 45.0
_PROXY_BENCHMARK_STARTUP_TIMEOUT_SECONDS = 240
_PROXY_BENCHMARK_PATH = os.path.join(
    os.path.dirname(CONFIG_PATH) or ".", "proxy_backend_benchmarks.json"
)


async def _proxy_benchmark_targets(
    instances: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Resolve o modelo concreto usado para medir cada backend online."""
    await _fetch_platform_model_catalog()
    models_by_port: Dict[int, List[Dict[str, Any]]] = {}
    for instance in instances:
        if instance.get("backend_type") != "platform":
            continue
        port = instance.get("port")
        if port is not None and port not in models_by_port:
            models_by_port[port] = await _fetch_sidecar_models(int(port))

    platform_configs = config_manager.get_platform_configs()
    targets: List[Dict[str, Any]] = []
    for instance in instances:
        if (
            instance.get("status") != "running"
            or instance.get("port") is None
            or instance.get("port") <= 0
            or instance.get("provider") in ("generic-openai", "ollama-cloud")
        ):
            continue
        backend_type = str(instance.get("backend_type") or "local")
        backend_id = proxy_router._backend_id(instance)
        if backend_type == "platform":
            provider = str(instance.get("provider") or "")
            available = filter_models_for_provider(
                models_by_port.get(int(instance["port"]), []),
                provider,
                catalog_ids=_provider_catalog_ids(),
            )
            for model in available:
                root = str(model.get("id") or "")
                if root:
                    register_platform_model_listings(root, provider)
            configured = platform_configs.get(backend_id, {}).get("default_model")
            model_name = resolve_platform_listing_model(str(configured or ""))
            if not model_name and available:
                model_name = str(available[0].get("id") or "")
            if not model_name:
                logger.warning(
                    "[proxy] startup benchmark skipped backend=%s: no model",
                    backend_id,
                )
                continue
        else:
            model_name = str(instance.get("model") or "")
            if not model_name:
                continue
        targets.append({
            "key": proxy_router.benchmark_key(instance),
            "backend_id": backend_id,
            "backend_type": backend_type,
            "provider": instance.get("provider"),
            "port": int(instance["port"]),
            "model": model_name,
            "model_path": instance.get("model_path"),
        })
    return targets


def _proxy_benchmark_fingerprint(targets: List[Dict[str, Any]]) -> str:
    """Assina o conjunto de modelos; portas e ordem de inicializacao nao contam."""
    descriptors: List[Dict[str, Any]] = []
    for target in targets:
        descriptor = {
            "key": target["key"],
            "backend_type": target["backend_type"],
            "model": target["model"],
        }
        if target["backend_type"] == "local" and target.get("model_path"):
            try:
                stat = os.stat(target["model_path"])
            except OSError:
                stat = None
            descriptor["file_size"] = stat.st_size if stat else None
            descriptor["file_mtime_ns"] = stat.st_mtime_ns if stat else None
        descriptors.append(descriptor)
    payload = {
        "schema": _PROXY_BENCHMARK_SCHEMA,
        "targets": sorted(descriptors, key=lambda item: item["key"]),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _load_proxy_benchmark_cache(
    fingerprint: str,
    path: str = _PROXY_BENCHMARK_PATH,
) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != _PROXY_BENCHMARK_SCHEMA
        or payload.get("fingerprint") != fingerprint
        or not isinstance(payload.get("latencies_ms"), dict)
    ):
        return None
    return payload


def _save_proxy_benchmark_cache(
    payload: Dict[str, Any],
    path: str = _PROXY_BENCHMARK_PATH,
) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


async def _measure_proxy_backend_latency(target: Dict[str, Any]) -> float:
    """Mede tempo ate o primeiro evento SSE com uma resposta minima."""
    body = {
        "model": target["model"],
        "messages": [{
            "role": "user",
            "content": "Responda somente OK.",
        }],
        "max_tokens": 1,
        "stream": True,
    }
    headers = {"Authorization": f"Bearer {token_manager.get_or_create()}"}
    timeout = httpx.Timeout(
        _PROXY_BENCHMARK_TIMEOUT_SECONDS,
        connect=5.0,
    )
    started = time.monotonic()
    first_event: Optional[float] = None
    async with client.stream(
        "POST",
        f"http://127.0.0.1:{target['port']}/v1/chat/completions",
        json=body,
        headers=headers,
        timeout=timeout,
    ) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if first_event is None and chunk.strip():
                first_event = time.monotonic()
    if first_event is None:
        raise RuntimeError("stream terminou sem eventos")
    return (first_event - started) * 1000.0


async def _wait_proxy_benchmark_ready(target: Dict[str, Any]) -> bool:
    """Aguarda o llama-server terminar de carregar antes de obter amostras."""
    if target["backend_type"] != "local":
        return True
    deadline = time.monotonic() + _PROXY_BENCHMARK_STARTUP_TIMEOUT_SECONDS
    headers = {"Authorization": f"Bearer {token_manager.get_or_create()}"}
    while not shutdown_event.is_set() and time.monotonic() < deadline:
        try:
            response = await client.get(
                f"http://127.0.0.1:{target['port']}/health",
                headers=headers,
                timeout=5.0,
            )
            if response.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1)
    return False


async def _benchmark_proxy_backends(targets: List[Dict[str, Any]]) -> Dict[str, float]:
    results: Dict[str, float] = {}
    for target in targets:
        if not await _wait_proxy_benchmark_ready(target):
            logger.warning(
                "[proxy] startup benchmark skipped backend=%s: readiness timeout",
                target["backend_id"],
            )
            continue
        samples: List[float] = []
        for sample in range(_PROXY_BENCHMARK_SAMPLES):
            try:
                latency = await _measure_proxy_backend_latency(target)
                samples.append(latency)
                logger.info(
                    "[proxy] startup benchmark backend=%s model=%s sample=%s latency=%.0fms",
                    target["backend_id"], target["model"], sample + 1, latency,
                )
            except (httpx.HTTPError, RuntimeError) as exc:
                logger.warning(
                    "[proxy] startup benchmark failed backend=%s model=%s sample=%s: %s",
                    target["backend_id"], target["model"], sample + 1, exc,
                )
        if samples:
            results[target["key"]] = statistics.median(samples)
    return results


def _expected_startup_backends() -> Tuple[set, set]:
    local_paths = {
        normalize_model_path(path)
        for path in config_manager.get_default_models()
        if path and os.path.exists(path)
    }
    platform_configs = config_manager.get_platform_configs()
    platform_ids = {
        item["backend_id"]
        for item in platform_manager.catalog()
        if platform_configs.get(item["backend_id"], {}).get("auto_start")
    }
    return local_paths, platform_ids


async def _startup_proxy_speed_ranking() -> None:
    """Carrega o ranking salvo ou mede novamente quando os modelos mudam."""
    if not config_manager.get_smart_proxy_settings().get("enabled"):
        return
    expected_local, expected_platform = _expected_startup_backends()
    deadline = time.monotonic() + _PROXY_BENCHMARK_STARTUP_TIMEOUT_SECONDS
    instances: List[Dict[str, Any]] = []
    while not shutdown_event.is_set():
        instances = _hybrid_status().get("instances", [])
        running_local = {
            normalize_model_path(item.get("model_path") or "")
            for item in instances
            if item.get("status") == "running"
            and item.get("backend_type") != "platform"
        }
        running_platform = {
            item.get("backend_id")
            for item in instances
            if item.get("status") == "running"
            and item.get("backend_type") == "platform"
        }
        if expected_local <= running_local and expected_platform <= running_platform:
            break
        if time.monotonic() >= deadline:
            logger.warning(
                "[proxy] startup benchmark timed out waiting for all configured models"
            )
            break
        await asyncio.sleep(1)
    if shutdown_event.is_set():
        return
    targets = await _proxy_benchmark_targets(instances)
    if not targets:
        return
    fingerprint = _proxy_benchmark_fingerprint(targets)
    cached = _load_proxy_benchmark_cache(fingerprint)
    target_keys = {target["key"] for target in targets}
    if cached is not None and target_keys <= set(cached["latencies_ms"]):
        proxy_router.set_benchmark_results(
            cached["latencies_ms"], measured_at=cached.get("measured_at")
        )
        logger.info("[proxy] startup speed ranking restored from cache")
        return
    if cached is not None:
        logger.info("[proxy] cached speed ranking is incomplete; measuring again")
    logger.info("[proxy] model set changed; measuring startup speed ranking")
    results = await _benchmark_proxy_backends(targets)
    measured_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "schema": _PROXY_BENCHMARK_SCHEMA,
        "fingerprint": fingerprint,
        "measured_at": measured_at,
        "latencies_ms": results,
        "models": {target["key"]: target["model"] for target in targets},
    }
    try:
        _save_proxy_benchmark_cache(payload)
    except OSError as exc:
        logger.warning("[proxy] failed to persist startup speed ranking: %s", exc)
    proxy_router.set_benchmark_results(results, measured_at=measured_at)


_PROXY_SESSION_JANITOR_INTERVAL_SEC = 60


async def _proxy_session_janitor() -> None:
    """Remove sticky sessions ociosas além do TTL, mesmo sem tráfego / poll da UI."""
    while not shutdown_event.is_set():
        try:
            removed = await proxy_router.expire_idle()
            if removed:
                logger.info(
                    "[proxy] auto-clean removed %d idle sticky session(s)", removed
                )
        except Exception:
            logger.exception("[proxy] auto-clean failed")
        for _ in range(_PROXY_SESSION_JANITOR_INTERVAL_SEC):
            if shutdown_event.is_set():
                return
            await asyncio.sleep(1)


@app.on_event("startup")
async def startup_event():
    """Start OOM watchdog, download runner, and optionally auto-start default model."""
    _chain_shutdown_signals()
    get_llama_server_bin()
    oom_watchdog.start()
    threading.Thread(target=_run_downloads, args=(shutdown_event,), daemon=True).start()
    threading.Thread(
        target=_auto_start_default_model,
        daemon=True,
        name="auto-start",
    ).start()
    threading.Thread(
        target=_auto_start_platforms,
        daemon=True,
        name="platform-auto-start",
    ).start()
    asyncio.create_task(_proxy_session_janitor(), name="proxy-session-janitor")
    asyncio.create_task(
        _startup_proxy_speed_ranking(),
        name="proxy-startup-speed-ranking",
    )


@app.on_event("shutdown")
async def shutdown_event_handler():
    """Signal all background tasks to stop and kill llama-server."""
    logger.info("Encerrando Automanager Llama.cpp...")
    shutdown_event.set()
    await proxy_router.flush()
    oom_watchdog.stop()
    process_manager.stop()


# ─────────────────────────────────────────────────────────
# Background download task runner
# ─────────────────────────────────────────────────────────


def _persist_vision_download_mmproj(download_id: str, dest_path: str) -> None:
    """Save mmproj_path to the parent model after a vision download completes."""
    with download_mgr._lock:
        entry = download_mgr._downloads.get(download_id) or {}
    if entry.get("status") != "completed":
        return
    model_path = entry.get("model_path")
    if not model_path:
        return
    if not _is_projector_filename(os.path.basename(dest_path).lower()):
        return
    mmproj_path = os.path.normpath(dest_path).replace("\\", "/")
    config_manager.update_model_settings(model_path, {"mmproj_path": mmproj_path})
    _invalidate_models_cache()


def _run_downloads(stop_event: threading.Event):
    """Periodically process background downloads."""
    while not stop_event.is_set():
        with download_mgr._lock:
            to_process = list(download_mgr._downloads_queue)
            download_mgr._downloads_queue.clear()
        for download_id, url, filename, path in to_process:
            if stop_event.is_set():
                break
            with download_mgr._lock:
                if download_mgr._downloads.get(download_id, {}).get("cancel_requested"):
                    continue
            download_mgr._do_download(download_id, url, filename, path)
            _persist_vision_download_mmproj(download_id, path)
        time.sleep(1)


# ─────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────


def get_local_ip() -> str:
    """Detect local IP address."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=MANAGER_PORT,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT_SEC,
    )
