from datetime import timedelta

import pytest
from tronenergy_domain.config import settings
from tronenergy_domain.models import Error, OrderInput, now
from tronenergy_rental import payment_worker, payments
from tronenergy_rental.service import cancel, idem
from tronenergy_storage.db import one, transaction

pytestmark = pytest.mark.integration
RECEIVER = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
PAYER = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"


@pytest.fixture
def setup(database, monkeypatch):
    monkeypatch.setenv("TE_PAYMENTS_ENABLED", "true")
    monkeypatch.setenv("TE_PAYMENT_RECEIVER_ADDRESS", RECEIVER)
    monkeypatch.setenv("TE_PAYMENT_START_BLOCK", "100")
    monkeypatch.setenv("TE_GENESIS_BLOCK_ID", "test-genesis")
    settings.cache_clear()
    with transaction() as conn:
        conn.execute("INSERT INTO pools(id,address) VALUES ('p','pool-wallet')")
        conn.execute(
            "INSERT INTO quotes VALUES ('q','t','ENERGY',65000,2000000,3600,1000000,'1',%s,now())",
            (now() + timedelta(minutes=5),),
        )
        conn.execute(
            "INSERT INTO payment_scan_cursors(network,receiver_address,next_block,last_block_time) VALUES ('nile',%s,100,now())",
            (RECEIVER,),
        )
    yield
    settings.cache_clear()


def snapshots(capacity=4000000):
    with transaction() as conn:
        version = one(conn, "SELECT capacity_version FROM pools WHERE id='p'")["capacity_version"]
    return [
        {"pool_id": "p", "capacity_version": version, "observed_at": now(), "max_delegatable_sun": capacity}
    ]


def create(capacity=4000000, tenant="t", payer=PAYER):
    snaps = snapshots(capacity)
    data = OrderInput(quote_id="q", receiver_address=RECEIVER, payer_address=payer)
    with transaction() as conn:
        return payments.create_payment_order(conn, tenant, data, snaps)


def transfer(payment, **changes):
    data = {
        "network": "nile",
        "txid": "tx1",
        "event_index": 0,
        "block_number": 100,
        "block_time": now(),
        "payer_address": PAYER,
        "receiver_address": RECEIVER,
        "amount_sun": payment["expected_amount_sun"],
    }
    data.update(changes)
    return data


def record(data):
    with transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (payments.PAYMENT_LOCK,))
        payments.record_transfer(conn, data)


def test_payment_holds_and_fulfills_once(setup):
    result = create()
    oid, payment = result["order_id"], result["payment"]
    with transaction() as conn:
        assert one(conn, "SELECT status FROM reservations")["status"] == "HELD"
        assert one(conn, "SELECT count(*) AS n FROM outbox_tasks")["n"] == 0
    record(transfer(payment))
    record(transfer(payment))
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM payment_transfers")["n"] == 1
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "PAID"
    with pytest.raises(Error):
        with transaction() as conn:
            cancel(conn, oid, "t", "cancel")
    snaps = snapshots()
    with transaction() as conn:
        payments.fulfill_payment(conn, oid, snaps)
        payments.fulfill_payment(conn, oid, snaps)
        assert one(conn, "SELECT count(*) AS n FROM outbox_tasks")["n"] == 1
        assert one(conn, "SELECT status FROM orders")["status"] == "RESERVED"
    record(transfer(payment, txid="duplicate-payment"))
    with transaction() as conn:
        assert (
            one(conn, "SELECT status FROM payment_transfers WHERE txid='duplicate-payment'")["status"]
            == "REVIEW"
        )


def test_capacity_and_pending_limits_are_atomic(setup):
    with pytest.raises(Error) as exc:
        create(capacity=1)
    assert exc.value.code == "INSUFFICIENT_CAPACITY"
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM orders")["n"] == 0
    create()
    with pytest.raises(Error) as exc:
        create()
    assert exc.value.code == "PAYMENT_ALREADY_PENDING"


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"payer_address": RECEIVER}, "WRONG_PAYER"),
        ({"amount_sun": 1}, "NO_EXACT_PAYMENT"),
        ({"block_number": 99}, "BEFORE_PAYMENT"),
        ({"block_time": now() - timedelta(days=1)}, "BEFORE_PAYMENT"),
        ({"network": "mainnet"}, "NO_EXACT_PAYMENT"),
    ],
)
def test_mismatch_never_credits(setup, changes, reason):
    payment = create()["payment"]
    record(transfer(payment, **changes))
    with transaction() as conn:
        assert one(conn, "SELECT reason FROM payment_transfers")["reason"] == reason
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "WAITING"


def test_expiry_uses_scanned_time_and_late_payment_is_reviewed(setup):
    payment = create()["payment"]
    with transaction() as conn:
        payments.expire_payments(conn, "nile", RECEIVER, payment["expires_at"] - timedelta(seconds=1))
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "WAITING"
        payments.expire_payments(conn, "nile", RECEIVER, payment["expires_at"] + timedelta(seconds=1))
        assert one(conn, "SELECT status FROM reservations")["status"] == "RELEASED"
    record(transfer(payment, block_time=payment["expires_at"] + timedelta(seconds=2)))
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders")["status"] == "PAYMENT_REVIEW"
        assert one(conn, "SELECT count(*) AS n FROM outbox_tasks")["n"] == 0


def test_cancel_and_amount_never_reused(setup, monkeypatch):
    monkeypatch.setattr(payments.secrets, "randbelow", lambda _: 0)
    first = create()
    with transaction() as conn:
        cancel(conn, first["order_id"], "t", "changed mind")
    second = create()
    assert second["payment"]["expected_amount_sun"] != first["payment"]["expected_amount_sun"]
    record(transfer(first["payment"]))
    with transaction() as conn:
        assert (
            one(conn, "SELECT status FROM payment_intents WHERE id=%s", (second["payment"]["id"],))["status"]
            == "WAITING"
        )


def test_paid_capacity_loss_requires_manual_review(setup):
    result = create()
    record(transfer(result["payment"]))
    snaps = snapshots(0)
    with transaction() as conn:
        payments.fulfill_payment(conn, result["order_id"], snaps)
        assert one(conn, "SELECT status FROM orders")["status"] == "PAYMENT_REVIEW"
        assert one(conn, "SELECT refund_status FROM orders")["refund_status"] == "PENDING_MANUAL"
        assert one(conn, "SELECT count(*) AS n FROM outbox_tasks")["n"] == 0


@pytest.mark.parametrize(
    "reservation,reason",
    [
        ("HELD", "INSUFFICIENT_CAPACITY"),
        ("RELEASED", "RESERVATION_NOT_HELD"),
        (None, "RESERVATION_MISSING"),
    ],
)
def test_review_diagnostic_before_release(setup, caplog, reservation, reason):
    import json

    from tronenergy_observability.log import JsonFormatter

    other = create()
    record(transfer(other["payment"]))
    with transaction() as conn:
        payments.fulfill_payment(conn, other["order_id"], snapshots())
        conn.execute(
            """INSERT INTO chain_operations(id,order_id,action,txid,status)
                        VALUES ('op',%s,'DELEGATE','pending-tx','PENDING')""",
            (other["order_id"],),
        )
    result = create()
    record(transfer(result["payment"], txid="tx2"))
    snaps = snapshots(2_000_000)
    with transaction() as conn:
        if reservation is None:
            conn.execute("DELETE FROM reservations WHERE order_id=%s", (result["order_id"],))
        else:
            conn.execute(
                "UPDATE reservations SET status=%s WHERE order_id=%s", (reservation, result["order_id"])
            )
        payments.fulfill_payment(conn, result["order_id"], snaps)
    (entry,) = [r for r in caplog.records if r.msg == "payment_capacity_review"]
    data = json.loads(JsonFormatter().format(entry))
    assert data["reservation_status"] == reservation
    assert data["error_reason"] == reason
    assert data["shortfall_sun"] == (2_000_000 if reservation == "HELD" else 0)
    assert data["candidate_stake_sun"] == 2_000_000
    assert data["candidate_delegations"][0]["txid"] == "pending-tx"


def test_idempotent_payment_creation(setup):
    snaps = snapshots()
    data = OrderInput(quote_id="q", receiver_address=RECEIVER, payer_address=PAYER)
    for _ in range(2):
        with transaction() as conn:
            result = idem(
                conn,
                "t",
                "orders",
                "key",
                data.model_dump(),
                lambda: payments.create_payment_order(conn, "t", data, snaps),
            )
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM payment_intents")["n"] == 1
        assert result["payment"]["status"] == "WAITING"


@pytest.mark.parametrize("fault", [None, "missing_result", "wrong_parent"])
def test_scanner_records_and_resumes_without_broadcast(setup, monkeypatch, fault):
    from tronpy.keys import to_hex_address

    payment = create()["payment"]
    block = {
        "blockID": "block100",
        "block_header": {"raw_data": {"number": 100, "timestamp": int(now().timestamp() * 1000)}},
        "transactions": [
            {
                "txID": "scan-tx",
                "ret": [{"contractRet": "SUCCESS"}],
                "raw_data": {
                    "contract": [
                        {
                            "type": "TransferContract",
                            "parameter": {
                                "value": {
                                    "owner_address": to_hex_address(PAYER),
                                    "to_address": to_hex_address(RECEIVER),
                                    "amount": payment["expected_amount_sun"],
                                }
                            },
                        }
                    ]
                },
            }
        ],
    }

    class Node:
        def network_check(self):
            pass

        def account(self, address):
            return {"address": address}

        def call(self, method, payload=None, solid=False):
            assert solid
            assert method in ("getnowblock", "getblockbynum")
            return block

    monkeypatch.setattr(payment_worker, "rpc", Node)
    if fault:
        if fault == "missing_result":
            block["transactions"][0]["ret"] = []
        else:
            with transaction() as conn:
                conn.execute("UPDATE payment_scan_cursors SET last_block_id='previous'")
            block["block_header"]["raw_data"]["parentHash"] = "wrong"
        with pytest.raises(Error) as exc:
            payment_worker.scan_batch()
        assert exc.value.code == (
            "PAYMENT_RESULT_MISSING" if fault == "missing_result" else "PAYMENT_CHAIN_DISCONTINUITY"
        )
        with transaction() as conn:
            assert one(conn, "SELECT next_block FROM payment_scan_cursors")["next_block"] == 100
            assert one(conn, "SELECT count(*) AS n FROM payment_transfers")["n"] == 0
            assert one(conn, "SELECT status FROM payment_intents")["status"] == "WAITING"
        block["transactions"][0]["ret"] = [{"contractRet": "SUCCESS"}]
        block["block_header"]["raw_data"]["parentHash"] = "previous"
    assert payment_worker.scan_batch()
    assert not payment_worker.scan_batch()
    with transaction() as conn:
        assert one(conn, "SELECT next_block FROM payment_scan_cursors")["next_block"] == 101
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "PAID"


@pytest.mark.parametrize("users,accepted", [(2, 1), (2, 2), (10, 10), (50, 50), (100, 100)])
def test_concurrent_orders_share_snapshot_without_overreservation(setup, users, accepted):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tronpy.keys import to_base58check_address

    capacity = accepted * 2_000_000
    barrier = Barrier(users)
    with transaction() as conn:
        conn.execute(
            """INSERT INTO quotes SELECT 'batch-'||i,'tenant-'||i,resource_type,target_units,stake_sun,
            duration_seconds,price_sun,price_version,expires_at,created_at
            FROM quotes CROSS JOIN generate_series(1,%s::int) i WHERE id='q'""",
            (users,),
        )
    snaps = snapshots(capacity)

    def attempt(i):
        data = OrderInput(
            quote_id=f"batch-{i}",
            receiver_address=RECEIVER,
            payer_address=to_base58check_address(f"41{i:040x}"),
        )
        barrier.wait(timeout=10)
        try:
            with transaction() as conn:
                payments.create_payment_order(conn, f"tenant-{i}", data, snaps)
            return "created"
        except Error as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=users) as executor:
        outcomes = list(executor.map(attempt, range(1, users + 1)))
        assert outcomes.count("created") == accepted
        assert outcomes.count("INSUFFICIENT_CAPACITY") == users - accepted
    with transaction() as conn:
        assert one(conn, "SELECT sum(stake_sun) AS n FROM reservations WHERE status='HELD'")["n"] == capacity
        assert one(conn, "SELECT count(*) AS n FROM payment_intents")["n"] == accepted
        assert one(conn, "SELECT version,capacity_version FROM pools") == dict(
            version=accepted, capacity_version=0
        )


def test_paid_fulfillment_reuses_pre_reservation_snapshot(setup):
    snaps = snapshots()
    result = create()
    record(transfer(result["payment"]))
    with transaction() as conn:
        payments.fulfill_payment(conn, result["order_id"], snaps)
        assert one(conn, "SELECT status FROM orders")["status"] == "RESERVED"


def test_failed_fulfillment_rotates_to_other_orders(setup, monkeypatch):
    first = create()
    record(transfer(first["payment"]))
    with transaction() as conn:
        conn.execute("UPDATE quotes SET resource_type='BANDWIDTH'")
    second = create()
    record(transfer(second["payment"], txid="tx2"))
    paths = []

    def capacity(url, method, path):
        paths.append(path)
        if path.endswith("ENERGY"):
            raise Error("RPC_UNAVAILABLE", "unavailable", 503, True)
        return [{**s, "observed_at": s["observed_at"].isoformat()} for s in snapshots()]

    monkeypatch.setattr(payment_worker, "call", capacity)
    with pytest.raises(Error):
        payment_worker.fulfill_one()
    assert payment_worker.fulfill_one()
    assert paths == ["/internal/capacity/ENERGY", "/internal/capacity/BANDWIDTH"]
    with transaction() as conn:
        assert (
            one(conn, "SELECT status FROM payment_intents WHERE order_id=%s", (first["order_id"],))["status"]
            == "PAID"
        )
        assert (
            one(conn, "SELECT status FROM payment_intents WHERE order_id=%s", (second["order_id"],))["status"]
            == "FULFILLED"
        )


def test_payment_api_replay_and_tenant_isolation(setup, monkeypatch):
    from fastapi.testclient import TestClient
    from tronenergy_rental import main as rental

    def chain(method, path):
        if path.startswith("accounts/"):
            return {"account": {"address": path.split("/")[1]}}
        return [{**s, "observed_at": s["observed_at"].isoformat()} for s in snapshots()]

    monkeypatch.setattr(rental, "chain", chain)
    client = TestClient(rental.app)
    headers = {"X-Internal-Token": "unit-test-internal", "X-Tenant": "t", "Idempotency-Key": "payment-api"}
    body = {"quote_id": "q", "receiver_address": RECEIVER, "payer_address": PAYER}
    first = client.post("/v1/orders", headers=headers, json=body)
    assert first.status_code == 202, first.text
    monkeypatch.setattr(rental, "chain", lambda *a: pytest.fail("replay must not use RPC"))
    assert client.post("/v1/orders", headers=headers, json=body).json() == first.json()
    oid = first.json()["order_id"]
    assert client.get("/v1/orders/" + oid, headers=headers).json()["payment"]["payer_address"] == PAYER
    assert client.get("/v1/orders/" + oid, headers={**headers, "X-Tenant": "other"}).status_code == 404
    assert client.get("/v1/admin/payments/review", headers=headers).status_code == 403


def empty_block(height, timestamp):
    return {
        "blockID": f"block{height}",
        "block_header": {
            "raw_data": {
                "number": height,
                "parentHash": f"block{height - 1}",
                "timestamp": int(timestamp.timestamp() * 1000),
            }
        },
    }


def scanner_node(monkeypatch, head, fetch):
    class Node:
        def network_check(self):
            pass

        def account(self, address):
            return {"address": address}

        def call(self, method, payload=None, solid=False):
            assert solid
            if method == "getnowblock":
                return {"block_header": {"raw_data": {"number": head}}}
            assert method == "getblockbynum"
            return fetch(payload["num"])

    monkeypatch.setattr(payment_worker, "rpc", Node)


def test_parallel_fetch_commits_in_order_and_respects_batch_limit(setup, monkeypatch):
    from threading import Barrier, Event

    monkeypatch.setenv("TE_PAYMENT_SCAN_CONCURRENCY", "4")
    monkeypatch.setenv("TE_PAYMENT_SCAN_BATCH_SIZE", "4")
    settings.cache_clear()
    barrier, later_done = Barrier(4), Event()
    fetched, committed = [], []
    timestamp = now()

    def fetch(height):
        # A sequential implementation cannot pass this barrier.
        barrier.wait(timeout=5)
        if height == 100:
            assert later_done.wait(timeout=5)
        fetched.append(height)
        if height == 103:
            later_done.set()
        return empty_block(height, timestamp + timedelta(seconds=height - 100))

    original = payment_worker.commit_block

    def commit(cfg, height, block):
        result = original(cfg, height, block)
        committed.append(height)
        return result

    monkeypatch.setattr(payment_worker, "commit_block", commit)
    scanner_node(monkeypatch, 200, fetch)
    assert payment_worker.scan_batch()
    assert fetched.index(103) < fetched.index(100)
    assert sorted(fetched) == committed == [100, 101, 102, 103]
    with transaction() as conn:
        cursor = one(conn, "SELECT * FROM payment_scan_cursors")
        assert cursor["next_block"] == 104
        assert cursor["last_block_id"] == "block103"


@pytest.mark.parametrize("fault", ["rpc", "parent", "database"])
def test_batch_failure_commits_prefix_and_resumes_without_skipping(setup, monkeypatch, fault):
    payment = create()["payment"]
    fetched = []
    failed = True
    original_expire = payment_worker.expire_payments

    def fetch(height):
        fetched.append(height)
        if failed and height == 101 and fault == "rpc":
            raise Error("RPC_UNAVAILABLE", "test RPC failure", 503, True)
        block = empty_block(height, payment["expires_at"] + timedelta(seconds=height - 101))
        if failed and height == 101 and fault == "parent":
            block["block_header"]["raw_data"]["parentHash"] = "wrong-parent"
        return block

    def expire(conn, network, receiver, watermark):
        original_expire(conn, network, receiver, watermark)
        if failed and fault == "database" and watermark >= payment["expires_at"] - timedelta(milliseconds=1):
            conn.execute("UPDATE payment_intents SET status='REVIEW'")
            raise RuntimeError("simulated transaction failure")

    monkeypatch.setattr(payment_worker, "expire_payments", expire)
    scanner_node(monkeypatch, 102, fetch)
    with pytest.raises((Error, RuntimeError)):
        payment_worker.scan_batch()
    with transaction() as conn:
        assert one(conn, "SELECT next_block FROM payment_scan_cursors")["next_block"] == 101
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "WAITING"
        assert one(conn, "SELECT status FROM reservations")["status"] == "HELD"
    failed = False
    fetched.clear()
    assert payment_worker.scan_batch()
    assert sorted(fetched) == [101, 102]
    with transaction() as conn:
        assert one(conn, "SELECT next_block FROM payment_scan_cursors")["next_block"] == 103
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "EXPIRED"
    assert not payment_worker.scan_batch()


def test_out_of_order_future_block_cannot_expire_on_time_payment(setup, monkeypatch):
    from threading import Event

    from tronpy.keys import to_hex_address

    payment = create()["payment"]
    later_received = Event()

    def fetch(height):
        block = empty_block(height, payment["expires_at"] + timedelta(seconds=2 * (height - 100) - 1))
        if height == 101:
            later_received.set()
            return block
        assert later_received.wait(timeout=5)
        block["transactions"] = [
            {
                "txID": "timely-payment",
                "ret": [{"contractRet": "SUCCESS"}],
                "raw_data": {
                    "contract": [
                        {
                            "type": "TransferContract",
                            "parameter": {
                                "value": {
                                    "owner_address": to_hex_address(PAYER),
                                    "to_address": to_hex_address(RECEIVER),
                                    "amount": payment["expected_amount_sun"],
                                }
                            },
                        }
                    ]
                },
            }
        ]
        return block

    scanner_node(monkeypatch, 101, fetch)
    assert payment_worker.scan_batch()
    with transaction() as conn:
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "PAID"
        assert one(conn, "SELECT status FROM payment_transfers")["status"] == "MATCHED"
        assert one(conn, "SELECT next_block FROM payment_scan_cursors")["next_block"] == 102


def test_latest_payment_reorg_and_reinclusion(setup, monkeypatch):
    result = create()
    payment = result["payment"]
    block = {
        "blockID": "early",
        "block_header": {"raw_data": {"number": 100, "timestamp": int(now().timestamp() * 1000) + 1}},
        "transactions": [
            {
                "txID": "tx1",
                "ret": [{"contractRet": "SUCCESS"}],
                "raw_data": {
                    "contract": [
                        {
                            "type": "TransferContract",
                            "parameter": {
                                "value": {
                                    "to_address": RECEIVER,
                                    "owner_address": PAYER,
                                    "amount": payment["expected_amount_sun"],
                                }
                            },
                        }
                    ]
                },
            }
        ],
    }

    class Node:
        def call(self, method):
            assert method == "getnowblock"
            return block

    monkeypatch.setattr(payment_worker, "rpc", Node)
    cfg = settings()
    head = payment_worker.scan_latest(None)
    assert payment_worker.scan_latest(head) is None
    with transaction() as conn:
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "PAID"
        assert one(conn, "SELECT finality FROM payment_transfers")["finality"] == "INCLUDED"
        assert one(conn, "SELECT next_block FROM payment_scan_cursors")["next_block"] == 100
    payment_worker.commit_block(cfg, 100, {**block, "blockID": "replacement", "transactions": []})
    with transaction() as conn:
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "REVIEW"
    block["block_header"]["raw_data"].update(number=101, parentHash="replacement")
    payment_worker.commit_block(cfg, 101, block)
    with transaction() as conn:
        assert one(conn, "SELECT finality FROM payment_transfers")["finality"] == "SOLID"
        assert one(conn, "SELECT status FROM payment_intents")["status"] == "PAID"


def test_reflected_held_delegation_frees_one_slot_only(setup):
    from tronpy.keys import to_base58check_address

    # Four units of capacity initially; the node now reports three because
    # order 1 was mined, while all three existing reservations are still HELD.
    with transaction() as conn:
        conn.execute("""INSERT INTO quotes SELECT 'q'||i,'t'||i,resource_type,target_units,stake_sun,
            duration_seconds,price_sun,price_version,expires_at,created_at
            FROM quotes CROSS JOIN generate_series(1,5) i WHERE id='q'""")

    def reserve(i, snaps):
        data = OrderInput(
            quote_id=f"q{i}", receiver_address=RECEIVER, payer_address=to_base58check_address(f"41{i:040x}")
        )
        with transaction() as conn:
            return payments.create_payment_order(conn, f"t{i}", data, snaps)

    initial = snapshots(8_000_000)
    first, _, _ = [reserve(i, initial) for i in range(1, 4)]
    snaps = snapshots(6_000_000)
    with pytest.raises(Error, match="available capacity"):
        reserve(4, snaps)
    snaps[0]["reflected_order_ids"] = [first["order_id"]]
    fourth = reserve(4, snaps)
    with pytest.raises(Error, match="available capacity"):
        reserve(5, snaps)
    record(transfer(fourth["payment"], payer_address=fourth["payment"]["payer_address"]))
    with transaction() as conn:
        payments.fulfill_payment(conn, fourth["order_id"], snaps)
        assert (
            one(conn, "SELECT status FROM orders WHERE id=%s", (fourth["order_id"],))["status"] == "RESERVED"
        )
