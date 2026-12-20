#!/usr/bin/env python3
"""
预警回测 —— 用当前 alerts.py 的规则，按 5 分钟轮询重放历史某一天的行情，
看看「如果那天一直开着盯盘，会推送哪些预警、几点推、推几条」。

做法：
  · 从本地 K 线库（watchlist_bars.sqlite3）取该日 5 分钟线，逐根当作一次轮询快照；
  · 用 watchlist_view.analyze_one 基于「截断到该时刻」的历史 K 线重新研判；
  · 把研判结果喂给真实的 alerts.evaluate()（时钟换成模拟时钟、状态文件隔离到临时目录），
    捕获它本来会推送的 report，不真的发出去；
  · 加 --send 时把汇总结果发到企业微信。

用法：
  python3 backtest_alerts.py --date 2026-12-17 --date 2026-12-18 --keys sz300613,sh688018
  python3 backtest_alerts.py --date 2026-12-17 --date 2026-12-18 --keys sz300613,sh688018 --send
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import history_store  # noqa: E402

NAMES = {"sz300613": "富瀚微", "sh688018": "乐鑫科技",
         "okx_NVDA-USDT-SWAP": "NVDA", "okx_BTC-USDT": "BTC"}


def _con():
    return sqlite3.connect(str(history_store.db_path()))


def load_bars(con, key, period, date, upto=None, limit=5000):
    """读本地库：period 的 bar_time <= upto（date 当天及之前）；1D 只取 date 之前（当天由 live_bar 合成）。"""
    if period == "1D":
        rows = con.execute(
            "SELECT bar_time,open,high,low,close,volume FROM bars "
            "WHERE symbol=? AND period='1D' AND bar_time < ? ORDER BY bar_time DESC LIMIT ?",
            (key, date, limit)).fetchall()
    else:
        rows = con.execute(
            "SELECT bar_time,open,high,low,close,volume FROM bars "
            "WHERE symbol=? AND period=? AND bar_time <= ? ORDER BY bar_time DESC LIMIT ?",
            (key, period, upto or (date + " 23:59:59"), limit)).fetchall()
    rows.reverse()
    return [{"day": r[0], "open": r[1], "high": r[2], "low": r[3],
             "close": r[4], "volume": r[5] or 0} for r in rows]


def run_day(date, keys, verbose=True, interval="5m"):
    """重放一天，返回 [{time, key, name, events:[{level,label,text}], blocks}] 及推送计数。"""
    import alerts
    import watchlist_view
    import ai_advice

    con = _con()
    # ---- 隔离状态文件，避免污染线上预警状态 ----
    tmpdir = tempfile.mkdtemp(prefix="wbn_bt_")
    alerts.STATE_PATH = os.path.join(tmpdir, "state.json")
    alerts.HISTORY_PATH = os.path.join(tmpdir, "history.json")
    alerts.QUOTES_PATH = os.path.join(tmpdir, "quotes.json")
    with open(alerts.QUOTES_PATH, "w", encoding="utf-8") as f:
        json.dump({"a_stale": False}, f)

    # ---- 模拟时钟 + 关闭时段/订阅/AI 的外部影响 ----
    class _FakeTime:
        now = 0.0

        @staticmethod
        def time():
            return _FakeTime.now

        @staticmethod
        def sleep(_):
            pass

    alerts.time = _FakeTime
    alerts._cn_session = lambda now=None: True
    alerts.subs.is_on = lambda scope, key, data=None: True
    ai_advice.load_config = lambda: {"enabled": False}

    # 捕获本来会推送的 report
    captured = []
    alerts._enqueue = lambda report: captured.append(report)

    # ---- 用截断到当前时刻的 K 线重算研判 ----
    def _read_upto(symbol, period, limit=120):
        return load_bars(con, symbol, period, date, upto=_cur_t, limit=limit)

    history_store.read_bars = _read_upto

    day_bars = {k: load_bars(con, k, interval, date) for k in keys}
    day_bars = {k: [b for b in v if b["day"].startswith(date)] for k, v in day_bars.items()}
    prev_close = {}
    for k in keys:
        d1 = load_bars(con, k, "1D", date)
        prev_close[k] = float(d1[-1]["close"]) if d1 else None

    slots = sorted({b["day"] for v in day_bars.values() for b in v})
    pushes = []
    _cur_t = ""
    for t in slots:
        _cur_t = t
        sim = datetime.strptime(t, "%Y-%m-%d %H:%M:%S").timestamp()
        _FakeTime.now = sim
        views = {}
        for k in keys:
            today = [b for b in day_bars[k] if b["day"] <= t]
            if not today or not prev_close[k]:
                continue
            price = float(today[-1]["close"])
            o = float(today[0]["open"])
            hi = max(float(b["high"]) for b in today)
            lo = min(float(b["low"]) for b in today)
            vol = sum(float(b["volume"]) for b in today)
            pc = prev_close[k]
            q = {
                "key": k, "name": NAMES.get(k, k), "price": price,
                "pct": (price / pc - 1) * 100,
                "open": o, "high": hi, "low": lo, "prev_close": pc,
                "volume": vol, "amplitude": (hi - lo) / pc * 100,
                "quote_date": date, "quote_time": t[11:],
                "asof": t, "quote_stale": False, "quote_status": "实时", "age_seconds": 0,
            }
            try:
                v = watchlist_view.analyze_one({"key": k, "name": NAMES.get(k, k)}, q, 0, 0)
                v["key"] = k
                views[k] = v
            except Exception as e:
                print(f"[回测] {k} {t} 研判失败: {type(e).__name__} {e}")
        if not views:
            continue
        payload = {"updated_at": t, "quote_time": t, "views": views,
                   "count": len(views), "market_pct": 0}
        n0 = len(captured)
        alerts.evaluate(payload)
        for rep in captured[n0:]:
            for blk in rep.get("blocks") or []:
                pos = blk.get("position")
                if pos:
                    pushes.append({
                        "time": t[11:16], "date": date,
                        "key": pos.get("key"), "name": pos.get("name"),
                        "events": [{"level": "动作", "label": pos.get("label", ""),
                                    "text": pos.get("headline", "")}],
                        "block": blk, "position": pos,
                    })
                    continue
                pushes.append({
                    "time": t[11:16], "date": date,
                    "key": blk.get("code"), "name": blk.get("stock_name") or blk.get("name"),
                    "events": blk.get("events") or [],
                    "block": blk,
                })
    if verbose:
        print(f"[{date}] {interval} 轮询 {len(slots)} 次，推送 {len(pushes)} 条（每标的每条一张卡）")
    return {"date": date, "interval": interval, "slots": len(slots), "pushes": pushes}


def build_report(results):
    blocks = []
    total = 0
    for res in results:
        d = res["date"]
        pushes = res["pushes"]
        total += len(pushes)
        by_key = {}
        for p in pushes:
            by_key.setdefault((p["key"], p["name"]), []).append(p)
        lines = [f"全天 {res.get('interval', '5m')} 轮询 {res['slots']} 次，共推送 {len(pushes)} 条"]
        if not pushes:
            lines.append("（无预警）")
        for (key, name), items in by_key.items():
            lines.append(f"· {name} {key}：{len(items)} 条")
            for it in items:
                evs = " / ".join((e["label"] if e.get("level") == "动作" else f"{e['level']}-{e['label']}") for e in it["events"])
                lines.append(f"  {it['time']}  {evs}")
                for e in it["events"]:
                    lines.append(f"    {e['text']}")
        blocks.append({"name": f"{d}（{len(pushes)} 条推送）", "text": "\n".join(lines), "tone": "blue"})
    return {
        "title": f"预警回测 · {results[0]['date']} ~ {results[-1]['date']} · 共 {total} 条",
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "mode": "回测汇总",
        "blocks": blocks,
    }


def _clip(s, n=100):
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def _chunk(lines, max_bytes=3600):
    """按 UTF-8 字节把 markdown 行切成多条，避免超企微 4096 字节上限。"""
    out, cur, size = [], [], 0
    for ln in lines:
        b = len((ln + "\n").encode("utf-8"))
        if cur and size + b > max_bytes:
            out.append("\n".join(cur))
            cur, size = [], 0
        cur.append(ln)
        size += b
    if cur:
        out.append("\n".join(cur))
    return out


def send_wecom(results):
    """把回测结果发到企业微信：一条汇总 + 每个「日期×标的」一条明细。"""
    import wecom
    total = sum(len(r["pushes"]) for r in results)
    summary = [
        f"## 预警回测 · {results[0]['date'][5:]} ~ {results[-1]['date'][5:]}",
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')} · 当前规则 · {results[0].get('interval', '5m')} 轮询重放",
        "",
    ]
    for r in results:
        d = r["date"][5:]
        per = {}
        for p in r["pushes"]:
            per.setdefault(p["name"] or p["key"], []).append(p)
        parts = " / ".join(f"{k} {len(v)} 条" for k, v in per.items()) or "无"
        summary.append(f"> **{d}** 轮询 {r['slots']} 次 → 推送 **{len(r['pushes'])}** 条（{parts}）")
    summary += [
        f"> 说明：每根 {results[0].get('interval', '5m')} K 线收盘时评估一次；订阅全开；不含 AI 建议；",
        "> 一只标的命中多条规则合并为一张卡，多只各发各的。",
    ]
    sent = []
    for msg in _chunk(summary):
        sent.append(wecom.send_markdown(msg))

    for r in results:
        d = r["date"]
        per = {}
        for p in r["pushes"]:
            per.setdefault((p["key"], p["name"]), []).append(p)
        for (key, name), items in per.items():
            lines = [f"## 预警回测 · {d[5:]} {name}",
                     f"全天轮询 {r['slots']} 次 · 推送 {len(items)} 条", ""]
            for it in items:
                evs = " / ".join((e["label"] if e.get("level") == "动作" else f"{e['level']}-{e['label']}") for e in it["events"])
                lines.append(f"> **{it['time']}** {evs}")
                for e in it["events"]:
                    lines.append(f"> · {_clip(e['text'], 90)}")
            for msg in _chunk(lines):
                sent.append(wecom.send_markdown(msg))
    return sent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", action="append", required=True)
    ap.add_argument("--keys", default="sz300613,sh688018")
    ap.add_argument("--interval", default="5m", choices=["5m", "15m", "60m"])
    ap.add_argument("--send", action="store_true", help="把汇总结果发到企业微信")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    keys = [k.strip() for k in args.keys.split(",") if k.strip()]
    results = [run_day(d, keys, interval=args.interval) for d in args.date]
    if args.json:
        slim = [{"date": r["date"], "slots": r["slots"],
                 "pushes": [{"time": p["time"], "key": p["key"], "name": p["name"],
                             "events": p["events"]} for p in r["pushes"]]} for r in results]
        print(json.dumps(slim, ensure_ascii=False, indent=1))
    report = build_report(results)
    for b in report["blocks"]:
        print("\n=== " + b["name"] + " ===")
        print(b["text"])
    if args.send:
        sent = send_wecom(results)
        for i, r in enumerate(sent, 1):
            print(f"[发送 {i}/{len(sent)}]", json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    main()
