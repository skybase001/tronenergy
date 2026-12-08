import hashlib
import secrets
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from tronenergy_domain.models import now
from tronenergy_storage.db import one, pool, transaction

from .settings import settings


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def user_lock(user_id):
    """Session advisory lock survives short commits, not connection death.

    No SQL transaction spans network I/O. Durable action keys protect remote writes;
    session compare-and-swap also rejects a stale worker after connection loss.
    """
    key = int.from_bytes(
        hashlib.sha256(f"tg:{settings().bot_id}:{user_id}".encode()).digest()[:8], "big", signed=True
    )
    with pool().connection() as conn:
        locked = one(conn, "SELECT pg_try_advisory_lock(%s) AS acquired", (key,))["acquired"]
        conn.commit()
        try:
            yield locked
        finally:
            if locked:
                conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
                conn.commit()


def ingest(update):
    if type(update.get("update_id")) is not int:
        return False
    callback = update.get("callback_query")
    message = (callback or {}).get("message") if callback else update.get("message")
    sender = (callback or message or {}).get("from", {})
    chat = (message or {}).get("chat", {})
    if (
        chat.get("type") != "private"
        or sender.get("is_bot")
        or type(sender.get("id")) is not int
        or chat.get("id") != sender["id"]
    ):
        return False
    # Only normalized fields are retained; attachments and full Telegram profiles are discarded.
    payload = {"text": str((message or {}).get("text", ""))[:512], "message_id": message.get("message_id")}
    if callback:
        payload = {
            "callback": str(callback.get("data", ""))[:64],
            "callback_id": str(callback.get("id", ""))[:128],
            "message_id": message.get("message_id"),
        }
    with transaction() as conn:
        inserted = conn.execute(
            """INSERT INTO telegram_updates(bot_id,update_id,user_id,chat_id,payload)
                      VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING update_id""",
            (settings().bot_id, update["update_id"], sender["id"], chat["id"], Jsonb(payload)),
        ).fetchone()
    return bool(inserted)


def invite(tenant, expected_user=None):
    token = secrets.token_urlsafe(24)
    with transaction() as conn:
        conn.execute(
            "INSERT INTO telegram_invites VALUES (%s,%s,%s,%s,%s,NULL,NULL)",
            (
                digest(token),
                settings().bot_id,
                tenant,
                expected_user,
                now() + timedelta(seconds=settings().invite_ttl_seconds),
            ),
        )
        conn.execute(
            "INSERT INTO telegram_audit(bot_id,user_id,action,target) VALUES (%s,%s,'INVITE_CREATED',%s)",
            (settings().bot_id, expected_user, tenant),
        )
    return token


def bind(user, chat, token):
    try:
        return bind_invite(user, chat, token)
    except UniqueViolation:
        # Different user locks can race on the same tenant. The unique index wins;
        # the losing invite remains unconsumed instead of retrying indefinitely.
        return False


def bind_invite(user, chat, token):
    with transaction() as conn:
        row = one(
            conn,
            "SELECT * FROM telegram_invites WHERE token_hash=%s AND bot_id=%s FOR UPDATE",
            (digest(token), settings().bot_id),
        )
        if not row or row["expires_at"] <= now() or row["expected_user_id"] not in (None, user):
            return False
        if row["consumed_by"] is not None:
            return row["consumed_by"] == user and bool(
                one(
                    conn,
                    "SELECT 1 FROM telegram_bindings WHERE bot_id=%s AND user_id=%s AND tenant_id=%s AND active",
                    (settings().bot_id, user, row["tenant_id"]),
                )
            )
        existing = one(
            conn,
            "SELECT * FROM telegram_bindings WHERE bot_id=%s AND (user_id=%s OR tenant_id=%s) FOR UPDATE",
            (settings().bot_id, user, row["tenant_id"]),
        )
        if existing:
            return False
        conn.execute(
            "INSERT INTO telegram_bindings(bot_id,user_id,chat_id,tenant_id) VALUES (%s,%s,%s,%s)",
            (settings().bot_id, user, chat, row["tenant_id"]),
        )
        conn.execute(
            "UPDATE telegram_invites SET consumed_by=%s,consumed_at=now() WHERE token_hash=%s",
            (user, digest(token)),
        )
        conn.execute(
            "INSERT INTO telegram_audit(bot_id,user_id,action,target) VALUES (%s,%s,'BOUND',%s)",
            (settings().bot_id, user, row["tenant_id"]),
        )
    return True


def register(user, chat):
    """Create one isolated customer atomically; never reactivate a revoked binding."""
    bot = settings().bot_id
    with transaction() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            (
                int.from_bytes(
                    hashlib.sha256(f"register:{bot}:{user}".encode()).digest()[:8], "big", signed=True
                ),
            ),
        )
        existing = one(conn, "SELECT * FROM telegram_bindings WHERE bot_id=%s AND user_id=%s", (bot, user))
        if existing:
            return existing
        tenant = "tg-" + str(uuid4())
        key = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO telegram_customers(tenant_id,api_key,api_key_hash) VALUES (%s,%s,%s)",
            (tenant, key, digest(key)),
        )
        binding = one(
            conn,
            "INSERT INTO telegram_bindings(bot_id,user_id,chat_id,tenant_id) VALUES (%s,%s,%s,%s) RETURNING *",
            (bot, user, chat, tenant),
        )
        conn.execute(
            "INSERT INTO telegram_audit(bot_id,user_id,action,target) VALUES (%s,%s,'REGISTERED',%s)",
            (bot, user, tenant),
        )
        return binding


def session(user):
    with transaction() as conn:
        conn.execute(
            "INSERT INTO telegram_sessions(bot_id,user_id,expires_at) VALUES (%s,%s,now()) ON CONFLICT DO NOTHING",
            (settings().bot_id, user),
        )
        row = one(
            conn, "SELECT * FROM telegram_sessions WHERE bot_id=%s AND user_id=%s", (settings().bot_id, user)
        )
    return row


def notify(conn, user, chat, text, buttons=(), version=0, notification_id=None):
    nid = notification_id or str(uuid4())
    # Insert intent before callbacks for the foreign key; all commit together.
    inserted = conn.execute(
        "INSERT INTO telegram_notifications(id,bot_id,user_id,chat_id,payload) VALUES (%s,%s,%s,%s,'{}') ON CONFLICT DO NOTHING RETURNING id",
        (nid, settings().bot_id, user, chat),
    ).fetchone()
    if not inserted:
        return
    keyboard = []
    for item in buttons:
        # Existing flat button pairs retain one button per row; menus can group rows.
        row = [item] if isinstance(item[0], str) else item
        keyboard_row = []
        for label, action in row:
            token = secrets.token_urlsafe(18)
            conn.execute(
                "INSERT INTO telegram_callbacks VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    digest(token),
                    settings().bot_id,
                    user,
                    chat,
                    nid,
                    version,
                    action,
                    now() + timedelta(seconds=settings().session_ttl_seconds),
                ),
            )
            keyboard_row.append({"text": label, "callback_data": token})
        keyboard.append(keyboard_row)
    payload = {"chat_id": chat, "text": text[:4000], "parse_mode": "HTML"}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    conn.execute("UPDATE telegram_notifications SET payload=%s WHERE id=%s", (Jsonb(payload), nid))


class StaleCallback(ValueError):
    """A missing or stale callback, not a failure of the current draft."""


def reusable_action(action):
    if action in {"help", "rent", "resources", "estimate"}:
        return True
    kind, separator, value = action.partition(":")
    if not separator or not value:
        return False
    if kind == "orders":
        return value.isascii() and value.isdecimal() and int(value) <= 10000
    return kind in {"order", "again", "cancel_order"}


def callback_action(update, current, recovering=False):
    with transaction() as conn:
        row = one(
            conn,
            """SELECT c.*,n.message_id FROM telegram_callbacks c JOIN telegram_notifications n ON n.id=c.notification_id
                   WHERE c.token_hash=%s AND c.bot_id=%s AND c.user_id=%s AND c.chat_id=%s""",
            (digest(update["payload"]["callback"]), settings().bot_id, update["user_id"], update["chat_id"]),
        )
    if not row or row["message_id"] != update["payload"].get("message_id"):
        raise StaleCallback("按钮已失效，请使用 /start 打开菜单。")
    if not reusable_action(row["action"]) and (
        (row["expires_at"] <= now() and not recovering) or row["version"] != current["version"]
    ):
        raise StaleCallback("此操作属于旧页面，请使用当前流程的最新按钮。")
    return row["action"]


def finish(update, current, draft, text, buttons=(), order_id=None, *, preserve_session=False):
    with transaction() as conn:
        if preserve_session:
            updated = one(
                conn,
                "SELECT version FROM telegram_sessions WHERE bot_id=%s AND user_id=%s AND version=%s FOR UPDATE",
                (settings().bot_id, update["user_id"], current["version"]),
            )
        else:
            updated = conn.execute(
                """UPDATE telegram_sessions SET version=version+1,draft=%s,expires_at=%s
                       WHERE bot_id=%s AND user_id=%s AND version=%s RETURNING version""",
                (
                    Jsonb(draft),
                    now() + timedelta(seconds=settings().session_ttl_seconds),
                    settings().bot_id,
                    update["user_id"],
                    current["version"],
                ),
            ).fetchone()
        if not updated:
            raise RuntimeError("stale session owner")
        if order_id:
            conn.execute(
                "INSERT INTO telegram_tracking(bot_id,user_id,order_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (settings().bot_id, update["user_id"], order_id),
            )
        notify(
            conn,
            update["user_id"],
            update["chat_id"],
            text,
            buttons,
            updated["version"],
            f"update:{settings().bot_id}:{update['update_id']}",
        )
        conn.execute(
            "UPDATE telegram_updates SET status='DONE',payload='{}' WHERE bot_id=%s AND update_id=%s",
            (settings().bot_id, update["update_id"]),
        )
