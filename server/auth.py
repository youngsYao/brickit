"""Stateful session cookie auth routes, login throttling and optional SMTP password reset."""

from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import threading
import time
from collections import deque
from email.message import EmailMessage

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth_store import (
    AuthStoreError,
    BaseAuthStore,
    DuplicateEmailError,
    DuplicateNameError,
    PERSISTENT_SESSION_TTL,
)
from .config import Settings
from .jobs import ServiceError

LOGGER = logging.getLogger("brick_it.auth")
SESSION_COOKIE = "brickit_session"
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def is_secure_request(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def set_session_cookie(response: JSONResponse, request: Request, raw_token: str, *, persistent: bool) -> None:
    kwargs: dict = {
        "key": SESSION_COOKIE,
        "value": raw_token,
        "httponly": True,
        "samesite": "lax",
        "secure": is_secure_request(request),
        "path": "/",
    }
    if persistent:
        kwargs["max_age"] = int(PERSISTENT_SESSION_TTL.total_seconds())
    response.set_cookie(**kwargs)


def clear_session_cookie(response: JSONResponse, request: Request) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE,
        path="/",
        samesite="lax",
        secure=is_secure_request(request),
        httponly=True,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


class SlidingWindowLimiter:
    """Bounded in-memory rate limiter for auth failure / reset request throttling."""

    def __init__(self, *, max_attempts: int = 10, window_seconds: float = 300.0, max_keys: int = 4096):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def _prune(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def is_limited(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if not bucket:
                return False
            self._prune(bucket, cutoff)
            if not bucket:
                self._buckets.pop(key, None)
                return False
            return len(bucket) >= self.max_attempts

    def record(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            if key not in self._buckets and len(self._buckets) >= self.max_keys:
                oldest = next(iter(self._buckets))
                self._buckets.pop(oldest, None)
            bucket = self._buckets.setdefault(key, deque())
            self._prune(bucket, cutoff)
            bucket.append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)


def _clean_email(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) > 80 or not EMAIL_PATTERN.fullmatch(cleaned) or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("请输入格式有效的联系邮箱。")
    return cleaned


def _clean_name(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 32:
        raise ValueError("创作者称呼长度需在 1 到 32 个字符之间。")
    if "@" in cleaned:
        raise ValueError("创作者称呼不能包含 @ 符号。")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("创作者称呼包含无效字符。")
    return cleaned


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=8, max_length=128)
    remember: bool = True

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _clean_name(value)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        return _clean_email(value)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=128)
    remember: bool = True

    @field_validator("account")
    @classmethod
    def valid_account(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 80 or any(ord(ch) < 32 for ch in cleaned):
            raise ValueError("请输入有效的邮箱或创作者称呼。")
        return cleaned


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=120)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        return _clean_email(value)


class PasswordResetConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=16, max_length=256)
    newPassword: str = Field(min_length=8, max_length=128)

    @field_validator("token")
    @classmethod
    def valid_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
            raise ValueError("重置链接无效，请重新申请密码重置。")
        return cleaned


def _build_reset_url(settings: Settings, request: Request, raw_token: str) -> str:
    if settings.public_base_url:
        base = settings.public_base_url.rstrip("/")
    else:
        scheme = "https" if is_secure_request(request) else request.url.scheme
        base = f"{scheme}://{request.url.netloc}"
    return f"{base}/login.html?reset_token={raw_token}"


def _deliver_smtp_reset(settings: Settings, email: str, user_name: str, reset_url: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = "brick.it 工作室通行证 · 密码重置指引"
    msg["From"] = settings.smtp_from or settings.smtp_user or "no-reply@brick.it"
    msg["To"] = email
    msg.set_content(
        f"你好，{user_name}：\n\n"
        "我们收到了你的 brick.it 工作室通行证密码重置申请。\n"
        f"请在 30 分钟内打开以下链接设置新密码：\n{reset_url}\n\n"
        "如果这不是你本人的操作，请直接忽略本邮件。\n"
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_tls:
            smtp.starttls()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)


async def dispatch_reset_link(settings: Settings, request: Request, email: str, user_name: str, raw_token: str) -> None:
    reset_url = _build_reset_url(settings, request, raw_token)
    if settings.smtp_host:
        try:
            await asyncio.to_thread(_deliver_smtp_reset, settings, email, user_name, reset_url)
        except (OSError, smtplib.SMTPException) as exc:
            LOGGER.warning("Failed to send password reset email (%s)", type(exc).__name__)
    else:
        LOGGER.info("Password reset link for %s: %s", email, reset_url)


async def current_user(request: Request) -> dict | None:
    store: BaseAuthStore | None = getattr(request.app.state, "auth_store", None)
    if store is None:
        return None
    raw_token = request.cookies.get(SESSION_COOKIE, "")
    if not raw_token:
        return None
    return await asyncio.to_thread(store.get_session_user, raw_token)


async def require_user(request: Request) -> dict:
    user = await current_user(request)
    if user is None:
        raise ServiceError("AUTH_REQUIRED", "请先登录工作室通行证。", 401)
    return user


def create_auth_router(settings: Settings, store: BaseAuthStore) -> APIRouter:
    router = APIRouter(prefix="/api/auth")
    login_limiter = SlidingWindowLimiter(max_attempts=10, window_seconds=300.0)
    reset_limiter = SlidingWindowLimiter(max_attempts=10, window_seconds=300.0)

    @router.get("/me")
    async def auth_me(request: Request):
        user = await current_user(request)
        return {
            "authenticated": user is not None,
            "user": user,
            "demoAvailable": settings.demo_account_enabled,
        }

    @router.post("/register", status_code=201)
    async def auth_register(payload: RegisterRequest, request: Request):
        try:
            user = await asyncio.to_thread(store.create_user, payload.name, payload.email, payload.password)
            raw_token, _ = await asyncio.to_thread(store.create_session, user["id"], persistent=payload.remember)
        except DuplicateEmailError as exc:
            raise ServiceError("EMAIL_TAKEN", str(exc), 409) from None
        except DuplicateNameError as exc:
            raise ServiceError("NAME_TAKEN", str(exc), 409) from None
        except AuthStoreError as exc:
            raise ServiceError("AUTH_STORAGE_ERROR", str(exc), 503) from None
        response = JSONResponse({"authenticated": True, "user": user}, status_code=201)
        set_session_cookie(response, request, raw_token, persistent=payload.remember)
        return response

    @router.post("/login")
    async def auth_login(payload: LoginRequest, request: Request):
        throttle_key = f"{_client_ip(request)}:{payload.account.lower()}"
        if login_limiter.is_limited(throttle_key):
            raise ServiceError("TOO_MANY_ATTEMPTS", "登录尝试过于频繁，请 5 分钟后再试。", 429)
        try:
            user = await asyncio.to_thread(store.authenticate, payload.account, payload.password)
        except AuthStoreError as exc:
            raise ServiceError("AUTH_STORAGE_ERROR", str(exc), 503) from None
        if user is None:
            login_limiter.record(throttle_key)
            raise ServiceError("INVALID_CREDENTIALS", "账号或密码不正确，请核对后重试。", 401)
        login_limiter.clear(throttle_key)
        try:
            raw_token, _ = await asyncio.to_thread(store.create_session, user["id"], persistent=payload.remember)
        except AuthStoreError as exc:
            raise ServiceError("AUTH_STORAGE_ERROR", str(exc), 503) from None
        response = JSONResponse({"authenticated": True, "user": user}, status_code=200)
        set_session_cookie(response, request, raw_token, persistent=payload.remember)
        return response

    @router.post("/logout")
    async def auth_logout(request: Request):
        raw_token = request.cookies.get(SESSION_COOKIE, "")
        if raw_token:
            await asyncio.to_thread(store.delete_session, raw_token)
        response = JSONResponse({"authenticated": False, "user": None}, status_code=200)
        clear_session_cookie(response, request)
        return response

    @router.post("/password-reset/request")
    async def auth_reset_request(payload: PasswordResetRequest, request: Request):
        throttle_key = f"{_client_ip(request)}:{payload.email.lower()}"
        if reset_limiter.is_limited(throttle_key):
            raise ServiceError("TOO_MANY_ATTEMPTS", "请求过于频繁，请稍后再试。", 429)
        reset_limiter.record(throttle_key)
        try:
            created = await asyncio.to_thread(store.create_reset_token, payload.email)
        except AuthStoreError as exc:
            raise ServiceError("AUTH_STORAGE_ERROR", str(exc), 503) from None
        if created is not None:
            raw_token, user = created
            await dispatch_reset_link(settings, request, user["email"], user["name"], raw_token)
        return {
            "ok": True,
            "message": "若该邮箱已注册通行证，重置指引已发送，请查收邮件或查看服务日志。",
        }

    @router.post("/password-reset/confirm")
    async def auth_reset_confirm(payload: PasswordResetConfirmRequest, request: Request):
        try:
            user = await asyncio.to_thread(store.consume_reset_token, payload.token, payload.newPassword)
        except AuthStoreError as exc:
            raise ServiceError("AUTH_STORAGE_ERROR", str(exc), 503) from None
        if user is None:
            raise ServiceError("INVALID_RESET_TOKEN", "重置链接已失效或已被使用，请重新申请。", 400)
        try:
            raw_token, _ = await asyncio.to_thread(store.create_session, user["id"], persistent=True)
        except AuthStoreError as exc:
            raise ServiceError("AUTH_STORAGE_ERROR", str(exc), 503) from None
        response = JSONResponse({"authenticated": True, "user": user}, status_code=200)
        set_session_cookie(response, request, raw_token, persistent=True)
        return response

    return router
