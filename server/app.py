"""Serve the editor, user auth and per-user generation API on one origin."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .ai_settings import AISettings, ModelsRequest, SaveSettingsRequest
from .auth import create_auth_router, current_user, require_user
from .auth_store import BaseAuthStore, create_auth_store
from .config import PART_LIMITS, ROOT, Settings
from .jobs import JobManager, ServiceError
from .mesh_assets import PostgresMeshStore
from .parts import create_router as create_parts_router
from .parts_postgres import PostgresCatalogue
from .schemas import GenerationRequest

LOGGER = logging.getLogger("brick_it")


def _auth_validation_message(exc: RequestValidationError) -> str:
    for err in exc.errors():
        msg = str(err.get("msg", ""))
        if msg.startswith("Value error, "):
            return msg.removeprefix("Value error, ")
        loc = err.get("loc", ())
        field = loc[-1] if loc else ""
        if field in {"password", "newPassword"}:
            return "密码长度需在 8 到 128 个字符之间。"
        if field == "email":
            return "请输入格式有效的联系邮箱。"
        if field == "name":
            return "创作者称呼长度需在 1 到 32 个字符之间。"
        if field == "token":
            return "重置链接无效，请重新申请密码重置。"
    return "请检查填写的账号信息后重试。"


def create_app(
    settings: Settings | None = None,
    *,
    manager: JobManager | None = None,
    env_path: Path | None = None,
    auth_store: BaseAuthStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    catalogue = (
        PostgresCatalogue(settings.parts_database_url, settings=settings)
        if settings.parts_backend == "postgres"
        else None
    )
    mesh_store = (
        PostgresMeshStore(catalogue.pool.connection, statement_timeout_ms=settings.db_statement_timeout_ms)
        if catalogue
        else None
    )
    manager = manager or JobManager(settings, mesh_store=mesh_store)
    shared_pool = (
        catalogue.pool
        if catalogue is not None
        and settings.auth_backend == "postgres"
        and settings.resolved_auth_database_url == settings.parts_database_url
        else None
    )
    auth_store = auth_store or create_auth_store(settings, shared_pool=shared_pool)
    ai_settings = AISettings(manager, auth_store, env_path)
    allowed_hosts = {host.lower() for host in settings.allowed_hosts}

    @asynccontextmanager
    async def lifespan(app):
        if catalogue:
            catalogue.open()
        await asyncio.to_thread(auth_store.open)
        try:
            await manager.start()
            try:
                yield
            finally:
                await manager.close()
        finally:
            await asyncio.to_thread(auth_store.close)
            if catalogue:
                await asyncio.to_thread(catalogue.close)

    app = FastAPI(title="brick.it studio service", lifespan=lifespan)
    app.state.jobs = manager
    app.state.ai_settings = ai_settings
    app.state.auth_store = auth_store
    app.include_router(create_auth_router(settings, auth_store))
    app.include_router(create_parts_router(list_catalogue=catalogue.list if catalogue else None, mesh_store=mesh_store))

    @app.middleware("http")
    async def origin_and_security_guard(request: Request, call_next):
        request_id = uuid.uuid4().hex
        hostname = (request.url.hostname or "").lower()
        if hostname not in allowed_hosts:
            return JSONResponse({"error": {"code": "LOCAL_ONLY", "message": "此主机域名未获允许访问服务。"}}, status_code=403)
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin:
                try:
                    parsed = urlsplit(origin)
                    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
                    request_scheme = forwarded_proto or request.url.scheme
                    expected_port = request.url.port or (443 if request_scheme == "https" else 80)
                    origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
                    valid_origin = (
                        (parsed.hostname or "").lower() == hostname
                        and origin_port == expected_port
                        and parsed.scheme == request_scheme
                    )
                except ValueError:
                    valid_origin = False
                if not valid_origin:
                    return JSONResponse({"error": {"code": "ORIGIN_REJECTED", "message": "请从同源网站页面发起操作。"}}, status_code=403)
            if request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"error": {"code": "ORIGIN_REJECTED", "message": "不允许跨站请求。"}}, status_code=403)
            if request.method == "POST":
                if not request.headers.get("content-type", "").lower().startswith("application/json"):
                    return JSONResponse({"error": {"code": "JSON_REQUIRED", "message": "请使用 JSON 请求。"}}, status_code=415)
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > settings.max_body_bytes:
                        return JSONResponse({"error": {"code": "PAYLOAD_TOO_LARGE", "message": "提交的数据太大。"}}, status_code=413)
                request._body = bytes(body)
        try:
            response = await call_next(request)
        except Exception:
            LOGGER.error(json.dumps({"event": "request_failed", "requestId": request_id}))
            response = JSONResponse({"error": {"code": "INTERNAL_ERROR", "message": "服务发生错误，请重试。"}}, status_code=500)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Request-ID"] = request_id
        if request.url.path.startswith("/api/") and not request.url.path.startswith("/api/ldraw/"):
            response.headers["Cache-Control"] = "no-store"
        elif response.headers.get("content-type", "").split(";", 1)[0] in {"text/html", "text/css", "text/javascript", "application/javascript"}:
            # Revalidate the shell and its code together after local updates.
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(ServiceError)
    async def service_error(request, exc):
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        if request.url.path.startswith("/api/auth/"):
            message = _auth_validation_message(exc)
        elif request.url.path.startswith("/api/ai/"):
            message = "API 地址、密钥或模型无效，请检查后重试。"
        else:
            message = "照片、提示词或生成选项无效，请检查后重试。"
        return JSONResponse({"error": {"code": "INVALID_REQUEST", "message": message}}, status_code=422)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        result = await asyncio.to_thread(manager.settings.capabilities)
        return JSONResponse(result, status_code=200 if result["available"] else 503)

    @app.get("/api/generation/capabilities")
    async def capabilities(request: Request):
        user = await current_user(request)
        if user is None:
            ref_disabled = not manager.settings.reference_images_enabled
            return {
                "available": False,
                "requiresAuth": True,
                "reason": "请先登录工作室通行证，再使用 AI 模型生成。",
                "referenceImages": {
                    "enabled": False,
                    "available": False,
                    **({"featureDisabled": True} if ref_disabled else {}),
                    "model": "",
                    "reason": "",
                    "views": ["front", "side", "rear", "perspective"],
                },
                "limits": {"parts": PART_LIMITS, "costUsd": manager.settings.max_cost, "timeoutSeconds": manager.settings.timeout},
            }
        return await asyncio.to_thread(ai_settings.effective_capabilities, user["id"])

    @app.get("/api/ai/settings")
    async def get_ai_settings(user: dict = Depends(require_user)):
        return await asyncio.to_thread(ai_settings.public, user["id"])

    @app.post("/api/ai/models")
    async def list_ai_models(request: ModelsRequest, user: dict = Depends(require_user)):
        return await ai_settings.models(request, user_id=user["id"])

    @app.post("/api/ai/settings")
    async def save_ai_settings(request: SaveSettingsRequest, user: dict = Depends(require_user)):
        return await ai_settings.save(request, user_id=user["id"])

    @app.get("/api/ai/vision/settings")
    async def get_vision_settings(user: dict = Depends(require_user)):
        return await asyncio.to_thread(ai_settings.public, user["id"], kind="vision")

    @app.post("/api/ai/vision/models")
    async def list_vision_models(request: ModelsRequest, user: dict = Depends(require_user)):
        return await ai_settings.models(request, user_id=user["id"], kind="vision")

    @app.post("/api/ai/vision/settings")
    async def save_vision_settings(request: SaveSettingsRequest, user: dict = Depends(require_user)):
        return await ai_settings.save(request, user_id=user["id"], kind="vision")

    @app.delete("/api/ai/vision/settings")
    async def clear_vision_settings(user: dict = Depends(require_user)):
        return await ai_settings.clear_vision(user["id"])

    @app.get("/api/ai/image/settings")
    async def get_image_settings(user: dict = Depends(require_user)):
        return await asyncio.to_thread(ai_settings.public, user["id"], image=True)

    @app.post("/api/ai/image/models")
    async def list_image_models(request: ModelsRequest, user: dict = Depends(require_user)):
        return await ai_settings.models(request, user_id=user["id"], image=True)

    @app.post("/api/ai/image/settings")
    async def save_image_settings(request: SaveSettingsRequest, user: dict = Depends(require_user)):
        return await ai_settings.save(request, user_id=user["id"], image=True)

    @app.post("/api/generations", status_code=202)
    async def create_generation(request: GenerationRequest, user: dict = Depends(require_user)):
        async with ai_settings.lock:
            effective, worker_env, has_builder_key, has_image_key = await asyncio.to_thread(
                ai_settings.effective_runtime, user["id"]
            )
            has_vision_key = (
                bool(worker_env.get("BRICK_IT_VISION_API_KEY", "").strip())
                if effective.vision_model
                else None
            )
            return await manager.create(
                request,
                user_id=user["id"],
                runtime_settings=effective,
                worker_env=worker_env,
                has_builder_key=has_builder_key,
                has_image_key=has_image_key,
                has_vision_key=has_vision_key,
            )

    @app.get("/api/generations/{job_id}")
    async def generation(job_id: str, user: dict = Depends(require_user)):
        return await asyncio.to_thread(manager.get, job_id, user_id=user["id"])

    @app.delete("/api/generations/{job_id}")
    async def cancel_generation(job_id: str, user: dict = Depends(require_user)):
        return await manager.cancel(job_id, user_id=user["id"])

    @app.get("/api/generations/{job_id}/artifacts/{name}")
    async def artifact(job_id: str, name: str, user: dict = Depends(require_user)):
        path = await asyncio.to_thread(manager.artifact, job_id, name, user_id=user["id"])
        media = "image/png" if name.endswith(".png") else "application/json" if name.endswith(".json") else "text/plain; charset=utf-8"
        return FileResponse(path, filename=name, media_type=media)

    # Keep unknown API routes out of the static-file fallback.
    @app.api_route("/api/{path:path}", methods=["GET", "POST", "DELETE", "PUT", "PATCH"])
    async def missing_api(path: str):
        raise ServiceError("NOT_FOUND", "接口不存在。", 404)

    app.mount("/", StaticFiles(directory=ROOT / "dist", html=True), name="editor")
    return app


app = create_app()
