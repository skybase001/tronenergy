-- Stop old rental/chain/observer workers before applying; old code assumes one order per pair.
ALTER TABLE chain_operations ADD COLUMN expected_delegated_sun bigint
    CHECK (expected_delegated_sun >= 0);
DROP INDEX active_delegation;
CREATE INDEX delegation_orders ON orders(pool_id,receiver,resource_type);
