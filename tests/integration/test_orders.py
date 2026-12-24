from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from tronenergy_domain.models import Approval, Error, OrderInput, now
from tronenergy_rental.service import apply_result, approve, create_order, idem, schedule_due
from tronenergy_rental.worker import claim, finish
from tronenergy_storage.db import one, transaction

pytestmark = pytest.mark.integration
RECEIVER = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"


def seed():
    with transaction() as conn:
        conn.execute("INSERT INTO pools(id,address) VALUES ('pool','pool-address')")
        conn.execute(
            """INSERT INTO quotes(id,tenant_id,resource_type,target_units,stake_sun,duration_seconds,
                        price_sun,price_version,expires_at) VALUES ('quote','tenant','ENERGY',100,2000000,
                        3600,1000,'1',%s)""",
            (now() + timedelta(hours=1),),
        )


def order(receiver=RECEIVER):
    with transaction() as conn:
        return create_order(conn, "tenant", OrderInput(quote_id="quote", receiver_address=receiver))[
            "order_id"
        ]


def snapshot():
    with transaction() as conn:
        version = one(conn, "SELECT capacity_version FROM pools WHERE id='pool'")["capacity_version"]
    return [
        {
            "pool_id": "pool",
            "capacity_version": version,
            "max_delegatable_sun": 2_000_000,
            "observed_at": now(),
        }
    ]


def test_idempotency_conflict_and_rollback(database):
    seed()
    body = {"quote_id": "quote", "receiver_address": RECEIVER}
    with transaction() as conn:
        first = idem(
            conn, "tenant", "orders", "key", body, lambda: create_order(conn, "tenant", OrderInput(**body))
        )
    with transaction() as conn:
        assert idem(conn, "tenant", "orders", "key", body, lambda: 1) == first
    with pytest.raises(Error):
        with transaction() as conn:
            idem(conn, "tenant", "orders", "key", {"changed": True}, lambda: 1)
    with pytest.raises(RuntimeError):
        with transaction() as conn:
            approve(
                conn,
                first["order_id"],
                "admin",
                Approval(reason="paid", settlement_reference="ref"),
                snapshot(),
            )
            raise RuntimeError("injected")
    with transaction() as conn:
        assert (
            one(conn, "SELECT status FROM orders WHERE id=%s", (first["order_id"],))["status"]
            == "PENDING_APPROVAL"
        )
        assert one(conn, "SELECT count(*) AS n FROM reservations")["n"] == 0
        assert one(conn, "SELECT count(*) AS n FROM outbox_tasks")["n"] == 0


def test_concurrent_last_capacity(database):
    seed()
    orders = [order(), order("TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7")]
    snap = snapshot()

    def attempt(oid):
        try:
            with transaction() as conn:
                approve(conn, oid, "admin", Approval(reason="paid", settlement_reference="ref"), snap)
            return True
        except Error:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(attempt, orders)) == 1
    with transaction() as conn:
        assert one(conn, "SELECT sum(stake_sun) AS n FROM reservations")["n"] == 2_000_000


def test_lifecycle_and_stale_claim(database):
    seed()
    oid = order()
    with transaction() as conn:
        approve(conn, oid, "admin", Approval(reason="paid", settlement_reference="ref"), snapshot())
    first = claim("worker-a")
    with transaction() as conn:
        conn.execute("UPDATE outbox_tasks SET lease_until=now()-interval '1 second'")
    second = claim("worker-b")
    finish(first, "DONE")
    with transaction() as conn:
        assert one(conn, "SELECT status FROM outbox_tasks WHERE id=%s", (first["id"],))["status"] == "RUNNING"
    apply_result(
        oid,
        "DELEGATE",
        {"status": "CONFIRMED", "block_timestamp": int(now().timestamp() * 1000), "txid": "delegate"},
    )
    assert snapshot()[0]["capacity_version"] == 1
    finish(second, "DONE")
    with transaction() as conn:
        conn.execute("UPDATE orders SET expires_at=now()-interval '1 second' WHERE id=%s", (oid,))
    schedule_due()
    reclaim = claim("worker-c")
    assert reclaim["action"] == "RECLAIM"
    apply_result(oid, "RECLAIM", {"status": "FAILED", "txid": "failed-reclaim"})
    assert snapshot()[0]["capacity_version"] == 2
    # A replayed delegation confirmation must not erase a later reclaim failure.
    apply_result(
        oid,
        "DELEGATE",
        {"status": "CONFIRMED", "block_timestamp": int(now().timestamp() * 1000), "txid": "delegate"},
    )
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders WHERE id=%s", (oid,))["status"] == "RECONCILING"
    apply_result(oid, "RECLAIM", {"status": "CONFIRMED", "txid": "reclaim"})
    assert snapshot()[0]["capacity_version"] == 3
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders WHERE id=%s", (oid,))["status"] == "COMPLETED"
        assert one(conn, "SELECT status FROM reservations WHERE order_id=%s", (oid,))["status"] == "RELEASED"


@pytest.mark.parametrize(
    "action,result_status",
    [
        ("DELEGATE", "RECONCILING"),
        ("RECLAIM", "RECONCILING"),
        ("RECLAIM", "FAILED"),
    ],
)
def test_repeated_reconciliation_is_idempotent(database, action, result_status):
    seed()
    oid = order()
    with transaction() as conn:
        approve(conn, oid, "admin", Approval(reason="paid", settlement_reference="ref"), snapshot())
    confirmed = {"status": "CONFIRMED", "block_timestamp": int(now().timestamp() * 1000), "txid": "tx"}
    if action == "RECLAIM":
        apply_result(oid, "DELEGATE", confirmed)
        with transaction() as conn:
            conn.execute("UPDATE orders SET expires_at=now()-interval '1 second' WHERE id=%s", (oid,))
        schedule_due()
    result = {"status": result_status, "txid": "uncertain"}
    apply_result(oid, action, result)
    with transaction() as conn:
        before = one(conn, "SELECT status,version FROM orders WHERE id=%s", (oid,))
    assert before["status"] == "RECONCILING"
    for _ in range(3):
        apply_result(oid, action, result)
    with transaction() as conn:
        assert one(conn, "SELECT status,version FROM orders WHERE id=%s", (oid,)) == before
        assert (
            one(
                conn,
                "SELECT count(*) AS n FROM order_events WHERE order_id=%s AND type='RECONCILING'",
                (oid,),
            )["n"]
            == 1
        )
    # Continued observation must still accept a late confirmation.
    apply_result(oid, action, confirmed)
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders WHERE id=%s", (oid,))["status"] == (
            "ACTIVE" if action == "DELEGATE" else "COMPLETED"
        )


def test_same_pair_allocation_still_accounts_for_capacity(database):
    seed()
    first, second, third = order(), order(), order()
    for oid in (first, second):
        snap = snapshot()
        snap[0]["max_delegatable_sun"] = 4_000_000
        with transaction() as conn:
            approve(conn, oid, "admin", Approval(reason="paid", settlement_reference="ref"), snap)
    snap = snapshot()
    snap[0]["max_delegatable_sun"] = 4_000_000
    with pytest.raises(Error) as caught:
        with transaction() as conn:
            approve(conn, third, "admin", Approval(reason="paid", settlement_reference="ref"), snap)
    assert caught.value.code == "INSUFFICIENT_CAPACITY"


def test_waiting_for_pair_does_not_exhaust_retries(database, monkeypatch):
    from tronenergy_rental import worker

    seed()
    oid = order()
    with transaction() as conn:
        approve(conn, oid, "admin", Approval(reason="paid", settlement_reference="ref"), snapshot())
        conn.execute("UPDATE outbox_tasks SET attempts=20")

    def call(*args):
        if args[1] == "GET":
            raise Error("NOT_FOUND", "not created", 404)
        raise Error("DELEGATION_BUSY", "waiting", 503, True)

    monkeypatch.setattr(worker, "call", call)
    worker.tick("test-worker")
    with transaction() as conn:
        task = one(conn, "SELECT * FROM outbox_tasks WHERE order_id=%s", (oid,))
    assert task["status"] == "PENDING"
    assert task["attempts"] == 20
    assert task["owner"] is None


@pytest.mark.parametrize(
    "reason",
    ["CAPACITY_SNAPSHOT_EXPIRED", "CAPACITY_VERSION_CONFLICT", "POOL_PAUSED", "POOL_RECEIVER_CONFLICT"],
)
def test_capacity_rejections(database, reason):
    seed()
    oid = order()
    snap = snapshot()
    with transaction() as conn:
        if reason == "CAPACITY_SNAPSHOT_EXPIRED":
            snap[0]["observed_at"] -= timedelta(hours=1)
        elif reason == "CAPACITY_VERSION_CONFLICT":
            conn.execute("UPDATE pools SET capacity_version=capacity_version+1")
        elif reason == "POOL_PAUSED":
            conn.execute("UPDATE pools SET paused=true")
        else:
            conn.execute("UPDATE pools SET address=%s", (RECEIVER,))
    with pytest.raises(Error) as err, transaction() as conn:
        approve(conn, oid, "admin", Approval(reason="paid", settlement_reference="ref"), snap)
    assert err.value.code == reason
    with transaction() as conn:
        assert not one(conn, "SELECT 1 FROM reservations")
