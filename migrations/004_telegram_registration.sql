-- Worker credentials are private database data, never returned to Telegram users.
CREATE TABLE telegram_customers (
 tenant_id text PRIMARY KEY,
 api_key text NOT NULL,
 api_key_hash text NOT NULL UNIQUE,
 created_at timestamptz NOT NULL DEFAULT now()
);
