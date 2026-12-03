"""Diagnostic check for Huawei Cloud RDS for PostgreSQL (with SSL/ca.pem) and ModelArts MaaS.

Never prints passwords, database credentials, or API keys.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from server.ai_settings import normalize_base_url
from server.config import Settings
from server.postgres import connect_rds


def _safe_url_summary(raw_url: str) -> str:
    if not raw_url:
        return ""
    try:
        parsed = urlsplit(raw_url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        path = parsed.path or ""
        return f"{parsed.scheme}://{host}{port}{path}"
    except ValueError:
        return "<invalid-url>"


def check_rds(settings: Settings) -> dict[str, Any]:
    url = settings.parts_database_url or settings.resolved_auth_database_url
    info: dict[str, Any] = {
        "partsBackend": settings.parts_backend,
        "authBackend": settings.auth_backend,
        "sslmode": settings.db_sslmode or ("verify-ca (default with ca.pem)" if settings.db_sslrootcert else "default"),
        "sslrootcert": settings.db_sslrootcert or None,
        "sslrootcertExists": bool(settings.db_sslrootcert and Path(settings.db_sslrootcert).is_file()),
    }
    if not url:
        info.update(configured=False, ok=True, message="未配置 PostgreSQL 连接串，当前使用本地模式。")
        return info

    info["configured"] = True
    info["target"] = _safe_url_summary(url)
    if settings.db_sslrootcert and not Path(settings.db_sslrootcert).is_file():
        info.update(ok=False, message=f"未找到 SSL 根证书文件：{settings.db_sslrootcert}")
        return info

    try:
        with connect_rds(url, settings=settings, error_label="BRICK_IT_PARTS_DATABASE_URL") as conn:
            version = conn.execute("SHOW server_version").fetchone()[0]
            ssl_row = conn.execute(
                "SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
            ).fetchone()
            has_trgm = conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone() is not None
            schemas = {
                row[0]
                for row in conn.execute(
                    "SELECT schema_name FROM information_schema.schemata "
                    "WHERE schema_name IN ('brick_it_catalog', 'brick_it_auth')"
                ).fetchall()
            }
        info.update(
            ok=True,
            serverVersion=version,
            sslActive=bool(ssl_row and ssl_row[0]),
            sslProtocol=ssl_row[1] if ssl_row else None,
            sslCipher=ssl_row[2] if ssl_row else None,
            pgTrgmInstalled=has_trgm,
            schemas=sorted(schemas),
            message="RDS PostgreSQL 连接成功。",
        )
    except (ValueError, psycopg.Error) as exc:
        info.update(ok=False, errorType=type(exc).__name__, message="RDS PostgreSQL 连接失败，请检查 EIP 白名单、端口、SSL 证书与账号权限。")
    return info


def check_maas(settings: Settings, *, probe: bool = False) -> dict[str, Any]:
    raw_base = (
        os.environ.get("OPENAI_BASE_URL", "").strip()
        or os.environ.get("OPENAI_API_BASE", "").strip()
        or os.environ.get("MAAS_API_BASE", "").strip()
    )
    api_key = os.environ.get("OPENAI_API_KEY", "").strip() or os.environ.get("MAAS_API_KEY", "").strip()
    vision_base_raw = settings.vision_api_base or raw_base
    vision_key = os.environ.get("BRICK_IT_VISION_API_KEY", "").strip() or (api_key if vision_base_raw == raw_base else "")

    normalized_base = ""
    if raw_base:
        try:
            normalized_base = normalize_base_url(raw_base)
        except ValueError:
            normalized_base = "<invalid>"

    normalized_vision_base = ""
    if vision_base_raw:
        try:
            normalized_vision_base = normalize_base_url(vision_base_raw)
        except ValueError:
            normalized_vision_base = "<invalid>"

    info: dict[str, Any] = {
        "builderModel": settings.model or None,
        "builderBaseUrl": normalized_base or None,
        "hasBuilderKey": bool(api_key),
        "visionModel": settings.vision_model or None,
        "visionBaseUrl": normalized_vision_base or None,
        "hasVisionKey": bool(vision_key),
        "referenceImagesEnabled": settings.reference_images_enabled,
        "routeMode": "route-b-dual-model" if settings.vision_model else "single-model",
    }
    if not probe:
        info["ok"] = True
        return info
    if not normalized_base or normalized_base == "<invalid>" or not api_key:
        info.update(ok=False, message="缺少有效的 MaaS / OpenAI 兼容服务地址或 API Key，无法发起探测。")
        return info
    try:
        with httpx.Client(timeout=15, follow_redirects=False) as client:
            resp = client.get(
                normalized_base + "/models",
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            )
        info["modelsStatus"] = resp.status_code
        if resp.is_success:
            data = resp.json()
            entries = data.get("data") if isinstance(data, dict) else None
            info["modelsCount"] = len(entries) if isinstance(entries, list) else 0
            info.update(ok=True, message="模型服务探测成功。")
        elif resp.status_code in {401, 403}:
            info.update(ok=False, message="API Key 认证失败或无权限。")
        else:
            info.update(ok=True, message="该端点未开放 /models 列表（如 MaaS v2 或专属部署），可在前端切换“手动输入”填写模型名称。")
    except (httpx.HTTPError, ValueError) as exc:
        info.update(ok=False, errorType=type(exc).__name__, message="无法连接到模型服务，请检查网络或服务地址。")
    return info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查华为云 RDS PostgreSQL 与 ModelArts MaaS 兼容配置")
    parser.add_argument("--maas", action="store_true", help="同时向已配置的 MaaS/OpenAI 兼容端点发起 /models 连通性探测")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    report = {
        "rds": check_rds(settings),
        "maas": check_maas(settings, probe=args.maas),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["rds"]["ok"] and report["maas"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
