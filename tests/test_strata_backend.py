"""Unit tests for Strata backend integration in AutoManager."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from model_manager import ModelScanner
from process_manager import ProcessManager
from schemas import GPUWeight
from strata_backend import build_strata_launch, is_strata_model


def _fake_gpu_manager():
    return SimpleNamespace(
        gpus=[
            SimpleNamespace(index=0, name="Tesla P100-PCIE-16GB"),
            SimpleNamespace(index=1, name="Tesla P100-PCIE-16GB"),
            SimpleNamespace(index=2, name="NVIDIA GeForce RTX 3090"),
        ]
    )


def test_is_strata_model(tmp_path):
    assert is_strata_model("/models/qwen4.strata.json")
    assert is_strata_model("/models/any.gguf", backend="strata")
    assert not is_strata_model("/models/qwen3.gguf")
    pack_dir = tmp_path / "qwen4-pack"
    (pack_dir / "pack-trunk40").mkdir(parents=True)
    assert is_strata_model(str(pack_dir))


def test_build_strata_launch_rtx3090_and_p100(tmp_path, monkeypatch):
    monkeypatch.setattr("strata_backend.DATA_DIR", str(tmp_path))
    strata_root = tmp_path / "Strata"
    (strata_root / "terminal").mkdir(parents=True)
    (strata_root / "terminal" / "strata.py").write_text("# stub\n", encoding="utf-8")
    for sub in ("build-q4lite-sm86", "build-q4lite-sm60"):
        d = strata_root / sub
        d.mkdir()
        exe = d / "strata"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
    monkeypatch.setenv("STRATA_ROOT", str(strata_root))

    desc = tmp_path / "qwen4.strata.json"
    desc.write_text(
        json.dumps({"args": ["--max-context", "32768", "--kv-resident", "20480"]}),
        encoding="utf-8",
    )
    gm = _fake_gpu_manager()

    # RTX 3090 (index 2)
    cmd_3090, env_3090, _cwd, cfg_3090_path = build_strata_launch(
        str(desc), [2], gm, port=8091, api_token="tok", context_size=262144
    )
    cfg_3090 = json.loads(open(cfg_3090_path, encoding="utf-8").read())
    assert cfg_3090["exe"].endswith("build-q4lite-sm86/strata")
    assert cfg_3090["gpu"] == 2
    assert "--kv-resident" not in cfg_3090["args"]
    assert cfg_3090["model_name"].endswith("-rtx3090")
    assert env_3090["CUDA_VISIBLE_DEVICES"] == "2"
    assert "serve" in cmd_3090

    # Tesla P100 (index 0)
    cmd_p100, env_p100, _cwd2, cfg_p100_path = build_strata_launch(
        str(desc), [0], gm, port=8092, api_token="tok", context_size=262144
    )
    cfg_p100 = json.loads(open(cfg_p100_path, encoding="utf-8").read())
    assert cfg_p100["exe"].endswith("build-q4lite-sm60/strata")
    assert cfg_p100["gpu"] == 0
    assert cfg_p100["model_name"].endswith("-p100-0")
    assert "--kv-resident" in cfg_p100["args"]
    assert env_p100["STRATA_HGEMM_SM60"] == "3"
    assert env_p100["CUDA_VISIBLE_DEVICES"] == "0"
    assert "serve" in cmd_p100

    # Dual Tesla P100 (indices 0, 1)
    _, _, _, cfg_2p_path = build_strata_launch(
        str(desc), [0, 1], gm, port=8093, api_token="tok", context_size=131072
    )
    cfg_2p = json.loads(open(cfg_2p_path, encoding="utf-8").read())
    assert cfg_2p["gpu"] == [0, 1]
    assert cfg_2p["layer_split"] == "auto"


def test_model_scanner_detects_strata_json(tmp_path):
    (tmp_path / "qwen4-iq4xs.strata.json").write_text("{}", encoding="utf-8")
    cfg = MagicMock()
    cfg.load.return_value = {"model_configs": {}}
    scanner = ModelScanner(cfg, MagicMock(), models_dir=str(tmp_path))
    res = scanner.scan()
    assert len(res["models"]) == 1
    assert res["models"][0]["backend"] == "strata"


def test_process_manager_routes_strata_start(tmp_path, monkeypatch):
    gm = _fake_gpu_manager()
    gm.normalize_gpu_weights = lambda w: w
    gm.validate_gpu_weights = lambda w: (True, None)
    gm.get_visible_devices = lambda w: "2"
    tok = MagicMock()
    tok.get_or_create.return_value = "secret"
    pm = ProcessManager(MagicMock(), tok, gm, MagicMock())

    fake_proc = MagicMock()
    fake_proc.pid = 99999
    fake_proc.poll.return_value = None

    with patch("process_manager.build_strata_launch") as mock_build, patch(
        "process_manager.subprocess.Popen", return_value=fake_proc
    ) as mock_popen:
        mock_build.return_value = (["python", "strata.py"], {"CUDA_VISIBLE_DEVICES": "2"}, "/tmp", "/tmp/cfg.json")
        res = pm.start(
            model_path="/models/qwen4.strata.json",
            gpu_weights=[GPUWeight(index=2, name="NVIDIA GeForce RTX 3090", weight=1.0)],
            context_size=262144,
            port=8095,
        )
        assert res["port"] == 8095
        assert mock_popen.called
        assert pm._requests[8095].backend == "strata"


def test_inject_ui_base_tag_sets_strata_api_key():
    from llama_manager import _inject_ui_base_tag

    html = "<html><head><title>Strata</title></head><body></body></html>"
    out = _inject_ui_base_tag(html, 8086, api_key="secret-123")
    assert '<base href="/ui/8086/">' in out
    assert 'localStorage.setItem("strata.apikey"' in out
    assert '"ui:8086:"' in out
    assert '"ui_8086_"' in out
    assert "/ui/extract-pdf" in out
    assert "secret-123" in out


def test_process_manager_reports_starting_until_health_ok():
    gm = _fake_gpu_manager()
    pm = ProcessManager(MagicMock(), MagicMock(), gm, MagicMock())
    fake_proc = MagicMock()
    fake_proc.pid = 42424
    fake_proc.poll.return_value = None
    pm.processes[8099] = fake_proc
    pm._requests[8099] = MagicMock(path="/models/q.strata.json", card_id=None, model_dump=lambda: {})

    with patch("urllib.request.urlopen", side_effect=OSError("not ready")):
        st = pm.get_status()
        assert st["instances"][0]["status"] == "starting"

    ok_resp = MagicMock()
    ok_resp.status = 200
    ok_resp.__enter__ = lambda self: self
    ok_resp.__exit__ = lambda *a: None
    with patch("urllib.request.urlopen", return_value=ok_resp):
        st = pm.get_status()
        assert st["instances"][0]["status"] == "running"


def test_keep_runtime_args_preserves_tuned_card(tmp_path, monkeypatch):
    strata_root = tmp_path / "strata"
    (strata_root / "terminal").mkdir(parents=True)
    (strata_root / "terminal" / "strata.py").write_text("# stub\n", encoding="utf-8")
    for sub in ("build-q4lite-sm86", "build-q4lite-sm60"):
        d = strata_root / sub
        d.mkdir()
        exe = d / "strata"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
    custom = tmp_path / "custom-strata"
    custom.write_text("#!/bin/sh\n", encoding="utf-8")
    custom.chmod(0o755)
    monkeypatch.setenv("STRATA_ROOT", str(strata_root))

    desc = tmp_path / "qwen4-1m.strata.json"
    desc.write_text(
        json.dumps({
            "args": ["--max-context", "1048576", "--kv-resident", "163840",
                     "--conversation-cache-mib", "0", "--prefill", "4096"],
            "env": {"STRATA_SELECT_LONG": "1", "STRATA_TOPK_MULTI": "1"},
            "exe": str(custom),
            "keep_runtime_args": True,
        }),
        encoding="utf-8",
    )
    _cmd, env, _cwd, cfg_path = build_strata_launch(
        str(desc), [2], _fake_gpu_manager(), port=8095, api_token="tok", context_size=1048576
    )
    cfg = json.loads(open(cfg_path, encoding="utf-8").read())
    args = cfg["args"]
    assert cfg["exe"] == str(custom)
    assert args[args.index("--kv-resident") + 1] == "163840"
    assert args[args.index("--conversation-cache-mib") + 1] == "0"
    assert cfg["env"]["STRATA_TOPK_MULTI"] == "1"
    assert "keep_runtime_args" not in cfg
