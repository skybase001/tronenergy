from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import escape
from unicodedata import combining, east_asian_width

from tronenergy_domain.models import now
from tronenergy_storage.db import one, transaction
from tronpy.keys import is_base58check_address

from .api_client import RemoteError, action, amount_units, api, trx
from .repository import bind, callback_action, finish, register, session
from .settings import settings

MENU = [
    [("⚡ 租赁资源 · Energy / Bandwidth", "rent")],
    [("📋 我的订单", "orders:0"), ("🔎 查询资源", "resources")],
    [("🧮 费用估算", "estimate"), ("💬 帮助 / 客服", "help")],
]


def rental_packages(tenant, resource, durations):
    prices = api(tenant, "GET", "/v1/pricing")
    buttons = []
    for tier, data in prices.get("tiers", {}).items():
        scale = {"m": 60, "h": 3600, "d": 86400}.get(tier[-1:])
        if not scale or not tier[:-1].isdigit():
            continue
        seconds = int(tier[:-1]) * scale
        if seconds not in durations:
            continue
        for quote in data.get(resource.lower() + "_quotes", []):
            units = quote["units"]
            if quote["rental_sun"] is not None:
                if resource == "BANDWIDTH":
                    label = f"{units:,} / {tier} · {trx(quote['rental_sun'])} TRX"
                else:
                    label = f"{units // 1000}K / {tier}"
                buttons.append((label, f"package:{units}:{seconds}"))
    return buttons


STATES = {
    "WAITING_PAYMENT": "待付款，资源已短期预占",
    "PAYMENT_REVIEW": "付款异常，待运营核实",
    "PENDING_APPROVAL": "待人工确认，尚未分配资源",
    "RESERVED": "资源已预占，正在交付",
    "DELEGATING": "正在交付",
    "ACTIVE": "资源已到账，租赁中",
    "RECLAIMING": "租期结束，正在回收",
    "COMPLETED": "✅️ 已完成",
    "RECONCILING": "正在核验链上结果，请勿重复下单",
    "FAILED": "❌ 交付失败，请联系客服",
    "CANCELLED": "已取消",
    "EXPIRED": "订单已过期，请勿付款；如已付款请联系客服核实",
}
ERRORS = {
    "PAYMENT_ADDRESS_REQUIRED": "未收到付款地址，请重新租赁并填写实际转出 TRX 的钱包地址。",
    "PAYMENT_PAYER_IS_RECEIVER": "付款地址不能是平台收款地址，请填写实际转出 TRX 的个人钱包地址。",
    "CAPACITY_VERSION_CONFLICT": "资源池状态已变化，请重新获取报价。",
    "CAPACITY_SNAPSHOT_EXPIRED": "资源池容量信息已过期，请重新获取报价。",
    "POOL_RECEIVER_CONFLICT": "接收地址不能与资源池地址相同。",
    "POOL_PAUSED": "资源池已暂停。",
    "POOL_UNAVAILABLE": "当前没有可用资源池。",
    "INSUFFICIENT_CAPACITY": "当前资源池不足，未创建付款单，请稍后重试。",
    "PRICING_UNAVAILABLE": "实时价格暂不可用，请稍后重新报价。",
    "PAYMENT_ALREADY_PENDING": "你或该付款地址已有待付款单，请先完成或取消，使用 /orders 查看。",
    "PAYMENT_QUEUE_FULL": "当前待付款订单较多，请稍后重试。",
    "PAYMENT_AMOUNT_EXHAUSTED": "暂时无法分配唯一付款金额，请联系运营。",
    "PAYMENT_LIMIT": "订单超过自动收款限额，请联系运营。",
    "INVALID_PAYER": "请使用当前网络上已激活的个人钱包付款地址。",
    "QUOTE_EXPIRED": "报价已过期，请重新报价并确认",
    "APPROVAL_EXPIRED": "审批时间已过，请联系客服",
    "UNTRACKED_DELEGATION": "该地址已有委托需要核验，请联系客服",
    "INVALID_RECEIVER": "接收地址必须是已激活的普通账户",
    "SIMULATION_FAILED": "转账模拟失败，请检查余额和地址",
    "INVALID_STATE": "订单状态已变化，请刷新详情",
    "ORDER_LIMIT": "数量超过当前可接受范围",
    "CUSTOMER_DISABLED": "客户凭据未配置或已停用，请联系客服",
}


def local_time(value):
    if not value:
        return "—"
    return (
        datetime.fromisoformat(str(value))
        .astimezone(timezone(timedelta(hours=8)))
        .strftime("%Y-%m-%d %H:%M:%S 北京时间")
    )


def order_text(order, network):
    rows = [
        ("资源类型", str(order["resource_type"])),
        ("资源数量", f"{order['target_units']:,}"),
        ("租期", f"{order['duration_seconds']} 秒"),
        ("基础租金", f"{trx(order['price_sun'])} TRX"),
    ]
    if not order.get("payment"):
        rows.append(("审批截止", local_time(order.get("approval_expires_at")).replace(" 北京时间", "")))
    rows.extend([
        ("交付时间（UTC+8）", local_time(order.get("delivered_at")).replace(" 北京时间", "")),
        ("到期时间（UTC+8）", local_time(order.get("expires_at")).replace(" 北京时间", "")),
        ("退款登记", {"PENDING_MANUAL": "待人工退款", "MANUALLY_REFUNDED": "已登记退款"}.get(
            order.get("refund_status"), order.get("refund_status") or "无")),
    ])
    lines = [
        "➖︎➖︎➖︎➖︎➖︎"+"<b>📋 订单详情</b>" + "➖︎➖︎➖︎➖︎➖︎",
        "<b>订单状态： </b>" + "<code>" + escape(STATES.get(order["status"], order["status"])) + "</code>",
        f"<b>订单号</b>\n<code>{escape(order['id'])}</code>",
        price_table(rows),
        f"<b>接收地址</b>\n<code>{escape(order['receiver'])}</code>",
    ]
    host = {"nile": "nile.tronscan.org", "shasta": "shasta.tronscan.org", "mainnet": "tronscan.org"}[network]
    for tx in order.get("transactions", []):
        if tx.get("txid"):
            lines.append(f"<b>{escape(tx['action'])}</b>\n<b>https://{host}/#/transaction/{escape(tx['txid'])}</b>")
    if order.get("payment"):
        lines.append(payment_text(order["payment"]))
    lines.append("\n")
    return "\n".join(lines)


def payment_text(payment):
    status = {
        "WAITING": "🎫 待付款",
        "PAID": "📦 到账已确认，等待交付",
        "FULFILLED": "🏁 到账已确认，已安排交付",
        "EXPIRED": "⛔ 付款单已过期，请勿付款",
        "CANCELLED": "⛔ 付款单已取消，请勿付款",
        "REVIEW": "⛔ 待运营核实，请勿重复付款",
    }.get(payment["status"], payment["status"])
    return "\n".join([
        "➖︎➖︎➖︎➖︎➖︎"+"<b>💳 付款详情</b>"+"➖︎➖︎➖︎➖︎➖︎",
        "<b>付款状态： </b> "+ "<code>" + escape(status) + "</code> ",
        price_table([
            ("网络", str(payment["network"])),
            ("支付币种", "TRX"),
            ("精确应付", f"{trx(payment['expected_amount_sun'])} TRX"),
            ("识别尾差", f"{trx(payment['expected_amount_sun'] - payment['base_amount_sun'])} TRX"),
            ("付款截止（UTC+8）", local_time(payment["expires_at"]).replace(" 北京时间", "")),
        ]),
        f"<b>付款地址</b>\n<code>{escape(payment['payer_address'])}</code>",
        f"<b>收款地址</b>\n<code>{escape(payment['receiver_address'])}</code>",
        f"<b>应付金额</b>\n<code>{trx(payment['expected_amount_sun'])}</code><b> TRX（点击复制）</b>",
        "➖︎➖︎➖︎➖︎➖︎"+"<b>💕 温馨提示</b>"+"➖︎➖︎➖︎➖︎➖︎",
        "❗<b>请从指定个人钱包一次性支付准确金额，不要四舍五入</b>",
        "❗<b>不支持交易所提现、代付、分笔或 USDT</b>",
        "❗<b>链上确认后自动交付，请勿重复付款，如已付款请联系客服核实</b>",
        "➖︎➖︎➖︎➖︎➖︎"+"<b>💕 温馨提示</b>"+"➖︎➖︎➖︎➖︎➖︎\n",
    ])


def address(value):
    if not is_base58check_address(value):
        raise ValueError("地址格式不正确，请输入完整 TRON 地址")
    return value


def text_width(text):
    return sum(0 if combining(char) else 2 if east_asian_width(char) in ("W", "F") else 1 for char in text)


def price_table(rows):
    """Align Latin and CJK fields by display columns in a monospace HTML block."""
    label_width = max(text_width(label) for label, _ in rows)
    amount_width = max(text_width(amount) for _, amount in rows)
    table_width = max(32, label_width + amount_width + 2)
    return (
        "<pre>"
        +
        escape("\n".join(
            label + " " * (table_width - text_width(label) - text_width(amount)) + amount
            for label, amount in rows
        ))
        + "</pre>"
    )


def menu_prices(tenant):
    try:
        prices = api(tenant, "GET", "/v1/pricing")
    except RemoteError:
        return "价格暂时无法获取，请稍后刷新首页。"
    lines = [
        "<b>"+"-"*5 + "💎 实时租赁报价 · TRX"+"-"*5+"</b>",
        price_table(
            [
                ("1 Energy / 1h", prices["energy_unit_trx"] or "暂不可用"),
                ("1 Bandwidth / 1h", prices["bandwidth_unit_trx"] or "暂不可用"),
                *[
                    (f"{q['units'] // 1000}K Energy / {tier}",
                     trx(q["rental_sun"]) if q["rental_sun"] is not None else "暂不可用")
                    for tier, data in (prices.get("tiers") or {"1h": prices}).items()
                    for q in data["energy_quotes"]
                ],
                *[
                    (f"{q['units']:,} Bandwidth / {tier}", trx(q["rental_sun"]))
                    for tier, data in prices.get("tiers", {}).items()
                    for q in data.get("bandwidth_quotes", [])
                    if q["rental_sun"] is not None
                ],
            ]
        ),
    ]
    if not prices["one_hour_available"]:
        lines.append("当前未开放 1 小时租期，以上仅作价格参考。")
    burn = prices.get("burn")
    lines.extend(["", "<b>"+"-"*5 + "🔥 直接燃烧费用 · TRX"+"-"*5 + "</b>"])
    if burn is None:
        lines.append("链上单价暂不可用，请稍后刷新。")
    else:
        lines.append(
            price_table(
                [
                    ("1 Energy", trx(burn["energy_sun"])),
                    *[(f"{q['units'] // 1000}K Energy", trx(q["burn_sun"])) for q in prices["energy_quotes"]],
                ]
            )
        )
        savings = [
            (1 - Decimal(q["rental_sun"]) / Decimal(q["burn_sun"])) * 100
            for q in prices["energy_quotes"]
            if q.get("rental_sun") is not None and q.get("burn_sun") and q["burn_sun"] > 0
        ]
        if savings and min(savings) >= 1:
            lines.extend(["", f"<b>📉 1h 能量费用节省约 {min(savings):.0f}%</b>"])
    lines.extend(
        [
            "",
            "<i>加入频道 https://t.me/+vvtZHFCj7pI3YTVh 获取最新租赁报价、链上燃烧费用、活动信息及客服支持</i>",
            "",
            f"🕒 <i>更新于 {local_time(prices.get('observed_at') or (None if prices.get('source') == 'tenergy' else burn['observed_at'] if burn else now().isoformat())).replace(' 北京时间', '（UTC+8）')}</i>",
        ]
    )
    return "\n".join(lines)


def handle(update):
    current = session(update["user_id"])
    draft = dict(current["draft"])
    # Unknown writes must recover even if the interactive session expires meanwhile.
    op = f"tg:{settings().bot_id}:{update['update_id']}"
    with transaction() as conn:
        pending = one(conn, "SELECT 1 FROM telegram_actions WHERE operation_id LIKE %s", (op + ":%",))
    if current["expires_at"] <= now() and not pending:
        draft = {}
    text = update["payload"].get("text", "").strip()
    command = callback_action(update, current, bool(pending)) if "callback" in update["payload"] else text
    if text.startswith("/start "):
        if not bind(update["user_id"], update["chat_id"], text.split(maxsplit=1)[1]):
            finish(update, current, {}, "邀请无效、已使用或已过期，请联系运营。")
            return
        command = "/start"
    binding = register(update["user_id"], update["chat_id"])
    if not binding["active"]:
        finish(
            update,
            current,
            {},
            "账户已停用，请联系客服。\n\n客服:" + settings().support_username,
        )
        return
    catalog = api(binding["tenant_id"], "GET", "/v1/catalog")
    banner = f"🧪 <b>当前网络:</b><code>{catalog['network']}</code>\n\n"

    def done(message, buttons=(), order_id=None, *, include_banner=True):
        prefix = banner if include_banner else ""
        navigation = command in ("/start", "/help", "help", "/orders") or command.startswith(
            ("orders:", "order:", "cancel_order:")
        )
        if navigation:
            finish(update, current, draft, prefix + message, buttons, order_id, preserve_session=True)
        else:
            finish(update, current, draft, prefix + message, buttons, order_id)

    def request(method, path, body=None, suffix="read"):
        if method == "POST":
            return action(binding, op + ":" + suffix, method, path, body)
        return api(binding["tenant_id"], method, path)

    def submit_order():
        nonlocal draft
        # Server checks quote TTL on first attempt; replay must work after TTL expires.
        result = request(
            "POST",
            "/v1/orders",
            {
                "quote_id": draft["quote"]["quote_id"],
                "receiver_address": draft["receiver_address"],
                **({"payer_address": draft["payer_address"]} if draft.get("payer_address") else {}),
            },
            "create",
        )
        oid = result["order_id"]
        draft = {}
        done(
            ("<b>订单:</b> " + "<code>" + oid + "</code>\n" + payment_text(result["payment"]))
            if result.get("payment")
            else "<b>订单已创建，待人工确认。</b>\n<b>订单</b>: " + oid + "\n请联系运营核实。此客户端不收款、不自动审批。",
            [("查看订单", "order:" + oid)],
            oid,
        )

    def packages():
        return rental_packages(binding["tenant_id"], draft["resource_type"], catalog["duration_options"])

    def show_packages():
        buttons = packages()
        done(
            f"请选择 {draft['resource_type']} 套餐：" if buttons else "暂无可用套餐，请稍后重试。",
            buttons + [("返回首页", "help")],
        )

    try:
        if command in ("/start", "/help", "help", "/cancel"):
            if command == "/cancel":
                draft = {}
            network = {"nile": "NILE TESTNET", "shasta": "SHASTA TESTNET", "mainnet": "MAINNET"}.get(
                catalog["network"], catalog["network"].upper()
            )
            done(
                "<b>⚡ SONIC ENERGY | 索尼克</b>\n\n"
                + ("🌐" if catalog["network"] == "mainnet" else "🧪")
                + f"<b>当前网络：</b><code>{escape(network)}</code>"
                + (
                    "\n\n"
                    if catalog.get("payments_enabled")
                    else "下单后由运营人工核实审批"
                )
                + menu_prices(binding["tenant_id"])
                + "\n\n💬 客服支持："
                + escape(settings().support_username)
                + "\n\n/cancel 退出当前操作，不取消已创建订单",
                MENU,
                include_banner=False,
            )
        elif command in ("/rent", "rent"):
            draft = {"state": "resource"}
            done(
                "请选择资源类型",
                [("Energy", "resource:ENERGY"), ("Bandwidth", "resource:BANDWIDTH")],
            )
        elif command.startswith("resource:") and draft.get("state") == "resource":
            draft = {"state": "address", "resource_type": command.split(":")[1]}
            done("请输入接收资源的完整 TRON 地址。")
        elif command in ("/resources", "resources"):
            draft = {"state": "resources"}
            done("请输入要查询的 TRON 地址。")
        elif command in ("/estimate", "estimate"):
            draft = {"state": "token"}
            done(
                "请选择转账资产。估算不会发送交易。",
                [("TRX", "token:TRX")]
                + [(t["symbol"], "token:" + str(i)) for i, t in enumerate(catalog["tokens"])],
            )
        elif command.startswith("token:") and draft.get("state") == "token":
            choice = command.split(":")[1]
            token = {"symbol": "TRX", "decimals": 6} if choice == "TRX" else catalog["tokens"][int(choice)]
            draft = {"state": "sender", "token": token}
            done("请输入发送方 TRON 地址。")
        elif command in ("/orders",) or command.startswith("orders:"):
            offset = int(command.split(":")[1]) if ":" in command else 0
            rows = request("GET", f"/v1/orders?limit=5&offset={offset}")
            buttons = [
                (f"{r['id'][:8]} · {STATES.get(r['status'], r['status'])}", "order:" + r["id"]) for r in rows
            ]
            if offset:
                buttons.append(("上一页", f"orders:{max(0, offset - 5)}"))
            if len(rows) == 5 and offset < 10000:
                buttons.append(("下一页", f"orders:{offset + 5}"))
            done("我的订单（每页 5 条）：" if rows else "暂无订单。", buttons + [("首页", "help")])
        elif command.startswith(("order:", "cancel_order:", "confirm_cancel:", "again:")):
            kind, oid = command.split(":", 1)
            order = request("GET", "/v1/orders/" + oid)
            if kind == "cancel_order":
                if order["status"] != "PENDING_APPROVAL":
                    done(
                        "订单状态已更新，当前不能取消。\n" + order_text(order, catalog["network"]),
                        [("查看最新详情", "order:" + oid)],
                    )
                    return
                done(
                    "确定取消这笔尚未交付的订单？取消后请勿再付款。\n" + oid,
                    [("确认取消", "confirm_cancel:" + oid), ("返回详情", "order:" + oid)],
                )
            elif kind == "again":
                draft = {
                    "state": "package",
                    "receiver_address": order["receiver"],
                    "target_units": order["target_units"],
                    "resource_type": order["resource_type"],
                }
                show_packages()
            else:
                if kind == "confirm_cancel" and order["status"] == "PENDING_APPROVAL":
                    request(
                        "POST",
                        f"/v1/orders/{oid}/cancel",
                        {"reason": "customer cancelled via Telegram"},
                        "cancel",
                    )
                    order = request("GET", "/v1/orders/" + oid)
                if kind == "confirm_cancel":
                    draft = {}
                buttons = [("刷新", "order:" + oid), ("再租一单", "again:" + oid)]
                if (
                    order["status"] in ("PENDING_APPROVAL", "WAITING_PAYMENT")
                    and (order.get("payment") or {}).get("status") != "PAID"
                ):
                    buttons.append(("取消订单", "cancel_order:" + oid))
                done(order_text(order, catalog["network"]), buttons, oid)
        elif command.startswith("package:") and draft.get("state") == "package":
            parts = command.split(":")
            units = int(parts[1])
            duration = int(parts[2]) if len(parts) == 3 else 3600
            selected = f"package:{units}:{duration}"
            if selected not in {value for _, value in packages()}:
                show_packages()
                return
            draft["target_units"] = units
            if duration not in catalog["duration_options"]:
                raise ValueError("租期已更新，请重新选择")
            quote = request(
                "POST",
                "/v1/quotes",
                {
                    "resource_type": draft["resource_type"],
                    "target_units": draft["target_units"],
                    "duration_seconds": duration,
                },
                "quote",
            )
            draft.update(state="review", duration_seconds=duration, quote=quote)
            next_step = (
                "<i>信息无误后请点击确认下单</i>"
                if catalog.get("payments_enabled")
                else "下单后等待人工核实与资源分配；锁价不代表预占库存。"
            )
            done(
                f"<b>请确认租赁信息，核对资源接收地址是否正确！</b>\n\n<b>资源</b>：{draft['resource_type']}\n<b>数量</b>：{draft['target_units']:,}\n<b>接收地址</b>：\n<code>{draft['receiver_address']}</code>\n<b>租期</b>：{duration} 秒（交付后开始）\n<b>租金</b>：{trx(quote['price_sun'])} TRX\n<b>报价截止</b>：{local_time(quote['expires_at'])}\n{next_step}",
                [("确认下单", "submit"), ("修改地址", "edit_address"), ("重新报价", "requote")],
            )
        elif command == "edit_address" and draft.get("state") == "review":
            draft["state"] = "address"
            draft.pop("quote", None)
            done("请输入新的接收地址。")
        elif command == "requote" and draft.get("state") == "review":
            draft["state"] = "package"
            show_packages()
        elif command == "submit" and draft.get("state") == "review" and catalog.get("payments_enabled"):
            draft["state"] = "payer"
            done(
                "➖︎➖︎➖︎➖︎➖︎"+"<b>💳 请输入付款钱包地址</b>"+"➖︎➖︎➖︎➖︎➖︎\n"
                "请输入将用于支付 TRX 的个人钱包地址（可与资源接收地址不同）\n"
                "➖︎➖︎➖︎➖︎➖︎"+"<b>⚠️ 注意事项</b>"+"➖︎➖︎➖︎➖︎➖︎\n"
                "❗ 此步骤不证明钱包所有权\n"
                "❗ 不支持交易所提现或代付\n"
                "❗ 提交地址后将直接生成付款单,生成付款单前请勿转账"

            )
        elif draft.get("state") == "payer" and not command.startswith("/"):
            draft["payer_address"] = address(text)
            draft["quote"] = request(
                "POST",
                "/v1/quotes",
                {
                    "resource_type": draft["resource_type"],
                    "target_units": draft["target_units"],
                    "duration_seconds": draft["duration_seconds"],
                },
                "quote",
            )
            submit_order()
        elif (command == "submit" and draft.get("state") == "review") or (
            command == "pay_submit" and draft.get("state") == "payment_review"
        ):
            submit_order()
        elif draft.get("state") in ("address", "resources", "sender", "receiver") and not command.startswith(
            "/"
        ):
            value = address(text)
            state = draft["state"]
            if state == "resources":
                result = request("GET", f"/v1/accounts/{value}/resources")
                r = result["resources"]
                energy = max(0, r.get("EnergyLimit", 0) - r.get("EnergyUsed", 0))
                net = max(0, r.get("NetLimit", 0) - r.get("NetUsed", 0)) + max(
                    0, r.get("freeNetLimit", 0) - r.get("freeNetUsed", 0)
                )
                draft = {}
                done(
                    f"地址：{value}\n已激活：{'是' if result['account'].get('address') else '否'}\n可用 Energy：{energy:,}\n可用 Bandwidth：{net:,}\n查询时间：{local_time(result['observed_at'])}",
                    MENU,
                )
            elif state == "address":
                account = request("GET", f"/v1/accounts/{value}/resources")["account"]
                if not account.get("address") or account.get("type") == "Contract":
                    raise ValueError("接收地址必须是已激活的普通账户")
                draft.update(state="package", receiver_address=value)
                show_packages()
            elif state == "sender":
                draft.update(state="receiver", sender=value)
                done("请输入转账接收方地址。")
            else:
                draft.update(state="amount", receiver=value)
                done(
                    f"请输入 {draft['token']['symbol']} 金额，最多 {draft['token']['decimals']} 位小数。按单签名估算。"
                )
        elif draft.get("state") in ("units", "duration", "package"):
            draft["state"] = "package"
            show_packages()
        elif draft.get("state") == "amount":
            token = draft["token"]
            body = {
                "kind": "TRC20" if token.get("contract_address") else "TRX",
                "sender": draft["sender"],
                "receiver": draft["receiver"],
                "amount": amount_units(text, token["decimals"]),
                "signatures": 1,
            }
            if token.get("contract_address"):
                body["contract_address"] = token["contract_address"]
            result = request("POST", "/v1/estimates/transfers", body, "estimate")
            draft = {}
            done(
                f"预计网络费：{trx(result['estimated_network_fee_sun'])} TRX\n保守上限：{trx(result['conservative_upper_sun'])} TRX\nEnergy：{result['energy']}\nBandwidth：{result['bandwidth']}\n估算时间：{local_time(result['observed_at'])}\n不含转账本金、租金；未发送交易，实际费用以链上结果为准。",
                MENU,
            )
        else:
            done("输入或按钮已失效，请使用 /start 打开菜单，或 /cancel 退出当前输入。", MENU)
    except ValueError as exc:
        done(str(exc))
    except RemoteError as exc:
        if exc.retryable:
            raise
        if draft.get("state") == "amount":
            draft = {}
            done(
                "本次费用估算未完成，未签名或发送转账。\n"
                "请检查当前网络、发送地址余额及转账金额后重新估算。\n"
                f"错误码：{exc.code}\n支持编号：{exc.request_id or op}",
                [("重新估算", "estimate"), ("返回首页", "help")],
            )
            return
        done(
            ERRORS.get(exc.code, "暂时无法完成此操作，请联系客服。")
            + f"\n错误码：{exc.code}\n支持编号：{exc.request_id or op}",
            [("查看订单", "orders:0"), ("重新租赁", "rent")],
        )
