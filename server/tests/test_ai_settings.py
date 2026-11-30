"""Per-user model discovery, encrypted private settings and live generation handoff."""

import asyncio
import base64
import io
import os
import stat
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from server.ai_settings import normalize_base_url
from server.app import create_app
from server.auth_store import AuthStoreError
from server.config import Settings
from server.jobs import JobManager


@pytest.fixture
def configured(tmp_path, monkeypatch):
    values = {"OPENAI_API_KEY": "private-old-token", "OPENAI_BASE_URL": "https://old.example/v1",
              "OPENAI_API_BASE": "https://old.example/v1", "BRICKWRIGHT_GENERATION_MODEL": "openai/old-model"}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    env_path = tmp_path / ".env"
    env_path.write_text("# Keep generation controls\nBRICK_IT_MAX_COST=0\nBRICK_IT_JOB_TIMEOUT=0\nBRICK_IT_REQUEST_TIMEOUT=0\nBRICK_IT_MAX_CRITIQUE_ROUNDS=1\nOPENAI_STREAM=true\n" + "".join(f"{key}={value}\n" for key, value in values.items()))
    settings = Settings(records_dir=tmp_path / "records", model="openai/old-model", max_cost=None,
                        timeout=None, request_timeout=None, openai_stream=True, demo_account_enabled=False)
    app = create_app(settings, env_path=env_path)
    with TestClient(app, base_url="http://localhost:4173") as client:
        reg = client.post("/api/auth/register", json={"name": "StudioMaker", "email": "maker@example.com", "password": "password123"})
        assert reg.status_code == 201
        yield client, app, env_path


def mock_models(monkeypatch, handler):
    real_client = httpx.AsyncClient
    monkeypatch.setattr("server.ai_settings.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))


def test_get_settings_never_returns_secret(configured):
    client, _, _ = configured
    response = client.get("/api/ai/settings")
    assert response.json() == {"baseUrl": "https://old.example/v1", "model": "old-model", "hasApiKey": True, "source": "default"}
    assert "private-old-token" not in response.text
    assert response.headers["cache-control"] == "no-store"
    for path in ("/", "/ai-settings.css?v=auth-1", "/ai-settings.js?v=auth-1"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(("given", "expected"), [
    ("https://cf.api.fan/", "https://cf.api.fan/v1"),
    ("https://proxy.example/api/v1/", "https://proxy.example/api/v1"),
    ("https://proxy.example/api", "https://proxy.example/api/v1"),
    ("http://127.0.0.1:8000/v1", "http://127.0.0.1:8000/v1"),
    ("http://[::1]:8000", "http://[::1]:8000/v1"),
])
def test_normalize_proxy_urls(given, expected):
    assert normalize_base_url(given) == expected


def test_models_fetches_ids_from_url_and_reuses_stored_key(configured, monkeypatch):
    client, _, _ = configured

    def handler(request):
        assert str(request.url) == "https://old.example/v1/models"
        assert request.headers["authorization"] == "Bearer private-old-token"
        return httpx.Response(200, json={"data": [{"id": "gpt-6-astra"}, {"id": "alpha"}, {"id": "gpt-6-astra"}, {"id": "bad id"}, {}]})

    mock_models(monkeypatch, handler)
    response = client.post("/api/ai/models", json={"baseUrl": "https://old.example", "apiKey": ""})
    assert response.json() == {"baseUrl": "https://old.example/v1", "models": [{"id": "alpha"}, {"id": "gpt-6-astra"}]}
    assert "private-old-token" not in response.text

    # Probing an unrelated host without a personal key is refused to protect the server .env secret.
    blocked = client.post("/api/ai/models", json={"baseUrl": "https://proxy.example/api/", "apiKey": ""})
    assert blocked.status_code == 422 and blocked.json()["error"]["code"] == "API_KEY_REQUIRED"


def test_models_uses_unsaved_credentials_without_saving_them(configured, monkeypatch):
    client, _, env_path = configured
    before = env_path.read_text()

    def handler(request):
        assert request.headers["authorization"] == "Bearer private-new-token"
        return httpx.Response(200, json={"data": [{"id": "available"}]})

    mock_models(monkeypatch, handler)
    assert client.post("/api/ai/models", json={"baseUrl": "https://new.example", "apiKey": "private-new-token"}).status_code == 200
    assert env_path.read_text() == before
    assert os.environ["OPENAI_API_KEY"] == "private-old-token"
    assert client.get("/api/ai/settings").json()["source"] == "default"


@pytest.mark.parametrize(("status", "body", "code"), [
    (401, {"error": "private-old-token"}, "MODEL_AUTH_FAILED"),
    (500, {"error": "private-old-token"}, "MODEL_LIST_FAILED"),
    (302, {}, "MODEL_LIST_FAILED"),
    (200, {"wrong": "private-old-token"}, "INVALID_MODEL_LIST"),
    (200, {"data": []}, "EMPTY_MODEL_LIST"),
])
def test_model_failures_are_safe(configured, monkeypatch, status, body, code):
    client, _, _ = configured
    mock_models(monkeypatch, lambda request: httpx.Response(status, json=body, headers={"location": "https://elsewhere.example"}))
    response = client.post("/api/ai/models", json={"baseUrl": "https://old.example"})
    assert response.json()["error"]["code"] == code
    assert "private-old-token" not in response.text


def test_connection_failure_and_missing_key_are_safe(configured, monkeypatch):
    client, _, _ = configured

    def failed(request):
        raise httpx.ConnectError("private-old-token")

    mock_models(monkeypatch, failed)
    response = client.post("/api/ai/models", json={"baseUrl": "https://old.example"})
    assert response.json()["error"]["code"] == "MODEL_CONNECTION_FAILED"
    assert "private-old-token" not in response.text
    monkeypatch.delenv("OPENAI_API_KEY")
    assert client.post("/api/ai/models", json={"baseUrl": "https://old.example"}).json()["error"]["code"] == "API_KEY_REQUIRED"


def test_save_is_private_durable_and_immediate_without_changing_limits(configured, monkeypatch):
    client, app, env_path = configured
    before = env_path.read_text()
    response = client.post("/api/ai/settings", json={"baseUrl": "https://new.example/api/", "apiKey": "private-new-token", "model": "gpt-6-astra"})
    assert response.status_code == 200
    assert response.json() == {"baseUrl": "https://new.example/api/v1", "model": "gpt-6-astra", "hasApiKey": True, "source": "user"}
    assert "private-new-token" not in response.text
    # Saving per-user settings must never mutate global .env or server process environment.
    assert env_path.read_text() == before
    assert os.environ["OPENAI_API_KEY"] == "private-old-token"
    db_path = app.state.jobs.settings.records_dir / "auth.sqlite3"
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert b"private-new-token" not in db_path.read_bytes()
    monkeypatch.setattr(Settings, "capabilities_with_keys", lambda self, **kw: {"available": self.model == "openai/gpt-6-astra", "reason": ""})
    assert client.get("/api/generation/capabilities").json()["available"] is True


def test_saved_settings_are_read_after_restart(configured):
    client, app, env_path = configured
    settings = app.state.jobs.settings
    assert client.post("/api/ai/settings", json={"baseUrl": "https://new.example", "apiKey": "persisted-user-key", "model": "new-model"}).status_code == 200
    token = client.cookies.get("brickit_session")

    restarted_app = create_app(settings, env_path=env_path)
    with TestClient(restarted_app, base_url="http://localhost:4173") as restarted_client:
        restarted_client.cookies.set("brickit_session", token)
        data = restarted_client.get("/api/ai/settings").json()
        assert data == {"baseUrl": "https://new.example/v1", "model": "new-model", "hasApiKey": True, "source": "user"}
        user = restarted_client.get("/api/auth/me").json()["user"]
        eff, worker_env, has_key, _ = restarted_app.state.ai_settings.effective_runtime(user["id"])
        assert eff.model == "openai/new-model"
        assert worker_env["OPENAI_BASE_URL"] == "https://new.example/v1"
        assert worker_env["OPENAI_API_KEY"] == "persisted-user-key"
        assert has_key is True


def test_blank_key_preserves_saved_key(configured):
    client, app, _ = configured
    assert client.post("/api/ai/settings", json={"baseUrl": "https://first.example", "apiKey": "first-personal-key", "model": "first-model"}).status_code == 200
    response = client.post("/api/ai/settings", json={"baseUrl": "https://second.example", "apiKey": "", "model": "second-model"})
    assert response.status_code == 200
    user = client.get("/api/auth/me").json()["user"]
    _, worker_env, _, _ = app.state.ai_settings.effective_runtime(user["id"])
    assert worker_env["OPENAI_API_KEY"] == "first-personal-key"


def test_save_refuses_active_generation_then_next_job_uses_new_model(configured, monkeypatch):
    client, app, env_path = configured
    before = env_path.read_text()
    monkeypatch.setattr(Settings, "capabilities_with_keys", lambda self, **kw: {"available": True, "reason": ""})
    used_models = []

    async def wait_for_cancel(self, job_id):
        eff, worker_env = self._job_runtime.get(job_id, (self.settings, os.environ))
        used_models.append((eff.model, worker_env["OPENAI_BASE_URL"], worker_env["OPENAI_API_KEY"]))
        await asyncio.Event().wait()

    monkeypatch.setattr(JobManager, "_run", wait_for_cancel)
    image = io.BytesIO()
    Image.new("RGB", (16, 16)).save(image, "PNG")
    payload = {"image": "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()}
    first = client.post("/api/generations", json=payload).json()["id"]
    response = client.post("/api/ai/settings", json={"baseUrl": "https://new.example", "apiKey": "private-new-token", "model": "new-model"})
    assert response.status_code == 409
    assert env_path.read_text() == before
    client.delete(f"/api/generations/{first}")
    assert client.post("/api/ai/settings", json={"baseUrl": "https://new.example", "apiKey": "private-new-token", "model": "new-model"}).status_code == 200
    second = client.post("/api/generations", json=payload).json()["id"]
    assert used_models[-1] == ("openai/new-model", "https://new.example/v1", "private-new-token")
    client.delete(f"/api/generations/{second}")


@pytest.mark.parametrize("bad", ["ftp://proxy.example", "not-a-url", "https://user:secret@proxy.example", "https://proxy.example/?key=secret", "https://proxy.example/#fragment", "https://proxy.example:bad", "https://proxy.example/a\nb", "https://☃.example", "https://\uffff.example", "https://[v1.foo]"])
def test_invalid_urls_cannot_write_or_send_requests(configured, bad):
    client, _, env_path = configured
    before = env_path.read_text()
    response = client.post("/api/ai/settings", json={"baseUrl": bad, "apiKey": "private-new-token", "model": "model"})
    assert response.status_code == 422
    assert "private-new-token" not in response.text
    assert env_path.read_text() == before


def test_cross_site_cannot_discover_or_save_models(configured):
    client, _, env_path = configured
    before = env_path.read_text()
    for path in ("/api/ai/models", "/api/ai/settings"):
        response = client.post(path, json={"baseUrl": "https://new.example", "apiKey": "private-new-token", "model": "model"}, headers={"origin": "https://elsewhere.example"})
        assert response.status_code == 403
    assert env_path.read_text() == before


def test_failed_persistence_does_not_change_live_configuration(configured, monkeypatch):
    client, app, _ = configured

    def fail(*args, **kwargs):
        raise AuthStoreError("private-new-token")

    monkeypatch.setattr(app.state.auth_store, "save_user_ai_settings", fail)
    response = client.post("/api/ai/settings", json={"baseUrl": "https://new.example", "apiKey": "private-new-token", "model": "new-model"})
    assert response.status_code == 503
    assert "private-new-token" not in response.text
    assert os.environ["OPENAI_API_KEY"] == "private-old-token"
    assert client.get("/api/ai/settings").json()["model"] == "old-model"


@pytest.fixture
def image_configured(configured, monkeypatch):
    client, app, env_path = configured
    values = {"BRICK_IT_IMAGE_API_KEY": "private-image-token",
              "BRICK_IT_IMAGE_API_BASE": "https://images.example/v1",
              "BRICK_IT_IMAGE_MODEL": "gpt-image-2.6-sunburst"}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    env_path.write_text(env_path.read_text() + "".join(f"{key}={value}\n" for key, value in values.items()))
    app.state.jobs.settings = replace(app.state.jobs.settings,
        image_model=values["BRICK_IT_IMAGE_MODEL"], image_api_base=values["BRICK_IT_IMAGE_API_BASE"], image_timeout=600)
    return client, app, env_path


def test_image_settings_and_discovery_use_independent_private_key(image_configured, monkeypatch):
    client, _, env_path = image_configured
    public = client.get("/api/ai/image/settings")
    assert public.json() == {"baseUrl": "https://images.example/v1", "model": "gpt-image-2.6-sunburst", "hasApiKey": True, "source": "default"}
    assert "private-image-token" not in public.text and "private-old-token" not in public.text
    assert public.headers["cache-control"] == "no-store"
    before = env_path.read_text()

    def handler(request):
        assert str(request.url) == "https://images.example/v1/models"
        assert request.headers["authorization"] == "Bearer private-image-token"
        return httpx.Response(200, json={"data": [{"id": "gpt-image-2.6-sunburst"}]})

    mock_models(monkeypatch, handler)
    result = client.post("/api/ai/image/models", json={"baseUrl": "https://images.example", "apiKey": ""})
    assert result.json()["models"] == [{"id": "gpt-image-2.6-sunburst"}]
    assert env_path.read_text() == before
    assert "private-image-token" not in result.text
    monkeypatch.delenv("BRICK_IT_IMAGE_API_KEY")
    # An existing modelling key cannot silently authorize the image provider.
    assert client.post("/api/ai/image/models", json={"baseUrl": "https://images.example"}).json()["error"]["code"] == "API_KEY_REQUIRED"


def test_image_save_updates_next_worker_without_changing_builder_or_limits(image_configured):
    client, app, env_path = image_configured
    before = env_path.read_text()
    result = client.post("/api/ai/image/settings", json={"baseUrl": "https://new-images.example/api/", "apiKey": "private-new-image-token", "model": "other-image-model"})
    assert result.status_code == 200
    assert result.json() == {"baseUrl": "https://new-images.example/api/v1", "model": "other-image-model", "hasApiKey": True, "source": "user"}
    assert "private-new-image-token" not in result.text
    assert env_path.read_text() == before
    user = client.get("/api/auth/me").json()["user"]
    eff, worker_env, _, has_img_key = app.state.ai_settings.effective_runtime(user["id"])
    assert eff.image_model == "other-image-model" and eff.image_api_base == "https://new-images.example/api/v1"
    assert worker_env["BRICK_IT_IMAGE_API_KEY"] == "private-new-image-token"
    assert has_img_key is True
    assert client.post("/api/ai/image/settings", json={"baseUrl": "https://new-images.example/api/v1", "apiKey": "", "model": "third-image-model"}).status_code == 200
    # Saving the builder subsequently must leave the image connection intact.
    client.post("/api/ai/settings", json={"baseUrl": "https://new-builder.example", "apiKey": "builder-key-only", "model": "new-builder"})
    eff2, worker_env2, _, _ = app.state.ai_settings.effective_runtime(user["id"])
    assert eff2.image_model == "third-image-model"
    assert worker_env2["BRICK_IT_IMAGE_API_KEY"] == "private-new-image-token"


def test_image_settings_survive_restart(image_configured):
    client, app, env_path = image_configured
    settings = app.state.jobs.settings
    assert client.post("/api/ai/image/settings", json={"baseUrl": "https://new-images.example", "apiKey": "persisted-img-key", "model": "new-image-model"}).status_code == 200
    token = client.cookies.get("brickit_session")

    restarted_app = create_app(settings, env_path=env_path)
    with TestClient(restarted_app, base_url="http://localhost:4173") as restarted_client:
        restarted_client.cookies.set("brickit_session", token)
        assert restarted_client.get("/api/ai/image/settings").json() == {
            "baseUrl": "https://new-images.example/v1", "model": "new-image-model", "hasApiKey": True, "source": "user"
        }
        user = restarted_client.get("/api/auth/me").json()["user"]
        eff, worker_env, _, _ = restarted_app.state.ai_settings.effective_runtime(user["id"])
        assert eff.image_model == "new-image-model"
        assert worker_env["BRICK_IT_IMAGE_API_KEY"] == "persisted-img-key"


def test_image_save_is_blocked_during_generation(image_configured):
    from types import SimpleNamespace

    client, app, env_path = image_configured
    before = env_path.read_text()
    app.state.jobs.tasks["held"] = SimpleNamespace(done=lambda: False)
    try:
        result = client.post("/api/ai/image/settings", json={"baseUrl": "https://other.example", "apiKey": "k", "model": "other"})
        assert result.status_code == 409
        assert env_path.read_text() == before
    finally:
        del app.state.jobs.tasks["held"]


def test_image_errors_never_leak_or_commit_credentials(image_configured, monkeypatch):
    client, app, env_path = image_configured
    before = env_path.read_text()
    for endpoint in ("/api/ai/image/models", "/api/ai/image/settings"):
        result = client.post(endpoint, json={"baseUrl": "https://invalid.example/?key=secret", "apiKey": "private-new-image-token", "model": "other"} if endpoint.endswith("settings") else {"baseUrl": "https://invalid.example/?key=secret", "apiKey": "private-new-image-token"})
        assert result.status_code == 422 and "private-new-image-token" not in result.text
        result = client.post(endpoint, json={"baseUrl": "https://other.example", "model": "other"}, headers={"origin": "https://evil.example"})
        assert result.status_code == 403
    assert env_path.read_text() == before

    def fail(*args, **kwargs):
        raise AuthStoreError("private-new-image-token")

    monkeypatch.setattr(app.state.auth_store, "save_user_ai_settings", fail)
    result = client.post("/api/ai/image/settings", json={"baseUrl": "https://other.example", "apiKey": "private-new-image-token", "model": "other"})
    assert result.status_code == 503 and "private-new-image-token" not in result.text
    assert env_path.read_text() == before
    assert client.get("/api/ai/image/settings").json()["model"] == "gpt-image-2.6-sunburst"
