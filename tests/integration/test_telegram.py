from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from tronenergy_domain.models import Approval, Error, OrderInput, now
from tronenergy_rental import main as rental
from tronenergy_rental.service import approve, create_order, schedule_due
from tronenergy_storage.db import one, transaction
from tronenergy_telegram import api_client, handlers, worker
from tronenergy_telegram.api_client import RemoteError, action
from tronenergy_telegram.main import app
from tronenergy_telegram.repository import bind, callback_action, digest, ingest, invite, register, session
from tronenergy_telegram.settings import settings

pytestmark = pytest.mark.integration
ADDRESS = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("TE_TG_BOT_ID", "123")
    monkeypatch.setenv("TE_TG_WEBHOOK_SECRET", "test-webhook-secret")
    settings.cache_clear()
    yield
    settings.cache_clear()


def message(uid=1, update_id=1, text="/start"):
    return {
        "update_id": update_id,
        "message": {
            "from": {"id": uid},
            "chat": {"id": uid, "type": "private"},
            "message_id": update_id,
            "text": text,
        },
    }


def seed_quote():
    with transaction() as conn:
        conn.execute("INSERT INTO pools(id,address) VALUES ('pool','owner')")
        conn.execute(
            "INSERT INTO quotes VALUES ('q','tenant','ENERGY',100,2000000,3600,1000,'1',%s,now())",
            (now() + timedelta(seconds=30),),
        )
        return create_order(conn, "tenant", OrderInput(quote_id="q", receiver_address=ADDRESS))["order_id"]


def test_invites_identity_and_expiry(database):
    token = invite("tenant", 1)
    assert not bind(2, 2, token)
    assert bind(1, 1, token)
    assert bind(1, 1, token)  # same update replay
    assert not bind(2, 2, token)
    other = invite("another", 1)
    assert not bind(1, 1, other)
    expired = invite("expired")
    with transaction() as conn:
        conn.execute(
            "UPDATE telegram_invites SET expires_at=now()-interval '1 second' WHERE token_hash=%s",
            (digest(expired),),
        )
    assert not bind(3, 3, expired)


def test_auto_registration_identity_and_revocation(database):
    from tronenergy_api.main import authenticate

    first = register(1, 1)
    assert register(1, 1)["tenant_id"] == first["tenant_id"]
    second = register(2, 2)
    assert first["tenant_id"] != second["tenant_id"]
    with transaction() as conn:
        customers = conn.execute("SELECT * FROM telegram_customers").fetchall()
    assert len(customers) == 2
    assert len({c["api_key"] for c in customers}) == 2
    for customer in customers:
        assert authenticate(customer["api_key"]) == (customer["tenant_id"], False)
    with transaction() as conn:
        conn.execute("UPDATE telegram_bindings SET active=false WHERE user_id=1")
    assert not register(1, 1)["active"]
    key = next(c["api_key"] for c in customers if c["tenant_id"] == first["tenant_id"])
    with pytest.raises(Error):
        authenticate(key)
    token = invite("legacy", 3)
    assert bind(3, 3, token)
    assert register(3, 3)["tenant_id"] == "legacy"


def test_start_registers_without_invitation(database, monkeypatch):
    def menu_api(tenant, method, path):
        if path == "/v1/pricing":
            raise RemoteError("BACKEND_UNAVAILABLE", True)
        return {"network": "nile"}

    monkeypatch.setattr(handlers, "api", menu_api)
    ingest(message())
    assert worker.process_one()
    with transaction() as conn:
        binding = one(conn, "SELECT * FROM telegram_bindings WHERE user_id=1")
        assert binding["active"]
        notification = one(conn, "SELECT * FROM telegram_notifications")
        assert "TronEnergy" in notification["payload"]["text"]
        assert one(conn, "SELECT count(*) AS n FROM telegram_invites")["n"] == 0


def test_webhook_auth_dedup_and_out_of_order(database):
    client = TestClient(app)
    assert client.post("/telegram/webhook", json=message()).status_code == 403
    headers = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
    for i in [2, 1, 2]:
        assert client.post("/telegram/webhook", headers=headers, json=message(update_id=i)).status_code == 200
    group = message(update_id=3)
    group["message"]["chat"]["type"] = "group"
    assert not ingest(group)
    assert client.post("/telegram/webhook", headers=headers, content=b"x" * 65537).status_code == 413
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_updates")["n"] == 2


def test_unknown_write_reuses_original_key(database, monkeypatch):
    binding = {"bot_id": 123, "user_id": 1, "tenant_id": "tenant"}
    calls = []

    def backend(tenant, method, path, body, key):
        calls.append((key, body))
        if len(calls) == 1:
            raise RemoteError("TIMEOUT", True)
        return {"order_id": "order", "status": "PENDING_APPROVAL"}

    monkeypatch.setattr(api_client, "api", backend)
    with pytest.raises(RemoteError):
        action(binding, "operation", "POST", "/v1/orders", {"quote_id": "q"})
    result = action(binding, "operation", "POST", "/v1/orders", {"quote_id": "q"})
    assert action(binding, "operation", "POST", "/v1/orders", {"quote_id": "q"}) == result
    assert calls == [("operation", {"quote_id": "q"})] * 2
    with pytest.raises(ValueError):
        action(binding, "operation", "POST", "/v1/orders", {"quote_id": "different"})


def test_manual_approval_window_and_expiry(database):
    oid = seed_quote()
    with transaction() as conn:
        conn.execute("UPDATE quotes SET expires_at=now()-interval '1 minute'")
        result = approve(
            conn,
            oid,
            "admin",
            Approval(reason="verified", settlement_reference="manual-ref"),
            [{"pool_id": "pool", "version": 0, "max_delegatable_sun": 2000000, "observed_at": now()}],
        )
        assert result["status"] == "RESERVED"
    with transaction() as conn:
        conn.execute("UPDATE quotes SET expires_at=now()+interval '1 minute'")
        second = create_order(conn, "tenant", OrderInput(quote_id="q", receiver_address=ADDRESS))["order_id"]
        conn.execute("UPDATE orders SET approval_expires_at=now()-interval '1 second' WHERE id=%s", (second,))
    with pytest.raises(Error) as error:
        with transaction() as conn:
            approve(conn, second, "admin", Approval(reason="verified", settlement_reference="ref"), [])
    assert error.value.code == "APPROVAL_EXPIRED"
    schedule_due()
    with transaction() as conn:
        assert one(conn, "SELECT status FROM orders WHERE id=%s", (second,))["status"] == "EXPIRED"


def test_order_replay_does_not_need_rpc(database, monkeypatch):
    seed_quote()
    monkeypatch.setattr(rental, "chain", lambda *a: {"account": {"address": ADDRESS}})
    data = OrderInput(quote_id="q", receiver_address=ADDRESS)
    result = rental.create(data, ("tenant", False), "request-key")
    monkeypatch.setattr(rental, "chain", lambda *a: pytest.fail("replay must not access RPC"))
    assert rental.create(data, ("tenant", False), "request-key") == result


@pytest.mark.parametrize("payments_enabled", [False, True])
@pytest.mark.parametrize("package_units", [65000, 131000])
def test_rental_wizard_duplicate_click_and_callback_isolation(database, monkeypatch, payments_enabled, package_units):
    assert bind(1, 1, invite("tenant", 1))
    catalog = {
        "network": "nile",
        "duration_options": [3600],
        "min_target_units": 1,
        "max_target_units": 100000,
        "tokens": [],
        "payments_enabled": payments_enabled,
    }
    posts = []

    def backend(tenant, method, path, body=None, key=""):
        assert tenant == "tenant"
        if path == "/v1/catalog":
            return catalog
        if "/accounts/" in path:
            return {"account": {"address": ADDRESS}}
        posts.append((path, key))
        if path == "/v1/quotes":
            assert body["target_units"] == package_units
            assert body["duration_seconds"] == 3600
            return {
                "quote_id": "q",
                "price_sun": 1000,
                "expires_at": (now() + timedelta(seconds=30)).isoformat(),
            }
        assert path == "/v1/orders"
        if payments_enabled:
            assert body["payer_address"] == "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
            return {
                "order_id": "order",
                "status": "WAITING_PAYMENT",
                "payment": {
                    "status": "WAITING",
                    "network": "nile",
                    "payer_address": body["payer_address"],
                    "receiver_address": ADDRESS,
                    "base_amount_sun": 1000,
                    "expected_amount_sun": 1001,
                    "expires_at": (now() + timedelta(minutes=10)).isoformat(),
                },
            }
        return {"order_id": "order", "status": "PENDING_APPROVAL"}

    monkeypatch.setattr(handlers, "api", backend)
    monkeypatch.setattr(api_client, "api", backend)
    monkeypatch.setattr(worker, "telegram", lambda method, data: {"message_id": 100})

    def send(i, text):
        ingest(message(update_id=i, text=text))
        assert worker.process_one()
        assert worker.send_one()

    def click(i, label, uid=1):
        with transaction() as conn:
            notification = one(
                conn, "SELECT * FROM telegram_notifications WHERE id=%s", (f"update:123:{i - 1}",)
            )
        token = next(
            row[0]["callback_data"]
            for row in notification["payload"]["reply_markup"]["inline_keyboard"]
            if row[0]["text"] == label
        )
        event = {
            "update_id": i,
            "callback_query": {
                "id": str(i),
                "from": {"id": uid},
                "data": token,
                "message": {"message_id": 100, "chat": {"id": uid, "type": "private"}},
            },
        }
        ingest(event)
        assert worker.process_one()
        worker.send_one()
        return event

    send(1, "/rent")
    click(2, "Energy")
    send(3, ADDRESS)
    send(4, "65000")
    click(5, f"{package_units // 1000}K / 1小时")
    event = click(6, "确认下单")
    if payments_enabled:
        assert not [p for p, k in posts if p == "/v1/orders"]
        send(7, "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb")
        event = click(8, "同意尾差并生成付款单")
        with transaction() as conn:
            payload = one(conn, "SELECT payload FROM telegram_notifications WHERE id='update:123:8'")[
                "payload"
            ]
            assert "精确应付 0.001001 TRX" in " ".join(payload["text"].split())
    event["update_id"] = 9
    ingest(event)
    worker.process_one()
    assert len([p for p, k in posts if p == "/v1/orders"]) == 1
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_tracking")["n"] == 1
    forged = {
        "user_id": 2,
        "chat_id": 2,
        "payload": {"callback": event["callback_query"]["data"], "message_id": 100},
    }
    with pytest.raises(ValueError):
        callback_action(forged, session(2))


def test_notifications_429_and_blocking_do_not_change_orders(database, monkeypatch):
    assert bind(1, 1, invite("tenant"))
    from tronenergy_telegram.repository import notify

    with transaction() as conn:
        notify(conn, 1, 1, "test")

    def rate_limit(*args):
        raise RemoteError("TELEGRAM_429", True, delay=60)

    monkeypatch.setattr(worker, "telegram", rate_limit)
    worker.send_one()
    with transaction() as conn:
        row = one(conn, "SELECT * FROM telegram_notifications")
        assert row["status"] == "PENDING" and (row["available_at"] - now()).total_seconds() > 55
        conn.execute("UPDATE telegram_notifications SET available_at=now()")

    def forbidden(*args):
        raise RemoteError("TELEGRAM_403", forbidden=True)

    monkeypatch.setattr(worker, "telegram", forbidden)
    worker.send_one()
    with transaction() as conn:
        assert not one(conn, "SELECT reachable FROM telegram_bindings")["reachable"]
        assert one(conn, "SELECT status FROM telegram_notifications")["status"] == "UNREACHABLE"


def test_crash_after_order_success_recovers_expired_callback(database, monkeypatch):
    from psycopg.types.json import Jsonb
    from tronenergy_telegram.repository import notify

    assert bind(1, 1, invite("tenant"))
    current = session(1)
    with transaction() as conn:
        conn.execute(
            "UPDATE telegram_sessions SET draft=%s,expires_at=now()+interval '1 minute'",
            (Jsonb({"state": "review", "receiver_address": ADDRESS, "quote": {"quote_id": "q"}}),),
        )
        notify(conn, 1, 1, "review", [("confirm", "submit")], current["version"], "review")
        conn.execute("UPDATE telegram_notifications SET message_id=100,status='SENT'")
        payload = one(conn, "SELECT payload FROM telegram_notifications WHERE id='review'")["payload"]
    token = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    ingest(
        {
            "update_id": 1,
            "callback_query": {
                "id": "cb",
                "from": {"id": 1},
                "data": token,
                "message": {"message_id": 100, "chat": {"id": 1, "type": "private"}},
            },
        }
    )
    calls = []

    def backend(tenant, method, path, body=None, key=""):
        if path == "/v1/catalog":
            return {"network": "nile"}
        calls.append(key)
        return {"order_id": "created", "status": "PENDING_APPROVAL"}

    monkeypatch.setattr(handlers, "api", backend)
    monkeypatch.setattr(api_client, "api", backend)
    monkeypatch.setattr(worker, "telegram", lambda *a: {})
    original_finish = handlers.finish

    def crash(*a, **k):
        raise RuntimeError("crash after API result persisted")

    monkeypatch.setattr(handlers, "finish", crash)
    worker.process_one()
    with transaction() as conn:
        assert one(conn, "SELECT status FROM telegram_actions")["status"] == "DONE"
        conn.execute("UPDATE telegram_sessions SET expires_at=now()-interval '1 hour'")
        conn.execute("UPDATE telegram_callbacks SET expires_at=now()-interval '1 hour'")
        conn.execute("UPDATE telegram_updates SET available_at=now()")
    monkeypatch.setattr(handlers, "finish", original_finish)
    worker.process_one()
    assert len(calls) == 1
    with transaction() as conn:
        assert one(conn, "SELECT status FROM telegram_updates")["status"] == "DONE"
        assert one(conn, "SELECT order_id FROM telegram_tracking")["order_id"] == "created"


def test_tracking_deduplicates_and_keeps_manual_refund(database, monkeypatch):
    assert bind(1, 1, invite("tenant"))
    with transaction() as conn:
        conn.execute("INSERT INTO telegram_tracking(bot_id,user_id,order_id) VALUES (123,1,'o')")
    order = {
        "id": "o",
        "status": "FAILED",
        "version": 2,
        "refund_status": "PENDING_MANUAL",
        "duration_seconds": 3600,
    }
    monkeypatch.setattr(worker, "api", lambda *a: order)
    for _ in range(2):
        with transaction() as conn:
            conn.execute("UPDATE telegram_bindings SET next_poll_at=now()")
        assert worker.track_one()
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_notifications")["n"] == 1
        assert not one(conn, "SELECT done FROM telegram_tracking")["done"]
        conn.execute("UPDATE telegram_bindings SET next_poll_at=now()")
    order["refund_status"] = "MANUALLY_REFUNDED"  # same business version
    worker.track_one()
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_notifications")["n"] == 2
        assert one(conn, "SELECT done FROM telegram_tracking")["done"]


def test_tracking_ignores_version_only_changes(database, monkeypatch):
    assert bind(1, 1, invite("tenant"))
    with transaction() as conn:
        conn.execute("INSERT INTO telegram_tracking(bot_id,user_id,order_id) VALUES (123,1,'o')")
    order = {"id": "o", "status": "RECONCILING", "version": 1, "duration_seconds": 3600}
    monkeypatch.setattr(worker, "api", lambda *a: order)
    for version in range(1, 4):
        order["version"] = version
        with transaction() as conn:
            conn.execute("UPDATE telegram_bindings SET next_poll_at=now()")
        assert worker.track_one()
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_notifications")["n"] == 1
        assert not one(conn, "SELECT done FROM telegram_tracking")["done"]
        conn.execute("UPDATE telegram_bindings SET next_poll_at=now()")
    order["status"] = "ACTIVE"
    assert worker.track_one()
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_notifications")["n"] == 2


def test_estimate_failure_releases_queued_cancel(database, monkeypatch):
    from psycopg.types.json import Jsonb

    assert bind(1, 1, invite("tenant"))
    session(1)
    draft = {
        "state": "amount",
        "token": {"symbol": "TRX", "decimals": 6},
        "sender": ADDRESS,
        "receiver": ADDRESS,
    }
    with transaction() as conn:
        conn.execute(
            "UPDATE telegram_sessions SET draft=%s,expires_at=now()+interval '1 hour'", (Jsonb(draft),)
        )
        # Emulate a request already stuck before upgrading the worker.
        conn.execute(
            """INSERT INTO telegram_actions
                     (operation_id,bot_id,user_id,tenant_id,method,path,body)
                     VALUES ('tg:123:1:estimate',123,1,'tenant','POST','/v1/estimates/transfers',%s)""",
            (
                Jsonb(
                    {
                        "kind": "TRX",
                        "sender": ADDRESS,
                        "receiver": ADDRESS,
                        "amount": 1000000,
                        "signatures": 1,
                    }
                ),
            ),
        )
    ingest(message(update_id=1, text="1"))
    ingest(message(update_id=2, text="/cancel"))

    def menu_api(tenant, method, path):
        if path == "/v1/pricing":
            raise RemoteError("BACKEND_UNAVAILABLE", True)
        return {"network": "nile"}

    monkeypatch.setattr(handlers, "api", menu_api)

    def fail(*args):
        raise RemoteError("RPC_REJECTED", True, "rpc-request")

    monkeypatch.setattr(api_client, "api", fail)
    assert worker.process_one()
    assert worker.process_one()
    with transaction() as conn:
        assert one(conn, "SELECT count(*) AS n FROM telegram_updates WHERE status='DONE'")["n"] == 2
        assert one(conn, "SELECT status FROM telegram_actions")["status"] == "REJECTED"
        payload = one(conn, "SELECT payload FROM telegram_notifications WHERE id='update:123:1'")["payload"]
        assert "RPC_REJECTED" in payload["text"]
        assert payload["reply_markup"]["inline_keyboard"][0][0]["text"] == "重新估算"


def test_old_navigation_preserves_current_wizard(database, monkeypatch):
    from psycopg.types.json import Jsonb
    from tronenergy_telegram.repository import notify

    assert bind(1, 1, invite("tenant"))
    current = session(1)
    with transaction() as conn:
        notify(conn, 1, 1, "old menu", [("帮助", "help"), ("确认", "submit")], current["version"], "old-menu")
        conn.execute("UPDATE telegram_notifications SET message_id=42 WHERE id='old-menu'")
        conn.execute("UPDATE telegram_callbacks SET expires_at=now()-interval '1 day'")
        conn.execute(
            "UPDATE telegram_sessions SET version=version+1,draft=%s,expires_at=now()+interval '1 hour'",
            (Jsonb({"state": "resource"}),),
        )
        payload = one(conn, "SELECT payload FROM telegram_notifications WHERE id='old-menu'")["payload"]
    before = session(1)

    def menu_api(tenant, method, path):
        if path == "/v1/pricing":
            raise RemoteError("BACKEND_UNAVAILABLE", True)
        return {"network": "nile"}

    monkeypatch.setattr(handlers, "api", menu_api)
    monkeypatch.setattr(worker, "telegram", lambda *args: True)
    for i, index in enumerate([0, 0, 1], 1):
        ingest(
            {
                "update_id": i,
                "callback_query": {
                    "id": str(i),
                    "from": {"id": 1},
                    "data": payload["reply_markup"]["inline_keyboard"][index][0]["callback_data"],
                    "message": {"message_id": 42, "chat": {"id": 1, "type": "private"}},
                },
            }
        )
        assert worker.process_one()
        after = session(1)
        assert after["version"] == before["version"]
        assert after["draft"] == before["draft"]
        assert after["expires_at"] == before["expires_at"]


def test_home_menu_displays_rental_and_burn_prices(database, monkeypatch):
    assert bind(1, 1, invite("tenant"))
    paths = []

    def backend(tenant, method, path):
        paths.append(path)
        assert method == "GET"
        if path == "/v1/catalog":
            return {"network": "nile", "payments_enabled": True}
        assert path == "/v1/pricing"
        return {
            "energy_unit_trx": "0.000001",
            "bandwidth_unit_trx": "0.000001",
            "one_hour_available": True,
            "energy_quotes": [
                {"units": 65000, "rental_sun": 65000, "burn_sun": 6500000},
                {"units": 131000, "rental_sun": 131000, "burn_sun": 13100000},
            ],
            "burn": {"energy_sun": 100, "observed_at": now().isoformat()},
        }

    monkeypatch.setattr(handlers, "api", backend)
    ingest(message(update_id=1, text="/start"))
    assert worker.process_one()
    with transaction() as conn:
        payload = one(conn, "SELECT payload FROM telegram_notifications WHERE id='update:123:1'")["payload"]
        assert "65K Energy / 1H</b>：0.065 TRX" in payload["text"]
        assert "131K Energy：<s>13.10 TRX</s>" in payload["text"]
        assert payload["reply_markup"]["inline_keyboard"]
        assert one(conn, "SELECT status FROM telegram_updates")["status"] == "DONE"
    assert paths == ["/v1/catalog", "/v1/pricing"]
