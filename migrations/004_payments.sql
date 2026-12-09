ALTER TABLE orders DROP CONSTRAINT orders_status_check;
ALTER TABLE orders ADD CONSTRAINT orders_status_check CHECK(status IN
 ('PENDING_APPROVAL','WAITING_PAYMENT','PAYMENT_REVIEW','RESERVED','DELEGATING','ACTIVE','RECLAIMING','RECONCILING','COMPLETED','CANCELLED','FAILED','EXPIRED'));
DROP INDEX active_delegation;
CREATE UNIQUE INDEX active_delegation ON orders(pool_id,receiver,resource_type)
 WHERE pool_id IS NOT NULL AND status IN ('WAITING_PAYMENT','RESERVED','DELEGATING','ACTIVE','RECLAIMING','RECONCILING');

CREATE TABLE payment_scan_cursors (
 network text NOT NULL, receiver_address text NOT NULL,
 next_block bigint NOT NULL, last_block_id text, last_block_time timestamptz,
 updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(network,receiver_address)
);
CREATE TABLE payment_intents (
 id text PRIMARY KEY, order_id text NOT NULL UNIQUE REFERENCES orders(id), tenant_id text NOT NULL,
 network text NOT NULL, asset text NOT NULL DEFAULT 'TRX' CHECK(asset='TRX'),
 payer_address text NOT NULL, receiver_address text NOT NULL,
 base_amount_sun bigint NOT NULL CHECK(base_amount_sun>0),
 expected_amount_sun bigint NOT NULL CHECK(expected_amount_sun>base_amount_sun),
 start_block bigint NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
 status text NOT NULL DEFAULT 'WAITING' CHECK(status IN ('WAITING','PAID','FULFILLED','EXPIRED','CANCELLED','REVIEW')),
 paid_txid text, review_reason text, last_fulfillment_attempt_at timestamptz,
 UNIQUE(network,receiver_address,expected_amount_sun)
);
CREATE UNIQUE INDEX one_waiting_payment_per_tenant ON payment_intents(tenant_id) WHERE status='WAITING';
CREATE UNIQUE INDEX one_waiting_payment_per_payer ON payment_intents(network,payer_address) WHERE status='WAITING';
CREATE TABLE payment_transfers (
 network text NOT NULL, txid text NOT NULL, event_index int NOT NULL,
 block_number bigint NOT NULL, block_time timestamptz NOT NULL,
 payer_address text NOT NULL, receiver_address text NOT NULL, amount_sun bigint NOT NULL CHECK(amount_sun>0),
 status text NOT NULL CHECK(status IN ('MATCHED','REVIEW')),
 payment_id text REFERENCES payment_intents(id), reason text,
 created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(network,txid,event_index)
);
CREATE UNIQUE INDEX one_matched_transfer ON payment_transfers(payment_id) WHERE status='MATCHED';
CREATE INDEX payment_waiting_expiry ON payment_intents(expires_at) WHERE status='WAITING';
