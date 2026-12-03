"""Central configuration. Missing AI configuration disables generation, not editing."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from importlib.util import find_spec
from math import isfinite
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_LDRAW_LIBRARY = Path.home() / ".cache" / "brick-it" / "ldraw"

ROOT = Path(__file__).resolve().parent.parent
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
PART_LIMITS = {"small": 80, "medium": 250, "large": 600}
MAX_CRITIQUE_ROUNDS = 1
PROVIDERS = {
    "openai": ("OPENAI_API_KEY", "MAAS_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "moonshot": ("MOONSHOT_API_KEY",),
}
VALID_DB_SSLMODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
VALID_REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high"}


def bounded_env(name: str, default: float, low: float, high: float) -> float:
    value = float(os.environ.get(name, str(default)))
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def optional_limit_env(name: str, default: float, low: float, high: float) -> float | None:
    """Zero or ``unlimited`` explicitly removes a limit; defaults stay bounded."""
    raw = os.environ.get(name, str(default)).strip().lower()
    if raw == "unlimited":
        return None
    value = float(raw)
    if value == 0:
        return None
    if not isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be 0/unlimited or between {low} and {high}")
    return value


def boolean_env(name: str, default: bool) -> bool:
    value = os.environ.get(name, "true" if default else "false").strip().lower()
    if value not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(f"{name} must be true or false")
    return value in {"true", "1", "yes"}


def optional_exchange_rate_env(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    value = float(raw)
    if not isfinite(value) or not 0 < value <= 1:
        raise ValueError(f"{name} must be a finite USD-per-CNY exchange rate between 0 and 1")
    return value


def moonshot_reasoning_effort_env() -> str:
    value = os.environ.get("MOONSHOT_REASONING_EFFORT", "high").strip().lower()
    if value not in {"low", "high", "max"}:
        raise ValueError("MOONSHOT_REASONING_EFFORT must be low, high or max")
    return value


def optional_nonnegative_env(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    value = float(raw)
    if not isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return value


def db_sslmode_env() -> str:
    value = os.environ.get("BRICK_IT_DB_SSLMODE", "").strip().lower()
    if value and value not in VALID_DB_SSLMODES:
        raise ValueError(f"BRICK_IT_DB_SSLMODE must be one of {', '.join(sorted(VALID_DB_SSLMODES))}")
    return value


def db_sslrootcert_env() -> str:
    raw = os.environ.get("BRICK_IT_DB_SSLROOTCERT", "").strip()
    if not raw:
        return ""
    if any(ord(char) < 32 for char in raw):
        raise ValueError("BRICK_IT_DB_SSLROOTCERT contains invalid control characters")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    return str(path.resolve())


def reasoning_effort_env() -> str:
    value = os.environ.get("BRICK_IT_REASONING_EFFORT", "").strip().lower()
    if value and value not in VALID_REASONING_EFFORTS:
        raise ValueError(f"BRICK_IT_REASONING_EFFORT must be one of {', '.join(sorted(VALID_REASONING_EFFORTS))}")
    return value


def allowed_hosts_env() -> tuple[str, ...]:
    raw = os.environ.get("BRICK_IT_ALLOWED_HOSTS", "")
    extras = [host.strip().lower() for host in raw.split(",") if host.strip()]
    seen: list[str] = []
    for host in (*LOCAL_HOSTS, *extras):
        if host not in seen:
            seen.append(host)
    return tuple(seen)


@dataclass(frozen=True)
class Settings:
    records_dir: Path
    model: str = ""
    max_cost: float | None = 1.0
    max_turns: int = 80
    max_validations: int = 30
    max_critique_rounds: int = MAX_CRITIQUE_ROUNDS
    max_viewpoint_iterations: int = 3
    timeout: float | None = 900
    request_timeout: float | None = 120
    max_active: int = 2
    max_image_bytes: int = 8 * 1024 * 1024
    max_body_bytes: int = 12 * 1024 * 1024
    auto_download_ldraw: bool = True
    openai_stream: bool = False
    moonshot_api_base: str = "https://api.moonshot.cn/v1"
    moonshot_max_output_tokens: int = 16384
    moonshot_usd_per_cny: float | None = None
    moonshot_reasoning_effort: str = "high"
    moonshot_stream: bool = False
    image_model: str = ""
    image_api_base: str = ""
    image_timeout: float = 300
    reference_images_enabled: bool = True
    vision_model: str = ""
    vision_api_base: str = ""
    reasoning_effort: str = ""
    allow_unpriced_compatible: bool = True
    compatible_input_cny_per_million: float | None = None
    compatible_output_cny_per_million: float | None = None
    compatible_usd_per_cny: float | None = None
    parts_backend: str = "local"
    parts_database_url: str = field(default="", repr=False)
    auth_backend: str = "local"
    auth_database_url: str = field(default="", repr=False)
    db_sslmode: str = ""
    db_sslrootcert: str = ""
    db_connect_timeout: int = 10
    db_statement_timeout_ms: int = 15000
    secret_key: str = field(default="", repr=False)
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS
    demo_account_enabled: bool = True
    public_base_url: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    smtp_from: str = ""
    smtp_tls: bool = True

    def __post_init__(self) -> None:
        if self.parts_backend not in {"local", "postgres"}:
            raise ValueError("BRICK_IT_PARTS_BACKEND must be local or postgres")
        if self.parts_backend == "postgres" and not self.parts_database_url:
            raise ValueError("BRICK_IT_PARTS_DATABASE_URL is required for the postgres parts backend")
        if self.auth_backend not in {"local", "postgres"}:
            raise ValueError("BRICK_IT_AUTH_BACKEND must be local or postgres")
        if self.auth_backend == "postgres" and not (self.auth_database_url or self.parts_database_url):
            raise ValueError("BRICK_IT_AUTH_DATABASE_URL or BRICK_IT_PARTS_DATABASE_URL is required for the postgres auth backend")
        if self.db_sslmode and self.db_sslmode not in VALID_DB_SSLMODES:
            raise ValueError(f"BRICK_IT_DB_SSLMODE must be one of {', '.join(sorted(VALID_DB_SSLMODES))}")
        if self.db_sslrootcert and any(ord(char) < 32 for char in self.db_sslrootcert):
            raise ValueError("BRICK_IT_DB_SSLROOTCERT contains invalid control characters")
        if not 1 <= self.db_connect_timeout <= 60:
            raise ValueError("BRICK_IT_DB_CONNECT_TIMEOUT must be between 1 and 60")
        if not 1000 <= self.db_statement_timeout_ms <= 120000:
            raise ValueError("BRICK_IT_DB_STATEMENT_TIMEOUT_MS must be between 1000 and 120000")
        if self.reasoning_effort and self.reasoning_effort not in VALID_REASONING_EFFORTS:
            raise ValueError(f"BRICK_IT_REASONING_EFFORT must be one of {', '.join(sorted(VALID_REASONING_EFFORTS))}")
        if not 1 <= self.smtp_port <= 65535:
            raise ValueError("BRICK_IT_SMTP_PORT must be between 1 and 65535")

    @property
    def resolved_auth_database_url(self) -> str:
        return self.auth_database_url or self.parts_database_url

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(ROOT / ".env", override=False)
        # A blank sample setting should still resolve to the same cache for the
        # parts browser, renderer, generated builds, and the bootstrap command.
        library = Path(os.environ.get("LDRAW_LIBRARY_PATH", "").strip() or DEFAULT_LDRAW_LIBRARY).expanduser()
        if not library.is_absolute():
            library = ROOT / library
        os.environ["LDRAW_LIBRARY_PATH"] = str(library.resolve())
        records = Path(os.environ.get("BRICK_IT_RECORDS_DIR", ".brick-it-records"))
        if not records.is_absolute():
            records = ROOT / records
        parts_backend = os.environ.get("BRICK_IT_PARTS_BACKEND", "local").strip().lower() or "local"
        parts_database_url = os.environ.get("BRICK_IT_PARTS_DATABASE_URL", "").strip()
        auth_database_url = os.environ.get("BRICK_IT_AUTH_DATABASE_URL", "").strip() or parts_database_url
        raw_auth_backend = os.environ.get("BRICK_IT_AUTH_BACKEND", "").strip().lower()
        auth_backend = raw_auth_backend or ("postgres" if parts_backend == "postgres" and auth_database_url else "local")
        image_model = os.environ.get("BRICK_IT_IMAGE_MODEL", "").strip()
        reference_images_enabled = boolean_env("BRICK_IT_REFERENCE_IMAGES_ENABLED", bool(image_model))
        return cls(
            records_dir=records,
            model=os.environ.get("BRICKWRIGHT_GENERATION_MODEL", "").strip(),
            max_cost=optional_limit_env("BRICK_IT_MAX_COST", 1, .05, 5),
            max_turns=int(optional_limit_env("BRICK_IT_MAX_TURNS", 80, 5, 100) or 0),
            max_validations=int(optional_limit_env("BRICK_IT_MAX_VALIDATIONS", 30, 1, 50) or 0),
            max_critique_rounds=int(bounded_env("BRICK_IT_MAX_CRITIQUE_ROUNDS", MAX_CRITIQUE_ROUNDS, 1, 20)),
            max_viewpoint_iterations=int(bounded_env("BRICK_IT_MAX_VIEWPOINT_ITERATIONS", 3, 1, 12)),
            timeout=optional_limit_env("BRICK_IT_JOB_TIMEOUT", 900, 30, 1800),
            request_timeout=optional_limit_env("BRICK_IT_REQUEST_TIMEOUT", 120, 10, 180),
            auto_download_ldraw=boolean_env("BRICK_IT_AUTO_DOWNLOAD_LDRAW", True),
            openai_stream=boolean_env("OPENAI_STREAM", False),
            moonshot_api_base=os.environ.get("MOONSHOT_API_BASE", "").strip() or "https://api.moonshot.cn/v1",
            moonshot_max_output_tokens=int(bounded_env("MOONSHOT_MAX_OUTPUT_TOKENS", 16384, 256, 1048576)),
            moonshot_usd_per_cny=optional_exchange_rate_env("MOONSHOT_USD_PER_CNY"),
            moonshot_reasoning_effort=moonshot_reasoning_effort_env(),
            moonshot_stream=boolean_env("MOONSHOT_STREAM", False),
            image_model=image_model,
            image_api_base=os.environ.get("BRICK_IT_IMAGE_API_BASE", "").strip(),
            image_timeout=bounded_env("BRICK_IT_IMAGE_TIMEOUT", 300, 30, 1800),
            reference_images_enabled=reference_images_enabled,
            vision_model=os.environ.get("BRICK_IT_VISION_MODEL", "").strip(),
            vision_api_base=os.environ.get("BRICK_IT_VISION_API_BASE", "").strip(),
            reasoning_effort=reasoning_effort_env(),
            allow_unpriced_compatible=boolean_env("BRICK_IT_ALLOW_UNPRICED_COMPATIBLE", True),
            compatible_input_cny_per_million=optional_nonnegative_env("BRICK_IT_INPUT_CNY_PER_MILLION"),
            compatible_output_cny_per_million=optional_nonnegative_env("BRICK_IT_OUTPUT_CNY_PER_MILLION"),
            compatible_usd_per_cny=optional_exchange_rate_env("BRICK_IT_USD_PER_CNY"),
            parts_backend=parts_backend,
            parts_database_url=parts_database_url,
            auth_backend=auth_backend,
            auth_database_url=auth_database_url,
            db_sslmode=db_sslmode_env(),
            db_sslrootcert=db_sslrootcert_env(),
            db_connect_timeout=int(bounded_env("BRICK_IT_DB_CONNECT_TIMEOUT", 10, 1, 60)),
            db_statement_timeout_ms=int(bounded_env("BRICK_IT_DB_STATEMENT_TIMEOUT_MS", 15000, 1000, 120000)),
            secret_key=os.environ.get("BRICK_IT_SECRET_KEY", "").strip(),
            allowed_hosts=allowed_hosts_env(),
            demo_account_enabled=boolean_env("BRICK_IT_DEMO_ACCOUNT", True),
            public_base_url=os.environ.get("BRICK_IT_PUBLIC_BASE_URL", "").strip().rstrip("/"),
            smtp_host=os.environ.get("BRICK_IT_SMTP_HOST", "").strip(),
            smtp_port=int(bounded_env("BRICK_IT_SMTP_PORT", 587, 1, 65535)),
            smtp_user=os.environ.get("BRICK_IT_SMTP_USER", "").strip(),
            smtp_password=os.environ.get("BRICK_IT_SMTP_PASSWORD", "").strip(),
            smtp_from=os.environ.get("BRICK_IT_SMTP_FROM", "").strip(),
            smtp_tls=boolean_env("BRICK_IT_SMTP_TLS", True),
        )

    @property
    def provider(self) -> str:
        prefix = self.model.split("/", 1)[0]
        if prefix in PROVIDERS:
            return prefix
        if prefix == "moonshotai":
            return "moonshot"
        if prefix == "maas":
            return "openai"
        if self.model.startswith(("gpt-", "o1", "o3", "o4")):
            return "openai"
        if self.model.startswith("claude-"):
            return "anthropic"
        if self.model.startswith("gemini-"):
            return "gemini"
        if self.model and "/" not in self.model:
            lowered = self.model.lower()
            if lowered.startswith(("deepseek", "qwen", "glm")) or any(
                os.environ.get(key, "").strip()
                for key in ("OPENAI_API_BASE", "OPENAI_BASE_URL", "MAAS_API_BASE", "MAAS_API_KEY")
            ):
                return "openai"
        return ""

    def capabilities(self) -> dict:
        return self._compute_capabilities()

    def capabilities_with_keys(
        self,
        *,
        has_builder_key: bool | None = None,
        has_image_key: bool | None = None,
        has_vision_key: bool | None = None,
    ) -> dict:
        if has_builder_key is None and has_image_key is None and has_vision_key is None:
            return self.capabilities()
        return self._compute_capabilities(
            has_builder_key=has_builder_key,
            has_image_key=has_image_key,
            has_vision_key=has_vision_key,
        )

    def _compute_capabilities(
        self,
        *,
        has_builder_key: bool | None = None,
        has_image_key: bool | None = None,
        has_vision_key: bool | None = None,
    ) -> dict:
        reference = self.reference_capabilities(has_image_key=has_image_key)
        result = {"available": False, "reason": "", "referenceImages": reference}
        if self.provider:
            result["provider"] = self.provider
        if self.vision_model:
            result["visionModel"] = self.vision_model.removeprefix("openai/").removeprefix("maas/")
        builder_key_ok = (
            has_builder_key if has_builder_key is not None
            else (bool(self.provider) and any(os.environ.get(key, "").strip() for key in PROVIDERS[self.provider]))
        )
        vision_reason = self._vision_config_reason(builder_key_ok=builder_key_ok, has_vision_key=has_vision_key)
        if not self.model:
            result["reason"] = "尚未配置生成模型。请通过右上角的 AI 模型设置完成配置。"
        elif not self.provider:
            result["reason"] = "生成模型配置无效，请通过右上角的 AI 模型设置重新选择。"
        elif not builder_key_ok:
            result["reason"] = "尚未配置 API Key，请通过右上角的 AI 模型设置填写。"
        elif self.provider == "moonshot" and self._moonshot_config_reason():
            result["reason"] = self._moonshot_config_reason()
        elif vision_reason:
            result["reason"] = vision_reason
        elif find_spec("brickwright") is None or find_spec("bricklayer") is None:
            result["reason"] = "尚未安装 BrickWright。请运行 uv sync 安装后端依赖。"
        else:
            try:
                from brickwright.tools.rendering import render_available

                if render_available():
                    result.update(available=True, reason="照片生成、BrickLayer 校验与渲染反馈已就绪。")
                else:
                    result["reason"] = "尚未配置 LDraw 零件库。设置 LDRAW_LIBRARY_PATH 后可启用照片渲染与视觉反馈。"
            except Exception:
                result["reason"] = "BrickWright 渲染依赖无法加载，请检查安装和 LDRAW_LIBRARY_PATH。"
        result["limits"] = {"parts": PART_LIMITS, "costUsd": self.max_cost, "timeoutSeconds": self.timeout}
        if result["available"] and reference["enabled"] and not reference["available"]:
            result.update(available=False, reason=reference["reason"])
        return result

    def _vision_config_reason(self, *, builder_key_ok: bool, has_vision_key: bool | None = None) -> str:
        if not self.vision_model:
            return ""
        from .ai_settings import normalize_base_url

        if self.vision_api_base:
            try:
                normalized_vision_base = normalize_base_url(self.vision_api_base)
            except ValueError:
                return "请为视觉模型配置有效的服务地址（BRICK_IT_VISION_API_BASE）。"
        else:
            normalized_vision_base = ""

        if has_vision_key is not None:
            vision_key_ok = has_vision_key
        else:
            explicit_key = bool(os.environ.get("BRICK_IT_VISION_API_KEY", "").strip())
            builder_base_raw = (
                os.environ.get("OPENAI_BASE_URL", "").strip()
                or os.environ.get("OPENAI_API_BASE", "").strip()
                or os.environ.get("MAAS_API_BASE", "").strip()
            )
            try:
                normalized_builder_base = normalize_base_url(builder_base_raw) if builder_base_raw else ""
            except ValueError:
                normalized_builder_base = ""
            same_base = (not normalized_vision_base) or (normalized_vision_base == normalized_builder_base)
            vision_key_ok = explicit_key or (builder_key_ok and same_base)

        if not vision_key_ok:
            return "尚未配置视觉模型 API Key，请设置 BRICK_IT_VISION_API_KEY 或在 AI 模型设置中填写。"
        return ""

    def reference_capabilities(self, *, has_image_key: bool | None = None) -> dict:
        if not self.reference_images_enabled:
            return {
                "enabled": False,
                "available": False,
                "featureDisabled": True,
                "model": "",
                "reason": "",
                "views": ["front", "side", "rear", "perspective"],
            }
        enabled = bool(self.image_model)
        reason = ""
        if enabled:
            image_key_ok = (
                has_image_key if has_image_key is not None
                else bool(os.environ.get("BRICK_IT_IMAGE_API_KEY", "").strip())
            )
            if not image_key_ok:
                reason = "尚未配置多视角生图 API Key，请设置 BRICK_IT_IMAGE_API_KEY。"
            else:
                from .ai_settings import normalize_base_url
                try:
                    normalize_base_url(self.image_api_base)
                except ValueError:
                    reason = "请为多视角生图配置有效的 BRICK_IT_IMAGE_API_BASE。"
        return {"enabled": enabled, "available": enabled and not reason,
                "model": self.image_model, "reason": reason,
                "views": ["front", "side", "rear", "perspective"]}

    def _moonshot_config_reason(self) -> str:
        from .providers import MoonshotPricing, normalize_moonshot_api_base

        try:
            normalize_moonshot_api_base(self.moonshot_api_base)
        except ValueError:
            return "MOONSHOT_API_BASE 需要使用有效的服务商 API 地址。"
        if self.moonshot_usd_per_cny is None:
            return "请配置 MOONSHOT_USD_PER_CNY，将人民币模型费用换算成美元预算估算。"
        if MoonshotPricing.from_settings(self) is None:
            return "尚未验证此 Moonshot 模型或端点的费用；当前支持中国区 kimi-k3.1-pro。"
        return ""
