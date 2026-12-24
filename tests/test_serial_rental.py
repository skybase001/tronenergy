import json
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from tronpy import Tron
from tronpy.keys import PrivateKey

spec = spec_from_file_location("serial_rental", Path(__file__).parents[1] / "scripts/serial_rental.py")
runner = module_from_spec(spec)
spec.loader.exec_module(runner)


@pytest.mark.parametrize("failure", ["timeout", "budget", "collector", "wrong_txid"])
def test_serial(tmp_path, monkeypatch, failure):
    monkeypatch.delenv("TE_DATABASE_URL", raising=False)
    wallet = PrivateKey.random()
    payer = wallet.public_key.to_base58check_address()
    collector = PrivateKey.random().public_key.to_base58check_address()
    chain = Tron(network="nile")
    chain.get_latest_solid_block_id = lambda: "00" * 32
    chain.broadcast = Mock(side_effect=TimeoutError)
    cfg = dict(
        payer=payer,
        collector=collector,
        quote={"duration_seconds": 3600},
        max_order_sun=120,
        max_total_sun=100 if failure == "budget" else 300,
    )
    rows = [
        dict(tenant_id="t", receiver=payer, payment_mode="auto", payer_address=payer, idempotency_key=str(i))
        for i in range(2)
    ]
    state = dict(config=cfg, rows=rows)

    def api(req):
        if req.method == "POST":
            i = req.headers["Idempotency-Key"][0]
            if req.url.path.endswith("quotes"):
                return httpx.Response(200, json=dict(quote_id="q" + i, price_sun=100))
            return httpx.Response(202, json=dict(order_id=i))
        i = req.url.path[-1]
        row = state["rows"][int(i)]
        paid = "txid" in row
        p = dict(
            id="p" + i,
            order_id=i,
            asset="TRX",
            network="nile",
            payer_address=payer,
            receiver_address=payer if failure == "collector" else collector,
            expected_amount_sun=110 + int(i),
            base_amount_sun=100,
            status="FULFILLED" if paid else "WAITING",
            paid_txid="bad" if failure == "wrong_txid" else row.get("txid"),
            expires_at=(datetime.now(UTC) + timedelta(minutes=9)).isoformat(),
        )
        return httpx.Response(
            200,
            json=dict(
                payment=p,
                id=i,
                tenant_id="t",
                quote_id="q" + i,
                receiver=payer,
                status="COMPLETED" if paid else "WAITING_PAYMENT",
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(api), base_url="https://test/v1/") as client:

        def run():
            runner.run(tmp_path, state, {"t": "key"}, client, chain, wallet)

        if failure in ("budget", "collector"):
            with pytest.raises(RuntimeError):
                run()
            chain.broadcast.assert_not_called()
            return
        with pytest.raises(TimeoutError):
            run()
        state = json.loads((tmp_path / "state.json").read_text())
        assert state["rows"][0]["txid"] == chain.broadcast.call_args.args[0].txid
        assert "quote_id" not in state["rows"][1]
        chain.broadcast.side_effect = lambda tx: dict(result=True, txid=tx.txid)
        if failure == "wrong_txid":
            with pytest.raises(RuntimeError):
                run()
            assert chain.broadcast.call_count == 1
            return
        run()
        assert chain.broadcast.call_count == 2
        assert len((tmp_path / "batch.csv").read_text().splitlines()) == 3
