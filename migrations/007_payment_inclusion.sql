ALTER TABLE payment_transfers ADD COLUMN finality text NOT NULL DEFAULT 'SOLID'
    CHECK (finality IN ('INCLUDED','SOLID','ORPHANED'));
CREATE INDEX payment_included_height ON payment_transfers(network,receiver_address,block_number)
    WHERE finality='INCLUDED';
ALTER TABLE orders ADD COLUMN delegation_provisional boolean NOT NULL DEFAULT false;
