import importlib.util
from pathlib import Path

import pytest

path = Path(__file__).resolve().parents[2] / "scripts/reconcile_batch.py"
spec = importlib.util.spec_from_file_location("reconcile_batch", path)
batch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(batch)


@pytest.fixture
def purchase():
    expected = dict(tenant_id="t", idempotency_key="k", quote_id="q", receiver="r",
                    payment_mode="auto", payer_address="p")
    order = dict(id="o", quote_id="q", receiver="r", tenant_id="t", status="COMPLETED",
                 stake_sun=1000000, quoted_stake=1000000, reserved_stake=1000000,
                 reservation="RELEASED", price_sun=100, quoted_price=100, base_amount_sun=100,
                 expected_amount_sun=101, amount_sun=101, payment_status="FULFILLED",
                 paid_txid="tx", transfer_txid="tx", event_index=0, payer_address="p",
                 transfer_payer="p", receiver_address="collection", transfer_receiver="collection",
                 network="test", transfer_network="test", delegate_status="CONFIRMED",
                 reclaim_status="CONFIRMED", delegate_sun="1000000", reclaim_sun="1000000",
                 delegate_txid="d", reclaim_txid="c")
    return expected, order


def test_completed_and_missing(purchase):
    expected, order = purchase
    mapping = {("t", "k"): "o"}
    assert batch.reconcile([expected], mapping, [order])["failed_rows"] == 0
    assert batch.reconcile([expected], {}, [])["failed_rows"] == 1
    assert batch.reconcile([expected], mapping, [order, dict(order, id="extra")])["failed_rows"] == 1


@pytest.mark.parametrize("changes", [dict(amount_sun=100), dict(reclaim_sun="1"),
                                     dict(delegate_status="PENDING"), dict(transfer_payer="other")])
def test_inconsistent_records(purchase, changes):
    expected, order = purchase
    assert batch.reconcile([expected], {("t", "k"): "o"}, [dict(order, **changes)])["failed_rows"] == 1


def test_manual_settlement(purchase):
    expected, order = purchase
    expected["payment_mode"] = "manual"
    order.update(payment_id=None, settlement_reference="receipt")
    assert batch.reconcile([expected], {("t", "k"): "o"}, [order])["failed_rows"] == 0
    order["settlement_reference"] = None
    assert batch.reconcile([expected], {("t", "k"): "o"}, [order])["failed_rows"] == 1
