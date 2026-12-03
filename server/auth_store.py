"""Dual-backend (SQLite / PostgreSQL) store for users, sessions, reset tokens and encrypted AI settings."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import tempfile
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from cryptography.fernet import Fernet, InvalidToken
from psycopg_pool import ConnectionPool

from .config import ROOT, Settings
from .postgres import create_rds_pool

LOGGER = logging.getLogger("brick_it.auth_store")

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32

PERSISTENT_SESSION_TTL = timedelta(days=30)
EPHEMERAL_SESSION_TTL = timedelta(hours=24)
RESET_TOKEN_TTL = timedelta(minutes=30)

DEMO_USER_NAME = "builder"
DEMO_USER_EMAIL = "builder@brick.it"
DEMO_USER_PASSWORD = "brickstudio2026"

PG_MIGRATION_PATH = ROOT / "server" / "migrations" / "003_auth.sql"

SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL,
    email_key TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_sha256 BLOB PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    persistent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions (expires_at);

CREATE TABLE IF NOT EXISTS password_reset_tokens (
    token_sha256 BLOB PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_reset_user_id ON password_reset_tokens (user_id);

CREATE TABLE IF NOT EXISTS user_ai_settings (
    user_id TEXT PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    builder_base_url TEXT NOT NULL DEFAULT '',
    builder_model TEXT NOT NULL DEFAULT '',
    builder_api_key_enc TEXT NOT NULL DEFAULT '',
    vision_base_url TEXT NOT NULL DEFAULT '',
    vision_model TEXT NOT NULL DEFAULT '',
    vision_api_key_enc TEXT NOT NULL DEFAULT '',
    image_base_url TEXT NOT NULL DEFAULT '',
    image_model TEXT NOT NULL DEFAULT '',
    image_api_key_enc TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


class AuthStoreError(Exception):
    """Base storage failure for authentication records."""


class DuplicateEmailError(AuthStoreError):
    """Raised when registering an email that already exists."""


class DuplicateNameError(AuthStoreError):
    """Raised when registering a creator name that already exists."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_iso(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return (
        f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}$"
        f"{base64.urlsafe_b64encode(salt).decode('ascii')}$"
        f"{base64.urlsafe_b64encode(derived).decode('ascii')}"
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_b64, dk_b64 = encoded.split("$", 5)
        if scheme != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(dk_b64.encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


DUMMY_PASSWORD_HASH = hash_password("brickit-constant-time-dummy-password")


def token_digest(raw_token: str) -> bytes:
    return hashlib.sha256(raw_token.encode("utf-8")).digest()


def _public_user(row: tuple) -> dict:
    user_id, name, email, created_at = row
    return {
        "id": user_id,
        "name": name,
        "email": email,
        "createdAt": _iso(_parse_iso(created_at)),
    }


def _empty_ai_settings() -> dict:
    return {
        "builderBaseUrl": "",
        "builderModel": "",
        "builderApiKey": "",
        "visionBaseUrl": "",
        "visionModel": "",
        "visionApiKey": "",
        "imageBaseUrl": "",
        "imageModel": "",
        "imageApiKey": "",
    }


def _resolve_profile_kind(*, image: bool = False, kind: str | None = None) -> str:
    resolved = kind if kind is not None else ("image" if image else "builder")
    if resolved not in {"builder", "vision", "image"}:
        raise ValueError(f"Unsupported AI profile kind: {resolved}")
    return resolved


class KeyBox:
    """Symmetric authenticated encryption for per-user API keys stored at rest."""

    def __init__(self, secret: str):
        digest = hashlib.sha256(secret.encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    @classmethod
    def from_settings(cls, settings: Settings) -> "KeyBox":
        if settings.secret_key:
            return cls(settings.secret_key)
        settings.records_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        key_path = settings.records_dir / ".secret_key"
        if key_path.is_file():
            stored = key_path.read_text(encoding="utf-8").strip()
            if stored:
                return cls(stored)
        generated = secrets.token_urlsafe(32)
        fd, temp = tempfile.mkstemp(prefix=".secret-key-", dir=settings.records_dir)
        temp_path = Path(temp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(generated + "\n")
            temp_path.chmod(0o600)
            try:
                # Prefer an existing key if another worker raced to create it.
                os.link(temp_path, key_path)
            except FileExistsError:
                stored = key_path.read_text(encoding="utf-8").strip()
                if stored:
                    return cls(stored)
                temp_path.replace(key_path)
            except OSError:
                temp_path.replace(key_path)
        finally:
            temp_path.unlink(missing_ok=True)
        return cls(generated)

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise AuthStoreError("无法解密已保存的个人密钥，请检查 BRICK_IT_SECRET_KEY 配置或重新保存密钥。") from exc


class BaseAuthStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.key_box = KeyBox.from_settings(settings)

    def open(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def ensure_demo_user(self) -> None:
        try:
            self.create_user(DEMO_USER_NAME, DEMO_USER_EMAIL, DEMO_USER_PASSWORD)
        except (DuplicateEmailError, DuplicateNameError):
            pass

    def create_user(self, name: str, email: str, password: str) -> dict:
        raise NotImplementedError

    def authenticate(self, account: str, password: str) -> dict | None:
        raise NotImplementedError

    def create_session(self, user_id: str, *, persistent: bool) -> tuple[str, datetime]:
        raise NotImplementedError

    def get_session_user(self, raw_token: str) -> dict | None:
        raise NotImplementedError

    def delete_session(self, raw_token: str) -> None:
        raise NotImplementedError

    def delete_user_sessions(self, user_id: str) -> None:
        raise NotImplementedError

    def create_reset_token(self, email: str) -> tuple[str, dict] | None:
        raise NotImplementedError

    def consume_reset_token(self, raw_token: str, new_password: str) -> dict | None:
        raise NotImplementedError

    def get_user_ai_settings(self, user_id: str) -> dict:
        raise NotImplementedError

    def save_user_ai_settings(
        self,
        user_id: str,
        *,
        image: bool = False,
        kind: str | None = None,
        base_url: str,
        model: str,
        api_key: str,
    ) -> dict:
        raise NotImplementedError

    def clear_user_ai_settings(self, user_id: str, *, kind: str) -> dict:
        raise NotImplementedError


class SqliteAuthStore(BaseAuthStore):
    def __init__(self, settings: Settings, db_path: Path | None = None):
        super().__init__(settings)
        self.db_path = db_path or (settings.records_dir / "auth.sqlite3")
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SQLITE_SCHEMA_SQL)
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(user_ai_settings)").fetchall()
            }
            for col in ("vision_base_url", "vision_model", "vision_api_key_enc"):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE user_ai_settings ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            conn.commit()
            try:
                self.db_path.chmod(0o600)
            except OSError:
                pass
            self._conn = conn
            if self.settings.demo_account_enabled:
                self.ensure_demo_user()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def create_user(self, name: str, email: str, password: str) -> dict:
        clean_name = name.strip()
        clean_email = email.strip()
        name_key = clean_name.lower()
        email_key = clean_email.lower()
        user_id = uuid.uuid4().hex
        stamp = _iso(_utc_now())
        pw_hash = hash_password(password)
        with self._lock:
            conn = self._require_conn()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO users (id, name, name_key, email, email_key, password_hash, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (user_id, clean_name, name_key, clean_email, email_key, pw_hash, stamp, stamp),
                    )
            except sqlite3.IntegrityError as exc:
                msg = str(exc).lower()
                if "email_key" in msg:
                    raise DuplicateEmailError("该邮箱已注册通行证，请直接登录。") from None
                if "name_key" in msg:
                    raise DuplicateNameError("该创作者称呼已被使用，请换一个称呼。") from None
                raise AuthStoreError("创建账号失败，请稍后重试。") from exc
        return {"id": user_id, "name": clean_name, "email": clean_email, "createdAt": stamp}

    def authenticate(self, account: str, password: str) -> dict | None:
        key = account.strip().lower()
        if not key or not password:
            verify_password(password or "x", DUMMY_PASSWORD_HASH)
            return None
        column = "email_key" if "@" in key else "name_key"
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                f"SELECT id, name, email, created_at, password_hash FROM users WHERE {column} = ?",
                (key,),
            ).fetchone()
        if row is None:
            verify_password(password, DUMMY_PASSWORD_HASH)
            return None
        if not verify_password(password, row[4]):
            return None
        return _public_user(row[:4])

    def create_session(self, user_id: str, *, persistent: bool) -> tuple[str, datetime]:
        raw_token = secrets.token_urlsafe(32)
        now_dt = _utc_now()
        expires = now_dt + (PERSISTENT_SESSION_TTL if persistent else EPHEMERAL_SESSION_TTL)
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_iso(now_dt),))
                conn.execute(
                    "INSERT INTO sessions (token_sha256, user_id, persistent, created_at, expires_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (token_digest(raw_token), user_id, 1 if persistent else 0, _iso(now_dt), _iso(expires), _iso(now_dt)),
                )
        return raw_token, expires

    def get_session_user(self, raw_token: str) -> dict | None:
        if not raw_token:
            return None
        digest = token_digest(raw_token)
        now_dt = _utc_now()
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT u.id, u.name, u.email, u.created_at, s.expires_at "
                "FROM sessions AS s JOIN users AS u ON u.id = s.user_id "
                "WHERE s.token_sha256 = ?",
                (digest,),
            ).fetchone()
            if row is None:
                return None
            if _parse_iso(row[4]) <= now_dt:
                with conn:
                    conn.execute("DELETE FROM sessions WHERE token_sha256 = ?", (digest,))
                return None
        return _public_user(row[:4])

    def delete_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute("DELETE FROM sessions WHERE token_sha256 = ?", (token_digest(raw_token),))

    def delete_user_sessions(self, user_id: str) -> None:
        with self._lock:
            conn = self._require_conn()
            with conn:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def create_reset_token(self, email: str) -> tuple[str, dict] | None:
        email_key = email.strip().lower()
        now_dt = _utc_now()
        expires = now_dt + RESET_TOKEN_TTL
        raw_token = secrets.token_urlsafe(32)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT id, name, email, created_at FROM users WHERE email_key = ?",
                (email_key,),
            ).fetchone()
            if row is None:
                return None
            user = _public_user(row)
            with conn:
                conn.execute(
                    "DELETE FROM password_reset_tokens WHERE user_id = ? AND used_at IS NULL",
                    (user["id"],),
                )
                conn.execute(
                    "INSERT INTO password_reset_tokens (token_sha256, user_id, created_at, expires_at, used_at) "
                    "VALUES (?, ?, ?, ?, NULL)",
                    (token_digest(raw_token), user["id"], _iso(now_dt), _iso(expires)),
                )
        return raw_token, user

    def consume_reset_token(self, raw_token: str, new_password: str) -> dict | None:
        if not raw_token:
            return None
        digest = token_digest(raw_token)
        now_dt = _utc_now()
        now_iso = _iso(now_dt)
        pw_hash = hash_password(new_password)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT t.user_id, t.expires_at, t.used_at, u.name, u.email, u.created_at "
                "FROM password_reset_tokens AS t JOIN users AS u ON u.id = t.user_id "
                "WHERE t.token_sha256 = ?",
                (digest,),
            ).fetchone()
            if row is None or row[2] is not None or _parse_iso(row[1]) <= now_dt:
                return None
            user_id = row[0]
            with conn:
                conn.execute(
                    "UPDATE password_reset_tokens SET used_at = ? WHERE token_sha256 = ? AND used_at IS NULL",
                    (now_iso, digest),
                )
                conn.execute(
                    "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                    (pw_hash, now_iso, user_id),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return _public_user((user_id, row[3], row[4], row[5]))

    def get_user_ai_settings(self, user_id: str) -> dict:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT builder_base_url, builder_model, builder_api_key_enc, "
                "vision_base_url, vision_model, vision_api_key_enc, "
                "image_base_url, image_model, image_api_key_enc "
                "FROM user_ai_settings WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return _empty_ai_settings()
        return {
            "builderBaseUrl": row[0],
            "builderModel": row[1],
            "builderApiKey": self.key_box.decrypt(row[2]),
            "visionBaseUrl": row[3],
            "visionModel": row[4],
            "visionApiKey": self.key_box.decrypt(row[5]),
            "imageBaseUrl": row[6],
            "imageModel": row[7],
            "imageApiKey": self.key_box.decrypt(row[8]),
        }

    def save_user_ai_settings(
        self,
        user_id: str,
        *,
        image: bool = False,
        kind: str | None = None,
        base_url: str,
        model: str,
        api_key: str,
    ) -> dict:
        profile = _resolve_profile_kind(image=image, kind=kind)
        stamp = _iso(_utc_now())
        with self._lock:
            conn = self._require_conn()
            existing = conn.execute(
                "SELECT builder_base_url, builder_model, builder_api_key_enc, "
                "vision_base_url, vision_model, vision_api_key_enc, "
                "image_base_url, image_model, image_api_key_enc "
                "FROM user_ai_settings WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc = (
                existing or ("", "", "", "", "", "", "", "", "")
            )
            if profile == "image":
                i_url = base_url
                i_model = model
                if api_key:
                    i_enc = self.key_box.encrypt(api_key)
            elif profile == "vision":
                v_url = base_url
                v_model = model
                if api_key:
                    v_enc = self.key_box.encrypt(api_key)
            else:
                b_url = base_url
                b_model = model
                if api_key:
                    b_enc = self.key_box.encrypt(api_key)
            with conn:
                conn.execute(
                    "INSERT INTO user_ai_settings "
                    "(user_id, builder_base_url, builder_model, builder_api_key_enc, "
                    "vision_base_url, vision_model, vision_api_key_enc, "
                    "image_base_url, image_model, image_api_key_enc, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "builder_base_url = excluded.builder_base_url, "
                    "builder_model = excluded.builder_model, "
                    "builder_api_key_enc = excluded.builder_api_key_enc, "
                    "vision_base_url = excluded.vision_base_url, "
                    "vision_model = excluded.vision_model, "
                    "vision_api_key_enc = excluded.vision_api_key_enc, "
                    "image_base_url = excluded.image_base_url, "
                    "image_model = excluded.image_model, "
                    "image_api_key_enc = excluded.image_api_key_enc, "
                    "updated_at = excluded.updated_at",
                    (user_id, b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc, stamp),
                )
        return {
            "builderBaseUrl": b_url,
            "builderModel": b_model,
            "builderApiKey": self.key_box.decrypt(b_enc),
            "visionBaseUrl": v_url,
            "visionModel": v_model,
            "visionApiKey": self.key_box.decrypt(v_enc),
            "imageBaseUrl": i_url,
            "imageModel": i_model,
            "imageApiKey": self.key_box.decrypt(i_enc),
        }

    def clear_user_ai_settings(self, user_id: str, *, kind: str) -> dict:
        profile = _resolve_profile_kind(kind=kind)
        stamp = _iso(_utc_now())
        with self._lock:
            conn = self._require_conn()
            existing = conn.execute(
                "SELECT builder_base_url, builder_model, builder_api_key_enc, "
                "vision_base_url, vision_model, vision_api_key_enc, "
                "image_base_url, image_model, image_api_key_enc "
                "FROM user_ai_settings WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if existing is None:
                return _empty_ai_settings()
            b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc = existing
            if profile == "vision":
                v_url, v_model, v_enc = "", "", ""
            elif profile == "image":
                i_url, i_model, i_enc = "", "", ""
            else:
                b_url, b_model, b_enc = "", "", ""
            with conn:
                conn.execute(
                    "UPDATE user_ai_settings SET "
                    "builder_base_url = ?, builder_model = ?, builder_api_key_enc = ?, "
                    "vision_base_url = ?, vision_model = ?, vision_api_key_enc = ?, "
                    "image_base_url = ?, image_model = ?, image_api_key_enc = ?, "
                    "updated_at = ? WHERE user_id = ?",
                    (b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc, stamp, user_id),
                )
        return {
            "builderBaseUrl": b_url,
            "builderModel": b_model,
            "builderApiKey": self.key_box.decrypt(b_enc),
            "visionBaseUrl": v_url,
            "visionModel": v_model,
            "visionApiKey": self.key_box.decrypt(v_enc),
            "imageBaseUrl": i_url,
            "imageModel": i_model,
            "imageApiKey": self.key_box.decrypt(i_enc),
        }


class PostgresAuthStore(BaseAuthStore):
    def __init__(
        self,
        settings: Settings,
        database_url: str | None = None,
        *,
        shared_pool: ConnectionPool | None = None,
    ):
        super().__init__(settings)
        if shared_pool is not None:
            self.pool = shared_pool
            self._owns_pool = False
        else:
            url = database_url or settings.resolved_auth_database_url
            self.pool = create_rds_pool(
                url,
                settings=settings,
                min_size=1,
                max_size=4,
                error_label="BRICK_IT_AUTH_DATABASE_URL",
            )
            self._owns_pool = True
        self._opened = False

    def _schema_ready(self, conn: psycopg.Connection) -> bool:
        rows = conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'brick_it_auth' "
            "AND table_name IN ('users', 'sessions', 'password_reset_tokens', 'user_ai_settings')"
        ).fetchall()
        tables = {table for table, _ in rows}
        ai_cols = {col for table, col in rows if table == "user_ai_settings"}
        return (
            tables >= {"users", "sessions", "password_reset_tokens", "user_ai_settings"}
            and ai_cols >= {"vision_base_url", "vision_model", "vision_api_key_enc"}
        )

    def open(self) -> None:
        if self._opened:
            return
        if self._owns_pool:
            self.pool.open()
        self._opened = True
        with self.pool.connection() as conn:
            if not self._schema_ready(conn):
                sql = PG_MIGRATION_PATH.read_text(encoding="utf-8")
                with conn.cursor() as cur:
                    cur.execute(sql)
                conn.commit()
        if self.settings.demo_account_enabled:
            self.ensure_demo_user()

    def close(self) -> None:
        if self._opened:
            if self._owns_pool:
                self.pool.close()
            self._opened = False

    def create_user(self, name: str, email: str, password: str) -> dict:
        clean_name = name.strip()
        clean_email = email.strip()
        name_key = clean_name.lower()
        email_key = clean_email.lower()
        user_id = uuid.uuid4().hex
        now_dt = _utc_now()
        pw_hash = hash_password(password)
        try:
            with self.pool.connection() as conn:
                conn.execute(
                    "INSERT INTO brick_it_auth.users "
                    "(id, name, name_key, email, email_key, password_hash, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (user_id, clean_name, name_key, clean_email, email_key, pw_hash, now_dt, now_dt),
                )
                conn.commit()
        except psycopg.errors.UniqueViolation as exc:
            constraint = (exc.diag.constraint_name or "").lower() if exc.diag else str(exc).lower()
            if "email" in constraint:
                raise DuplicateEmailError("该邮箱已注册通行证，请直接登录。") from None
            if "name" in constraint:
                raise DuplicateNameError("该创作者称呼已被使用，请换一个称呼。") from None
            raise AuthStoreError("创建账号失败，请稍后重试。") from exc
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL create_user failed (%s)", type(exc).__name__)
            raise AuthStoreError("认证数据库暂时不可用，请稍后重试。") from None
        return {"id": user_id, "name": clean_name, "email": clean_email, "createdAt": _iso(now_dt)}

    def authenticate(self, account: str, password: str) -> dict | None:
        key = account.strip().lower()
        if not key or not password:
            verify_password(password or "x", DUMMY_PASSWORD_HASH)
            return None
        column = "email_key" if "@" in key else "name_key"
        try:
            with self.pool.connection() as conn:
                row = conn.execute(
                    f"SELECT id, name, email, created_at, password_hash FROM brick_it_auth.users WHERE {column} = %s",
                    (key,),
                ).fetchone()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL authenticate failed (%s)", type(exc).__name__)
            raise AuthStoreError("认证数据库暂时不可用，请稍后重试。") from None
        if row is None:
            verify_password(password, DUMMY_PASSWORD_HASH)
            return None
        if not verify_password(password, row[4]):
            return None
        return _public_user(row[:4])

    def create_session(self, user_id: str, *, persistent: bool) -> tuple[str, datetime]:
        raw_token = secrets.token_urlsafe(32)
        now_dt = _utc_now()
        expires = now_dt + (PERSISTENT_SESSION_TTL if persistent else EPHEMERAL_SESSION_TTL)
        try:
            with self.pool.connection() as conn:
                conn.execute("DELETE FROM brick_it_auth.sessions WHERE expires_at <= %s", (now_dt,))
                conn.execute(
                    "INSERT INTO brick_it_auth.sessions "
                    "(token_sha256, user_id, persistent, created_at, expires_at, last_seen_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (token_digest(raw_token), user_id, persistent, now_dt, expires, now_dt),
                )
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL create_session failed (%s)", type(exc).__name__)
            raise AuthStoreError("认证数据库暂时不可用，请稍后重试。") from None
        return raw_token, expires

    def get_session_user(self, raw_token: str) -> dict | None:
        if not raw_token:
            return None
        digest = token_digest(raw_token)
        now_dt = _utc_now()
        try:
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT u.id, u.name, u.email, u.created_at, s.expires_at "
                    "FROM brick_it_auth.sessions AS s "
                    "JOIN brick_it_auth.users AS u ON u.id = s.user_id "
                    "WHERE s.token_sha256 = %s",
                    (digest,),
                ).fetchone()
                if row is None:
                    return None
                if _parse_iso(row[4]) <= now_dt:
                    conn.execute("DELETE FROM brick_it_auth.sessions WHERE token_sha256 = %s", (digest,))
                    conn.commit()
                    return None
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL get_session_user failed (%s)", type(exc).__name__)
            return None
        return _public_user(row[:4])

    def delete_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        try:
            with self.pool.connection() as conn:
                conn.execute("DELETE FROM brick_it_auth.sessions WHERE token_sha256 = %s", (token_digest(raw_token),))
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL delete_session failed (%s)", type(exc).__name__)

    def delete_user_sessions(self, user_id: str) -> None:
        try:
            with self.pool.connection() as conn:
                conn.execute("DELETE FROM brick_it_auth.sessions WHERE user_id = %s", (user_id,))
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL delete_user_sessions failed (%s)", type(exc).__name__)

    def create_reset_token(self, email: str) -> tuple[str, dict] | None:
        email_key = email.strip().lower()
        now_dt = _utc_now()
        expires = now_dt + RESET_TOKEN_TTL
        raw_token = secrets.token_urlsafe(32)
        try:
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT id, name, email, created_at FROM brick_it_auth.users WHERE email_key = %s",
                    (email_key,),
                ).fetchone()
                if row is None:
                    return None
                user = _public_user(row)
                conn.execute(
                    "DELETE FROM brick_it_auth.password_reset_tokens WHERE user_id = %s AND used_at IS NULL",
                    (user["id"],),
                )
                conn.execute(
                    "INSERT INTO brick_it_auth.password_reset_tokens "
                    "(token_sha256, user_id, created_at, expires_at, used_at) "
                    "VALUES (%s, %s, %s, %s, NULL)",
                    (token_digest(raw_token), user["id"], now_dt, expires),
                )
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL create_reset_token failed (%s)", type(exc).__name__)
            raise AuthStoreError("认证数据库暂时不可用，请稍后重试。") from None
        return raw_token, user

    def consume_reset_token(self, raw_token: str, new_password: str) -> dict | None:
        if not raw_token:
            return None
        digest = token_digest(raw_token)
        now_dt = _utc_now()
        pw_hash = hash_password(new_password)
        try:
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT t.user_id, t.expires_at, t.used_at, u.name, u.email, u.created_at "
                    "FROM brick_it_auth.password_reset_tokens AS t "
                    "JOIN brick_it_auth.users AS u ON u.id = t.user_id "
                    "WHERE t.token_sha256 = %s FOR UPDATE",
                    (digest,),
                ).fetchone()
                if row is None or row[2] is not None or _parse_iso(row[1]) <= now_dt:
                    conn.rollback()
                    return None
                user_id = row[0]
                conn.execute(
                    "UPDATE brick_it_auth.password_reset_tokens SET used_at = %s WHERE token_sha256 = %s",
                    (now_dt, digest),
                )
                conn.execute(
                    "UPDATE brick_it_auth.users SET password_hash = %s, updated_at = %s WHERE id = %s",
                    (pw_hash, now_dt, user_id),
                )
                conn.execute("DELETE FROM brick_it_auth.sessions WHERE user_id = %s", (user_id,))
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL consume_reset_token failed (%s)", type(exc).__name__)
            raise AuthStoreError("认证数据库暂时不可用，请稍后重试。") from None
        return _public_user((user_id, row[3], row[4], row[5]))

    def get_user_ai_settings(self, user_id: str) -> dict:
        try:
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT builder_base_url, builder_model, builder_api_key_enc, "
                    "vision_base_url, vision_model, vision_api_key_enc, "
                    "image_base_url, image_model, image_api_key_enc "
                    "FROM brick_it_auth.user_ai_settings WHERE user_id = %s",
                    (user_id,),
                ).fetchone()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL get_user_ai_settings failed (%s)", type(exc).__name__)
            raise AuthStoreError("无法读取个人 AI 设置，请稍后重试。") from None
        if row is None:
            return _empty_ai_settings()
        return {
            "builderBaseUrl": row[0],
            "builderModel": row[1],
            "builderApiKey": self.key_box.decrypt(row[2]),
            "visionBaseUrl": row[3],
            "visionModel": row[4],
            "visionApiKey": self.key_box.decrypt(row[5]),
            "imageBaseUrl": row[6],
            "imageModel": row[7],
            "imageApiKey": self.key_box.decrypt(row[8]),
        }

    def save_user_ai_settings(
        self,
        user_id: str,
        *,
        image: bool = False,
        kind: str | None = None,
        base_url: str,
        model: str,
        api_key: str,
    ) -> dict:
        profile = _resolve_profile_kind(image=image, kind=kind)
        now_dt = _utc_now()
        try:
            with self.pool.connection() as conn:
                existing = conn.execute(
                    "SELECT builder_base_url, builder_model, builder_api_key_enc, "
                    "vision_base_url, vision_model, vision_api_key_enc, "
                    "image_base_url, image_model, image_api_key_enc "
                    "FROM brick_it_auth.user_ai_settings WHERE user_id = %s FOR UPDATE",
                    (user_id,),
                ).fetchone()
                b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc = (
                    existing or ("", "", "", "", "", "", "", "", "")
                )
                if profile == "image":
                    i_url = base_url
                    i_model = model
                    if api_key:
                        i_enc = self.key_box.encrypt(api_key)
                elif profile == "vision":
                    v_url = base_url
                    v_model = model
                    if api_key:
                        v_enc = self.key_box.encrypt(api_key)
                else:
                    b_url = base_url
                    b_model = model
                    if api_key:
                        b_enc = self.key_box.encrypt(api_key)
                conn.execute(
                    "INSERT INTO brick_it_auth.user_ai_settings "
                    "(user_id, builder_base_url, builder_model, builder_api_key_enc, "
                    "vision_base_url, vision_model, vision_api_key_enc, "
                    "image_base_url, image_model, image_api_key_enc, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "builder_base_url = EXCLUDED.builder_base_url, "
                    "builder_model = EXCLUDED.builder_model, "
                    "builder_api_key_enc = EXCLUDED.builder_api_key_enc, "
                    "vision_base_url = EXCLUDED.vision_base_url, "
                    "vision_model = EXCLUDED.vision_model, "
                    "vision_api_key_enc = EXCLUDED.vision_api_key_enc, "
                    "image_base_url = EXCLUDED.image_base_url, "
                    "image_model = EXCLUDED.image_model, "
                    "image_api_key_enc = EXCLUDED.image_api_key_enc, "
                    "updated_at = EXCLUDED.updated_at",
                    (user_id, b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc, now_dt),
                )
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL save_user_ai_settings failed (%s)", type(exc).__name__)
            raise AuthStoreError("无法保存个人 AI 设置，请稍后重试。") from None
        return {
            "builderBaseUrl": b_url,
            "builderModel": b_model,
            "builderApiKey": self.key_box.decrypt(b_enc),
            "visionBaseUrl": v_url,
            "visionModel": v_model,
            "visionApiKey": self.key_box.decrypt(v_enc),
            "imageBaseUrl": i_url,
            "imageModel": i_model,
            "imageApiKey": self.key_box.decrypt(i_enc),
        }

    def clear_user_ai_settings(self, user_id: str, *, kind: str) -> dict:
        profile = _resolve_profile_kind(kind=kind)
        now_dt = _utc_now()
        try:
            with self.pool.connection() as conn:
                existing = conn.execute(
                    "SELECT builder_base_url, builder_model, builder_api_key_enc, "
                    "vision_base_url, vision_model, vision_api_key_enc, "
                    "image_base_url, image_model, image_api_key_enc "
                    "FROM brick_it_auth.user_ai_settings WHERE user_id = %s FOR UPDATE",
                    (user_id,),
                ).fetchone()
                if existing is None:
                    return _empty_ai_settings()
                b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc = existing
                if profile == "vision":
                    v_url, v_model, v_enc = "", "", ""
                elif profile == "image":
                    i_url, i_model, i_enc = "", "", ""
                else:
                    b_url, b_model, b_enc = "", "", ""
                conn.execute(
                    "UPDATE brick_it_auth.user_ai_settings SET "
                    "builder_base_url = %s, builder_model = %s, builder_api_key_enc = %s, "
                    "vision_base_url = %s, vision_model = %s, vision_api_key_enc = %s, "
                    "image_base_url = %s, image_model = %s, image_api_key_enc = %s, "
                    "updated_at = %s WHERE user_id = %s",
                    (b_url, b_model, b_enc, v_url, v_model, v_enc, i_url, i_model, i_enc, now_dt, user_id),
                )
                conn.commit()
        except psycopg.Error as exc:
            LOGGER.warning("PostgreSQL clear_user_ai_settings failed (%s)", type(exc).__name__)
            raise AuthStoreError("无法清空个人 AI 设置，请稍后重试。") from None
        return {
            "builderBaseUrl": b_url,
            "builderModel": b_model,
            "builderApiKey": self.key_box.decrypt(b_enc),
            "visionBaseUrl": v_url,
            "visionModel": v_model,
            "visionApiKey": self.key_box.decrypt(v_enc),
            "imageBaseUrl": i_url,
            "imageModel": i_model,
            "imageApiKey": self.key_box.decrypt(i_enc),
        }


def create_auth_store(
    settings: Settings,
    *,
    shared_pool: ConnectionPool | None = None,
) -> BaseAuthStore:
    if settings.auth_backend == "postgres":
        return PostgresAuthStore(settings, shared_pool=shared_pool)
    return SqliteAuthStore(settings)
