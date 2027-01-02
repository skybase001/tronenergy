"""TRX payment intents and matching. No private keys, signatures or broadcasts."""

import secrets
from datetime import timedelta

from tronenergy_domain.config import settings
from tronenergy_domain.models import Approval, Error, now
from tronenergy_storage.db import audit, one

from .service import approve, create_order, identifier, order_for, snapshot_version_matches, transition

# Issuance and scanning serialize their short DB transactions, never RPC calls.
PAYMENT_LOCK = 875211


def create_payment_order(conn, tenant, data, snapshots):
    cfg = settings()
    if not data.payer_address:
        raise Error("PAYMENT_ADDRESS_REQUIRED", "provide your own direct TRX sending address", 422)
    if data.payer_address == cfg.payment_receiver_address:
        raise Error(
            "PAYMENT_PAYER_IS_RECEIVER",
            "payer address must differ from the platform collection address",
            422,
        )
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (PAYMENT_LOCK,))
    cursor = one(
        conn,
        "SELECT * FROM payment_scan_cursors WHERE network=%s AND receiver_address=%s",
        (cfg.network, cfg.payment_receiver_address),
    )
    if (
        not cursor
        or not cursor["last_block_time"]
        or (now() - cursor["last_block_time"]).total_seconds() > cfg.payment_scanner_max_lag_seconds
    ):
        raise Error("PAYMENT_SCANNER_UNAVAILABLE", "payment scanner is not caught up", 503, True)
    if one(
        conn,
        "SELECT 1 FROM payment_intents WHERE status='WAITING' AND (tenant_id=%s OR (network=%s AND payer_address=%s))",
        (tenant, cfg.network, data.payer_address),
    ):
        raise Error("PAYMENT_ALREADY_PENDING", "finish or cancel your existing payment first", 409)
    count = one(conn, "SELECT count(*) AS n FROM payment_intents WHERE status='WAITING'")["n"]
    if count >= cfg.payment_max_waiting:
        raise Error("PAYMENT_QUEUE_FULL", "too many pending payments", 409)
    result = create_order(conn, tenant, data)
    oid = result["order_id"]
    order = order_for(conn, oid, tenant)
    if order["price_sun"] > cfg.payment_max_order_sun:
        raise Error("PAYMENT_LIMIT", "order exceeds automatic payment limit", 422)
    amount = None
    # Never reuse an amount for this network and collection address, even after expiry.
    start = secrets.randbelow(9999)
    for offset in range(9999):
        candidate = order["price_sun"] + 1 + (start + offset) % 9999
        if not one(
            conn,
            "SELECT 1 FROM payment_intents WHERE network=%s AND receiver_address=%s AND expected_amount_sun=%s",
            (cfg.network, cfg.payment_receiver_address, candidate),
        ):
            amount = candidate
            break
    if amount is None:
        raise Error("PAYMENT_AMOUNT_EXHAUSTED", "no unique payment amount available", 409)
    approve(
        conn,
        oid,
        tenant,
        Approval(reason="payment capacity hold", settlement_reference="unpaid"),
        snapshots,
        reserve_only=True,
    )
    payment = one(
        conn,
        """INSERT INTO payment_intents
        (id,order_id,tenant_id,network,payer_address,receiver_address,base_amount_sun,expected_amount_sun,start_block,expires_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (
            identifier(),
            oid,
            tenant,
            cfg.network,
            data.payer_address,
            cfg.payment_receiver_address,
            order["price_sun"],
            amount,
            cursor["next_block"],
            now() + timedelta(seconds=cfg.payment_ttl_seconds),
        ),
    )
    audit(conn, tenant, "PAYMENT_CREATED", oid, {"payment_id": payment["id"], "amount_sun": amount})
    return {"order_id": oid, "status": "WAITING_PAYMENT", "payment": payment}


def match_reason(payment, transfer):
    if not payment:
        return "NO_EXACT_PAYMENT"
    if payment["payer_address"] != transfer["payer_address"]:
        return "WRONG_PAYER"
    if transfer["block_number"] < payment["start_block"] or transfer["block_time"] < payment["created_at"]:
        return "BEFORE_PAYMENT"
    if transfer["block_time"] > payment["expires_at"]:
        return "LATE_PAYMENT"
    if payment["status"] != "WAITING":
        return "PAYMENT_NOT_WAITING"
    return None


def record_transfer(conn, transfer, finality="SOLID"):
    """Caller holds PAYMENT_LOCK; only successful native TRX reaches here."""
    inserted = one(
        conn,
        """INSERT INTO payment_transfers
        (network,txid,event_index,block_number,block_time,payer_address,receiver_address,amount_sun,status,finality)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'REVIEW',%s) ON CONFLICT DO NOTHING RETURNING txid""",
        tuple(
            transfer[k]
            for k in (
                "network",
                "txid",
                "event_index",
                "block_number",
                "block_time",
                "payer_address",
                "receiver_address",
                "amount_sun",
            )
        )
        + (finality,),
    )
    if not inserted:
        if finality == "SOLID":
            recovered = one(
                conn,
                """UPDATE payment_transfers SET finality='SOLID',block_number=%s,block_time=%s
                WHERE network=%s AND txid=%s AND event_index=%s AND finality<>'SOLID' RETURNING payment_id""",
                (
                    transfer["block_number"],
                    transfer["block_time"],
                    transfer["network"],
                    transfer["txid"],
                    transfer["event_index"],
                ),
            )
            if recovered:
                conn.execute(
                    """UPDATE payment_intents SET review_reason=NULL,
                    status=CASE WHEN status='REVIEW' THEN 'PAID' ELSE status END
                    WHERE id=%s AND review_reason='PAYMENT_REORG'""",
                    (recovered["payment_id"],),
                )
        return
    payment = one(
        conn,
        """SELECT * FROM payment_intents WHERE network=%s AND receiver_address=%s
        AND expected_amount_sun=%s""",
        (transfer["network"], transfer["receiver_address"], transfer["amount_sun"]),
    )
    order = order_for(conn, payment["order_id"]) if payment else None
    if payment:
        payment = one(conn, "SELECT * FROM payment_intents WHERE id=%s FOR UPDATE", (payment["id"],))
    reason = match_reason(payment, transfer)
    if not reason and order["status"] != "WAITING_PAYMENT":
        reason = "ORDER_NOT_WAITING"
    conn.execute(
        """UPDATE payment_transfers SET status=%s,payment_id=%s,reason=%s
        WHERE network=%s AND txid=%s AND event_index=%s""",
        (
            "REVIEW" if reason else "MATCHED",
            payment["id"] if payment else None,
            reason,
            transfer["network"],
            transfer["txid"],
            transfer["event_index"],
        ),
    )
    if reason:
        audit(conn, "payment-worker", "PAYMENT_REVIEW", transfer["txid"], {"reason": reason})
        # A wrong sender must not be able to cancel another user's valid payment.
        if (
            payment
            and reason == "LATE_PAYMENT"
            and payment["payer_address"] == transfer["payer_address"]
            and payment["status"] in ("WAITING", "EXPIRED", "CANCELLED")
        ):
            review_order(conn, order, payment, reason)
        return
    conn.execute(
        "UPDATE payment_intents SET status='PAID',paid_txid=%s WHERE id=%s", (transfer["txid"], payment["id"])
    )
    conn.execute(
        "UPDATE orders SET settlement_reference=%s,version=version+1 WHERE id=%s",
        (transfer["txid"], order["id"]),
    )
    audit(
        conn,
        "payment-worker",
        "PAYMENT_CONFIRMED" if finality == "SOLID" else "PAYMENT_INCLUDED",
        order["id"],
        {"txid": transfer["txid"]},
    )


def review_order(conn, order, payment, reason):
    conn.execute(
        "UPDATE payment_intents SET status='REVIEW',review_reason=%s WHERE id=%s", (reason, payment["id"])
    )
    conn.execute("UPDATE reservations SET status='RELEASED' WHERE order_id=%s", (order["id"],))
    conn.execute("UPDATE orders SET refund_status='PENDING_MANUAL' WHERE id=%s", (order["id"],))
    transition(conn, order, "PAYMENT_REVIEW", "payment-worker", {"reason": reason})


def expire_payments(conn, network, receiver, watermark):
    # Only expire after every solidified block up to the deadline was scanned.
    rows = conn.execute(
        """SELECT order_id FROM payment_intents WHERE network=%s AND receiver_address=%s
        AND status='WAITING' AND expires_at<%s ORDER BY order_id""",
        (network, receiver, watermark),
    ).fetchall()
    for row in rows:
        order = order_for(conn, row["order_id"])
        payment = one(conn, "SELECT * FROM payment_intents WHERE order_id=%s FOR UPDATE", (order["id"],))
        if payment["status"] == "WAITING" and order["status"] == "WAITING_PAYMENT":
            conn.execute("UPDATE payment_intents SET status='EXPIRED' WHERE id=%s", (payment["id"],))
            conn.execute("UPDATE reservations SET status='RELEASED' WHERE order_id=%s", (order["id"],))
            transition(conn, order, "EXPIRED", "payment-worker")


def fulfill_payment(conn, oid, snapshots):
    order = order_for(conn, oid)
    payment = one(conn, "SELECT * FROM payment_intents WHERE order_id=%s FOR UPDATE", (oid,))
    if not payment or payment["status"] != "PAID":
        return
    if order["status"] != "WAITING_PAYMENT":
        review_order(conn, order, payment, "ORDER_NOT_WAITING")
        return
    pool = one(conn, "SELECT * FROM pools WHERE id=%s FOR UPDATE", (order["pool_id"],))
    snap = next((s for s in snapshots if s["pool_id"] == order["pool_id"]), None)
    if not pool or pool["paused"] or not snap:
        review_order(conn, order, payment, "POOL_UNAVAILABLE")
        return
    if (
        not snapshot_version_matches(pool, snap)
        or (now() - snap["observed_at"]).total_seconds() > settings().snapshot_ttl_seconds
    ):
        raise Error("STALE_CAPACITY", "refresh capacity before fulfillment", 503, True)
    held = one(
        conn,
        "SELECT COALESCE(sum(stake_sun),0) AS n FROM reservations WHERE pool_id=%s AND resource_type=%s AND status='HELD'",
        (pool["id"], order["resource_type"]),
    )["n"]
    own = one(conn, "SELECT * FROM reservations WHERE order_id=%s", (oid,))
    if not own or own["status"] != "HELD" or snap["max_delegatable_sun"] < held:
        review_order(conn, order, payment, "CAPACITY_CHANGED")
        return
    conn.execute(
        "INSERT INTO outbox_tasks(id,order_id,action) VALUES (%s,%s,'DELEGATE') ON CONFLICT(order_id,action) DO NOTHING",
        (identifier(), oid),
    )
    conn.execute("UPDATE payment_intents SET status='FULFILLED' WHERE id=%s", (payment["id"],))
    transition(conn, order, "RESERVED", "payment-worker", {"payment_id": payment["id"]})
