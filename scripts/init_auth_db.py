"""Initialize the PostgreSQL brick_it_auth schema using server/migrations/003_auth.sql."""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg

from server.config import ROOT, Settings
from server.postgres import connect_rds

MIGRATION_PATH = ROOT / "server" / "migrations" / "003_auth.sql"


def apply_auth_migration(database_url: str, *, settings: Settings | None = None) -> None:
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    with connect_rds(
        database_url,
        settings=settings,
        statement_timeout_ms=60000,
        error_label="BRICK_IT_AUTH_DATABASE_URL",
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()


def main() -> int:
    settings = Settings.from_env()
    database_url = settings.resolved_auth_database_url
    if not database_url:
        print("Set BRICK_IT_AUTH_DATABASE_URL or BRICK_IT_PARTS_DATABASE_URL before running init_auth_db.", file=sys.stderr)
        return 1
    apply_auth_migration(database_url, settings=settings)
    print("Initialized brick_it_auth schema successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
