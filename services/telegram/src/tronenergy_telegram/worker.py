import hashlib
import json
import logging
import random
import time
from datetime import timedelta

from tronenergy_domain.models import now
from tronenergy_observability.log import configure
from tronenergy_storage.db import one, pool, transaction

from .api_client import RemoteError, api, telegram
from .handlers import STATES, handle
from .repository import StaleCallback, finish, notify, session, user_lock
from .settings import settings

log = logging.getLogger("telegram-worker")


def process_one():
    with transaction() as conn:
        rows = conn.execute(
            """SELECT DISTINCT user_id FROM telegram_updates
                             WHERE bot_id=%s AND status='PENDING' AND available_at<=now() LIMIT 50""",
            (settings().bot_id,),
        ).fetchall()
    for candidate in rows:
        with user_lock(candidate["user_id"]) as locked:
            if not locked:
                continue
            with transaction() as conn:
                # Earlier unknown results block subsequent input for this user, including /cancel.
                update = one(
                    conn,
                    "SELECT * FROM telegram_updates WHERE bot_id=%s AND user_id=%s AND status='PENDING' ORDER BY update_id LIMIT 1",
                    (settings().bot_id, candidate["user_id"]),
                )
            if not update or update["available_at"] > now():
                continue
            if update["payload"].get("callback_id"):
                try:
                    telegram("answerCallbackQuery", {"callback_query_id": update["payload"]["callback_id"]})
                except RemoteError:
                    pass
            try:
                handle(update)
                log.info("update_processed", extra={"update_id": update["update_id"]})
            except StaleCallback as exc:
                current = session(update["user_id"])
                finish(
                    update, current, current["draft"], str(exc), [("打开菜单", "help")], preserve_session=True
                )
            except ValueError:
                finish(update, session(update["user_id"]), {}, "页面已过期，请使用 /start。")
            except Exception as exc:
                delay = (
                    max(getattr(exc, "delay", 0), min(300, 2 ** min(update["attempts"], 8))) + random.random()
                )
                with transaction() as conn:
                    conn.execute(
                        "UPDATE telegram_updates SET attempts=attempts+1,available_at=%s WHERE bot_id=%s AND update_id=%s",
                        (now() + timedelta(seconds=delay), settings().bot_id, update["update_id"]),
                    )
                    if update["attempts"] == 0:
                        notify(
                            conn,
                            update["user_id"],
                            update["chat_id"],
                            "正在核实请求结果，请稍候。系统会沿用原请求重试，请勿重复下单。",
                            notification_id=f"retry:{settings().bot_id}:{update['update_id']}",
                        )
                log.warning(
                    "update_retry",
                    extra={
                        "update_id": update["update_id"],
                        "error_type": type(exc).__name__,
                        "error_code": getattr(exc, "code", "INTERNAL"),
                        "request_id": getattr(exc, "request_id", None),
                    },
                )
            return True
    return False


def send_one():
    with transaction() as conn:
        rows = conn.execute(
            "SELECT user_id FROM telegram_notifications WHERE bot_id=%s AND status='PENDING' AND available_at<=now() ORDER BY available_at LIMIT 50",
            (settings().bot_id,),
        ).fetchall()
    for candidate in rows:
        with user_lock(candidate["user_id"]) as locked:
            if not locked:
                continue
            with transaction() as conn:
                row = one(
                    conn,
                    "SELECT * FROM telegram_notifications WHERE bot_id=%s AND user_id=%s AND status='PENDING' AND available_at<=now() ORDER BY created_at LIMIT 1",
                    (settings().bot_id, candidate["user_id"]),
                )
                binding = one(
                    conn,
                    "SELECT * FROM telegram_bindings WHERE bot_id=%s AND user_id=%s",
                    (settings().bot_id, candidate["user_id"]),
                )
                if not row:
                    continue
                if binding and (not binding["active"] or not binding["reachable"]):
                    conn.execute(
                        "UPDATE telegram_notifications SET status='UNREACHABLE' WHERE id=%s", (row["id"],)
                    )
                    return True
            try:
                result = telegram("sendMessage", row["payload"])
                with transaction() as conn:
                    conn.execute(
                        "UPDATE telegram_notifications SET status='SENT',message_id=%s WHERE id=%s",
                        (result["message_id"], row["id"]),
                    )
                log.info("notification_sent")
            except RemoteError as exc:
                with transaction() as conn:
                    status = (
                        "UNREACHABLE"
                        if exc.forbidden
                        else ("BLOCKED" if not exc.retryable or row["attempts"] >= 9 else "PENDING")
                    )
                    conn.execute(
                        "UPDATE telegram_notifications SET status=%s,attempts=attempts+1,available_at=%s WHERE id=%s",
                        (
                            status,
                            now()
                            + timedelta(
                                seconds=max(exc.delay, min(300, 2 ** min(row["attempts"], 8)))
                                + random.random()
                            ),
                            row["id"],
                        ),
                    )
                    if exc.forbidden:
                        conn.execute(
                            "UPDATE telegram_bindings SET reachable=false WHERE bot_id=%s AND user_id=%s",
                            (settings().bot_id, row["user_id"]),
                        )
                log.warning("notification_retry", extra={"error_code": exc.code})
            return True
    return False


def track_one():
    # Round-robin one order per tenant per interval: query load stays bounded as order count grows.
    with transaction() as conn:
        binding = one(
            conn,
            """SELECT b.* FROM telegram_bindings b WHERE bot_id=%s AND active AND reachable
                      AND next_poll_at<=now() AND EXISTS (SELECT 1 FROM telegram_tracking t WHERE t.bot_id=b.bot_id AND t.user_id=b.user_id AND NOT t.done)
                      ORDER BY next_poll_at LIMIT 1""",
            (settings().bot_id,),
        )
    if not binding:
        return False
    with user_lock(binding["user_id"]) as locked:
        if not locked:
            return False
        with transaction() as conn:
            claimed = conn.execute(
                "UPDATE telegram_bindings SET next_poll_at=%s WHERE bot_id=%s AND user_id=%s AND next_poll_at<=now() RETURNING user_id",
                (
                    now() + timedelta(seconds=settings().order_poll_seconds + random.uniform(0, 3)),
                    settings().bot_id,
                    binding["user_id"],
                ),
            ).fetchone()
            if not claimed:
                return False
            tracked = one(
                conn,
                "SELECT * FROM telegram_tracking WHERE bot_id=%s AND user_id=%s AND NOT done ORDER BY polled_at NULLS FIRST LIMIT 1",
                (settings().bot_id, binding["user_id"]),
            )
        if not tracked:
            return False
        try:
            order = api(binding["tenant_id"], "GET", "/v1/orders/" + tracked["order_id"])
            expiry = datetime_value(order.get("expires_at"))
            soon = (
                order["status"] == "ACTIVE"
                and order["duration_seconds"] > 600
                and expiry is not None
                and 0 < (expiry - now()).total_seconds() <= 300
            )
            fingerprint = hashlib.sha256(
                json.dumps(
                    [
                        order["status"],
                        order.get("version"),
                        order.get("refund_status"),
                        (order.get("payment") or {}).get("status"),
                        soon,
                    ]
                ).encode()
            ).hexdigest()
            done = (
                order["status"] in ("COMPLETED", "CANCELLED", "EXPIRED", "FAILED")
                and order.get("refund_status") != "PENDING_MANUAL"
            )
            with transaction() as conn:
                if fingerprint != tracked["last_fingerprint"]:
                    message = (
                        "租赁即将在 5 分钟内到期" if soon else STATES.get(order["status"], order["status"])
                    )
                    payment_status = (order.get("payment") or {}).get("status")
                    if payment_status == "PAID":
                        message = "付款已确认，正在安排资源交付，请勿重复付款。"
                    elif payment_status == "REVIEW":
                        message = "付款需要运营核实，请联系客服，勿重复付款。"
                    notify(
                        conn,
                        binding["user_id"],
                        binding["chat_id"],
                        f"<b>订单：</b><code>{order['id']}</code>\n{message}\n<b>退款登记：</b><code>{order.get('refund_status') or '无'}</code>\n<b>使用 /orders 查看详情。</b>",
                        notification_id=f"order:{settings().bot_id}:{binding['user_id']}:{order['id']}:{fingerprint}",
                    )
                conn.execute(
                    "UPDATE telegram_tracking SET last_fingerprint=%s,done=%s,polled_at=now() WHERE bot_id=%s AND user_id=%s AND order_id=%s",
                    (fingerprint, done, settings().bot_id, binding["user_id"], order["id"]),
                )
        except RemoteError as exc:
            log.warning("tracking_retry", extra={"error_code": exc.code, "request_id": exc.request_id})
            with transaction() as conn:
                conn.execute(
                    "UPDATE telegram_tracking SET polled_at=now() WHERE bot_id=%s AND user_id=%s AND order_id=%s",
                    (settings().bot_id, binding["user_id"], tracked["order_id"]),
                )
    return True


def datetime_value(value):
    from datetime import datetime

    return datetime.fromisoformat(value) if value else None


def main():
    configure(settings().log_level, service="telegram-worker")
    # Both httpx INFO and httpcore DEBUG contain token-bearing Telegram URLs.
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        while True:
            try:
                process_one()
                send_one()
                track_one()
            except Exception as exc:
                log.warning("worker_retry", extra={"error_type": type(exc).__name__})
            time.sleep(0.25)
    finally:
        pool().close()


if __name__ == "__main__":
    main()
