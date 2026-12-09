"""Read solidified blocks, match native TRX payments, and queue existing rental tasks."""

import logging
import time
from datetime import datetime, timezone

from tronenergy_chain.rpc import rpc
from tronenergy_domain.client import call
from tronenergy_domain.config import settings
from tronenergy_domain.models import Error
from tronenergy_observability.log import configure
from tronenergy_storage.db import one, pool, transaction
from tronpy.keys import to_base58check_address

from .payments import PAYMENT_LOCK, expire_payments, fulfill_payment, record_transfer

log = logging.getLogger("payment-worker")


def extract_transfers(block, network, receiver):
    raw = block["block_header"]["raw_data"]
    timestamp = datetime.fromtimestamp(raw["timestamp"] / 1000, timezone.utc)
    for tx in block.get("transactions", []):
        contracts = tx["raw_data"]["contract"]
        for index, contract in enumerate(contracts):
            if contract["type"] != "TransferContract":
                continue  # Token transfers and smart-contract/internal transfers are not supported in V1.
            value = contract["parameter"]["value"]
            if to_base58check_address(value["to_address"]) != receiver:
                continue
            results = tx.get("ret", [])
            if len(results) != len(contracts) or not results[index].get("contractRet"):
                raise Error("PAYMENT_RESULT_MISSING", "solidified transfer result unavailable", 503, True)
            if results[index]["contractRet"] != "SUCCESS":
                continue
            amount = value["amount"]
            if type(amount) is not int or amount <= 0:
                raise Error("PAYMENT_INVALID_TRANSFER", "invalid transfer amount", 503)
            yield {
                "network": network,
                "txid": tx["txID"],
                "event_index": index,
                "block_number": raw["number"],
                "block_time": timestamp,
                "payer_address": to_base58check_address(value["owner_address"]),
                "receiver_address": receiver,
                "amount_sun": amount,
            }


def scan_one():
    cfg = settings()
    node = rpc()
    node.network_check()
    account = node.account(cfg.payment_receiver_address)
    if not account.get("address") or account.get("type") == "Contract":
        raise Error(
            "PAYMENT_RECEIVER_INVALID", "collection address must be an activated external account", 503
        )
    with transaction() as conn:
        conn.execute(
            """INSERT INTO payment_scan_cursors(network,receiver_address,next_block)
            VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
            (cfg.network, cfg.payment_receiver_address, cfg.payment_start_block),
        )
        cursor = one(
            conn,
            "SELECT * FROM payment_scan_cursors WHERE network=%s AND receiver_address=%s",
            (cfg.network, cfg.payment_receiver_address),
        )
    head = node.call("getnowblock", solid=True)["block_header"]["raw_data"]["number"]
    height = cursor["next_block"]
    if height > head:
        return False
    block = node.call("getblockbynum", {"num": height}, solid=True)
    raw = block["block_header"]["raw_data"]
    if raw.get("number", 0) != height or not block.get("blockID"):
        raise Error("PAYMENT_BLOCK_MISMATCH", "unexpected block response", 503)
    if cursor["last_block_id"] and raw.get("parentHash") != cursor["last_block_id"]:
        raise Error(
            "PAYMENT_CHAIN_DISCONTINUITY", "solidified parent hash changed; operator review required", 503
        )
    transfers = list(extract_transfers(block, cfg.network, cfg.payment_receiver_address))
    block_time = datetime.fromtimestamp(raw["timestamp"] / 1000, timezone.utc)
    with transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (PAYMENT_LOCK,))
        current = one(
            conn,
            "SELECT * FROM payment_scan_cursors WHERE network=%s AND receiver_address=%s FOR UPDATE",
            (cfg.network, cfg.payment_receiver_address),
        )
        if current["next_block"] != height:
            return True
        for transfer in transfers:
            record_transfer(conn, transfer)
        expire_payments(conn, cfg.network, cfg.payment_receiver_address, block_time)
        conn.execute(
            """UPDATE payment_scan_cursors SET next_block=%s,last_block_id=%s,last_block_time=%s,updated_at=now()
            WHERE network=%s AND receiver_address=%s""",
            (height + 1, block["blockID"], block_time, cfg.network, cfg.payment_receiver_address),
        )
    log.info("payment_block_scanned", extra={"block_number": height})
    return True


def fulfill_one():
    cfg = settings()
    with transaction() as conn:
        row = one(
            conn,
            """SELECT p.order_id,o.resource_type FROM payment_intents p JOIN orders o ON o.id=p.order_id
            WHERE p.status='PAID' AND p.network=%s
            ORDER BY p.last_fulfillment_attempt_at NULLS FIRST,p.created_at
            LIMIT 1 FOR UPDATE OF p SKIP LOCKED""",
            (cfg.network,),
        )
        if row:
            # Rotate failed attempts so one failing pool cannot starve other paid orders.
            conn.execute(
                "UPDATE payment_intents SET last_fulfillment_attempt_at=clock_timestamp() WHERE order_id=%s",
                (row["order_id"],),
            )
    if not row:
        return False
    snapshots = call(cfg.chain_url, "GET", "/internal/capacity/" + row["resource_type"])
    for snapshot in snapshots:
        snapshot["observed_at"] = datetime.fromisoformat(snapshot["observed_at"])
    with transaction() as conn:
        fulfill_payment(conn, row["order_id"], snapshots)
    return True


def main():
    cfg = settings()
    configure(cfg.log_level)
    if not cfg.payments_enabled:
        log.info("payments_disabled")
        return
    try:
        while True:
            scanned = False
            try:
                scanned = scan_one()
            except Exception as exc:
                log.warning(
                    "payment_scan_retry",
                    extra={"error_code": getattr(exc, "code", "INTERNAL"), "error_type": type(exc).__name__},
                )
            try:
                fulfill_one()
            except Exception as exc:
                log.warning(
                    "payment_fulfillment_retry",
                    extra={"error_code": getattr(exc, "code", "INTERNAL"), "error_type": type(exc).__name__},
                )
            time.sleep(0.1 if scanned else cfg.payment_poll_seconds)
    finally:
        pool().close()


if __name__ == "__main__":
    main()
