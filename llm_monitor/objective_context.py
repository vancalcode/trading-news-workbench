#!/usr/bin/env python3
"""L1 客观数据层：只提供价格、周期 K 线、成交量等客观事实。

设计约束（用户明确要求）：
  · 只给客观数据，不返回支撑/压力/失效/均线排列/结构/研判/量比/ATR/区间位置/数据门槛结论。
  · 那些结论必须由 WorkBuddy 会话里的大模型基于客观数据自行计算，避免复述本地规则引擎。
  · 只读取现有快照与本地 K 线库，不写任何文件，不调外部 API。

数据源：
  · 现价/报价元数据 -> watchlist_quotes.json（kline.latest_quote 同款回退）
  · 各周期 K 线 -> kline.bars()（本地 history_store，已含 live bar 合成）
  · 持仓成本 -> watchlist_costs.json（客观持仓事实，非规则结论）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

PERIODS = ("1D", "60m", "15m", "5m")


def _read(name: str, default=None):
    try:
        with open(PROJECT_ROOT / name, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _parse_periods(periods) -> list[str]:
    """接受 '1D,60m' 字符串或 ['1D','60m'] 列表，统一成合法周期列表。"""
    if not periods:
        return list(PERIODS)
    raw = periods.split(",") if isinstance(periods, str) else list(periods)
    out = [p.strip() for p in raw if str(p).strip() in PERIODS]
    return out or list(PERIODS)


def _position(key: str) -> dict:
    """客观持仓事实：成本/方向/数量，不含任何盈亏比或止损建议。"""
    rec = (_read("watchlist_costs.json", {}) or {}).get(key) or {}
    if not rec:
        return {}
    return {k: rec.get(k) for k in ("cost", "side", "shares", "updated_at", "note") if rec.get(k) is not None}


def _quote_contract(quote: dict) -> dict:
    return {
        "asof": quote.get("asof") or quote.get("quote_time") or "",
        "quality": "低" if quote.get("quote_stale") else "高",
        "source": quote.get("quote_source") or "新浪行情",
    }


def get_quote(key: str) -> dict:
    """现价 + 报价元数据 + 持仓事实（不含 K 线、不含任何研判结论）。"""
    key = str(key or "").strip()
    try:
        import kline
        quote = kline.latest_quote(key)
    except Exception as e:
        return {"ok": False, "error": f"报价读取失败: {type(e).__name__}: {e}"}
    if not quote:
        return {"ok": False, "error": f"{key} 没有可用报价快照"}
    out_quote = {k: quote.get(k) for k in (
        "key", "name", "price", "prev_close", "pct", "open", "high", "low",
        "volume", "amount", "turnover", "pe", "amplitude", "float_mv",
        "quote_date", "quote_time", "quote_source", "quote_status", "quote_stale",
        "age_seconds", "asof", "received_at",
    ) if quote.get(k) is not None}
    return {
        "ok": True, "key": key, "name": quote.get("name") or key,
        "quote": out_quote, "position": _position(key),
        "data_contract": _quote_contract(quote),
    }


def get_price_bars(key: str, periods=None, limit: int = 60) -> dict:
    """一只自选股的客观行情：现价 + 持仓事实 + 各周期 OHLCV。

    返回里没有任何规则引擎结论。periods 用逗号分隔字符串或列表，默认四个周期。
    limit 默认 60 根，够大模型自行算支撑压力/均线，又不至于撑爆上下文。
    """
    key = str(key or "").strip()
    base = get_quote(key)
    if not base.get("ok"):
        return base
    period_list = _parse_periods(periods)
    try:
        limit = max(30, min(int(limit or 60), 500))
    except (TypeError, ValueError):
        limit = 60

    bars = {}
    for p in period_list:
        try:
            import kline as _k
            r = _k.bars(key, p, limit)
            raw = r.get("bars") or []
            bars[p] = {
                "ok": bool(r.get("ok")),
                "count": r.get("count", 0),
                "source": r.get("source", ""),
                "period_label": r.get("period_label", ""),
                "asof": raw[-1].get("t") if raw else "",
                "bars": [{"t": b["t"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]}
                         for b in raw],
                "note": r.get("note", ""),
            }
        except Exception as e:
            bars[p] = {"ok": False, "count": 0, "bars": [], "error": f"{type(e).__name__}: {e}"}

    base["bars"] = bars
    return base


def get_market_prices() -> dict:
    """大盘客观价格：指数现价涨跌 + 板块资金原始数值（不下结论、不判方向）。"""
    tv = _read("technical_view.json", {})
    indexes = []
    for k in ("sh000001", "sz399006", "sh000688"):
        v = (tv.get("views") or {}).get(k) or {}
        if v:
            indexes.append({f: v.get(f) for f in ("key", "name", "price", "pct", "asof", "quote_source")
                            if v.get(f) is not None})
    ff = _read("fund_flow.json", {})
    sectors = [{
        "name": s.get("name"), "change": s.get("change"),
        "today_net": s.get("today_net"), "data_date": s.get("data_date"),
    } for s in (ff.get("sectors") or [])[:12]]
    return {"indexes": indexes, "sectors": sectors, "data_date": ff.get("data_date")}
