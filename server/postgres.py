"""Shared PostgreSQL / Huawei Cloud RDS connection, SSL and extension helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool

if TYPE_CHECKING:
    from .config import Settings


def build_connect_kwargs(
    database_url: str,
    *,
    settings: Settings | None = None,
    statement_timeout_ms: int | None = None,
    error_label: str = "PostgreSQL connection string",
) -> dict[str, Any]:
    """Build psycopg connect kwargs with Huawei Cloud RDS SSL and keepalive settings."""
    try:
        parsed = conninfo_to_dict(database_url)
    except psycopg.Error:
        raise ValueError(f"{error_label} is not a valid PostgreSQL connection string") from None

    connect_timeout = settings.db_connect_timeout if settings is not None else 10
    timeout_ms = (
        statement_timeout_ms
        if statement_timeout_ms is not None
        else (settings.db_statement_timeout_ms if settings is not None else 15000)
    )
    existing_options = str(parsed.get("options", "") or "").strip()
    options = f"{existing_options} -c statement_timeout={int(timeout_ms)}".strip()

    kwargs: dict[str, Any] = {
        "connect_timeout": int(connect_timeout),
        "options": options,
        # Prevent silent NAT / EIP idle disconnects from leaving stale sockets.
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
    }

    sslrootcert = settings.db_sslrootcert if settings is not None else ""
    sslmode = settings.db_sslmode if settings is not None else ""
    if sslrootcert:
        kwargs["sslrootcert"] = sslrootcert
        if not sslmode and not parsed.get("sslmode"):
            # verify-ca validates Huawei Cloud RDS CA chain cleanly even over a numeric public EIP.
            kwargs["sslmode"] = "verify-ca"
    if sslmode:
        kwargs["sslmode"] = sslmode

    return kwargs


def create_rds_pool(
    database_url: str,
    *,
    settings: Settings | None = None,
    min_size: int = 1,
    max_size: int = 4,
    error_label: str = "PostgreSQL connection string",
) -> ConnectionPool:
    """Create a resilient ConnectionPool suitable for Huawei Cloud RDS over VPC or public EIP."""
    kwargs = build_connect_kwargs(database_url, settings=settings, error_label=error_label)
    pool_timeout = max(5.0, float(kwargs["connect_timeout"]))
    return ConnectionPool(
        database_url,
        min_size=min_size,
        max_size=max_size,
        timeout=pool_timeout,
        max_idle=240.0,
        check=ConnectionPool.check_connection,
        open=False,
        kwargs=kwargs,
    )


def connect_rds(
    database_url: str,
    *,
    settings: Settings | None = None,
    statement_timeout_ms: int | None = None,
    error_label: str = "PostgreSQL connection string",
) -> psycopg.Connection:
    """Open a single psycopg connection honoring RDS SSL and timeout settings."""
    kwargs = build_connect_kwargs(
        database_url,
        settings=settings,
        statement_timeout_ms=statement_timeout_ms,
        error_label=error_label,
    )
    return psycopg.connect(database_url, **kwargs)


def ensure_pg_trgm(conn: psycopg.Connection) -> bool:
    """Ensure pg_trgm is installed, supporting least-privilege users and Huawei Cloud RDS.

    Returns True if pg_trgm was already installed before this call, False if newly created.
    """
    if conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone() is not None:
        return True
    try:
        with conn.transaction():
            conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        return False
    except psycopg.errors.InsufficientPrivilege:
        pass
    try:
        with conn.transaction():
            conn.execute("SELECT control_extension('create', 'pg_trgm')")
        return False
    except psycopg.Error:
        raise ValueError(
            "当前数据库账号无权启用 pg_trgm 插件。请使用华为云 RDS 管理员账号（root）连接目标库执行 "
            "CREATE EXTENSION IF NOT EXISTS pg_trgm; 或 SELECT control_extension('create', 'pg_trgm'); 后重试。"
        ) from None
