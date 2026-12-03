"""Huawei Cloud RDS for PostgreSQL and ModelArts MaaS (Route B) compatibility tests."""

from __future__ import annotations

import base64
import importlib
import io
import json
import stat
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import litellm
import openai
import psycopg
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from scripts import check_huaweicloud
from server import config, worker
from server.ai_settings import normalize_base_url
from server.app import create_app
from server.config import Settings
from server.postgres import build_connect_kwargs, ensure_pg_trgm
from server.providers import (
    OpenAIAccounting,
    normalize_critique_json_content,
    worker_completion_provider,
)
from server.storage import atomic_json


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.modelarts-maas.com", "https://api.modelarts-maas.com/openai/v1"),
        ("https://api.modelarts-maas.com/", "https://api.modelarts-maas.com/openai/v1"),
        ("https://api-ap-southeast-1.modelarts-maas.com", "https://api-ap-southeast-1.modelarts-maas.com/openai/v1"),
        ("https://api.modelarts-maas.com/openai/v1", "https://api.modelarts-maas.com/openai/v1"),
        ("https://api.modelarts-maas.com/openai/v1/chat/completions", "https://api.modelarts-maas.com/openai/v1"),
        ("https://api.modelarts-maas.com/v2", "https://api.modelarts-maas.com/v2"),
        ("https://api.modelarts-maas.com/v2/chat/completions", "https://api.modelarts-maas.com/v2"),
        ("https://maas-cn-southwest-2.modelarts-maas.com/v1/infers/abc123/v2", "https://maas-cn-southwest-2.modelarts-maas.com/v1/infers/abc123/v2"),
        ("https://maas-cn-southwest-2.modelarts-maas.com/v1/infers/abc123/v1/chat/completions", "https://maas-cn-southwest-2.modelarts-maas.com/v1/infers/abc123/v1"),
    ],
)
def test_maas_url_normalization(raw, expected):
    assert normalize_base_url(raw) == expected


def test_critique_json_markdown_fence_extraction():
    wrapped = 'Here is the review:\n```json\n{"differences_description": "Roof matches well.", "done": true}\n```'
    extracted = normalize_critique_json_content(wrapped)
    assert json.loads(extracted) == {"differences_description": "Roof matches well.", "done": True}

    inline = 'Result: {"differences_description": "Make tower taller.", "done": false} end.'
    assert json.loads(normalize_critique_json_content(inline)) == {
        "differences_description": "Make tower taller.",
        "done": False,
    }


def test_unpriced_maas_model_runs_multi_turn_strips_reasoning_and_passes_export_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "maas-unit-test-key")
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.modelarts-maas.com/openai/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.modelarts-maas.com/openai/v1")
    settings = Settings(
        records_dir=tmp_path,
        model="openai/DeepSeek-V3",
        max_cost=1.0,
        request_timeout=30,
        reference_images_enabled=False,
    )
    captured_bodies = []

    def transport(request: httpx.Request):
        body = json.loads(request.content)
        captured_bodies.append(body)
        assert "reasoning_effort" not in body
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{len(captured_bodies)}",
                "object": "chat.completion",
                "created": 1,
                "model": "DeepSeek-V3",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": f"turn {len(captured_bodies)}"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 500, "completion_tokens": 120, "total_tokens": 620},
            },
        )

    original_complete = litellm.completion
    with httpx.Client(transport=httpx.MockTransport(transport), timeout=1) as http:
        def mock_litellm(**kwargs):
            client = openai.OpenAI(
                api_key=kwargs.get("api_key") or "maas-unit-test-key",
                base_url=kwargs.get("api_base") or "https://api.modelarts-maas.com/openai/v1",
                http_client=http,
                max_retries=0,
            )
            return original_complete(client=client, **kwargs)

        monkeypatch.setattr(litellm, "completion", mock_litellm)
        with worker_completion_provider(settings) as accounting:
            loop_complete = importlib.import_module("brickwright.driver.loop").litellm_complete()
            r1 = loop_complete(model=settings.model, messages=[{"role": "user", "content": "turn 1"}], reasoning_effort="high")
            r2 = loop_complete(model=settings.model, messages=[{"role": "user", "content": "turn 2"}], reasoning_effort="high")
            assert r1._hidden_params["response_cost"] == 0.0
            assert r2._hidden_params["response_cost"] == 0.0
            assert isinstance(accounting, OpenAIAccounting)
            snap = accounting.snapshot()
            assert snap["responses"] == 2
            assert snap["unpricedMeteredResponses"] == 2
            assert snap["totalTokens"] == 1240
            assert snap["estimatedCostUsd"] is None
            assert snap["estimateComplete"] is False

    # Verify verify_completed_run accepts metered unpriced usage when cost_usd is None.
    from brickwright.record import StopReason

    render_path = tmp_path / "render.png"
    render_path.write_bytes(b"fake-png")
    fake_record = SimpleNamespace(
        read_meta=lambda: SimpleNamespace(over_budget=False, finalized=True),
        render_path=render_path,
        source_sha256="abc123",
    )
    fake_report = SimpleNamespace(
        over_budget=False,
        stop_reason=StopReason.FINALIZED,
        succeeded=True,
        usage=SimpleNamespace(cost_usd=None, total_tokens=1240),
        critique_rounds=1,
        source_sha256="abc123",
    )
    worker.verify_completed_run(fake_record, fake_report)


def test_custom_cny_pricing_computes_usd_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "maas-unit-test-key")
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.modelarts-maas.com/openai/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.modelarts-maas.com/openai/v1")
    settings = Settings(
        records_dir=tmp_path,
        model="openai/DeepSeek-V3",
        compatible_input_cny_per_million=2.0,
        compatible_output_cny_per_million=8.0,
        compatible_usd_per_cny=0.14,
    )

    def transport(request: httpx.Request):
        return httpx.Response(
            200,
            json={
                "id": "priced-1",
                "object": "chat.completion",
                "created": 1,
                "model": "DeepSeek-V3",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 500_000, "total_tokens": 1_500_000},
            },
        )

    original_complete = litellm.completion
    with httpx.Client(transport=httpx.MockTransport(transport), timeout=1) as http:
        def mock_litellm(**kwargs):
            client = openai.OpenAI(
                api_key=kwargs.get("api_key") or "maas-unit-test-key",
                base_url=kwargs.get("api_base") or "https://api.modelarts-maas.com/openai/v1",
                http_client=http,
                max_retries=0,
            )
            return original_complete(client=client, **kwargs)

        monkeypatch.setattr(litellm, "completion", mock_litellm)
        with worker_completion_provider(settings) as accounting:
            resp = importlib.import_module("brickwright.driver.loop").litellm_complete()(
                model=settings.model,
                messages=[{"role": "user", "content": "price check"}],
            )
            # (1M * 2 + 0.5M * 8) / 1M * 0.14 = 6.0 * 0.14 = 0.84 USD
            assert resp._hidden_params["response_cost"] == pytest.approx(0.84)
            snap = accounting.snapshot()
            assert snap["estimatedCostUsd"] == pytest.approx(0.84)
            assert snap["estimateComplete"] is True


def test_route_b_dual_model_bridge_caching_checkpoint_and_critique_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "maas-builder-key")
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.modelarts-maas.com/openai/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.modelarts-maas.com/openai/v1")
    monkeypatch.setenv("BRICK_IT_VISION_API_KEY", "maas-vision-key")
    settings = Settings(
        records_dir=tmp_path,
        model="openai/DeepSeek-V3",
        vision_model="openai/Qwen2.5-VL-72B-Instruct",
        vision_api_base="https://api-ap-southeast-1.modelarts-maas.com/openai/v1",
        max_cost=1.0,
        reference_images_enabled=False,
    )
    checkpoint = tmp_path / "conversation-checkpoint.json"
    calls: list[dict] = []
    critique_attempts = 0

    def transport(request: httpx.Request):
        nonlocal critique_attempts
        body = json.loads(request.content)
        calls.append({"url": str(request.url), "auth": request.headers.get("authorization"), "body": body})
        model = body["model"]

        # Simulate MaaS VLM rejecting response_format once during critique, then wrapping JSON in markdown fences.
        if model == "Qwen2.5-VL-72B-Instruct" and "response_format" in body:
            critique_attempts += 1
            return httpx.Response(400, json={"error": {"message": "不支持 response_format 参数"}})

        if model == "Qwen2.5-VL-72B-Instruct":
            user_content = body["messages"][-1]["content"]
            is_critique = "Original prompt" in str(user_content)
            is_render_check = "Current rendered LEGO build views" in str(user_content)
            reply = (
                '```json\n{"differences_description": "Looks great.", "done": true}\n```'
                if is_critique
                else "Render matches reference roof and arches."
                if is_render_check
                else "Red sloped roof, white columns, 16x12x14 stud proportions."
            )
            return httpx.Response(
                200,
                json={
                    "id": f"vlm-{len(calls)}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 400, "completion_tokens": 80, "total_tokens": 480},
                },
            )

        # Builder model must receive pure text messages (no image_url blocks) and tools intact.
        for msg in body["messages"]:
            assert not isinstance(msg.get("content"), list), "Text-only builder should receive flattened string content"
            assert "image_url" not in json.dumps(msg)
        return httpx.Response(
            200,
            json={
                "id": f"builder-{len(calls)}",
                "object": "chat.completion",
                "created": 1,
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "built"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 100, "total_tokens": 400},
            },
        )

    ref_img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,cmVmLWltYWdl"}}
    render_img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,cmVuZGVyLWltYWdl"}}
    tools = [{"type": "function", "function": {"name": "write_build", "parameters": {"type": "object", "properties": {}}}}]

    original_complete = litellm.completion
    with httpx.Client(transport=httpx.MockTransport(transport), timeout=1) as http:
        def mock_litellm(**kwargs):
            client = openai.OpenAI(
                api_key=kwargs.get("api_key") or "maas-builder-key",
                base_url=kwargs.get("api_base") or "https://api.modelarts-maas.com/openai/v1",
                http_client=http,
                max_retries=0,
            )
            return original_complete(client=client, **kwargs)

        monkeypatch.setattr(litellm, "completion", mock_litellm)
        with worker_completion_provider(settings, checkpoint_path=checkpoint) as accounting:
            loop_complete = importlib.import_module("brickwright.driver.loop").litellm_complete()
            viewpoint_complete = importlib.import_module("brickwright.driver.viewpoint").litellm_complete()
            critique_complete = importlib.import_module("brickwright.driver.critique").litellm_complete()

            # Turn 1: VLM translates initial reference photo -> DeepSeek-V3 receives blueprint text.
            turn1_messages = [
                {"role": "system", "content": "Build LEGO."},
                {"role": "user", "content": [{"type": "text", "text": "Build XMU gate."}, ref_img]},
            ]
            loop_complete(model=settings.model, messages=turn1_messages, tools=tools)

            # Original messages must NOT be mutated and checkpoint must keep image_url intact.
            assert turn1_messages[1]["content"][1] == ref_img
            saved_cp = json.loads(checkpoint.read_text(encoding="utf-8"))
            assert saved_cp["messages"][1]["content"][1] == ref_img

            # Turn 2: Same reference image (cached!) + new render image (triggers comparison VLM call).
            turn2_messages = [
                *turn1_messages,
                {"role": "assistant", "content": "rendered"},
                {"role": "user", "content": [render_img]},
            ]
            loop_complete(model=settings.model, messages=turn2_messages, tools=tools)

            # Viewpoint & critique route directly to Vision endpoint & key.
            viewpoint_complete(model=settings.vision_model, messages=[{"role": "user", "content": [ref_img]}])
            critique_resp = critique_complete(
                model=settings.vision_model,
                messages=[{"role": "user", "content": [{"type": "text", "text": "Original prompt: XMU"}, ref_img]}],
                response_format=SimpleNamespace,
            )

            assert json.loads(critique_resp.choices[0].message.content) == {
                "differences_description": "Looks great.",
                "done": True,
            }
            assert critique_attempts == 1
            assert accounting.vision_responses == 2

    # Check exact call routing and caching:
    # 1) VLM reference blueprint, 2) DeepSeek turn 1, 3) VLM render inspection (cached ref!),
    # 4) DeepSeek turn 2, 5) VLM viewpoint, 6) VLM critique (400), 7) VLM critique (retried without response_format).
    assert [c["body"]["model"] for c in calls] == [
        "Qwen2.5-VL-72B-Instruct",
        "DeepSeek-V3",
        "Qwen2.5-VL-72B-Instruct",
        "DeepSeek-V3",
        "Qwen2.5-VL-72B-Instruct",
        "Qwen2.5-VL-72B-Instruct",
        "Qwen2.5-VL-72B-Instruct",
    ]
    assert calls[0]["url"] == "https://api-ap-southeast-1.modelarts-maas.com/openai/v1/chat/completions"
    assert calls[0]["auth"] == "Bearer maas-vision-key"
    assert calls[1]["url"] == "https://api.modelarts-maas.com/openai/v1/chat/completions"
    assert calls[1]["auth"] == "Bearer maas-builder-key"
    assert "[Vision Reference Blueprint]" in calls[1]["body"]["messages"][1]["content"]
    assert "[Vision Render Inspection]" in calls[3]["body"]["messages"][3]["content"]
    # Second VLM call (render inspection) must have received BOTH target ref and render image.
    vlm_render_images = [p for p in calls[2]["body"]["messages"][1]["content"] if p.get("type") == "image_url"]
    assert len(vlm_render_images) == 2

    cache_path = tmp_path / "vision-cache.json"
    assert cache_path.is_file()
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600
    assert len(json.loads(cache_path.read_text(encoding="utf-8"))) == 2


def test_per_user_vision_settings_api_same_host_key_reuse_and_ref_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *_args, **_kwargs: None)
    for var in ("OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL", "MAAS_API_KEY", "MAAS_API_BASE",
                "BRICK_IT_VISION_MODEL", "BRICK_IT_VISION_API_BASE", "BRICK_IT_VISION_API_KEY",
                "BRICK_IT_IMAGE_MODEL", "BRICK_IT_IMAGE_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(
        records_dir=tmp_path / "records",
        reference_images_enabled=False,
        demo_account_enabled=False,
    )
    app = create_app(settings, env_path=tmp_path / ".env")
    with TestClient(app, base_url="http://localhost:4173") as client:
        reg = client.post("/api/auth/register", json={"name": "HuaweiDev", "email": "dev@huaweicloud.example", "password": "password123"})
        assert reg.status_code == 201
        user_id = reg.json()["user"]["id"]

        # Reference images feature is disabled in capabilities.
        cap_initial = client.get("/api/generation/capabilities").json()
        assert cap_initial["referenceImages"]["enabled"] is False
        assert cap_initial["referenceImages"]["featureDisabled"] is True

        # Save Huawei Cloud MaaS builder model with bare host -> normalized to /openai/v1.
        saved_builder = client.post(
            "/api/ai/settings",
            json={"baseUrl": "https://api.modelarts-maas.com", "apiKey": "maas-secret-token", "model": "DeepSeek-V3"},
        )
        assert saved_builder.status_code == 200
        assert saved_builder.json() == {
            "baseUrl": "https://api.modelarts-maas.com/openai/v1",
            "model": "DeepSeek-V3",
            "hasApiKey": True,
            "source": "user",
        }
        assert "maas-secret-token" not in saved_builder.text

        # Vision settings default to builder's MaaS URL and reuse builder's key on the same host!
        vision_default = client.get("/api/ai/vision/settings").json()
        assert vision_default == {
            "baseUrl": "https://api.modelarts-maas.com/openai/v1",
            "model": "",
            "hasApiKey": True,
            "source": "default",
        }

        # Saving Vision model on the SAME MaaS URL with blank apiKey succeeds by reusing builder key.
        saved_vision = client.post(
            "/api/ai/vision/settings",
            json={"baseUrl": "https://api.modelarts-maas.com/openai/v1/chat/completions", "apiKey": "", "model": "Qwen2.5-VL-72B-Instruct"},
        )
        assert saved_vision.status_code == 200
        assert saved_vision.json() == {
            "baseUrl": "https://api.modelarts-maas.com/openai/v1",
            "model": "Qwen2.5-VL-72B-Instruct",
            "hasApiKey": True,
            "source": "user",
        }

        # Cross-host vision discovery without a key is blocked (anti-SSRF).
        cross_host = client.post(
            "/api/ai/vision/models",
            json={"baseUrl": "https://other-host.example/v1", "apiKey": ""},
        )
        assert cross_host.status_code == 422
        assert cross_host.json()["error"]["code"] == "API_KEY_REQUIRED"

        # effective_runtime stays a 4-tuple and populates Route B vision env + disables image stage.
        eff, worker_env, has_builder_key, _ = app.state.ai_settings.effective_runtime(user_id)
        assert eff.model == "openai/DeepSeek-V3"
        assert eff.vision_model == "openai/Qwen2.5-VL-72B-Instruct"
        assert eff.vision_api_base == "https://api.modelarts-maas.com/openai/v1"
        assert eff.image_model == ""
        assert worker_env["BRICK_IT_VISION_API_KEY"] == "maas-secret-token"
        assert has_builder_key is True

        # Encrypted at rest in SQLite.
        db_bytes = (settings.records_dir / "auth.sqlite3").read_bytes()
        assert b"maas-secret-token" not in db_bytes

        # DELETE /api/ai/vision/settings reverts cleanly to single-model mode.
        cleared = client.delete("/api/ai/vision/settings")
        assert cleared.status_code == 200
        assert cleared.json()["model"] == ""
        eff_after, _, _, _ = app.state.ai_settings.effective_runtime(user_id)
        assert eff_after.vision_model == ""

    # prepare_reference skips generate_references when reference_images_enabled=False even if image_model is set.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(buf, "PNG")
    (job_dir / "input.png").write_bytes(buf.getvalue())
    disabled_settings = Settings(records_dir=tmp_path, image_model="gpt-image-2.6", reference_images_enabled=False)
    monkeypatch.setattr(worker, "generate_references", lambda *_a, **_kw: pytest.fail("Should not call image generator"))
    path, meta = worker.prepare_reference(job_dir, {"prompt": "test"}, disabled_settings)
    assert path == job_dir / "input.png" and meta is None


def test_rds_ssl_ca_pem_connect_kwargs_and_ensure_pg_trgm(tmp_path):
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n", encoding="utf-8")
    settings = Settings(
        records_dir=tmp_path,
        db_sslrootcert=str(ca_file),
        db_connect_timeout=12,
        db_statement_timeout_ms=20000,
    )
    kwargs = build_connect_kwargs(
        "postgresql://rdsuser:secret@121.36.1.2:5432/brickit",
        settings=settings,
    )
    assert kwargs["sslrootcert"] == str(ca_file)
    assert kwargs["sslmode"] == "verify-ca"
    assert kwargs["connect_timeout"] == 12
    assert kwargs["keepalives"] == 1
    assert "statement_timeout=20000" in kwargs["options"]

    # Explicit sslmode overrides default verify-ca.
    full_kwargs = build_connect_kwargs(
        "postgresql://rdsuser:secret@rds.example.com:5432/brickit",
        settings=replace(settings, db_sslmode="verify-full"),
    )
    assert full_kwargs["sslmode"] == "verify-full"

    # ensure_pg_trgm skips DDL if extension is already installed (least-privilege account).
    executed: list[str] = []

    class FakeConn:
        def __init__(self, installed: bool, allow_control_ext: bool = False):
            self.installed = installed
            self.allow_control_ext = allow_control_ext

        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql: str):
            executed.append(sql)
            if "FROM pg_extension" in sql:
                return SimpleNamespace(fetchone=lambda: (1,) if self.installed else None)
            if "CREATE EXTENSION" in sql:
                raise psycopg.errors.InsufficientPrivilege("permission denied")
            if "control_extension" in sql:
                if self.allow_control_ext:
                    return SimpleNamespace(fetchone=lambda: ("ok",))
                raise psycopg.errors.InsufficientPrivilege("permission denied")
            return SimpleNamespace(fetchone=lambda: None)

    assert ensure_pg_trgm(FakeConn(installed=True)) is True
    assert len(executed) == 1

    executed.clear()
    assert ensure_pg_trgm(FakeConn(installed=False, allow_control_ext=True)) is False
    assert any("control_extension" in sql for sql in executed)

    with pytest.raises(ValueError, match="control_extension"):
        ensure_pg_trgm(FakeConn(installed=False, allow_control_ext=False))


def test_check_huaweicloud_redacts_secrets(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("MAAS_API_BASE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-super-secret-maas-key")
    monkeypatch.setenv("OPENAI_API_BASE", "https://api.modelarts-maas.com")
    settings = Settings(
        records_dir=tmp_path,
        model="openai/DeepSeek-V3",
        vision_model="openai/Qwen2.5-VL-72B-Instruct",
        parts_database_url="postgresql://root:super-secret-rds-pass@121.36.1.2:5432/brickit",
        db_sslrootcert=str(tmp_path / "missing-ca.pem"),
        reference_images_enabled=False,
    )
    rds_report = check_huaweicloud.check_rds(settings)
    maas_report = check_huaweicloud.check_maas(settings, probe=False)
    serialized = json.dumps({"rds": rds_report, "maas": maas_report}, ensure_ascii=False)
    assert "super-secret-rds-pass" not in serialized
    assert "sk-super-secret-maas-key" not in serialized
    assert rds_report["ok"] is False
    assert rds_report["target"] == "postgresql://121.36.1.2:5432/brickit"
    assert maas_report["builderBaseUrl"] == "https://api.modelarts-maas.com/openai/v1"
    assert maas_report["routeMode"] == "route-b-dual-model"
    assert maas_report["referenceImagesEnabled"] is False
