"""Per-user encrypted OpenAI-compatible AI settings with safe server .env fallback."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth_store import AuthStoreError, BaseAuthStore
from .config import ROOT, Settings
from .jobs import JobManager, ServiceError

DEFAULT_BASE_URL = "https://api.openai.com/v1"


def normalize_base_url(value: str) -> str:
    value = value.strip()
    try:
        parsed = urlsplit(value)
        _ = parsed.port  # Reject invalid ports before constructing a request.
        httpx.URL(value)  # Validate IDNA hostnames and HTTP URL syntax too.
    except (ValueError, httpx.InvalidURL) as exc:
        raise ValueError("请输入有效的 API 地址。") from exc
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "${" in value
            or any(char.isspace() or ord(char) < 32 for char in value)):
        raise ValueError("请输入完整的 HTTP 或 HTTPS API 地址，不包含密钥、查询参数或片段。")
    path = parsed.path.rstrip("/")
    if not re.search(r"/v\d+(?:[a-z0-9.-]*)?$", path, re.I):
        path += "/v1"
    # Preserve proxy path prefixes, IPv6 brackets and explicitly supplied ports.
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _safe_default_url(raw: str) -> str:
    if not raw:
        return DEFAULT_BASE_URL
    try:
        return normalize_base_url(raw)
    except ValueError:
        return raw.strip() or DEFAULT_BASE_URL


class ModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    baseUrl: str = Field(min_length=1, max_length=2048)
    apiKey: str = Field(default="", max_length=4096)

    @field_validator("baseUrl")
    @classmethod
    def valid_base(cls, value: str) -> str:
        return normalize_base_url(value)

    @field_validator("apiKey")
    @classmethod
    def valid_key(cls, value: str) -> str:
        if "${" in value or (value and any(ord(char) < 33 or ord(char) > 126 for char in value)):
            raise ValueError("API Key 包含无效字符。")
        return value


class SaveSettingsRequest(ModelsRequest):
    model: str = Field(min_length=1, max_length=256)

    @field_validator("model")
    @classmethod
    def valid_model(cls, value: str) -> str:
        if "${" in value or any(char.isspace() or ord(char) < 32 for char in value):
            raise ValueError("请选择有效的模型。")
        return value


class AISettings:
    def __init__(self, manager: JobManager, auth_store: BaseAuthStore, env_path: Path | None = None):
        self.manager = manager
        self.auth_store = auth_store
        self.env_path = env_path or ROOT / ".env"
        # Coordinates saving personal AI settings with submitting a new generation job.
        self.lock = asyncio.Lock()

    def _server_default(self, *, image: bool = False) -> tuple[str, str, str]:
        if image:
            base = _safe_default_url(self.manager.settings.image_api_base or DEFAULT_BASE_URL)
            model = self.manager.settings.image_model
            key = os.environ.get("BRICK_IT_IMAGE_API_KEY", "").strip()
            return base, model, key
        base = _safe_default_url(
            os.environ.get("OPENAI_BASE_URL", "").strip()
            or os.environ.get("OPENAI_API_BASE", "").strip()
            or DEFAULT_BASE_URL
        )
        raw_model = self.manager.settings.model
        model = raw_model.removeprefix("openai/") if self.manager.settings.provider == "openai" else ""
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        return base, model, key

    def _read_user_saved(self, user_id: str) -> dict:
        try:
            return self.auth_store.get_user_ai_settings(user_id)
        except AuthStoreError as exc:
            raise ServiceError("SETTINGS_READ_FAILED", str(exc), 503) from None

    def public(self, user_id: str, *, image: bool = False) -> dict:
        saved = self._read_user_saved(user_id)
        default_base, default_model, default_key = self._server_default(image=image)
        if image:
            if saved["imageModel"]:
                has_key = bool(saved["imageApiKey"]) or (saved["imageBaseUrl"] == default_base and bool(default_key))
                return {"baseUrl": saved["imageBaseUrl"], "model": saved["imageModel"], "hasApiKey": has_key, "source": "user"}
            return {"baseUrl": default_base, "model": default_model, "hasApiKey": bool(default_key), "source": "default"}
        if saved["builderModel"]:
            has_key = bool(saved["builderApiKey"]) or (saved["builderBaseUrl"] == default_base and bool(default_key))
            return {"baseUrl": saved["builderBaseUrl"], "model": saved["builderModel"], "hasApiKey": has_key, "source": "user"}
        return {"baseUrl": default_base, "model": default_model, "hasApiKey": bool(default_key), "source": "default"}

    def resolve_api_key(self, provided: str, *, user_id: str, base_url: str, image: bool = False) -> str:
        if provided:
            return provided
        saved = self._read_user_saved(user_id)
        personal_key = saved["imageApiKey"] if image else saved["builderApiKey"]
        if personal_key:
            return personal_key
        default_base, _, default_key = self._server_default(image=image)
        # Anti-SSRF guard: never forward the server administrator's .env API key to an arbitrary host.
        if default_key and base_url == default_base:
            return default_key
        raise ServiceError("API_KEY_REQUIRED", "请先填写 API Key。", 422)

    async def models(self, request: ModelsRequest, *, user_id: str, image: bool = False) -> dict:
        key = await asyncio.to_thread(
            self.resolve_api_key, request.apiKey, user_id=user_id, base_url=request.baseUrl, image=image
        )
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                response = await client.get(
                    request.baseUrl + "/models",
                    headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                )
        except (httpx.HTTPError, httpx.InvalidURL):
            raise ServiceError("MODEL_CONNECTION_FAILED", "无法连接模型服务，请检查 API 地址和网络后重试。", 502) from None
        if response.status_code in {401, 403}:
            raise ServiceError("MODEL_AUTH_FAILED", "API Key 无效或没有读取模型列表的权限。", 422)
        if not response.is_success:
            raise ServiceError("MODEL_LIST_FAILED", "模型服务暂时无法提供列表，请检查 API 地址后重试。", 502)
        try:
            data = response.json()
            entries = data.get("data") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                raise ValueError
            ids = {entry["id"].strip() for entry in entries
                   if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                   and 0 < len(entry["id"].strip()) <= 256
                   and "${" not in entry["id"]
                   and not any(char.isspace() or ord(char) < 32 for char in entry["id"].strip())}
        except (ValueError, TypeError):
            raise ServiceError("INVALID_MODEL_LIST", "该地址没有返回有效的模型列表，请确认它支持 OpenAI 兼容接口。", 502) from None
        if not ids:
            raise ServiceError("EMPTY_MODEL_LIST", "此 API Key 暂无可选模型，请检查服务商的模型权限。", 422)
        return {"baseUrl": request.baseUrl, "models": [{"id": value} for value in sorted(ids, key=str.casefold)]}

    async def save(self, request: SaveSettingsRequest, *, user_id: str, image: bool = False) -> dict:
        async with self.lock:
            if self.manager.has_active_for_user(user_id):
                raise ServiceError("GENERATION_ACTIVE", "请等待当前生成完成，或取消后再修改 AI 模型设置。", 409)
            # Validate that either a personal key is present/supplied or the server default matches baseUrl.
            await asyncio.to_thread(
                self.resolve_api_key, request.apiKey, user_id=user_id, base_url=request.baseUrl, image=image
            )
            try:
                await asyncio.to_thread(
                    self.auth_store.save_user_ai_settings,
                    user_id,
                    image=image,
                    base_url=request.baseUrl,
                    model=request.model,
                    api_key=request.apiKey,
                )
            except (AuthStoreError, OSError):
                raise ServiceError("SETTINGS_SAVE_FAILED", "无法保存个人 AI 模型设置，请稍后重试。", 503) from None
            return await asyncio.to_thread(self.public, user_id, image=image)

    def effective_runtime(self, user_id: str) -> tuple[Settings, dict[str, str], bool | None, bool | None]:
        saved = self._read_user_saved(user_id)
        effective = self.manager.settings
        worker_env = dict(os.environ)

        default_b_url, _, default_b_key = self._server_default(image=False)
        has_builder_key: bool | None = None
        if saved["builderModel"]:
            builder_key = saved["builderApiKey"] or (default_b_key if saved["builderBaseUrl"] == default_b_url else "")
            builder_model = "openai/" + saved["builderModel"]
            effective = replace(effective, model=builder_model)
            worker_env["BRICKWRIGHT_GENERATION_MODEL"] = builder_model
            worker_env["OPENAI_BASE_URL"] = saved["builderBaseUrl"]
            worker_env["OPENAI_API_BASE"] = saved["builderBaseUrl"]
            worker_env["OPENAI_API_KEY"] = builder_key
            has_builder_key = bool(builder_key)

        default_i_url, _, default_i_key = self._server_default(image=True)
        has_image_key: bool | None = None
        if saved["imageModel"]:
            image_key = saved["imageApiKey"] or (default_i_key if saved["imageBaseUrl"] == default_i_url else "")
            effective = replace(effective, image_model=saved["imageModel"], image_api_base=saved["imageBaseUrl"])
            worker_env["BRICK_IT_IMAGE_MODEL"] = saved["imageModel"]
            worker_env["BRICK_IT_IMAGE_API_BASE"] = saved["imageBaseUrl"]
            worker_env["BRICK_IT_IMAGE_API_KEY"] = image_key
            has_image_key = bool(image_key)

        return effective, worker_env, has_builder_key, has_image_key

    def effective_capabilities(self, user_id: str) -> dict:
        effective, _, has_builder_key, has_image_key = self.effective_runtime(user_id)
        result = effective.capabilities_with_keys(has_builder_key=has_builder_key, has_image_key=has_image_key)
        result["requiresAuth"] = False
        return result
