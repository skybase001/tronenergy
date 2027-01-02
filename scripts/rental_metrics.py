"""Append-only client observations and read-only rental performance reports."""

import csv
import json
import os
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from html import escape
from statistics import mean

import psycopg

_write_lock = threading.Lock()
_writer = ContextVar("metrics", default=None)
HTTP = {"quote", "create_order", "get_order"}
LABELS = dict(
    register="模拟用户注册",
    quote="报价",
    create_order="创建订单",
    get_order="查询订单",
    broadcast="广播 RPC",
    payment_seen="广播至客户端发现付款",
    payment="建单至确认付款",
    delegation="确认付款至 ACTIVE",
    delivery="建单至 ACTIVE",
    reclaim="到期至 COMPLETED",
)
FIELDS = ["start_unix", "operation", "elapsed_ms", "result", "attempt", "order_id"]
COLUMNS = ["avg", "min", "p50", "p90", "p95", "p99", "max"]


@contextmanager
def measure(operation, attempt=1, order_id=""):
    writer = _writer.get()
    if not writer:
        yield {}
        return
    start = time.time()
    tick = time.perf_counter()
    info = {}
    try:
        yield info
    except BaseException as exc:
        info["result"] = type(exc).__name__
        raise
    finally:
        with _write_lock:
            writer.writerow(
                [
                    start,
                    operation,
                    round((time.perf_counter() - tick) * 1000, 4),
                    info.get("result", "ok"),
                    attempt,
                    info.get("order_id", order_id),
                ]
            )


def stats(values):
    if not values:
        return {key: None for key in COLUMNS}
    v = sorted(values)

    def percentile(p):
        index = (len(v) - 1) * p / 100
        lo = int(index)
        return v[lo] + (v[min(lo + 1, len(v) - 1)] - v[lo]) * (index - lo)

    return dict(
        zip(
            COLUMNS, [round(x, 3) for x in [mean(v), v[0], *(percentile(p) for p in (50, 90, 95, 99)), v[-1]]]
        )
    )


def events(ids):
    with psycopg.connect(os.environ["TE_DATABASE_URL"], connect_timeout=5) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL statement_timeout='15s'")
        return conn.execute(
            """
            SELECT o.id,o.created_at,o.expires_at,
                   min(a.occurred_at) FILTER (WHERE a.action IN ('PAYMENT_INCLUDED','PAYMENT_CONFIRMED')),
                   min(a.occurred_at) FILTER (WHERE a.action='ACTIVE'),
                   min(a.occurred_at) FILTER (WHERE a.action='COMPLETED')
            FROM orders o LEFT JOIN audit_events a ON a.target=o.id
              AND a.action IN ('PAYMENT_INCLUDED','PAYMENT_CONFIRMED','ACTIVE','COMPLETED')
            WHERE o.id=ANY(%s::text[]) GROUP BY o.id""",
            (ids,),
        ).fetchall()


def summarize(folder, state, outcome):
    rows = state["rows"]
    ids = [r["order_id"] for r in rows if r.get("order_id")]
    notes = []
    groups = defaultdict(list)
    errors = defaultdict(Counter)
    retries = Counter()
    order_events = []
    http_count = 0
    first = last = None
    path = folder / "latency.csv"
    if path.exists():
        with path.open(newline="") as f:
            for r in csv.DictReader(f):
                try:
                    op = r["operation"]
                    start = float(r["start_unix"])
                    ms = float(r["elapsed_ms"])
                    attempt = int(r["attempt"])
                    if op not in LABELS or not r["result"] or r["order_id"] is None:
                        raise ValueError
                except (ValueError, TypeError, KeyError):
                    notes.append("已跳过不完整采样行")
                    continue
                retries[op] += int(attempt > 1)
                if op == "create_order":
                    order_events.extend([(start, 1), (start + ms / 1000, -1)])
                if op in HTTP:
                    http_count += 1
                    first = min(first or start, start)
                    last = max(last or start, start + ms / 1000)
                if r["result"] == "ok" or r["result"] in ("200", "202"):
                    groups[op].append(ms)
                else:
                    errors[op][r["result"]] += 1
    if not http_count:
        notes.append("没有 HTTP 采样，历史请求耗时无法补录")
    durations = {}
    for r in rows:
        if r.get("matched_ms") is not None:
            durations[r["order_id"]] = {"payment_seen": r["matched_ms"]}
    if ids and os.getenv("TE_DATABASE_URL"):
        try:
            records = events(ids)
        except psycopg.Error as exc:
            notes.append("数据库指标不可用 " + type(exc).__name__)
        else:
            if len(records) != len(ids):
                notes.append("数据库订单数量与批次不符，请检查连接")
            for oid, created, expires, paid, active, done in records:
                data = durations.setdefault(oid, {})
                for key, a, b in [
                    ("payment", created, paid),
                    ("delegation", paid, active),
                    ("delivery", created, active),
                    ("reclaim", expires, done),
                ]:
                    if a and b:
                        data[key] = round((b - a).total_seconds() * 1000, 3)
    elif ids:
        notes.append("未配置 TE_DATABASE_URL，缺少后台事件耗时")
    for data in durations.values():
        for op, value in data.items():
            groups[op].append(value)
    metrics = {}
    for op in LABELS:
        n = len(groups[op])
        failed = sum(errors[op].values())
        total = n + failed
        metrics[op] = dict(
            samples=n,
            failed=failed,
            retries=retries[op],
            errors=dict(errors[op]),
            success_pct=round(100 * n / total, 2)
            if total and op not in ("payment_seen", "payment", "delivery", "delegation", "reclaim")
            else None,
            **stats(groups[op]),
        )
    peak = active = 0
    for _, delta in sorted(order_events):
        active += delta
        peak = max(peak, active)
    window = last - first if http_count else 0
    return dict(
        generated_utc=datetime.now(UTC).isoformat(),
        outcome=outcome,
        concurrency=state["config"].get("concurrency", 1),
        peak_order_requests=peak,
        planned=state["config"]["orders"],
        created=len(ids),
        paid=sum(bool(r.get("paid")) for r in rows),
        completed=sum(r.get("status") == "COMPLETED" for r in rows),
        http_attempts=http_count,
        http_window_s=round(window, 3),
        http_rps=round(http_count / window, 5) if window > 0 else None,
        metrics_ms=metrics,
        orders_ms=durations,
        notes=notes,
    )


def render(report):
    def show(x):
        return "—" if x is None else escape(str(x))

    html = """<!doctype html><html lang="zh"><meta charset="utf-8"><title>Nile 租赁测试</title>
    <style>body{font:15px system-ui;color:#163545;background:#f3f7f9;margin:4%}
    table{background:white;border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
    th,td{text-align:right;padding:10px;border-bottom:1px solid #d7e3ea;white-space:nowrap}
    th{background:#12374b;color:white}td:first-child,th:first-child{text-align:left}
    tr:hover{background:#e4f6f2}b{color:#087669}section{overflow:auto}p{line-height:1.8}</style>
    <h1>Nile 租赁测试</h1>"""
    html += f"""<p>{report["generated_utc"]} · {show(report["outcome"])}</p>
    <h2>完成 {report["completed"]} / {report["planned"]}　建单 {report["created"]}　付款匹配 {report["paid"]}</h2>
    <p>配置并发度 {report["concurrency"]} · 下单请求同时在途峰值 {report["peak_order_requests"]}</p>
    <p>HTTP 共 {report["http_attempts"]} 次，观测窗口 {report["http_window_s"]} 秒，平均 <b>{show(report["http_rps"])} RPS</b></p>"""
    for business in (False, True):
        html += "<h2>" + ("业务阶段" if business else "客户端调用") + " · ms</h2><section><table><tr>"
        cols = ["samples"] + ([] if business else ["failed", "retries", "success_pct"]) + COLUMNS
        headings = (
            ["项目", "样本"]
            + ([] if business else ["失败", "重试", "成功率 %"])
            + [k.upper() for k in COLUMNS]
        )
        html += "".join(f"<th>{k}</th>" for k in headings) + "</tr>"
        for op, label in LABELS.items():
            if (op in ("payment_seen", "payment", "delivery", "delegation", "reclaim")) != business:
                continue
            m = report["metrics_ms"][op]
            html += f"<tr><td>{label}</td>" + "".join(f"<td>{show(m[k])}</td>" for k in cols) + "</tr>"
        html += "</table></section>"
    html += "<p>仅成功样本参与线性插值。少于 100 条时 P99 仅供参考。每次重试独立计数。RPS 含轮询与等待，不能代表并发容量。缺失值显示为 —。</p>"
    return html + "".join("<p>" + escape(n) + "</p>" for n in report["notes"]) + "</html>"


def publish(folder, state, outcome):
    report = summarize(folder, state, outcome)
    for name, content in [
        ("performance.json", json.dumps(report, ensure_ascii=False, indent=2)),
        ("performance.html", render(report)),
    ]:
        path = folder / name
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    print("Performance:", folder / "performance.html", "HTTP RPS", report["http_rps"])
    for op, m in report["metrics_ms"].items():
        if m["samples"] or m["failed"]:
            print(op, "n", m["samples"], "failed", m["failed"], "P95", m["p95"], "P99", m["p99"], "ms")
    for note in report["notes"]:
        print(note)


@contextmanager
def recording(folder, state):
    path = folder / "latency.csv"
    outcome = "interrupted"
    with path.open("a", buffering=1, newline="") as f:
        writer = csv.writer(f)
        if not f.tell():
            writer.writerow(FIELDS)
        token = _writer.set(writer)
        try:
            yield
            outcome = "finished"
        finally:
            _writer.reset(token)
            f.flush()
            try:
                publish(folder, state, outcome)
            except Exception as exc:
                if outcome == "finished":
                    raise
                print("Report generation failed:", type(exc).__name__)
