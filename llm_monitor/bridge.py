#!/usr/bin/env python3
"""上下文桥接层：给 WorkBuddy 会话提供客观数据 + 外部信息缓存。

设计约束（用户明确要求）：
  · 不再读取 ai_advice.collect_context 里的支撑/压力/失效/均线排列/结构/研判/量比/ATR
    等本地规则引擎结论——那会让大模型复述规则引擎，失去独立研判价值。
  · 个股上下文 = L1 客观数据（现价/持仓/周期K线）+ L2 外部信息缓存（连接器取数）
    + 项目消息流里的相关新闻。技术面/基本面评分与关键位由大模型自行计算。
  · 只读本地快照与缓存，不调用外部 API、不启动调度线程。

依赖顺序：objective_context(L1) / external_context(L2) -> 本层 -> 会话大模型评分 -> store(L4)。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import objective_context as oc  # noqa: E402
import external_context as ec  # noqa: E402


def _read(name: str, default=None):
    try:
        with open(PROJECT_ROOT / name, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def cn_keys() -> list[str]:
    """本地 A 股自选股代码列表。"""
    try:
        import watchlist
        return [s.get("key") for s in watchlist.cn_stocks() if s.get("key")]
    except Exception:
        stocks = (_read("watchlist.json", {}).get("stocks") or [])
        return [s.get("key") for s in stocks
                if str(s.get("key") or "").startswith(("sh", "sz"))]


def list_watchlist() -> list[dict]:
    """自选股清单：现价、涨跌、报价时间（客观字段，无交易结论）。"""
    keys = cn_keys()
    quotes = (_read("watchlist_quotes.json", {}).get("quotes") or {})
    out = []
    for key in keys:
        q = quotes.get(key) or {}
        out.append({
            "key": key, "name": q.get("name") or key,
            "price": q.get("price"), "pct": q.get("pct"),
            "asof": q.get("asof"), "stale": bool(q.get("quote_stale")),
        })
    return out


def _related_news(key: str) -> list[dict]:
    """从项目消息流里挑出与该标的相关的条目（客观消息，非研判）。"""
    quotes = (_read("watchlist_quotes.json", {}).get("quotes") or {})
    name = (quotes.get(key) or {}).get("name") or ""
    digits = "".join(ch for ch in key if ch.isdigit())[-6:]
    needles = [x for x in (name, digits) if x]
    messages = _read("news.json", {}).get("messages") or []
    hits = []
    for m in messages:
        text = str(m.get("title") or m.get("text") or m.get("content") or "")
        if any(n and n in text for n in needles):
            hits.append({k: m.get(k) for k in ("time", "level", "title", "source", "url") if k in m})
            if len(hits) >= 8:
                break
    return hits


def get_stock_context(key: str, periods=None, limit: int = 60) -> dict:
    """个股盯盘上下文（客观版）：现价/持仓/周期K线 + 外部信息缓存 + 相关消息。

    不含支撑/压力/失效/均线/结构/研判等规则引擎结论；由大模型自行评分与定关键位。
    periods 默认四个周期；limit 默认每周期 60 根。
    """
    key = str(key or "").strip()
    if key not in cn_keys():
        return {"error": f"{key} 不在 A 股自选股中", "available": cn_keys()}
    ctx = oc.get_price_bars(key, periods=periods, limit=limit)
    if not ctx.get("ok"):
        return ctx
    ext = ec.get_external_context(key=key)
    ctx["外部信息"] = ext
    ctx["相关消息"] = _related_news(key)
    return ctx


def get_market_context() -> dict:
    """大盘客观价格 + 板块资金原始数据 + 已缓存的行业信息（无规则结论）。"""
    out = oc.get_market_prices()
    out["外部信息"] = ec.get_external_context()
    return out


def get_sector_context(sector: str) -> dict:
    """板块观察复用：某行业的缓存信息 + 板块资金原始数据，供盘后复盘展示。"""
    sector = str(sector or "").strip()
    ext = ec.get_external_context(sector=sector) if sector else ec.get_external_context()
    ff = _read("fund_flow.json", {})
    flow = next((s for s in (ff.get("sectors") or [])
                 if str(s.get("name")) == sector), None) if sector else None
    return {"sector": sector, "外部信息": ext, "资金": flow, "data_date": ff.get("data_date")}
