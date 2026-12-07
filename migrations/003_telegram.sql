ALTER TABLE orders ADD COLUMN approval_expires_at timestamptz;
ALTER TABLE orders ADD COLUMN target_units bigint;
UPDATE orders o SET approval_expires_at=q.expires_at,target_units=q.target_units
FROM quotes q WHERE q.id=o.quote_id;
ALTER TABLE orders ALTER COLUMN approval_expires_at SET NOT NULL;
ALTER TABLE orders ALTER COLUMN target_units SET NOT NULL;
CREATE INDEX orders_approval_due ON orders(approval_expires_at) WHERE status='PENDING_APPROVAL';

CREATE TABLE telegram_bindings (
 bot_id bigint NOT NULL,user_id bigint NOT NULL,chat_id bigint NOT NULL,tenant_id text NOT NULL,
 active boolean NOT NULL DEFAULT true,reachable boolean NOT NULL DEFAULT true,
 next_poll_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(bot_id,user_id),UNIQUE(bot_id,tenant_id)
);
CREATE TABLE telegram_invites (
 token_hash text PRIMARY KEY,bot_id bigint NOT NULL,tenant_id text NOT NULL,expected_user_id bigint,
 expires_at timestamptz NOT NULL,consumed_by bigint,consumed_at timestamptz
);
CREATE TABLE telegram_updates (
 bot_id bigint NOT NULL,update_id bigint NOT NULL,user_id bigint NOT NULL,chat_id bigint NOT NULL,
 payload jsonb NOT NULL,status text NOT NULL DEFAULT 'PENDING',attempts int NOT NULL DEFAULT 0,
 available_at timestamptz NOT NULL DEFAULT now(),created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(bot_id,update_id)
);
CREATE INDEX telegram_updates_pending ON telegram_updates(bot_id,user_id,update_id) WHERE status='PENDING';
CREATE TABLE telegram_sessions (
 bot_id bigint NOT NULL,user_id bigint NOT NULL,version bigint NOT NULL DEFAULT 0,
 draft jsonb NOT NULL DEFAULT '{}',expires_at timestamptz NOT NULL,
 PRIMARY KEY(bot_id,user_id)
);
CREATE TABLE telegram_actions (
 operation_id text PRIMARY KEY,bot_id bigint NOT NULL,user_id bigint NOT NULL,tenant_id text NOT NULL,
 method text NOT NULL,path text NOT NULL,body jsonb,status text NOT NULL DEFAULT 'UNKNOWN',response jsonb,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE telegram_notifications (
 id text PRIMARY KEY,bot_id bigint NOT NULL,user_id bigint NOT NULL,chat_id bigint NOT NULL,
 payload jsonb NOT NULL,status text NOT NULL DEFAULT 'PENDING',message_id bigint,
 attempts int NOT NULL DEFAULT 0,available_at timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX telegram_notifications_due ON telegram_notifications(bot_id,available_at) WHERE status='PENDING';
CREATE TABLE telegram_callbacks (
 token_hash text PRIMARY KEY,bot_id bigint NOT NULL,user_id bigint NOT NULL,chat_id bigint NOT NULL,
 notification_id text NOT NULL REFERENCES telegram_notifications(id),version bigint NOT NULL,
 action text NOT NULL,expires_at timestamptz NOT NULL
);
CREATE TABLE telegram_tracking (
 bot_id bigint NOT NULL,user_id bigint NOT NULL,order_id text NOT NULL,last_fingerprint text,
 done boolean NOT NULL DEFAULT false,polled_at timestamptz,PRIMARY KEY(bot_id,user_id,order_id)
);
CREATE TABLE telegram_audit (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,bot_id bigint NOT NULL,user_id bigint,
 action text NOT NULL,target text,created_at timestamptz NOT NULL DEFAULT now()
);
