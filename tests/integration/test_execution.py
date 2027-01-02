import hashlib
import time
from copy import deepcopy

import pytest
from google.protobuf.any_pb2 import Any
from tronenergy_chain import execution
from tronenergy_chain.encoding import contract_bytes
from tronenergy_domain.config import settings
from tronenergy_domain.models import Error
from tronenergy_storage.db import one, transaction
from tronpy.keys import PrivateKey
from tronpy.proto import tron_pb2

pytestmark = pytest.mark.integration
OWNER = PrivateKey(bytes.fromhex("01" * 32)).public_key.to_base58check_address()
RECEIVER = PrivateKey(bytes.fromhex("02" * 32)).public_key.to_base58check_address()


def seed():
    with transaction() as conn:
        conn.execute("INSERT INTO pools(id,address) VALUES ('p',%s)", (OWNER,))
        conn.execute("""INSERT INTO quotes(id,tenant_id,resource_type,target_units,stake_sun,duration_seconds,
                        price_sun,price_version,expires_at) VALUES ('q','t','ENERGY',1,2000000,3600,1,'1',now())""")
        conn.execute(
            """INSERT INTO orders(id,tenant_id,quote_id,receiver,resource_type,stake_sun,pool_id,
                        duration_seconds,price_sun,approval_expires_at,target_units,status) VALUES ('o','t','q',%s,'ENERGY',2000000,'p',
                        3600,1,now()+interval '30 minutes',1,'RESERVED')""",
            (RECEIVER,),
        )


class Node:
    def __init__(self):
        self.builds = 0
        self.broadcasts = []
        self.confirmed = False
        self.tx = None

    def network_check(self):
        pass

    def receiver(self, address):
        return {"address": address}

    def capacity(self, *args):
        return 2000000

    def delegated(self, *args):
        return 2000000 if self.confirmed else 0

    def call(self, method, payload=None, solid=False):
        if method == "delegateresource":
            self.builds += 1
            clock = int(time.time() * 1000)
            raw = tron_pb2.Transaction.raw(
                ref_block_bytes=b"ab", ref_block_hash=b"12345678", expiration=clock + 60000, timestamp=clock
            )
            raw.contract.add(
                type=57,
                parameter=Any(
                    type_url="type.googleapis.com/protocol.DelegateResourceContract",
                    value=contract_bytes(OWNER, RECEIVER, "ENERGY", 2000000),
                ),
            )
            wire = raw.SerializeToString()
            self.tx = {
                "raw_data_hex": wire.hex(),
                "txID": hashlib.sha256(wire).hexdigest(),
                "raw_data": {
                    "expiration": clock + 60000,
                    "contract": [
                        {
                            "parameter": {
                                "value": {
                                    "owner_address": OWNER,
                                    "receiver_address": RECEIVER,
                                    "resource": "ENERGY",
                                    "balance": 2000000,
                                }
                            }
                        }
                    ],
                },
            }
            return self.tx
        if method == "broadcasttransaction":
            self.broadcasts.append(deepcopy(payload))
            if len(self.broadcasts) == 1:
                raise Error("RPC_UNAVAILABLE", "response lost", 503, True)
            return {"result": True}
        if method == "gettransactioninfobyid":
            return (
                {"id": self.tx["txID"], "blockNumber": 100, "blockTimeStamp": int(time.time() * 1000)}
                if self.confirmed
                else {}
            )
        if method == "gettransactionbyid":
            return {"txID": self.tx["txID"], "ret": [{"contractRet": "SUCCESS"}]} if self.confirmed else {}
        raise AssertionError(method)


def test_broadcast_timeout_reuses_persisted_signature(database, monkeypatch):
    seed()
    monkeypatch.setenv("TE_BROADCASTING_ENABLED", "true")
    settings.cache_clear()
    node = Node()
    monkeypatch.setattr(execution, "rpc", lambda: node)

    class SignClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, *args, **kw):
            class Response:
                status_code = 200

                def json(self):
                    return {**node.tx, "signature": ["ab" * 65]}

            return Response()

    monkeypatch.setattr(execution.httpx, "Client", SignClient)
    with pytest.raises(Error):
        execution.execute("o", "DELEGATE")
    with transaction() as conn:
        assert one(conn, "SELECT signed_tx FROM chain_operations WHERE order_id='o'")["signed_tx"]
    execution.execute("o", "DELEGATE")
    assert node.builds == 1
    assert node.broadcasts[0] == node.broadcasts[1]
    node.confirmed = True
    assert execution.observe("o:DELEGATE")["status"] == "CONFIRMED"
    assert execution.execute("o", "DELEGATE")["status"] == "CONFIRMED"
    assert len(node.broadcasts) == 2


def test_expired_transaction_is_not_rebuilt(database, monkeypatch):
    seed()
    monkeypatch.setenv("TE_BROADCASTING_ENABLED", "true")
    settings.cache_clear()
    node = Node()
    monkeypatch.setattr(execution, "rpc", lambda: node)
    tx = node.call("delegateresource")
    tx["raw_data"]["expiration"] = 0
    from psycopg.types.json import Jsonb

    with transaction() as conn:
        conn.execute(
            """INSERT INTO chain_operations(id,order_id,action,txid,raw_tx)
                        VALUES ('o:DELEGATE','o','DELEGATE',%s,%s)""",
            (tx["txID"], Jsonb(tx)),
        )
    assert execution.execute("o", "DELEGATE")["status"] == "RECONCILING"
    assert node.builds == 1
    assert not node.broadcasts


class MultiNode(Node):
    def __init__(self):
        super().__init__()
        self.balance = 0
        self.receipts = {}
        self.transactions = {}
        self.height = 100

    def capacity(self, *args):
        return 100_000_000

    def delegated(self, *args):
        return self.balance

    def call(self, method, payload=None, solid=False):
        if method in ("delegateresource", "undelegateresource"):
            self.builds += 1
            clock = int(time.time() * 1000)
            reclaim = method == "undelegateresource"
            raw = tron_pb2.Transaction.raw(
                ref_block_bytes=b"ab",
                ref_block_hash=b"12345678",
                expiration=clock + 60000,
                timestamp=clock + self.builds,
            )
            raw.contract.add(
                type=58 if reclaim else 57,
                parameter=Any(
                    type_url="type.googleapis.com/protocol."
                    + ("UnDelegateResourceContract" if reclaim else "DelegateResourceContract"),
                    value=contract_bytes(OWNER, RECEIVER, "ENERGY", payload["balance"]),
                ),
            )
            wire = raw.SerializeToString()
            self.tx = dict(
                raw_data_hex=wire.hex(),
                txID=hashlib.sha256(wire).hexdigest(),
                raw_data={"expiration": clock + 60000, "contract": [{"parameter": {"value": payload}}]},
            )
            self.transactions[self.tx["txID"]] = payload["balance"] * (-1 if reclaim else 1)
            return self.tx
        if method == "broadcasttransaction":
            self.broadcasts.append(payload)
            return {"result": True}
        if method == "gettransactioninfobyid":
            return self.receipts.get(payload["value"], {})
        if method == "gettransactionbyid":
            return (
                {"txID": payload["value"], "ret": [{"contractRet": "SUCCESS"}]}
                if payload["value"] in self.receipts
                else {}
            )
        raise AssertionError(method)

    def confirm(self, txid):
        self.balance += self.transactions[txid]
        self.height += 1
        self.receipts[txid] = dict(id=txid, blockNumber=self.height, blockTimeStamp=int(time.time() * 1000))


def multi_setup(monkeypatch):
    seed()
    with transaction() as conn:
        conn.execute("""INSERT INTO orders(id,tenant_id,quote_id,receiver,resource_type,stake_sun,pool_id,
            duration_seconds,price_sun,approval_expires_at,target_units,status)
            SELECT 'o2',tenant_id,quote_id,receiver,resource_type,3000000,pool_id,7200,price_sun,
                approval_expires_at,target_units,status FROM orders WHERE id='o'""")
        conn.execute("""INSERT INTO reservations(order_id,pool_id,resource_type,stake_sun,status)
            SELECT id,pool_id,resource_type,stake_sun,'HELD' FROM orders""")
    monkeypatch.setenv("TE_BROADCASTING_ENABLED", "true")
    settings.cache_clear()
    node = MultiNode()
    monkeypatch.setattr(execution, "rpc", lambda: node)
    from unittest.mock import MagicMock

    client = MagicMock()
    client.__enter__.return_value = client
    client.post.return_value.status_code = 200
    client.post.return_value.json.side_effect = lambda: {**node.tx, "signature": ["ab" * 65]}
    monkeypatch.setattr(execution.httpx, "Client", lambda **kw: client)
    return node


def test_multiple_orders_partial_reclaim_and_independent_expiry(database, monkeypatch):
    from tronenergy_rental.service import apply_result, schedule_due

    node = multi_setup(monkeypatch)
    first = execution.execute("o", "DELEGATE")
    with pytest.raises(Error) as caught:
        execution.execute("o2", "DELEGATE")
    assert caught.value.code == "DELEGATION_BUSY"
    assert node.builds == 1
    node.confirm(first["txid"])
    first = execution.observe("o:DELEGATE")
    assert first["status"] == "CONFIRMED"
    # Rental status still RESERVED: confirmed chain deltas must suffice for the next operation.
    second = execution.execute("o2", "DELEGATE")
    node.confirm(second["txid"])
    second = execution.observe("o2:DELEGATE")
    assert second["status"] == "CONFIRMED"
    assert node.balance == 5_000_000
    apply_result("o", "DELEGATE", first)
    apply_result("o2", "DELEGATE", second)
    with transaction() as conn:
        durations = conn.execute(
            "SELECT extract(epoch from expires_at-delivered_at)::int AS seconds FROM orders ORDER BY id"
        ).fetchall()
        assert [r["seconds"] for r in durations] == [3600, 7200]
        conn.execute("UPDATE orders SET expires_at=now()-interval '1 second' WHERE id='o'")
    schedule_due()
    reclaim = execution.execute("o", "RECLAIM")
    node.confirm(reclaim["txid"])
    result = execution.observe("o:RECLAIM")
    assert result["status"] == "CONFIRMED"
    apply_result("o", "RECLAIM", result)
    assert node.balance == 3_000_000
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders WHERE id='o2'")["status"] == "ACTIVE"
        assert one(conn, "SELECT status FROM reservations WHERE order_id='o2'")["status"] == "COMMITTED"
        conn.execute("UPDATE orders SET expires_at=now()-interval '1 second' WHERE id='o2'")
    schedule_due()
    reclaim = execution.execute("o2", "RECLAIM")
    node.confirm(reclaim["txid"])
    result = execution.observe("o2:RECLAIM")
    assert result["status"] == "CONFIRMED"
    apply_result("o2", "RECLAIM", result)
    assert node.balance == 0
    # Old confirmed results are replayed without comparing against today's balance.
    assert execution.observe("o:DELEGATE")["status"] == "CONFIRMED"


def test_unknown_balance_and_reconciliation_block_following_order(database, monkeypatch):
    node = multi_setup(monkeypatch)
    node.balance = 1
    with pytest.raises(Error) as caught:
        execution.execute("o", "DELEGATE")
    assert caught.value.code == "UNTRACKED_DELEGATION"
    assert node.builds == 0
    node.balance = 0
    first = execution.execute("o", "DELEGATE")
    node.confirm(first["txid"])
    node.balance += 1
    assert execution.observe("o:DELEGATE")["status"] == "RECONCILING"
    with pytest.raises(Error) as caught:
        execution.execute("o2", "DELEGATE")
    assert caught.value.code == "DELEGATION_BUSY"
    node.balance -= 1
    assert execution.observe("o:DELEGATE")["status"] == "CONFIRMED"
    execution.execute("o2", "DELEGATE")
    assert node.builds == 2


@pytest.mark.parametrize("legacy", [False, True])
def test_failed_or_legacy_operation_does_not_corrupt_position(database, monkeypatch, legacy):
    node = multi_setup(monkeypatch)
    first = execution.execute("o", "DELEGATE")
    if legacy:
        with transaction() as conn:
            conn.execute("UPDATE chain_operations SET expected_delegated_sun=NULL WHERE id='o:DELEGATE'")
        node.confirm(first["txid"])
        assert execution.observe("o:DELEGATE")["status"] == "CONFIRMED"
    else:
        node.receipts[first["txid"]] = dict(
            id=first["txid"], blockNumber=101, blockTimeStamp=int(time.time() * 1000), result="FAILED"
        )
        assert execution.observe("o:DELEGATE")["status"] == "FAILED"
    second = execution.execute("o2", "DELEGATE")
    node.confirm(second["txid"])
    assert execution.observe("o2:DELEGATE")["status"] == "CONFIRMED"
    assert node.balance == (5_000_000 if legacy else 3_000_000)


def test_concurrent_same_pair_only_builds_one_transaction(database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    node = multi_setup(monkeypatch)

    def attempt(oid):
        try:
            return execution.execute(oid, "DELEGATE")["status"]
        except Error as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, ["o", "o2"]))
    assert results.count("PENDING") == 1
    assert any(r in ("POOL_BUSY", "DELEGATION_BUSY") for r in results)
    assert node.builds == 1


def test_included_delegation_activates_once_and_recovers_after_fork(database, monkeypatch):
    from tronenergy_rental.service import apply_result

    seed()
    with transaction() as conn:
        conn.execute("""INSERT INTO chain_operations(id,order_id,action,txid,expected_delegated_sun)
                        VALUES ('o:DELEGATE','o','DELEGATE','tx',2000000)""")

    class HeadNode:
        visible = True
        solid = False

        def call(self, method, payload=None, solid=False):
            if method == "getnowblock":
                return {"block_header": {"raw_data": {"number": 100}}}
            if not self.visible or (solid and not self.solid):
                return {}
            if method == "gettransactioninfobyid":
                return {"id": "tx", "blockNumber": 100, "blockTimeStamp": 100000}
            return {"txID": "tx", "ret": [{"contractRet": "SUCCESS"}]}

        def delegated(self, *args, solid=True):
            assert solid == self.solid
            return 2000000

    node = HeadNode()
    monkeypatch.setattr(execution, "rpc", lambda: node)

    def observe():
        result = execution.observe("o:DELEGATE")
        apply_result("o", "DELEGATE", result)
        return result["status"]

    assert observe() == observe() == "INCLUDED"
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders")["status"] == "ACTIVE"
        assert one(conn, "SELECT count(*) AS n FROM order_events WHERE type='ACTIVE'")["n"] == 1
    node.visible = False
    assert observe() == "RECONCILING"
    node.visible = node.solid = True
    assert observe() == "CONFIRMED"
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders")["status"] == "ACTIVE"
