"""Strata inference engine backend integration for AutoManager."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

from paths import INSTALL_ROOT

DATA_DIR = os.path.join(INSTALL_ROOT, "data")
_WARMED_FILES: Set[str] = set()
_WARM_LOCK = threading.Lock()


def _warm_files_async(paths: List[str]) -> None:
    """Advise the OS to preload shared PLE/expert files into page cache once."""
    to_warm: List[str] = []
    with _WARM_LOCK:
        for p in paths:
            if p and os.path.isfile(p) and p not in _WARMED_FILES:
                _WARMED_FILES.add(p)
                to_warm.append(p)
    if not to_warm:
        return

    def _worker() -> None:
        buf_size = 16 * 1024 * 1024
        for path in to_warm:
            try:
                fd = os.open(path, os.O_RDONLY)
                try:
                    if hasattr(os, "posix_fadvise"):
                        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_WILLNEED)
                    while os.read(fd, buf_size):
                        pass
                finally:
                    os.close(fd)
            except OSError:
                pass

    threading.Thread(target=_worker, name="strata-page-warmer", daemon=True).start()


def warm_strata_instance_async(
    port: int, api_token: str, proc: Any, logger: Any = None
) -> None:
    """Wait for a Strata instance to become ready and run 2 short warmup prompts.

    Populates VRAM expert cache, CUDA graphs, and DFlash2 state so the first
    real user request runs at full speed instead of hitting cold-start stalls.
    """
    def _worker() -> None:
        health_url = f"http://127.0.0.1:{port}/health"
        deadline = time.time() + 360.0
        ready = False
        while time.time() < deadline:
            if proc is not None and proc.poll() is not None:
                return
            try:
                with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                pass
            time.sleep(2.0)

        if not ready:
            return

        chat_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        prompts = (
            "List numbers 1 to 15.",
            "Briefly explain how a GPU works.",
        )
        for idx, text in enumerate(prompts, start=1):
            if proc is not None and proc.poll() is not None:
                return
            payload = json.dumps(
                {
                    "model": "qwen4",
                    "messages": [{"role": "user", "content": text}],
                    "max_tokens": 150,
                    "temperature": 0.2,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                chat_url,
                data=payload,
                headers={
                    "Authorization": f"Bearer {api_token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=60.0) as resp:
                    resp.read()
                if logger is not None:
                    logger.info("Strata warmup %d/%d completed on port %s", idx, len(prompts), port)
            except Exception as exc:
                if logger is not None:
                    logger.warning("Strata warmup %d/%d failed on port %s: %s", idx, len(prompts), port, exc)
                break

    threading.Thread(
        target=_worker, name=f"strata-warmup-{port}", daemon=True
    ).start()

_DEFAULT_STRATA_ROOTS = (
    os.environ.get("STRATA_ROOT", "").strip(),
    "/media/Dados/Strata-v0225",
    "/media/Dados/Strata",
)

_SM60_ENV: Dict[str, str] = {
    "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    "STRATA_NO_ARENA_THP": "1",
    "STRATA_EXCHANGE_ROTATE": "1",
    "STRATA_DENSE_F32": "1",
    "STRATA_KQ_DENSE_SM60": "1",
    "STRATA_KQ_EXPERT_SM60": "1",
    "STRATA_KQ256": "1",
    "STRATA_DF2_HFMA2": "1",
    "STRATA_DF2_HEAD_Q4": "1",
    "STRATA_DF2_LOOKUP_SKIP": "8",
    "STRATA_GR_Q8_SM60": "3",
    "STRATA_HGEMM_SM60": "3",
    "STRATA_PATTN_SM60": "1",
    "STRATA_SELECT_SIMT": "3",
    "STRATA_SELECT_LONG": "1",
    "STRATA_SCORES_DX_HFMA2": "1",
    "STRATA_ARGMAX_ROWS_SM70": "1",
    "STRATA_VERIFY_DEVICE_HITS": "1",
    "STRATA_SH_STREAM": "1",
    "STRATA_SPEC_COST": "1",
    "STRATA_TSUM": "1",
    "STRATA_LFUSE": "1",
    "STRATA_DEQUANT_SIDE": "1",
    "STRATA_PLE_COMPACT": "1",
    "STRATA_PLE_COPY_STREAM": "1",
    "STRATA_SMALL_UNR": "3",
    "STRATA_GR_NORM_FAST": "1",
    "STRATA_QSA_ROWS": "1",
}

_SM86_ENV: Dict[str, str] = {
    "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    "STRATA_NO_ARENA_THP": "1",
    "STRATA_DF2_HEAD_Q4": "1",
}


def is_strata_model(model_path: str, backend: Optional[str] = None) -> bool:
    """Return True when the target model should be served by Strata."""
    if (backend or "").strip().lower() == "strata":
        return True
    if not model_path:
        return False
    lower = model_path.lower()
    if lower.endswith(".strata.json"):
        return True
    if os.path.isdir(model_path):
        return os.path.isdir(os.path.join(model_path, "pack-trunk40"))
    return False


def resolve_strata_root() -> str:
    """Locate the Strata repository root containing terminal/strata.py."""
    for root in _DEFAULT_STRATA_ROOTS:
        if root and os.path.isfile(os.path.join(root, "terminal", "strata.py")):
            return root
    raise FileNotFoundError(
        "Repositório Strata não encontrado (esperado terminal/strata.py em STRATA_ROOT ou /media/Dados/Strata-v0225)."
    )


def _gpu_arch_for_indices(gpu_manager: Any, gpu_indices: List[int]) -> str:
    """Return 'sm60' if any selected GPU is Pascal/P100, else 'sm86'."""
    gpus = []
    if hasattr(gpu_manager, "detect_gpus"):
        try:
            gpus = gpu_manager.detect_gpus() or []
        except Exception:
            gpus = []
    if not gpus:
        gpus = getattr(gpu_manager, "gpus", None) or getattr(gpu_manager, "_gpus_cache", None) or []

    by_idx: Dict[int, str] = {}
    for i, g in enumerate(gpus):
        if isinstance(g, dict):
            by_idx[int(g.get("index", i))] = str(g.get("name", ""))
        else:
            by_idx[int(getattr(g, "index", i))] = str(getattr(g, "name", ""))

    for idx in gpu_indices:
        name = (by_idx.get(idx) or "").lower()
        if "p100" in name or "pascal" in name or "1080" in name or "1070" in name:
            return "sm60"
    return "sm86"


def resolve_strata_exe(strata_root: str, arch: str) -> str:
    """Select the compiled Strata engine binary for the target GPU architecture."""
    candidates = (
        [
            os.path.join(strata_root, "build-q4lite-sm60", "strata"),
            os.path.join(strata_root, "build-q4lite-p100", "strata"),
        ]
        if arch == "sm60"
        else [
            os.path.join(strata_root, "build-q4lite-sm86", "strata"),
            os.path.join(strata_root, "build-q4lite", "strata"),
        ]
    )
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise FileNotFoundError(
        f"Binário Strata para {arch} não encontrado. Candidatos: {', '.join(candidates)}"
    )


def _replace_or_append_arg(args: List[str], flag: str, value: Optional[str] = None) -> None:
    """Update a CLI flag in args in-place or append it."""
    if flag in args:
        idx = args.index(flag)
        if value is None:
            return
        if idx + 1 < len(args):
            args[idx + 1] = value
        else:
            args.append(value)
    else:
        args.append(flag)
        if value is not None:
            args.append(value)


def _remove_arg(args: List[str], flag: str, has_value: bool = True) -> None:
    if flag not in args:
        return
    idx = args.index(flag)
    del args[idx : idx + (2 if has_value else 1)]


def friendly_strata_model_name(
    model_path: str, arch: str, gpu_indices: List[int], base_name: Optional[str] = None
) -> str:
    """Build a friendly, per-GPU model identifier for Strata instances."""
    raw = (base_name or os.path.basename(model_path) or "strata-model").strip()
    lower = raw.lower()
    if "qwen4" in lower and "35b" in lower:
        prefix = "qwen4-35b"
    else:
        prefix = raw.removesuffix(".strata.json").removesuffix("-strata")
    if arch == "sm86":
        suffix = f"rtx3090-{gpu_indices[0]}" if len(gpu_indices) > 1 else "rtx3090"
    elif len(gpu_indices) == 1:
        suffix = f"p100-{gpu_indices[0]}"
    else:
        suffix = "p100"
    return f"{prefix}-{suffix}"


def build_strata_launch(
    model_path: str,
    gpu_indices: List[int],
    gpu_manager: Any,
    port: int,
    api_token: str,
    context_size: int,
    parallel_slots: int = 1,
    cache_type_k: str = "int8",
) -> Tuple[List[str], Dict[str, str], str, str]:
    """Build (cmd, env, cwd, run_config_path) to launch `strata.py serve`."""
    strata_root = resolve_strata_root()
    strata_py = os.path.join(strata_root, "terminal", "strata.py")
    arch = _gpu_arch_for_indices(gpu_manager, gpu_indices)
    exe_path = resolve_strata_exe(strata_root, arch)

    if model_path.lower().endswith(".strata.json"):
        with open(model_path, "r", encoding="utf-8") as fh:
            cfg: Dict[str, Any] = json.load(fh)
    else:
        base_dir = model_path
        cfg = {
            "arch": "qwen4exp",
            "args": [
                "--pack", os.path.join(base_dir, "pack-trunk40"),
                "--native", os.path.join(base_dir, "qwen4-35b-a3b-trunk40.gguf"),
                "--native-dense-gguf", os.path.join(base_dir, "qwen4-35b-a3b-trunk40.gguf"),
                "--expert-profile", os.path.join(base_dir, "expert-profile.bin"),
                "--expert-cache", "auto",
                "--prefill", "auto:16384" if arch == "sm60" else "4096",
                "--max-context", str(max(4096, int(context_size))),
                "--kv", "int8" if cache_type_k in ("", "f16", "q8_0", "int8") else cache_type_k,
                "--ple-io", "mmap",
                "--vram-reserve-mib", "448",
                "--pcie-frac", "0",
            ],
            "tokenizer": os.path.join(base_dir, "pack-trunk40", "tokenizer"),
            "model_name": os.path.basename(base_dir),
        }

    # Cards tuned by hand (e.g. the RTX 3090 1M-context profile) can opt out of the
    # automatic KV-resident/prefill/conversation-cache/executable overrides below.
    keep_runtime = bool(cfg.pop("keep_runtime_args", False))

    args = list(cfg.get("args") or [])
    if context_size and context_size > 0:
        _replace_or_append_arg(args, "--max-context", str(int(context_size)))

    if keep_runtime:
        pass
    elif arch == "sm60":
        # 16 GB P100 requires KV streaming for large contexts
        _replace_or_append_arg(args, "--kv-resident", "20480")
        _replace_or_append_arg(args, "--prefill", "auto:16384")
    else:
        _remove_arg(args, "--kv-resident", has_value=True)
        _replace_or_append_arg(args, "--prefill", "4096")

    # Share experts.bin via OS page cache so 3 concurrent instances fit in 62 GiB RAM,
    # and lock the 11.5 GiB PLE table in RAM so token generation never hits the HDD.
    _replace_or_append_arg(args, "--mmap-experts")
    _replace_or_append_arg(args, "--ple-io", "ram")
    if not keep_runtime:
        _replace_or_append_arg(args, "--conversation-cache-mib", "4096")

    # Preserve DFlash2 tuning flags in user_args so `strata.py serve` does not
    # reset them to its built-in defaults (--spec 6 --draft-conf 0.7).
    user_args = list(cfg.get("user_args") or [])
    for flag in ("--spec", "--draft-conf"):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 < len(args):
                _replace_or_append_arg(user_args, flag, args[idx + 1])
    if user_args:
        cfg["user_args"] = user_args

    custom_exe = str(cfg.get("exe") or "") if keep_runtime else ""
    if custom_exe and os.path.isfile(custom_exe) and os.access(custom_exe, os.X_OK):
        exe_path = custom_exe
    cfg["exe"] = exe_path
    cfg["args"] = args
    cfg["cwd"] = strata_root
    cfg["port"] = int(port)
    cfg["api_key"] = api_token
    cfg["model_name"] = friendly_strata_model_name(
        model_path, arch, gpu_indices, base_name=cfg.get("model_name")
    )
    cfg["gpus_asked"] = True
    if len(gpu_indices) > 1:
        cfg["gpu"] = list(gpu_indices)
        cfg["layer_split"] = cfg.get("layer_split") or "auto"
    elif len(gpu_indices) == 1:
        cfg["gpu"] = int(gpu_indices[0])
        cfg.pop("layer_split", None)
    else:
        cfg["gpu"] = 0

    base_env = dict(_SM60_ENV if arch == "sm60" else _SM86_ENV)
    base_env.update(cfg.get("env") or {})
    cfg["env"] = base_env

    os.makedirs(DATA_DIR, exist_ok=True)
    run_cfg_path = os.path.join(DATA_DIR, f"strata_run_{port}.json")
    with open(run_cfg_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)

    cmd = [
        sys.executable,
        strata_py,
        "serve",
        "--config",
        run_cfg_path,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    if parallel_slots and parallel_slots > 1:
        cmd.extend(["--parallel", str(int(parallel_slots))])

    env = os.environ.copy()
    env.update(base_env)
    env["CUDA_VISIBLE_DEVICES"] = ",".join(str(i) for i in gpu_indices) if gpu_indices else "0"

    warm_targets: List[str] = []
    for flag in ("--ple-gguf", "--native"):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 < len(args):
                warm_targets.append(args[idx + 1])
    if "--pack" in args:
        idx = args.index("--pack")
        if idx + 1 < len(args):
            warm_targets.append(os.path.join(args[idx + 1], "experts.bin"))
    _warm_files_async(warm_targets)

    return cmd, env, strata_root, run_cfg_path
