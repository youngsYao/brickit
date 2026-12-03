CREATE SCHEMA IF NOT EXISTS brick_it_auth;

CREATE TABLE IF NOT EXISTS brick_it_auth.users (
    id text PRIMARY KEY,
    name text NOT NULL,
    name_key text NOT NULL UNIQUE,
    email text NOT NULL,
    email_key text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS brick_it_auth.sessions (
    token_sha256 bytea PRIMARY KEY CHECK (octet_length(token_sha256) = 32),
    user_id text NOT NULL REFERENCES brick_it_auth.users (id) ON DELETE CASCADE,
    persistent boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON brick_it_auth.sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON brick_it_auth.sessions (expires_at);

CREATE TABLE IF NOT EXISTS brick_it_auth.password_reset_tokens (
    token_sha256 bytea PRIMARY KEY CHECK (octet_length(token_sha256) = 32),
    user_id text NOT NULL REFERENCES brick_it_auth.users (id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at timestamptz
);

CREATE INDEX IF NOT EXISTS idx_reset_user_id ON brick_it_auth.password_reset_tokens (user_id);

CREATE TABLE IF NOT EXISTS brick_it_auth.user_ai_settings (
    user_id text PRIMARY KEY REFERENCES brick_it_auth.users (id) ON DELETE CASCADE,
    builder_base_url text NOT NULL DEFAULT '',
    builder_model text NOT NULL DEFAULT '',
    builder_api_key_enc text NOT NULL DEFAULT '',
    vision_base_url text NOT NULL DEFAULT '',
    vision_model text NOT NULL DEFAULT '',
    vision_api_key_enc text NOT NULL DEFAULT '',
    image_base_url text NOT NULL DEFAULT '',
    image_model text NOT NULL DEFAULT '',
    image_api_key_enc text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE brick_it_auth.user_ai_settings ADD COLUMN IF NOT EXISTS vision_base_url text NOT NULL DEFAULT '';
ALTER TABLE brick_it_auth.user_ai_settings ADD COLUMN IF NOT EXISTS vision_model text NOT NULL DEFAULT '';
ALTER TABLE brick_it_auth.user_ai_settings ADD COLUMN IF NOT EXISTS vision_api_key_enc text NOT NULL DEFAULT '';
