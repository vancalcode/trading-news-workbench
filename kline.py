#!/usr/bin/env python3
"""
K 线数据接口（卡片点击弹窗用）

统一走本地 K 线库 history_store（与研判同一份数据，避免"图和研判对不上"）：
  · A股 / 指数 / ETF：新浪日线 + 分钟线，本地库不足时按需补齐
  · OKX 标的：OKX V5 K 线
  · 美股（gb_ 前缀）：只有日线（新浪/腾讯为延迟行情，无分钟级）
最后一根用最新报价合成 live bar，与页面报价同一时刻。
"""
import os
import json
from datetime import datetime

import history_store

BASE = os.path.dirname(os.path.abspath(__file__))

PERIODS = {"1D": "日线", "60m": "60分", "15m": "15分", "5m": "5分"}
SCALE = {"60m": 60, "15m": 15, "5m": 5}


def _load_json(name, default):
    try:
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def latest_quote(key):
    """最新报价（合成 live bar 用）。优先自选股报价，其次盯盘中心报价。"""
    if key.startswith("gb_"):
        return (_load_json("technical_view.json", {}).get("us_quotes") or {}).get(key)
    q = (_load_json("watchlist_quotes.json", {}).get("quotes") or {}).get(key)
    if q:
        return q
    return (_load_json("technical_view.json", {}).get("quotes") or {}).get(key)


def _fetch_period(key, period, limit):
    """按需拉一个周期的 K 线。返回 (bars, source)。"""
    if key.startswith("okx_"):
        import okx
        inst = key[4:]
        bar = "1H" if period == "60m" else period     # OKX 的 60 分钟周期名是 1H
        return okx.fetch_kline(inst, bar=bar, limit=limit), "okx"
    import technical
    if period == "1D":
        return technical.fetch_kline(key, datalen=limit), "sina"
    return technical.fetch_intraday_kline(key, SCALE[period], datalen=limit), "sina"


def available_periods(key):
    """该标的能出图的周期（美股只有日线）。"""
    if key.startswith("gb_"):
        return ["1D"]
    return list(PERIODS.keys())


def bars(key, period="15m", limit=180):
    """返回 {ok, key, period, bars:[{t,o,h,l,c,v}], source, count, fetched_at, note}"""
    if period not in PERIODS:
        return {"ok": False, "error": f"不支持的周期：{period}"}
    try:
        limit = max(30, min(int(limit or 180), 500))
    except (TypeError, ValueError):
        limit = 180

    note, source = "", "local"
    if key.startswith("gb_"):
        if period != "1D":
            return {"ok": True, "key": key, "period": period, "period_label": PERIODS[period],
                    "source": "sina-us", "count": 0, "bars": [],
                    "periods": available_periods(key),
                    "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "note": "美股只有日线 K 线（新浪/腾讯为延迟行情，没有分钟级数据）"}
        import ictpa
        raw = ictpa.fetch_us_kline_cached(key, datalen=limit)
        source = "sina-us"
    else:
        have = history_store.read_bars(key, period, limit)
        if len(have) < min(limit, 60):
            # 本地库不够：按需整段补齐（只补当前周期，不拉满四周期）
            try:
                fetched, src = _fetch_period(key, period, max(limit, 120))
                if fetched:
                    history_store.upsert_bars(key, period, fetched, src)
                    source = src
            except Exception as e:
                print(f"[K线] 补齐失败 {key} {period}: {type(e).__name__} {str(e)[:60]}")
        else:
            try:
                history_store.sync_incremental(key, key)   # 自带 TTL 节流
            except Exception as e:
                print(f"[K线] 增量失败 {key}: {type(e).__name__} {str(e)[:60]}")
        raw = history_store.series(key, period, limit, quote=latest_quote(key))

    out, seen = [], set()
    for b in raw or []:
        t = str(b.get("day") or "").strip()
        if not t or t in seen:
            continue
        try:
            o = float(b.get("open") or 0)
            h = float(b.get("high") or 0)
            l = float(b.get("low") or 0)
            c = float(b.get("close") or 0)
        except (TypeError, ValueError):
            continue
        if c <= 0:
            continue
        seen.add(t)
        out.append({"t": t, "o": o or c, "h": h or c, "l": l or c, "c": c,
                    "v": float(b.get("volume") or 0)})
    out.sort(key=lambda x: x["t"])

    if not out:
        note = note or "这个周期没有拉到 K 线（本地库为空且接口未返回数据）"
    return {"ok": True, "key": key, "period": period, "period_label": PERIODS[period],
            "source": source, "count": len(out), "bars": out,
            "periods": available_periods(key),
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "note": note}


if __name__ == "__main__":
    import sys
    k = sys.argv[1] if len(sys.argv) > 1 else "sh688018"
    p = sys.argv[2] if len(sys.argv) > 2 else "15m"
    r = bars(k, p)
    print(r["key"], r["period"], r["source"], r["count"], r["note"])
    for b in r["bars"][-3:]:
        print(" ", b)
