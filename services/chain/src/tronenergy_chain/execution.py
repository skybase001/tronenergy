import hashlib
import logging
import time
from contextlib import contextmanager

import httpx
from psycopg.types.json import Jsonb
from tronenergy_domain.config import settings
from tronenergy_domain.models import Error
from tronenergy_storage.db import audit, one, pool, transaction

from tronenergy_chain.encoding import validate_transaction
from tronenergy_chain.rpc import rpc


def context(oid):
    with transaction() as conn:
        row = one(
            conn,
            """SELECT o.*,p.address,p.paused FROM orders o JOIN pools p ON p.id=o.pool_id
                           WHERE o.id=%s""",
            (oid,),
        )
    if not row:
        raise Error("NOT_FOUND", "allocated order not found", 404)
    return row


def public_operation(row):
    return {
        key: row[key]
        for key in (
            "id",
            "order_id",
            "action",
            "status",
            "txid",
            "block_number",
            "block_timestamp",
            "last_error",
        )
    }


@contextmanager
def pool_guard(order):
    lock = int.from_bytes(hashlib.sha256(order["pool_id"].encode()).digest()[:8], "big", signed=True)
    # Session lock serializes a pool while short DB transactions commit before network calls.
    # Failover of this write path still requires fencing the old process (see operations guide).
    with pool().connection() as guard:
        guard.autocommit = True
        acquired = one(guard, "SELECT pg_try_advisory_lock(%s) AS acquired", (lock,))["acquired"]
        if not acquired:
            guard.autocommit = False
            raise Error("POOL_BUSY", "pool has an operation in flight", 503, True)
        try:
            yield
        finally:
            guard.execute("SELECT pg_advisory_unlock(%s)", (lock,))
            guard.autocommit = False


def execute(oid, action):
    if action not in ("DELEGATE", "RECLAIM"):
        raise Error("INVALID_ACTION", "unsupported action", 422)
    order = context(oid)
    with pool_guard(order):
        # Refresh after acquiring the lock, not before waiting for another caller.
        return _execute(context(oid), action, settings())


def delegation_position(conn, order):
    """Confirmed transaction deltas, independent of delayed rental status updates."""
    params = (order["pool_id"], order["receiver"], order["resource_type"])
    pending = one(
        conn,
        """SELECT c.id FROM chain_operations c JOIN orders o ON o.id=c.order_id
        WHERE o.pool_id=%s AND o.receiver=%s AND o.resource_type=%s
          AND c.status NOT IN ('CONFIRMED','FAILED') LIMIT 1""",
        params,
    )
    balance = one(
        conn,
        """SELECT COALESCE(sum(CASE WHEN c.action='DELEGATE'
        THEN o.stake_sun ELSE -o.stake_sun END),0) AS value
        FROM chain_operations c JOIN orders o ON o.id=c.order_id
        WHERE o.pool_id=%s AND o.receiver=%s AND o.resource_type=%s
          AND c.status='CONFIRMED'""",
        params,
    )["value"]
    return int(balance), pending


def _execute(order, action, cfg):
    opid = order["id"] + ":" + action
    with transaction() as conn:
        op = one(conn, "SELECT * FROM chain_operations WHERE id=%s", (opid,))
    if op and op["status"] in ("INCLUDED", "CONFIRMED", "FAILED", "RECONCILING"):
        return public_operation(op)
    if not cfg.broadcasting_enabled:
        raise Error("EXECUTION_DISABLED", "broadcasting is disabled", 503)
    rpc().network_check()
    allowed = ("RESERVED", "DELEGATING") if action == "DELEGATE" else ("RECLAIMING", "RECONCILING")
    if order["status"] not in allowed:
        raise Error("INVALID_STATE", "order does not authorize this operation")
    if action == "DELEGATE" and order["paused"]:
        raise Error("POOL_PAUSED", "pool is paused", 503)
    if not op:
        with transaction() as conn:
            if action == "DELEGATE" and one(
                conn,
                """SELECT 1 FROM payment_intents
                    WHERE order_id=%s AND review_reason='PAYMENT_REORG'""",
                (order["id"],),
            ):
                raise Error("PAYMENT_REORG", "payment requires reconciliation", 503, True)
            before, pending = delegation_position(conn, order)
        if pending:
            raise Error(
                "DELEGATION_BUSY", "previous operation awaits confirmation or reconciliation", 503, True
            )
        actual = rpc().delegated(order["address"], order["receiver"], order["resource_type"])
        if before < 0 or actual != before:
            logging.getLogger(__name__).error(
                "委托余额不一致: order_id=%s 数据库余额=%s 链上余额=%s",
                order["id"],
                before,
                actual,
            )
            raise Error("UNTRACKED_DELEGATION", "delegation balance does not match confirmed operations")
        after = before + (order["stake_sun"] if action == "DELEGATE" else -order["stake_sun"])
        if after < 0:
            logging.getLogger(__name__).error(
                "委托余额不足: order_id=%s 数据库余额=%s",
                order["id"],
                after,
            )
            raise Error("UNTRACKED_DELEGATION", "insufficient tracked delegation to reclaim")
        if action == "DELEGATE":
            rpc().receiver(order["receiver"])
            if rpc().capacity(order["address"], order["resource_type"]) < order["stake_sun"]:
                raise Error("INSUFFICIENT_CAPACITY", "pool capacity changed", 503, True)
        method = "delegateresource" if action == "DELEGATE" else "undelegateresource"
        payload = {
            "owner_address": order["address"],
            "receiver_address": order["receiver"],
            "balance": order["stake_sun"],
            "resource": order["resource_type"],
            "visible": True,
        }
        if action == "DELEGATE":
            payload["lock"] = False
        if cfg.permission_id:
            payload["Permission_id"] = cfg.permission_id
        tx = rpc().call(method, payload)
        validate_transaction(tx, order, action, cfg.permission_id)
        with transaction() as conn:
            conn.execute(
                """INSERT INTO chain_operations(id,order_id,action,txid,raw_tx,expected_delegated_sun)
                            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING""",
                (opid, order["id"], action, tx["txID"], Jsonb(tx), after),
            )
            audit(conn, "chain-service", "TRANSACTION_PREPARED", opid, {"txid": tx["txID"]})
            op = one(conn, "SELECT * FROM chain_operations WHERE id=%s", (opid,))
    # Never replace an expired transaction automatically; absence from one RPC is insufficient proof.
    if op["raw_tx"]["raw_data"]["expiration"] <= int(time.time() * 1000):
        with transaction() as conn:
            conn.execute(
                "UPDATE chain_operations SET status='RECONCILING',last_error='expired' WHERE id=%s AND status NOT IN ('CONFIRMED','FAILED')",
                (opid,),
            )
        return {**public_operation(op), "status": "RECONCILING"}
    if not op["signed_tx"]:
        with httpx.Client(timeout=cfg.rpc_timeout) as client:
            response = client.post(
                cfg.signer_url + "/internal/sign/" + opid,
                headers={"X-Signer-Token": cfg.signer_token.get_secret_value()},
            )
            if response.status_code != 200:
                raise Error("SIGNER_UNAVAILABLE", "signer refused operation", 503, True)
            signed = response.json()
        if signed.get("txID") != op["txid"] or signed.get("raw_data_hex") != op["raw_tx"]["raw_data_hex"]:
            raise Error("INVALID_SIGNATURE_RESPONSE", "signer returned a different transaction", 503)
        with transaction() as conn:
            conn.execute(
                "UPDATE chain_operations SET signed_tx=%s,status='SIGNED' WHERE id=%s", (Jsonb(signed), opid)
            )
            audit(conn, "chain-service", "SIGNED_TRANSACTION_STORED", opid, {"txid": op["txid"]})
        op["signed_tx"] = signed
    # Persist intent before attempting the irreversible network side effect.
    with transaction() as conn:
        current = one(conn, "SELECT status FROM chain_operations WHERE id=%s FOR UPDATE", (opid,))
        if current["status"] in ("CONFIRMED", "FAILED", "RECONCILING"):
            return public_operation(one(conn, "SELECT * FROM chain_operations WHERE id=%s", (opid,)))
        conn.execute("UPDATE chain_operations SET status='BROADCASTING' WHERE id=%s", (opid,))
        audit(conn, "chain-service", "BROADCAST_INTENT", opid, {"txid": op["txid"]})
    result = rpc().call("broadcasttransaction", op["signed_tx"])
    # Even a rejection can mean the transaction was previously broadcast. Observer decides finality.
    with transaction() as conn:
        conn.execute(
            "UPDATE chain_operations SET status='PENDING',last_error=%s WHERE id=%s AND status NOT IN ('CONFIRMED','FAILED','RECONCILING')",
            (None if result.get("result") else "broadcast_not_accepted", opid),
        )
        audit(conn, "chain-service", "BROADCAST_RESULT", opid, {"accepted": bool(result.get("result"))})
        op = one(conn, "SELECT * FROM chain_operations WHERE id=%s", (opid,))
    logging.getLogger("chain-service").info(
        "broadcast_attempted", extra={"operation_id": opid, "txid": op["txid"]}
    )
    return public_operation(op)


def observe(opid):
    with transaction() as conn:
        op = one(conn, "SELECT order_id FROM chain_operations WHERE id=%s", (opid,))
    if not op:
        raise Error("NOT_FOUND", "operation not found", 404)
    with pool_guard(context(op["order_id"])):
        return _observe(opid)


def _observe(opid):
    with transaction() as conn:
        conn.execute("UPDATE chain_operations SET observed_at=now() WHERE id=%s", (opid,))
        op = one(conn, "SELECT * FROM chain_operations WHERE id=%s", (opid,))
    if not op:
        raise Error("NOT_FOUND", "operation not found", 404)
    if op["status"] in ("CONFIRMED", "FAILED"):
        return public_operation(op)
    if not op["txid"]:
        return public_operation(op)
    node = rpc()
    payload = {"value": op["txid"]}
    solid = True
    receipt = node.call("gettransactioninfobyid", payload, solid=True)
    if not receipt.get("id") and op["action"] == "DELEGATE":
        solid = False
        receipt = node.call("gettransactioninfobyid", payload)
    if not receipt.get("id"):
        if op["status"] == "INCLUDED":
            head = node.call("getnowblock", solid=True)["block_header"]["raw_data"]["number"]
            if head >= op["block_number"]:
                with transaction() as conn:
                    conn.execute("UPDATE chain_operations SET status='RECONCILING' WHERE id=%s", (opid,))
                op["status"] = "RECONCILING"
        return public_operation(op)
    tx = node.call("gettransactionbyid", payload, solid=solid)
    if not tx.get("txID"):
        return public_operation(op)
    if receipt["id"] != op["txid"] or tx["txID"] != op["txid"]:
        raise Error("RPC_INCONSISTENT", "receipt identity mismatch", 503)
    ret = tx.get("ret", [])
    if not ret or "blockNumber" not in receipt or "blockTimeStamp" not in receipt:
        return public_operation(op)
    success = all(x.get("contractRet") == "SUCCESS" for x in ret) and receipt.get("result") != "FAILED"
    status = "CONFIRMED" if success else "FAILED"
    if not solid:
        if not success or op["status"] == "RECONCILING":
            return public_operation(op)
        status = "INCLUDED"
    if success:
        order = context(op["order_id"])
        args = (order["address"], order["receiver"], order["resource_type"])
        amount = node.delegated(*args) if solid else node.delegated(*args, solid=False)
        expected = op["expected_delegated_sun"]
        if expected is None:
            # Pre-migration operations were prepared under the single-order invariant.
            # Confirmed deltas also permit recovery after newer operations on other orders.
            with transaction() as conn:
                before, _ = delegation_position(conn, order)
            expected = before + (order["stake_sun"] if op["action"] == "DELEGATE" else -order["stake_sun"])
        if amount != expected:
            if not solid:
                return public_operation(op)
            status = "RECONCILING"
    with transaction() as conn:
        conn.execute(
            """UPDATE chain_operations SET status=%s,block_number=%s,block_timestamp=%s
                        WHERE id=%s AND status NOT IN ('CONFIRMED','FAILED')""",
            (status, receipt["blockNumber"], receipt["blockTimeStamp"], opid),
        )
        audit(conn, "observer", "CHAIN_OBSERVED", opid, {"status": status, "txid": op["txid"]})
        return public_operation(one(conn, "SELECT * FROM chain_operations WHERE id=%s", (opid,)))
