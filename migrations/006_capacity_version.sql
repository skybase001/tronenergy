-- Ordinary HELD reservations change business version only.
ALTER TABLE pools ADD COLUMN capacity_version bigint NOT NULL DEFAULT 0;
