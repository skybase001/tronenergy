from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from tronenergy_domain.models import now
from tronenergy_telegram import repository


@pytest.fixture
def callback(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(repository, "transaction", lambda: nullcontext(conn))
    monkeypatch.setattr(repository, "settings", lambda: SimpleNamespace(bot_id=123))
    row = {"action": "help", "expires_at": now() - timedelta(days=1), "version": 1, "message_id": 42}
    monkeypatch.setattr(repository, "one", lambda *args: row)
    update = {"user_id": 7, "chat_id": 7, "payload": {"callback": "token", "message_id": 42}}
    return row, update, {"version": 10}


@pytest.mark.parametrize(
    "action",
    [
        "help",
        "rent",
        "resources",
        "estimate",
        "orders:0",
        "orders:5",
        "order:abc",
        "again:abc",
        "cancel_order:abc",
    ],
)
def test_old_navigation_is_reusable(callback, action):
    row, update, current = callback
    row["action"] = action
    assert repository.callback_action(update, current) == action
    assert repository.callback_action(update, current) == action


@pytest.mark.parametrize(
    "action",
    [
        "submit",
        "confirm_cancel:abc",
        "resource:ENERGY",
        "token:0",
        "duration:3600",
        "edit_address",
        "requote",
        "unknown",
    ],
)
def test_old_workflow_buttons_stay_strict(callback, action):
    row, update, current = callback
    row["action"] = action
    with pytest.raises(repository.StaleCallback):
        repository.callback_action(update, current)


def test_navigation_still_checks_message_and_missing_record(callback, monkeypatch):
    row, update, current = callback
    row["message_id"] = 43
    with pytest.raises(repository.StaleCallback):
        repository.callback_action(update, current)
    monkeypatch.setattr(repository, "one", lambda *args: None)
    with pytest.raises(repository.StaleCallback):
        repository.callback_action(update, current)


def test_recovering_write_still_requires_matching_version(callback):
    row, update, current = callback
    row["action"] = "submit"
    with pytest.raises(repository.StaleCallback):
        repository.callback_action(update, current, recovering=True)
    current["version"] = row["version"]
    assert repository.callback_action(update, current, recovering=True) == "submit"


def test_navigation_finish_does_not_update_session(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(repository, "transaction", lambda: nullcontext(conn))
    monkeypatch.setattr(repository, "settings", lambda: SimpleNamespace(bot_id=123))
    monkeypatch.setattr(repository, "one", lambda *args: {"version": 7})
    notify = MagicMock()
    monkeypatch.setattr(repository, "notify", notify)
    repository.finish(
        {"user_id": 1, "chat_id": 1, "update_id": 2},
        {"version": 7},
        {"state": "review"},
        "help",
        preserve_session=True,
    )
    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert not any("UPDATE telegram_sessions" in sql for sql in statements)
    assert any("UPDATE telegram_updates" in sql for sql in statements)
    assert notify.call_args.args[5] == 7
