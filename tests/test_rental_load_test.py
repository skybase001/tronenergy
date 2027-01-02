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
    import rental_load_test as runner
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


@pytest.mark.parametrize("distinct", [False, True])
def test_simulated_resume(tmp_path, monkeypatch, distinct):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from tronenergy_domain import config
    from tronenergy_storage import db
    from tronenergy_telegram import repository

    monkeypatch.delenv("TENANT_KEYS", raising=False)
    monkeypatch.setenv("TE_DATABASE_URL", "test")
    monkeypatch.setenv("TE_TG_BOT_ID", "1")
    cfg = {"receiver": PrivateKey.random().public_key.to_base58check_address()}
    users = 2 if distinct else 200
    if distinct:
        cfg = {"receivers": [PrivateKey.random().public_key.to_base58check_address() for _ in range(users)]}
    args = SimpleNamespace(auto_register=True, users=users, orders_per_user=2)
    assert runner.configure(cfg, args) == {}
    assert cfg["orders"] == users * 2
    state = runner.simulated_batch(cfg)
    assert len({u["user_id"] for u in state["users"]}) == users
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
    assert len(registry) == len(keys) == len(targets) == users
    assert [address for _, address in targets] == (cfg["receivers"] if distinct else [cfg["receiver"]] * users)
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
    monkeypatch.setattr(sys, "argv", ["rental_load_test.py", "--report-only", str(tmp_path)])
    runner.main()
    report = json.loads((tmp_path / "performance.json").read_text(encoding="utf8"))
    assert report["orders_ms"]["o"] == dict(payment=10000, delegation=6000, delivery=16000, reclaim=3000)
    assert report["http_rps"] is None
    assert not (tmp_path / "latency.csv").exists()


@pytest.mark.parametrize("n,rounds", [(2, 2), (100, 1)])
def test_concurrent_waves(tmp_path, monkeypatch, n, rounds):
    from threading import Barrier

    monkeypatch.delenv("TE_DATABASE_URL", raising=False)
    monkeypatch.setattr(runner, "nile_client", lambda: None)
    keys = {str(i): str(i) for i in range(n)}
    wallets = {k: PrivateKey.random() for k in keys}
    rows = [
        dict(
            tenant_id=k,
            payer_address=wallets[k].public_key.to_base58check_address(),
            receiver="r",
            idempotency_key=str(i),
        )
        for i, k in enumerate(list(keys) * rounds)
    ]
    state = dict(config=dict(orders=n * rounds, concurrency=n, quote={}), rows=rows)
    barrier = Barrier(n, timeout=15)

    def api(req):
        token = req.headers["Idempotency-Key"]
        if req.url.path.endswith("quotes"):
            if int(token.split("-")[0]) >= n:
                assert rows[0]["paid"] and rows[1]["paid"]
            return httpx.Response(200, json=dict(quote_id=token, price_sun=100))
        barrier.wait()
        assert json.loads(req.content)["payer_address"] == rows[int(token)]["payer_address"]
        return httpx.Response(202, json={"order_id": token})

    def settle(client, key, chain, wallet, cfg, row, spent, checkpoint):
        assert wallet == wallets[key]
        row["paid"] = True
        checkpoint()

    monkeypatch.setattr(runner, "settle", settle)
    with httpx.Client(base_url="https://test/", transport=httpx.MockTransport(api)) as client:
        with runner.metrics.recording(tmp_path, state):
            runner.parallel_orders(tmp_path, state, keys, client, wallets)
            runner.parallel_orders(tmp_path, state, keys, client, wallets)
    report = json.loads((tmp_path / "performance.json").read_text(encoding="utf8"))
    assert report["peak_order_requests"] == n
    assert report["metrics_ms"]["create_order"]["samples"] == n * rounds
    assert report["paid"] == n * rounds


def test_funding_resume(tmp_path, monkeypatch):
    from types import SimpleNamespace

    if sys.platform == "win32":
        monkeypatch.setattr(runner, "check_private", lambda path: None)
    master = PrivateKey.random()
    chain = Tron(network="nile")
    chain.get_latest_solid_block_id = lambda: "00" * 32
    chain.broadcast = Mock(side_effect=TimeoutError)
    chain.get_solid_transaction_info = lambda tid: dict(id=tid, blockNumber=1)
    chain.get_account = lambda address: dict(balance=1000)
    cfg = dict(
        payer=master.public_key.to_base58check_address(),
        collector="c",
        users=2,
        orders=2,
        orders_per_user=1,
        max_order_sun=100,
        max_total_sun=200,
        fund_per_wallet_sun=200,
        max_funding_sun=399,
    )
    args = SimpleNamespace(auto_register=True, concurrency=2, fund_wallets=True)
    with pytest.raises(RuntimeError, match="cap"):
        runner.validate_parallel(cfg, args)
    cfg["max_funding_sun"] = 400
    runner.validate_parallel(cfg, args)
    state = dict(config=cfg, users=[dict(tenant_id=k) for k in "ab"])
    old = runner.os.umask(0o077)
    try:
        with pytest.raises(TimeoutError):
            runner.prepare_wallets(tmp_path, state, chain, master)
        state = json.loads((tmp_path / "state.json").read_text())
        assert state["users"][0]["fund_txid"] == chain.broadcast.call_args.args[0].txid
        chain.broadcast.side_effect = lambda tx: dict(result=True, txid=tx.txid)
        wallets = runner.prepare_wallets(tmp_path, state, chain, master)
        assert chain.broadcast.call_count == 2 and wallets["a"] != wallets["b"]
    finally:
        runner.os.umask(old)


def test_sweep_preview_and_resume(tmp_path, monkeypatch):
    if sys.platform == "win32":
        monkeypatch.setattr(runner, "check_private", lambda path: None)

    def address():
        return PrivateKey.random().public_key.to_base58check_address()

    master = address()
    state = dict(
        config=dict(concurrency=2, payer=master, collector=address(), users=2, orders=2), users=[], rows=[]
    )
    report = dict(expected_orders=2, observed_orders=2, failed_rows=0, rows=[])
    vault = tmp_path / "wallets"
    vault.mkdir(mode=0o700)
    balances = {}
    for i in range(2):
        key = PrivateKey.random()
        addr = key.public_key.to_base58check_address()
        path = vault / f"{i}.key"
        runner.save(path, key.hex())
        path.chmod(0o600)
        balances[addr] = [2500000, 900000][i]
        state["users"].append(dict(payer=addr, tenant_id=str(i), funded=True))
        state["rows"].append(
            dict(
                order_id=str(i),
                tenant_id=str(i),
                payer_address=addr,
                status="COMPLETED",
                paid=True,
                txid=str(i),
            )
        )
        report["rows"].append(
            dict(
                response_order_id=str(i),
                tenant_id=str(i),
                payer_address=addr,
                errors=[],
                orders=[dict(paid_txid=str(i))],
            )
        )
    runner.save(tmp_path / "report.json", report)
    chain = Tron(network="nile")
    chain.get_account = lambda addr: dict(balance=balances[addr])
    chain.get_latest_solid_block_id = lambda: "00" * 32
    chain.broadcast = Mock(side_effect=TimeoutError)
    chain.get_solid_transaction_info = lambda tid: dict(id=tid, blockNumber=123, fee=100)

    def sweep(send=True, destination=master):
        runner.sweep_wallets(tmp_path, state, chain, destination, 1000000, send)

    sweep(False)
    assert not (tmp_path / "sweep.json").exists()
    with pytest.raises(RuntimeError, match="original"):
        sweep(destination=address())
    state["rows"][0]["status"] = "ACTIVE"
    with pytest.raises(RuntimeError, match="Unreconciled"):
        sweep()
    state["rows"][0]["status"] = "COMPLETED"
    chain.broadcast.assert_not_called()
    with pytest.raises(TimeoutError):
        sweep()
    ledger = json.loads((tmp_path / "sweep.json").read_text())
    assert ledger["wallets"][state["users"][0]["payer"]]["txid"] == chain.broadcast.call_args.args[0].txid
    sweep()
    sweep()
    assert chain.broadcast.call_count == 1
    ledger = json.loads((tmp_path / "sweep.json").read_text())
    assert ledger["confirmed_sun"] == 1500000
    assert ledger["wallets"][state["users"][1]["payer"]]["status"] == "skipped"


@pytest.mark.parametrize("code,ttl,last_status,expected", [
    ("INSUFFICIENT_CAPACITY", 60, 202, [409, 202]),
    ("INSUFFICIENT_CAPACITY", 60, 409, [409, 409]),
    ("INSUFFICIENT_CAPACITY", 3, 202, [409]),
    ("CAPACITY_VERSION_CONFLICT", 60, 202, [409]),
])
def test_capacity_retry(tmp_path, monkeypatch, code, ttl, last_status, expected):
    import csv

    sleep = Mock()
    monkeypatch.setattr(runner.time, "sleep", sleep)
    row = {"idempotency_key": "test-key", "receiver": "receiver"}
    cfg = {"payer": "payer", "quote": {}, "orders": 1}
    calls = []

    def respond(req):
        if req.url.path == "/quotes":
            return httpx.Response(200, json={"quote_id": "q", "price_sun": 10,
                                  "expires_at": (datetime.now(UTC) + timedelta(seconds=ttl)).isoformat()})
        calls.append((req.headers["Idempotency-Key"], req.content))
        status = 409 if len(calls) == 1 else last_status
        return httpx.Response(status, json={"code": code} if status == 409 else {"order_id": "ok"})

    with httpx.Client(base_url="https://test/", transport=httpx.MockTransport(respond)) as client:
        with runner.metrics.recording(tmp_path, {"config": cfg, "rows": [row]}):
            if expected[-1] == 202:
                runner.issue(client, "key", cfg, row, lambda: None)
                assert row["order_id"] == "ok"
            else:
                with pytest.raises(RuntimeError, match=code):
                    runner.issue(client, "key", cfg, row, lambda: None)
    if len(expected) == 2:
        sleep.assert_called_once_with(6)
        assert calls[0] == calls[1]
    else:
        sleep.assert_not_called()
    with (tmp_path / "latency.csv").open() as f:
        samples = [r for r in csv.DictReader(f) if r["operation"] == "create_order"]
    assert [int(r["result"]) for r in samples] == expected
    assert [int(r["attempt"]) for r in samples] == list(range(1, len(expected) + 1))
