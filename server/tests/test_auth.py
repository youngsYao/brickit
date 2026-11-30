"""End-to-end tests for dual-backend auth, sessions, password reset, and per-user AI isolation."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from server.app import create_app
from server.auth_store import DEMO_USER_EMAIL, DEMO_USER_NAME, DEMO_USER_PASSWORD
from server.config import Settings
from server.jobs import JobManager


def _png_data_url() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _make_settings(tmp_path, backend: str = "local", **overrides) -> Settings:
    if backend == "postgres":
        url = os.environ.get("BRICK_IT_TEST_PARTS_DATABASE_URL", "").strip()
        if not url:
            pytest.skip("Set BRICK_IT_TEST_PARTS_DATABASE_URL to run PostgreSQL auth tests")
        import psycopg
        from scripts.init_auth_db import apply_auth_migration

        apply_auth_migration(url)
        with psycopg.connect(url) as conn:
            conn.execute("TRUNCATE brick_it_auth.users CASCADE")
            conn.commit()
        overrides.setdefault("auth_database_url", url)
    return Settings(records_dir=tmp_path / "records", auth_backend=backend, **overrides)


@pytest.mark.parametrize("backend", ["local", "postgres"])
def test_register_login_by_email_or_name_and_logout(tmp_path, backend):
    settings = _make_settings(tmp_path, backend, demo_account_enabled=False)
    with TestClient(create_app(settings), base_url="http://localhost:4173") as client:
        me = client.get("/api/auth/me").json()
        assert me == {"authenticated": False, "user": None, "demoAvailable": False}

        # Reject invalid name containing '@' and short passwords
        assert client.post("/api/auth/register", json={"name": "bad@name", "email": "a@example.com", "password": "password123"}).status_code == 422
        assert client.post("/api/auth/register", json={"name": "valid", "email": "a@example.com", "password": "short"}).status_code == 422

        # Register persistent session
        reg = client.post(
            "/api/auth/register",
            json={"name": "BrickMaker", "email": "Maker@Example.com", "password": "password123", "remember": True},
        )
        assert reg.status_code == 201
        assert reg.json()["authenticated"] is True
        assert reg.json()["user"]["name"] == "BrickMaker"
        cookie_header = reg.headers["set-cookie"]
        assert "HttpOnly" in cookie_header and "SameSite=lax" in cookie_header and "Max-Age=2592000" in cookie_header

        # Case-insensitive duplicate email and duplicate creator name rejected
        dup_email = client.post("/api/auth/register", json={"name": "OtherUser", "email": "maker@example.com", "password": "password123"})
        assert dup_email.status_code == 409 and dup_email.json()["error"]["code"] == "EMAIL_TAKEN"
        dup_name = client.post("/api/auth/register", json={"name": "brickmaker", "email": "other@example.com", "password": "password123"})
        assert dup_name.status_code == 409 and dup_name.json()["error"]["code"] == "NAME_TAKEN"

        # Authenticated session works on /me
        assert client.get("/api/auth/me").json()["user"]["email"] == "Maker@Example.com"

        # Logout invalidates session in DB and clears cookie
        old_token = client.cookies.get("brickit_session")
        assert old_token
        assert client.post("/api/auth/logout", json={}).status_code == 200
        assert client.get("/api/auth/me").json()["authenticated"] is False

        # Replaying revoked cookie must not authenticate
        client.cookies.set("brickit_session", old_token)
        assert client.get("/api/auth/me").json()["authenticated"] is False
        client.cookies.clear()

        # Login by creator name (case-insensitive) with non-persistent session cookie
        login_name = client.post("/api/auth/login", json={"account": "brickmaker", "password": "password123", "remember": False})
        assert login_name.status_code == 200
        assert "Max-Age=" not in login_name.headers["set-cookie"]
        assert client.get("/api/auth/me").json()["user"]["name"] == "BrickMaker"

        # Login by email (case-insensitive)
        client.post("/api/auth/logout", json={})
        login_email = client.post("/api/auth/login", json={"account": "maker@example.com", "password": "password123"})
        assert login_email.status_code == 200 and login_email.json()["user"]["name"] == "BrickMaker"

        # Wrong password rejected
        bad = client.post("/api/auth/login", json={"account": "maker@example.com", "password": "wrong-password"})
        assert bad.status_code == 401 and bad.json()["error"]["code"] == "INVALID_CREDENTIALS"


def test_demo_account_auto_seed_and_login(tmp_path):
    settings = _make_settings(tmp_path, demo_account_enabled=True)
    with TestClient(create_app(settings), base_url="http://localhost:4173") as client:
        assert client.get("/api/auth/me").json()["demoAvailable"] is True
        resp = client.post("/api/auth/login", json={"account": DEMO_USER_EMAIL, "password": DEMO_USER_PASSWORD})
        assert resp.status_code == 200
        assert resp.json()["user"]["name"] == DEMO_USER_NAME


def test_login_rate_limiting_and_https_allowed_hosts(tmp_path):
    settings = _make_settings(tmp_path, allowed_hosts=("localhost", "127.0.0.1", "::1", "brickit.dpdns.org"))
    with TestClient(create_app(settings), base_url="https://brickit.dpdns.org") as client:
        # Allowed public host succeeds and sets Secure cookie
        reg = client.post(
            "/api/auth/register",
            json={"name": "PublicUser", "email": "pub@example.com", "password": "password123"},
            headers={"origin": "https://brickit.dpdns.org"},
        )
        assert reg.status_code == 201
        assert "Secure" in reg.headers["set-cookie"]

        # Unlisted host is still blocked with 403
        assert client.get("/api/auth/me", headers={"host": "evil.example"}).status_code == 403

        # Trigger login throttling after 10 failures
        for _ in range(10):
            r = client.post(
                "/api/auth/login",
                json={"account": "pub@example.com", "password": "wrong-password"},
                headers={"origin": "https://brickit.dpdns.org"},
            )
            assert r.status_code == 401
        throttled = client.post(
            "/api/auth/login",
            json={"account": "pub@example.com", "password": "wrong-password"},
            headers={"origin": "https://brickit.dpdns.org"},
        )
        assert throttled.status_code == 429
        assert throttled.json()["error"]["code"] == "TOO_MANY_ATTEMPTS"


def test_password_reset_dev_log_flow_and_session_revocation(tmp_path, caplog):
    settings = _make_settings(tmp_path, demo_account_enabled=False)
    caplog.set_level(logging.INFO, logger="brick_it.auth")
    with TestClient(create_app(settings), base_url="http://localhost:4173") as client_a, TestClient(
        create_app(settings), base_url="http://localhost:4173"
    ) as client_b:
        reg = client_a.post("/api/auth/register", json={"name": "Resetter", "email": "reset@example.com", "password": "oldpassword1"})
        assert reg.status_code == 201
        assert client_a.get("/api/auth/me").json()["authenticated"] is True

        # Non-existent email returns generic 200 without logging a reset token
        missing = client_b.post("/api/auth/password-reset/request", json={"email": "nobody@example.com"})
        assert missing.status_code == 200
        assert not any("nobody@example.com" in rec.message for rec in caplog.records)

        # Existing email logs reset URL containing reset_token
        req = client_b.post("/api/auth/password-reset/request", json={"email": "reset@example.com"})
        assert req.status_code == 200
        matches = [re.search(r"reset_token=([^\s]+)", rec.message) for rec in caplog.records]
        tokens = [m.group(1) for m in matches if m]
        assert len(tokens) == 1
        token = tokens[0]

        # Confirm reset updates password, logs in client_b, and revokes client_a's old session
        confirm = client_b.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": "newpassword9"})
        assert confirm.status_code == 200
        assert confirm.json()["user"]["name"] == "Resetter"
        assert client_a.get("/api/auth/me").json()["authenticated"] is False

        # Reusing the same reset token must fail
        reuse = client_b.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": "anotherpass9"})
        assert reuse.status_code == 400 and reuse.json()["error"]["code"] == "INVALID_RESET_TOKEN"

        # Old password rejected, new password accepted
        assert client_a.post("/api/auth/login", json={"account": "reset@example.com", "password": "oldpassword1"}).status_code == 401
        assert client_a.post("/api/auth/login", json={"account": "reset@example.com", "password": "newpassword9"}).status_code == 200


def test_password_reset_smtp_delivery(tmp_path, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.host, self.port = host, port
            self.tls = False
            self.logged_in = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            self.tls = True

        def login(self, user, password):
            self.logged_in = (user, password)

        def send_message(self, msg):
            sent.append((self.host, self.port, self.tls, self.logged_in, msg["To"], msg.get_content()))

    monkeypatch.setattr("server.auth.smtplib.SMTP", FakeSMTP)
    settings = _make_settings(
        tmp_path,
        demo_account_enabled=False,
        public_base_url="https://brickit.dpdns.org",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="mailer@example.com",
        smtp_password="smtp-secret-value",
        smtp_from="brick.it <no-reply@brick.it>",
        smtp_tls=True,
    )
    with TestClient(create_app(settings), base_url="http://localhost:4173") as client:
        client.post("/api/auth/register", json={"name": "MailUser", "email": "mail@example.com", "password": "password123"})
        resp = client.post("/api/auth/password-reset/request", json={"email": "mail@example.com"})
        assert resp.status_code == 200
    assert len(sent) == 1
    host, port, tls, creds, to_addr, body = sent[0]
    assert (host, port, tls, creds, to_addr) == ("smtp.example.com", 587, True, ("mailer@example.com", "smtp-secret-value"), "mail@example.com")
    assert "https://brickit.dpdns.org/login.html?reset_token=" in body


def test_guest_access_and_per_user_ai_and_job_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "server-default-admin-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://default.example/v1")
    monkeypatch.setenv("OPENAI_API_BASE", "https://default.example/v1")
    monkeypatch.setenv("BRICK_IT_IMAGE_API_KEY", "server-default-image-key")

    settings = _make_settings(
        tmp_path,
        model="openai/server-default-model",
        image_model="server-default-img",
        image_api_base="https://default-img.example/v1",
        demo_account_enabled=False,
    )
    app = create_app(settings)

    with TestClient(app, base_url="http://localhost:4173") as guest, TestClient(
        app, base_url="http://localhost:4173"
    ) as client_a, TestClient(app, base_url="http://localhost:4173") as client_b:
        # Guest can access static pages, health, and capabilities (requiresAuth=True), but not AI or generation endpoints
        assert guest.get("/").status_code == 200
        assert guest.get("/login.html").status_code == 200
        cap_guest = guest.get("/api/generation/capabilities").json()
        assert cap_guest["available"] is False and cap_guest["requiresAuth"] is True
        assert guest.get("/api/ai/settings").status_code == 401
        assert guest.post("/api/ai/settings", json={"baseUrl": "https://a.example", "apiKey": "k", "model": "m"}).status_code == 401
        assert guest.post("/api/generations", json={"image": _png_data_url()}).status_code == 401

        # Register User A and User B
        assert client_a.post("/api/auth/register", json={"name": "Alice", "email": "alice@example.com", "password": "password123"}).status_code == 201
        assert client_b.post("/api/auth/register", json={"name": "Bob", "email": "bob@example.com", "password": "password123"}).status_code == 201

        # Both start with server default fallback (without leaking server key)
        b_settings = client_b.get("/api/ai/settings").json()
        assert b_settings == {"baseUrl": "https://default.example/v1", "model": "server-default-model", "hasApiKey": True, "source": "default"}
        assert "server-default-admin-key" not in str(b_settings)

        # Anti-SSRF guard: User B cannot probe an arbitrary host using the server admin's .env key
        ssrf = client_b.post("/api/ai/models", json={"baseUrl": "https://attacker.example/v1", "apiKey": ""})
        assert ssrf.status_code == 422 and ssrf.json()["error"]["code"] == "API_KEY_REQUIRED"

        # User A saves personal builder & image keys (encrypted in SQLite, never touching os.environ)
        save_a = client_a.post(
            "/api/ai/settings",
            json={"baseUrl": "https://alice.example/api", "apiKey": "alice-secret-builder-key", "model": "alice-model"},
        )
        assert save_a.status_code == 200
        assert save_a.json() == {"baseUrl": "https://alice.example/api/v1", "model": "alice-model", "hasApiKey": True, "source": "user"}
        assert "alice-secret-builder-key" not in save_a.text
        assert os.environ["OPENAI_API_KEY"] == "server-default-admin-key"

        # Plaintext secret must NEVER exist in SQLite DB bytes on disk
        db_bytes = (settings.records_dir / "auth.sqlite3").read_bytes()
        assert b"alice-secret-builder-key" not in db_bytes

        # User B still sees server default, completely isolated from User A
        assert client_b.get("/api/ai/settings").json()["model"] == "server-default-model"
        assert client_b.get("/api/ai/settings").json()["source"] == "default"

        # User A starts a job: worker_env receives Alice's personal key; Bob gets 404 on Alice's job AND can save Bob's AI settings
        monkeypatch.setattr(Settings, "capabilities_with_keys", lambda self, **kw: {"available": True, "reason": "ready"})
        captured_runtime = {}

        async def fake_run(self, job_id):
            captured_runtime[job_id] = self._job_runtime.get(job_id)
            await asyncio.Event().wait()

        monkeypatch.setattr(JobManager, "_run", fake_run)
        created = client_a.post("/api/generations", json={"image": _png_data_url()})
        assert created.status_code == 202
        job_id = created.json()["id"]
        assert "userId" not in created.json()

        eff_settings, worker_env = captured_runtime[job_id]
        assert eff_settings.model == "openai/alice-model"
        assert worker_env["OPENAI_API_KEY"] == "alice-secret-builder-key"
        assert worker_env["OPENAI_BASE_URL"] == "https://alice.example/api/v1"

        # Alice is blocked from editing settings while her own job is running, but Bob is NOT blocked
        assert client_a.post("/api/ai/settings", json={"baseUrl": "https://alice.example/api/v1", "apiKey": "", "model": "alice-model-2"}).status_code == 409
        assert client_b.post("/api/ai/settings", json={"baseUrl": "https://bob.example/v1", "apiKey": "bob-secret-key", "model": "bob-model"}).status_code == 200

        # Bob cannot view, cancel, or fetch artifacts of Alice's job (404), nor can guest (401)
        assert client_b.get(f"/api/generations/{job_id}").status_code == 404
        assert client_b.delete(f"/api/generations/{job_id}").status_code == 404
        assert client_b.get(f"/api/generations/{job_id}/artifacts/build.ldr").status_code == 404
        assert guest.get(f"/api/generations/{job_id}").status_code == 401

        # Alice can view and cancel her own job
        assert client_a.get(f"/api/generations/{job_id}").status_code == 200
        assert client_a.delete(f"/api/generations/{job_id}").status_code == 200
