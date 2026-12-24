import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from tronpy import Tron
from tronpy.keys import PrivateKey

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
try:
    import serial_rental as runner
finally:
    sys.path.pop(0)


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


def test_simulated_resume(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from tronenergy_domain import config
    from tronenergy_storage import db
    from tronenergy_telegram import repository

    monkeypatch.delenv("TENANT_KEYS", raising=False)
    monkeypatch.setenv("TE_DATABASE_URL", "test")
    monkeypatch.setenv("TE_TG_BOT_ID", "1")
    cfg = {"receiver": PrivateKey.random().public_key.to_base58check_address()}
    args = SimpleNamespace(auto_register=True, users=200, orders_per_user=2)
    assert runner.configure(cfg, args) == {}
    assert cfg["orders"] == 400
    state = runner.simulated_batch(cfg)
    assert len({u["user_id"] for u in state["users"]}) == 200
    path = tmp_path / "state.json"
    runner.save(path, state)
    monkeypatch.setattr(config, "settings", lambda: SimpleNamespace(network="nile"))
    monkeypatch.setattr(repository, "settings", lambda: SimpleNamespace(bot_id=state["bot_id"]))
    registry = {}

    def register(uid, chat):
        assert uid == chat
        registry.setdefault(uid, dict(active=True, chat_id=chat, tenant_id=str(uid)))
        if len(registry) == 2 and not state.get("interrupted"):
            state["interrupted"] = True
            raise TimeoutError
        return registry[uid]

    monkeypatch.setattr(repository, "register", register)
    monkeypatch.setattr(db, "transaction", nullcontext)
    monkeypatch.setattr(db, "one", lambda conn, sql, params: dict(api_key="private-key-" + params[-1]))
    with pytest.raises(TimeoutError):
        runner.register_targets(state, path, {})
    keys = {}
    targets = runner.register_targets(json.loads(path.read_text()), path, keys)
    assert len(registry) == len(keys) == len(targets) == 200
    assert "private-key-" not in path.read_text()
    monkeypatch.setattr(repository, "register", Mock(side_effect=AssertionError))
    assert runner.register_targets(json.loads(path.read_text()), path, {}) == targets
    monkeypatch.setattr(db, "one", lambda *args: None)
    with pytest.raises(RuntimeError, match="active test binding"):
        runner.register_targets(json.loads(path.read_text()), path, {})


def test_metrics_retry_and_resume(tmp_path, monkeypatch):
    metrics = runner.metrics
    state = {"config": {"orders": 1}, "rows": []}
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    replies = iter([503, 200])
    with httpx.Client(
        base_url="https://test/",
        transport=httpx.MockTransport(lambda req: httpx.Response(next(replies), json={"quote_id": "q"})),
    ) as client:
        with pytest.raises(TimeoutError), metrics.recording(tmp_path, state):
            runner.request(client, "private-test-key", "quotes", "token", {})
            with metrics.measure("broadcast"):
                raise TimeoutError
    assert json.loads((tmp_path / "performance.json").read_text(encoding="utf8"))["outcome"] == "interrupted"
    with metrics.recording(tmp_path, state):
        with metrics.measure("register"):
            pass
    report = json.loads((tmp_path / "performance.json").read_text(encoding="utf8"))
    assert report["http_attempts"] == 2
    q = report["metrics_ms"]["quote"]
    assert (q["samples"], q["failed"], q["success_pct"], q["retries"]) == (1, 1, 50, 1)
    assert q["errors"] == {"503": 1}
    assert report["metrics_ms"]["broadcast"]["errors"] == {"TimeoutError": 1}
    assert report["metrics_ms"]["get_order"]["p95"] is None
    assert "private-test-key" not in (tmp_path / "latency.csv").read_text()
    assert "P99" in (tmp_path / "performance.html").read_text(encoding="utf8")
    assert metrics.stats(range(101))["p99"] == 99
    assert metrics.stats([10, 20])["p95"] == 19.5


def test_historical_report(tmp_path, monkeypatch):
    metrics = runner.metrics
    t = datetime.now(UTC)
    monkeypatch.setenv("TE_DATABASE_URL", "test")
    monkeypatch.setattr(
        metrics,
        "events",
        lambda ids: [
            (
                ids[0],
                t,
                t + timedelta(seconds=3615),
                t + timedelta(seconds=10),
                t + timedelta(seconds=16),
                t + timedelta(seconds=3618),
            )
        ],
    )
    state = {"config": {"orders": 1}, "rows": [dict(order_id="o", paid=True, status="COMPLETED")]}
    (tmp_path / "state.json").write_text(json.dumps(state))
    monkeypatch.setattr(sys, "argv", ["serial_rental.py", "--report-only", str(tmp_path)])
    runner.main()
    report = json.loads((tmp_path / "performance.json").read_text(encoding="utf8"))
    assert report["orders_ms"]["o"] == dict(payment=10000, delegation=6000, delivery=16000, reclaim=3000)
    assert report["http_rps"] is None
    assert not (tmp_path / "latency.csv").exists()
