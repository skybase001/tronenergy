"""Explicit operator commands; no webhook registration at service startup."""

import argparse
import json
import logging
import re
import time
from pathlib import Path

from tronenergy_observability.log import configure
from tronenergy_storage.db import one, pool, transaction

from .api_client import RemoteError, telegram
from .repository import ingest, invite, user_lock
from .settings import settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=["invite", "revoke", "register-webhook", "delete-webhook", "poll", "cleanup", "status"],
    )
    parser.add_argument("--tenant")
    parser.add_argument("--user-id", type=int)
    args = parser.parse_args()
    configure(service="telegram-cli")
    cfg = settings()
    try:
        if args.command == "invite":
            if not args.tenant:
                parser.error("--tenant required")
            credentials = json.loads(Path(cfg.credentials_file).read_text(encoding="utf-8"))
            if not credentials.get(args.tenant):
                parser.error("tenant customer credential is not configured")
            token = invite(args.tenant, args.user_id)
            print("Private one-time invitation (send to customer privately): /start " + token)
        elif args.command == "revoke":
            if not args.user_id:
                parser.error("--user-id required")
            with user_lock(args.user_id) as locked:
                if not locked:
                    parser.error("user operation in progress; retry shortly")
                with transaction() as conn:
                    conn.execute(
                        "UPDATE telegram_bindings SET active=false WHERE bot_id=%s AND user_id=%s",
                        (cfg.bot_id, args.user_id),
                    )
                    conn.execute(
                        "INSERT INTO telegram_audit(bot_id,user_id,action) VALUES (%s,%s,'REVOKED')",
                        (cfg.bot_id, args.user_id),
                    )
        elif args.command in ("register-webhook", "delete-webhook", "poll"):
            bot = telegram("getMe", {})
            if bot["id"] != cfg.bot_id:
                parser.error("BOT_ID does not match BOT_TOKEN")
            if args.command == "register-webhook":
                secret = cfg.webhook_secret.get_secret_value()
                if (
                    cfg.mode != "webhook"
                    or not cfg.webhook_public_url.startswith("https://")
                    or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret)
                ):
                    parser.error("webhook mode, HTTPS public URL and 32+ character URL-safe secret required")
                telegram(
                    "setWebhook",
                    {
                        "url": cfg.webhook_public_url,
                        "secret_token": secret,
                        "allowed_updates": ["message", "callback_query"],
                        "drop_pending_updates": False,
                    },
                )
            elif args.command == "delete-webhook":
                telegram("deleteWebhook", {"drop_pending_updates": False})
            else:
                if cfg.mode != "polling" or telegram("getWebhookInfo", {}).get("url"):
                    parser.error("polling mode required; explicitly delete webhook first")
                with user_lock(-1) as locked:
                    if not locked:
                        parser.error("another poller is running")
                    offset = None
                    while True:
                        try:
                            updates = telegram(
                                "getUpdates",
                                {
                                    "offset": offset,
                                    "timeout": 30,
                                    "allowed_updates": ["message", "callback_query"],
                                },
                            )
                            for update in updates:
                                ingest(update)  # Only acknowledge the offset after durable insertion.
                                offset = update["update_id"] + 1
                        except RemoteError as exc:
                            logging.getLogger("telegram-poller").warning(
                                "poll_retry", extra={"error_code": exc.code}
                            )
                            time.sleep(min(60, exc.delay))
        elif args.command == "cleanup":
            with transaction() as conn:
                conn.execute(
                    "DELETE FROM telegram_callbacks WHERE expires_at<now()-interval '7 days' AND NOT EXISTS (SELECT 1 FROM telegram_updates u WHERE u.bot_id=telegram_callbacks.bot_id AND u.user_id=telegram_callbacks.user_id AND u.status='PENDING')"
                )
                conn.execute(
                    "DELETE FROM telegram_updates WHERE status='DONE' AND created_at<now()-interval '7 days'"
                )
                conn.execute("DELETE FROM telegram_invites WHERE expires_at<now()-interval '7 days'")
        else:
            with transaction() as conn:
                print(
                    json.dumps(
                        {
                            "pending_updates": one(
                                conn,
                                "SELECT count(*) AS n FROM telegram_updates WHERE bot_id=%s AND status='PENDING'",
                                (cfg.bot_id,),
                            )["n"],
                            "unknown_actions": one(
                                conn,
                                "SELECT count(*) AS n FROM telegram_actions WHERE bot_id=%s AND status='UNKNOWN'",
                                (cfg.bot_id,),
                            )["n"],
                            "notifications": conn.execute(
                                "SELECT status,count(*) FROM telegram_notifications WHERE bot_id=%s GROUP BY status",
                                (cfg.bot_id,),
                            ).fetchall(),
                        }
                    )
                )
    except RemoteError as exc:
        parser.exit(1, "Remote request failed: " + exc.code + "\n")
    finally:
        pool().close()


if __name__ == "__main__":
    main()
