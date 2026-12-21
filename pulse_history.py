#!/usr/bin/env python3
"""
盘面脉搏 · 日频存档与回看

目标：给「盘面脉搏」补上历史视角 —— 每天的量能温度/广度/资金，回头能验证信号准不准。

数据来源（全部读 data-infra 的现有 SQLite，只读、不重复拉网络）：
  a_share_history.sqlite3 / stock_daily      成交额、涨跌家数、全市场等权涨跌
  sentiment_history.sqlite3 / market_breadth_daily  涨停/跌停/炸板（有则合并）
  margin_history.sqlite3 / stock_margin_daily 融资净买入（两融，T+1 披露）

实时信号存档（只有盘中能拿到，历史没有）由 market_pulse.build() 调 record_signal()
写入 pulse_signals.json；build() 时按日期合并进回看记录。

输出 pulse_history.json：
  {
    "updated_at": ..., "data_through": "...",
    "days": [ {date, amount_yi, volume_temp, up, down, flat, breadth_ratio,
               eq_pct, limit_up, limit_down, margin_net_yi,
               signal, signal_score, next_eq_pct} ... ]   # 最新在前
  }

口径说明：
  volume_temp = 当日全市场成交额 / 前5个交易日平均成交额（东财实时卡用的是指数成交量
  口径，两者数值接近但非严格一致）。
  eq_pct = 全部个股涨跌幅的算术平均（等权），非指数涨跌。
  next_eq_pct = 下一交易日全市场等权涨跌，用于回看信号方向是否对得上。
"""
import os
import json
import time
import sqlite3
from datetime import datetime

import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(BASE, "pulse_history.json")
SIGNAL_PATH = os.path.join(BASE, "pulse_signals.json")

MAX_DAYS = 30          # 回看保留最近 N 个交易日
_CACHE_TTL = 300       # 内存/文件缓存 5 分钟
_cache = {"ts": 0.0, "data": None}


def _data_dir():
    """复用 fund_flow 的数据目录解析（QUANTDATA_DATA_DIR / data-infra config）。"""
    import fund_flow
    return os.path.dirname(fund_flow._resolve_db_path())


def _connect_ro(path):
    """只读打开 SQLite，绝不写 data-infra。"""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _exists(path):
    return os.path.isfile(path)


# ---------- 实时信号存档 ----------

def _load_signals():
    try:
        with open(SIGNAL_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_signals(d):
    tmp = SIGNAL_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SIGNAL_PATH)


def record_signal(result):
    """从 market_pulse.build() 的结果存档当日信号。

    日期取 flow_time（主力净流入分钟数据的日期，即真实交易日期），
    这样周末用上一交易日收盘数据算出的信号也能归到正确的交易日。
    """
    if not result:
        return
    date = (result.get("flow_time") or "")[:10] or (result.get("updated_at") or "")[:10]
    sig = result.get("signal") or {}
    if not date or not sig.get("signal") or result.get("stale") or not sig.get("actionable"):
        return
    d = _load_signals()
    d[date] = {
        "signal": sig.get("signal", ""),
        "score": sig.get("score", 0),
        "main_delta_yi": result.get("main_delta_yi"),
        "volume_temp": result.get("volume_temp"),
        "breadth_ratio": result.get("breadth_ratio"),
        "sh_pct": result.get("sh_pct"),
        "up": result.get("up"),
        "down": result.get("down"),
    }
    _save_signals(d)


# ---------- 历史日频（读 data-infra） ----------

def _load_stock_daily(data_dir):
    db = os.path.join(data_dir, "a_share_history.sqlite3")
    if not _exists(db):
        return []
    con = _connect_ro(db)
    try:
        dates = [r[0] for r in con.execute(
            "SELECT DISTINCT trade_date FROM stock_daily ORDER BY trade_date DESC LIMIT ?",
            (MAX_DAYS + 12,))]
        if not dates:
            return []
        since = min(dates)
        rows = con.execute(
            """SELECT trade_date,
                      SUM(amount) AS amount,
                      SUM(CASE WHEN pct_change>0 THEN 1 ELSE 0 END) AS up,
                      SUM(CASE WHEN pct_change<0 THEN 1 ELSE 0 END) AS down,
                      SUM(CASE WHEN pct_change=0 THEN 1 ELSE 0 END) AS flat,
                      AVG(pct_change) AS eq_pct
               FROM stock_daily WHERE trade_date >= ? GROUP BY trade_date ORDER BY trade_date""",
            (since,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _load_breadth(data_dir, since):
    db = os.path.join(data_dir, "sentiment_history.sqlite3")
    if not _exists(db):
        return {}
    con = _connect_ro(db)
    try:
        rows = con.execute(
            "SELECT trade_date, limit_up_cnt, limit_down_cnt, broken_rate, max_boards "
            "FROM market_breadth_daily WHERE trade_date >= ?", (since,)).fetchall()
        return {r["trade_date"]: dict(r) for r in rows}
    except Exception:
        return {}
    finally:
        con.close()


def _load_margin(data_dir, since):
    db = os.path.join(data_dir, "margin_history.sqlite3")
    if not _exists(db):
        return {}
    con = _connect_ro(db)
    try:
        rows = con.execute(
            "SELECT trade_date, SUM(rzjme) AS rzjme FROM stock_margin_daily "
            "WHERE trade_date >= ? GROUP BY trade_date", (since,)).fetchall()
        return {r["trade_date"]: (r["rzjme"] or 0) / 1e8 for r in rows}
    except Exception:
        return {}
    finally:
        con.close()


def build(verbose=False):
    """从 data-infra 读日频数据 + 合并实时信号存档 → 写 pulse_history.json。"""
    data_dir = _data_dir()
    rows = _load_stock_daily(data_dir)
    if not rows:
        payload = {"updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "data_through": None, "days": [], "error": "data-infra 无 stock_daily 数据"}
        _cache.update(ts=time.time(), data=payload)
        return payload

    since = rows[0]["trade_date"]
    breadth = _load_breadth(data_dir, since)
    margin = _load_margin(data_dir, since)
    signals = _load_signals()

    days = []
    n = len(rows)
    for i, r in enumerate(rows):
        amount = float(r.get("amount") or 0)
        up, down, flat = int(r.get("up") or 0), int(r.get("down") or 0), int(r.get("flat") or 0)
        eq = r.get("eq_pct")
        vt = None
        if i >= 5:
            prev = [float(rows[j].get("amount") or 0) for j in range(i - 5, i)]
            avg = sum(prev) / 5
            if avg > 0:
                vt = round(amount / avg, 2)
        nxt = rows[i + 1].get("eq_pct") if i + 1 < n else None
        b = breadth.get(r["trade_date"]) or {}
        sig = signals.get(r["trade_date"]) or {}
        days.append({
            "date": r["trade_date"],
            "amount_yi": round(amount / 1e8, 0),
            "volume_temp": vt,
            "up": up, "down": down, "flat": flat,
            "breadth_ratio": round(up / max(down, 1), 2),
            "eq_pct": round(float(eq), 2) if eq is not None else None,
            "limit_up": b.get("limit_up_cnt"),
            "limit_down": b.get("limit_down_cnt"),
            "margin_net_yi": round(margin[r["trade_date"]], 2) if r["trade_date"] in margin else None,
            "signal": sig.get("signal"),
            "signal_score": sig.get("score"),
            "next_eq_pct": round(float(nxt), 2) if nxt is not None else None,
        })

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_through": rows[-1]["trade_date"],
        "source": "data-infra(sqlite 只读) + 实时信号存档",
        "days": list(reversed(days[-MAX_DAYS:])),
    }
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_PATH)
    _cache.update(ts=time.time(), data=payload)
    if verbose:
        print(f"  [盘面回看] 已生成 {len(payload['days'])} 日，截止 {payload['data_through']}")
    return payload


def load_or_build(ttl=_CACHE_TTL):
    """内存缓存（TTL）→ 文件 → 重建。供 API 调用。"""
    now = time.time()
    if _cache["data"] and now - _cache["ts"] < ttl:
        return _cache["data"]
    try:
        if os.path.isfile(OUT_PATH) and now - os.path.getmtime(OUT_PATH) < ttl:
            with open(OUT_PATH, encoding="utf-8") as f:
                data = json.load(f)
            _cache.update(ts=now, data=data)
            return data
    except Exception:
        pass
    with runlog.trace("pulse", "history_build", trigger="api", input={"ttl": ttl}) as t:
        d = build()
        t.set_output({"data_through": d.get("data_through"), "days": len(d.get("days") or []),
                      "error": d.get("error")})
        if d.get("error"):
            t.set_status("degraded")
        return d


if __name__ == "__main__":
    r = build(verbose=True)
    for d in r["days"][:8]:
        print(d["date"], "量能", d["volume_temp"], "涨跌比", d["breadth_ratio"],
              "均涨", d["eq_pct"], "涨停", d["limit_up"], "两融", d["margin_net_yi"],
              "信号", d["signal"], "次日", d["next_eq_pct"])
