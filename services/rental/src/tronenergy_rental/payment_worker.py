"""Match included TRX payments early and reconcile them against contiguous solid blocks."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from tronenergy_chain.rpc import rpc
from tronenergy_domain.client import call
from tronenergy_domain.config import settings
from tronenergy_domain.models import Error
from tronenergy_observability.log import configure
from tronenergy_storage.db import audit, one, pool, transaction
from tronpy.keys import to_base58check_address

from .payments import PAYMENT_LOCK, expire_payments, fulfill_payment, match_reason, record_transfer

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


def scan_batch():
    """Fetch a bounded batch concurrently; commit its contiguous prefix in height order."""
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
    head_started = time.perf_counter()
    head = node.call("getnowblock", solid=True)["block_header"]["raw_data"]["number"]
    height = cursor["next_block"]
    log.info(
        "payment_scan_head",
        extra={
            "solid_head": head,
            "next_block": height,
            "scan_lag_blocks": head - (height - 1),
            "duration_ms": round((time.perf_counter() - head_started) * 1000, 2),
        },
    )
    if height > head:
        return False
    stop = min(head + 1, height + cfg.payment_scan_batch_size)
    # httpx.Client supports sharing between threads; only RPC reads run in this pool.
    executor = ThreadPoolExecutor(max_workers=cfg.payment_scan_concurrency, thread_name_prefix="payment-rpc")
    futures = []
    try:
        for number in range(height, stop):
            futures.append(executor.submit(node.call, "getblockbynum", {"num": number}, solid=True))
        for number, future in zip(range(height, stop), futures, strict=True):
            try:
                block = future.result()
                if not commit_block(cfg, number, block):
                    # Another scanner advanced the cursor; start again from its persisted position.
                    break
            except Exception as exc:
                log.warning(
                    "payment_block_retry",
                    extra={
                        "block_number": number,
                        "error_code": getattr(exc, "code", "INTERNAL"),
                        "error_type": type(exc).__name__,
                    },
                )
                raise
    finally:
        # Do not keep fetching queued blocks after a gap/failure. In-flight RPCs have their own timeout.
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
    return True


def scan_latest(previous):
    """Follow recent full-node blocks. The independent solid cursor covers gaps and forks."""
    cfg = settings()
    with transaction() as conn:
        waiting = one(
            conn,
            """SELECT min(start_block) AS first FROM payment_intents
            WHERE network=%s AND receiver_address=%s AND status='WAITING'""",
            (cfg.network, cfg.payment_receiver_address),
        )
    if waiting["first"] is None:
        return None
    node = rpc()
    head = node.call("getnowblock")
    height = head["block_header"]["raw_data"]["number"]
    block_id = head["blockID"]
    if previous == (height, block_id):
        return previous
    first = waiting["first"] if previous is None else min(height, previous[0] + 1)
    if (
        previous
        and height == previous[0] + 1
        and head["block_header"]["raw_data"].get("parentHash") != previous[1]
    ):
        first = waiting["first"]
    first = max(first, cfg.payment_start_block, height - cfg.payment_scan_batch_size + 1)
    for number in range(first, height + 1):
        block = head if number == height else node.call("getblockbynum", {"num": number})
        if block["block_header"]["raw_data"]["number"] != number or not block.get("blockID"):
            raise Error("PAYMENT_BLOCK_MISMATCH", "unexpected latest block", 503)
        transfers = list(extract_transfers(block, cfg.network, cfg.payment_receiver_address))
        if not transfers:
            continue
        with transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (PAYMENT_LOCK,))
            cursor = one(
                conn,
                """SELECT next_block FROM payment_scan_cursors
                WHERE network=%s AND receiver_address=%s""",
                (cfg.network, cfg.payment_receiver_address),
            )
            if not cursor or number < cursor["next_block"]:
                continue
            for transfer in transfers:
                payment = one(
                    conn,
                    """SELECT * FROM payment_intents WHERE network=%s
                    AND receiver_address=%s AND expected_amount_sun=%s AND status='WAITING'""",
                    (cfg.network, cfg.payment_receiver_address, transfer["amount_sun"]),
                )
                if payment and match_reason(payment, transfer) is None:
                    record_transfer(conn, transfer, finality="INCLUDED")
    return height, block_id


def commit_block(cfg, height, block):
    """Commit one block atomically. No network I/O while holding database locks."""
    started = time.perf_counter()
    raw = block["block_header"]["raw_data"]
    if raw.get("number", 0) != height or not block.get("blockID"):
        raise Error("PAYMENT_BLOCK_MISMATCH", "unexpected block response", 503)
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
            return False
        if current["last_block_id"] and raw.get("parentHash") != current["last_block_id"]:
            raise Error(
                "PAYMENT_CHAIN_DISCONTINUITY", "solidified parent hash changed; operator review required", 503
            )
        for transfer in transfers:
            record_transfer(conn, transfer)
        missing = conn.execute(
            """UPDATE payment_transfers SET finality='ORPHANED'
            WHERE network=%s AND receiver_address=%s AND block_number=%s AND finality='INCLUDED'
            RETURNING payment_id,txid""",
            (cfg.network, cfg.payment_receiver_address, height),
        ).fetchall()
        for row in missing:
            conn.execute(
                """UPDATE payment_intents SET review_reason='PAYMENT_REORG',
                status=CASE WHEN status='PAID' THEN 'REVIEW' ELSE status END WHERE id=%s""",
                (row["payment_id"],),
            )
            audit(conn, "payment-worker", "PAYMENT_REORG", row["payment_id"], {"txid": row["txid"]})
        expire_payments(conn, cfg.network, cfg.payment_receiver_address, block_time)
        conn.execute(
            """UPDATE payment_scan_cursors SET next_block=%s,last_block_id=%s,last_block_time=%s,updated_at=now()
            WHERE network=%s AND receiver_address=%s""",
            (height + 1, block["blockID"], block_time, cfg.network, cfg.payment_receiver_address),
        )
    log.info(
        "payment_block_scanned",
        extra={"block_number": height, "duration_ms": round((time.perf_counter() - started) * 1000, 2)},
    )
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
    configure(cfg.log_level, service="payment-worker")
    if not cfg.payments_enabled:
        log.info("payments_disabled")
        return
    try:
        previous_head = None
        while True:
            scanned = False
            try:
                scanned = scan_batch()
                previous_head = scan_latest(previous_head)
            except Exception as exc:
                log.warning(
                    "payment_scan_retry",
                    extra={"error_code": getattr(exc, "code", "INTERNAL"), "error_type": type(exc).__name__},
                )
            started = time.perf_counter()
            try:
                if fulfill_one():
                    log.info(
                        "payment_fulfillment_attempt",
                        extra={"duration_ms": round((time.perf_counter() - started) * 1000, 2)},
                    )
            except Exception as exc:
                log.warning(
                    "payment_fulfillment_retry",
                    extra={
                        "error_code": getattr(exc, "code", "INTERNAL"),
                        "error_type": type(exc).__name__,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                    },
                )
            time.sleep(0.1 if scanned else cfg.payment_poll_seconds)
    finally:
        pool().close()


if __name__ == "__main__":
    main()
