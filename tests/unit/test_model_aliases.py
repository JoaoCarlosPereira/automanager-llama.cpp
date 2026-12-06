import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import llama_manager
from config_manager import ConfigManager
from llama_manager import app, auth_manager, config_manager
from platform_manager import (
    clear_platform_listing_registry,
    platform_model_listing_id,
    register_platform_bare_model,
)

client = TestClient(app)

PLATFORM_INST = {
    "port": 9100,
    "backend_type": "platform",
    "model": "Codex",
    "provider": "antigravity",
}
GEMINI_LISTING = platform_model_listing_id("gemini-3.1-pro-low", "antigravity")


@pytest.fixture(autouse=True)
def override_auth():
    app.dependency_overrides[llama_manager.require_api_token] = lambda: True
    app.dependency_overrides[auth_manager.check_auth] = lambda: True
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def alias_cfg(tmp_path, monkeypatch):
    cfg = ConfigManager(config_path=str(tmp_path / "cfg.json"))
    monkeypatch.setattr(llama_manager, "config_manager", cfg)
    cfg.set_model_alias("gpt-4o", "gemini-3.1-pro-low")
    return cfg


def test_config_resolve_model_alias(alias_cfg):
    assert alias_cfg.resolve_model_alias("gpt-4o") == "gemini-3.1-pro-low"
    assert alias_cfg.resolve_model_alias("other") == "other"
    assert alias_cfg.is_removed_model_alias("gpt-4o") is False


def test_config_accepts_custom_alias_beyond_predefined(tmp_path):
    cfg = ConfigManager(config_path=str(tmp_path / "cfg.json"))
    cfg.set_model_alias("meu-modelo-rapido", "gemini-3.1-pro-low")
    assert cfg.get_model_aliases() == {
        "meu-modelo-rapido": "gemini-3.1-pro-low",
    }
    assert cfg.resolve_model_alias("meu-modelo-rapido") == "gemini-3.1-pro-low"


def test_config_updates_local_alias_target_on_model_rename(tmp_path):
    cfg = ConfigManager(config_path=str(tmp_path / "cfg.json"))
    cfg.set_model_alias("qwen-local", "/models/Qwen3.gguf")

    cfg.replace_model_alias_target("/models/Qwen3.gguf", "/models/Qwen3-renamed.gguf")

    assert cfg.get_model_aliases() == {
        "qwen-local": "/models/Qwen3-renamed.gguf",
    }


def test_config_removes_local_alias_target_on_model_delete(tmp_path):
    cfg = ConfigManager(config_path=str(tmp_path / "cfg.json"))
    cfg.set_model_alias("qwen-local", "/models/Qwen3.gguf")

    cfg.replace_model_alias_target("/models/Qwen3.gguf", None)

    assert cfg.get_model_aliases() == {}


def test_removed_alias_is_marked_and_can_be_reused(tmp_path):
    cfg = ConfigManager(config_path=str(tmp_path / "cfg.json"))
    cfg.set_model_alias("qwen-local", "/models/Qwen3.gguf")

    cfg.set_model_alias("qwen-local", None)

    assert cfg.get_model_aliases() == {}
    assert cfg.is_removed_model_alias("qwen-local") is True

    cfg.set_model_alias("qwen-local", "/models/Qwen4.gguf")

    assert cfg.is_removed_model_alias("qwen-local") is False


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
def test_v1_models_includes_aliases(mock_get, mock_status, alias_cfg):
    mock_status.return_value = {"instances": [PLATFORM_INST]}
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "object": "list",
        "data": [{"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"}],
    }
    mock_get.return_value = resp

    response = client.get("/v1/models")
    assert response.status_code == 200
    ids = [m["id"] for m in response.json()["data"]]
    assert GEMINI_LISTING in ids
    assert "gpt-4o" in ids
    # Aliases must appear before real model names (higher priority for clients).
    assert ids.index("gpt-4o") < ids.index(GEMINI_LISTING)
    alias_entry = next(m for m in response.json()["data"] if m["id"] == "gpt-4o")
    assert alias_entry["owned_by"] == "llamacpp"
    assert "meta" in alias_entry
    assert alias_entry["meta"].get("is_alias") is True


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
def test_v1_models_custom_alias_listed_before_real_name(mock_get, mock_status, alias_cfg):
    alias_cfg.set_model_alias("agente-local", "gemini-3.1-pro-low")
    mock_status.return_value = {"instances": [PLATFORM_INST]}
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "object": "list",
        "data": [{"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"}],
    }
    mock_get.return_value = resp

    response = client.get("/v1/models")
    assert response.status_code == 200
    ids = [m["id"] for m in response.json()["data"]]
    assert "agente-local" in ids
    assert ids.index("agente-local") < ids.index(GEMINI_LISTING)
    assert ids.index("gpt-4o") < ids.index(GEMINI_LISTING)


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
def test_v1_models_local_alias_copies_local_entry(mock_get, mock_status, alias_cfg):
    local_inst = {
        "port": 9101,
        "backend_type": "local",
        "model": "Qwen3.gguf",
        "model_path": "/models/Qwen3.gguf",
    }
    alias_cfg.set_model_alias("qwen-local", "/models/Qwen3.gguf")
    mock_status.return_value = {"instances": [local_inst]}
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "object": "list",
        "data": [{"id": "/models/Qwen3.gguf", "object": "model", "owned_by": "llamacpp"}],
    }
    mock_get.return_value = resp

    response = client.get("/v1/models")

    assert response.status_code == 200
    alias_entry = next(
        model for model in response.json()["data"] if model["id"] == "qwen-local"
    )
    assert alias_entry["owned_by"] == "llamacpp"
    assert alias_entry["meta"]["root_model"] == "/models/Qwen3.gguf"


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
def test_v1_models_platform_entries_use_opaque_cursor_slug(mock_get, mock_status, alias_cfg):
    mock_status.return_value = {"instances": [PLATFORM_INST]}
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "object": "list",
        "data": [{"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"}],
    }
    mock_get.return_value = resp

    response = client.get("/v1/models")
    assert response.status_code == 200
    entry = next(m for m in response.json()["data"] if m["id"] == GEMINI_LISTING)
    assert entry["owned_by"] == "llamacpp"
    assert entry["meta"]["root_model"] == "gemini-3.1-pro-low"
    assert "n_ctx" in entry["meta"]


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
@patch("llama_manager.client.post", new_callable=AsyncMock)
def test_chat_resolves_opaque_platform_listing(mock_post, mock_get, mock_status, alias_cfg):
    mock_status.return_value = {
        "instances": [
            {"port": 8085, "backend_type": "local", "model": "Qwen3.6-35B.gguf", "model_path": "/m/Qwen.gguf"},
            PLATFORM_INST,
        ],
    }
    models_resp = MagicMock(spec=httpx.Response)
    models_resp.raise_for_status.return_value = None
    models_resp.json.return_value = {
        "object": "list",
        "data": [{"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"}],
    }
    mock_get.return_value = models_resp
    upstream = MagicMock(spec=httpx.Response)
    upstream.status_code = 200
    upstream.headers = httpx.Headers({"Content-Type": "application/json"})
    upstream.content = json.dumps({"id": "x", "model": "gemini-3.1-pro-low"}).encode()
    mock_post.return_value = upstream

    response = client.post(
        "/v1/chat/completions",
        json={"model": GEMINI_LISTING, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    sent = json.loads(mock_post.call_args.kwargs["content"])
    assert sent["model"] == "gemini-3.1-pro-low"
    assert response.json()["model"] == "gemini-3.1-pro-low"


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
@patch("llama_manager.client.post", new_callable=AsyncMock)
def test_chat_resolves_alias_before_forward(mock_post, mock_get, mock_status, alias_cfg):
    mock_status.return_value = {"instances": [PLATFORM_INST]}
    models_resp = MagicMock(spec=httpx.Response)
    models_resp.raise_for_status.return_value = None
    models_resp.json.return_value = {
        "object": "list",
        "data": [{"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"}],
    }
    mock_get.return_value = models_resp
    upstream = MagicMock(spec=httpx.Response)
    upstream.status_code = 200
    upstream.headers = httpx.Headers({"Content-Type": "application/json"})
    upstream.content = json.dumps({"id": "x", "model": "gemini-3.1-pro-low"}).encode()
    mock_post.return_value = upstream

    response = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    sent = json.loads(mock_post.call_args.kwargs["content"])
    assert sent["model"] == "gemini-3.1-pro-low"
    assert response.json()["model"] == "gemini-3.1-pro-low"


def test_inject_model_aliases_replaces_colliding_real_id(alias_cfg):
    """Se a plataforma já expõe o id do alias, o alias substitui essa entrada."""
    alias_cfg.set_model_alias("haiku-5.5", "/models/luna-5.gguf")
    models = [
        {
            "id": "haiku-5.5",
            "object": "model",
            "owned_by": "antigravity",
            "meta": {"root_model": "haiku-5.5"},
        },
        {
            "id": "/models/luna-5.gguf",
            "object": "model",
            "owned_by": "llamacpp",
            "meta": {"root_model": "/models/luna-5.gguf"},
        },
    ]

    result = llama_manager._inject_model_aliases(models)
    ids = [m["id"] for m in result]
    alias_entry = next(m for m in result if m["id"] == "haiku-5.5")

    assert ids.count("haiku-5.5") == 1
    assert ids.index("haiku-5.5") < ids.index("/models/luna-5.gguf")
    assert alias_entry["meta"]["is_alias"] is True
    assert alias_entry["meta"]["alias_target"] == "/models/luna-5.gguf"
    assert alias_entry["owned_by"] == "llamacpp"


@patch("llama_manager._ensure_platform_listing_registry", new_callable=AsyncMock)
@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
@patch("llama_manager.client.post", new_callable=AsyncMock)
def test_chat_alias_overrides_platform_model_with_same_name(
    mock_post, mock_get, mock_status, _mock_registry, alias_cfg
):
    """Pedido pelo nome do alias vai ao alvo, mesmo com plataforma tendo esse modelo."""
    local_inst = {
        "port": 8085,
        "backend_type": "local",
        "model": "luna-5.gguf",
        "model_path": "/models/luna-5.gguf",
    }
    alias_cfg.set_model_alias("haiku-5.5", "/models/luna-5.gguf")
    mock_status.return_value = {"instances": [PLATFORM_INST, local_inst]}
    clear_platform_listing_registry()
    register_platform_bare_model("haiku-5.5", "antigravity")
    models_resp = MagicMock(spec=httpx.Response)
    models_resp.raise_for_status.return_value = None
    models_resp.json.return_value = {
        "object": "list",
        "data": [
            {"id": "haiku-5.5", "object": "model", "owned_by": "antigravity"},
            {"id": "/models/luna-5.gguf", "object": "model", "owned_by": "llamacpp"},
        ],
    }
    mock_get.return_value = models_resp
    upstream = MagicMock(spec=httpx.Response)
    upstream.status_code = 200
    upstream.headers = httpx.Headers({"Content-Type": "application/json"})
    upstream.content = json.dumps(
        {"id": "x", "model": "/models/luna-5.gguf"}
    ).encode()
    mock_post.return_value = upstream

    try:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "haiku-5.5", "messages": [{"role": "user", "content": "hi"}]},
        )
    finally:
        clear_platform_listing_registry()

    assert response.status_code == 200
    assert "8085" in mock_post.call_args.args[0]
    assert "9100" not in mock_post.call_args.args[0]
    sent = json.loads(mock_post.call_args.kwargs["content"])
    assert sent["model"] == "/models/luna-5.gguf"


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
def test_v1_models_by_id_returns_listing_entry(mock_get, mock_status, alias_cfg):
    mock_status.return_value = {"instances": [PLATFORM_INST]}
    resp = MagicMock(spec=httpx.Response)
    resp.raise_for_status.return_value = None
    resp.json.return_value = {
        "object": "list",
        "data": [{"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"}],
    }
    mock_get.return_value = resp

    response = client.get(f"/v1/models/{GEMINI_LISTING}")
    assert response.status_code == 200
    assert response.json()["id"] == GEMINI_LISTING
    assert response.json()["owned_by"] == "llamacpp"


def test_reject_removed_model_alias_raises_for_dead_alias(alias_cfg):
    alias_cfg.set_model_alias("custom-defunct-alias", "/models/old.gguf")
    alias_cfg.set_model_alias("custom-defunct-alias", None)
    assert alias_cfg.is_removed_model_alias("custom-defunct-alias") is True

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        llama_manager._reject_removed_model_alias("custom-defunct-alias", instances=[PLATFORM_INST])
    assert exc_info.value.status_code == 404
    assert "custom-defunct-alias" in exc_info.value.detail


def test_reject_removed_model_alias_does_not_reject_real_platform_model(alias_cfg):
    # Simulate a real platform model (e.g. claude-sonnet-5-5) being in removed_model_aliases
    alias_cfg.set_model_alias("claude-sonnet-5-5", "/models/test.gguf")
    alias_cfg.set_model_alias("claude-sonnet-5-5", None)
    assert alias_cfg.is_removed_model_alias("claude-sonnet-5-5") is True

    claude_inst = {
        "port": 8317,
        "backend_type": "platform",
        "model": "Claude Code",
        "provider": "claude",
    }
    with patch("llama_manager._provider_catalog_ids") as mock_catalog:
        mock_catalog.return_value = {"claude": {"claude-sonnet-5-5"}}
        # Neither the bare platform model nor its listing ID should be rejected
        llama_manager._reject_removed_model_alias("claude-sonnet-5-5", instances=[claude_inst])
        listing_id = platform_model_listing_id("claude-sonnet-5-5", "claude")
        llama_manager._reject_removed_model_alias(listing_id, instances=[claude_inst])


def test_reject_removed_model_alias_does_not_reject_real_local_model(alias_cfg):
    alias_cfg.set_model_alias("Qwen3.gguf", "/models/other.gguf")
    alias_cfg.set_model_alias("Qwen3.gguf", None)
    assert alias_cfg.is_removed_model_alias("Qwen3.gguf") is True

    local_inst = {
        "port": 8085,
        "backend_type": "local",
        "model": "Qwen3.gguf",
        "model_path": "/models/Qwen3.gguf",
    }
    llama_manager._reject_removed_model_alias("Qwen3.gguf", instances=[local_inst])


@patch("llama_manager._hybrid_status")
@patch("llama_manager.client.get", new_callable=AsyncMock)
def test_v1_models_prefixes_duplicate_models_across_platforms(mock_get, mock_status, alias_cfg):
    clear_platform_listing_registry()
    alias_cfg.set_model_alias("gpt-4o", None)
    claude_inst = {
        "port": 9101,
        "backend_type": "platform",
        "model": "Claude",
        "provider": "claude",
    }
    antigravity_inst = {
        "port": 9102,
        "backend_type": "platform",
        "model": "Antigravity",
        "provider": "antigravity",
    }
    mock_status.return_value = {"instances": [claude_inst, antigravity_inst]}

    def make_resp(models):
        resp = MagicMock(spec=httpx.Response)
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"object": "list", "data": models}
        return resp

    async def fake_get(url, *args, **kwargs):
        if ":9101/" in str(url):
            return make_resp([
                {"id": "haiku5.5", "object": "model", "owned_by": "claude"},
                {"id": "sonnet-unique", "object": "model", "owned_by": "claude"},
            ])
        return make_resp([
            {"id": "haiku5.5", "object": "model", "owned_by": "antigravity"},
            {"id": "gemini-3.1-pro-low", "object": "model", "owned_by": "antigravity"},
        ])

    mock_get.side_effect = fake_get

    with patch("llama_manager._fetch_platform_model_catalog", new=AsyncMock(return_value={})), \
         patch("llama_manager._provider_catalog_ids", return_value={}):
        response = client.get("/v1/models")

    assert response.status_code == 200
    ids = [m["id"] for m in response.json()["data"]]
    assert "claude-haiku5.5" in ids
    assert "antigravity-haiku5.5" in ids
    assert "haiku5.5" not in ids
    assert "sonnet-unique" in ids
    assert "gemini-3.1-pro-low" in ids


