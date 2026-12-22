#!/usr/bin/env python3
"""告警融合层：客观量价（实时报价）+ 研判结论（大模型落盘）→ 告警引擎 payload。

设计约束（用户明确要求）：
  · 告警依赖的所有「研判结论」——立场、关键位、目标、失效位、结构——一律来自
    deep_analysis.json（WorkBuddy 大模型研判结果），不再来自 ictpa 规则引擎。
  · 价格/涨跌/量比/振幅/开盘/昨收等客观量价仍取实时报价 watchlist_quotes.json，
    保证价格穿越类告警保持盘中实时性。
  · 本层只读、不写盘，不调用任何外部接口。

字段映射（LLM signal → 告警引擎 view）：
  action 加仓→偏多 / 减仓·止损·规避→偏空 / 持有·观望→中性
  confidence → score（0-100）
  key_levels.support/resistance/invalidation → levels / zones
"""
from __future__ import annotations

import json
import os
import time

BASE = os.path.dirname(os.path.abspath(__file__))
QUOTES_PATH = os.path.join(BASE, "watchlist_quotes.json")
DEEP_PATH = os.path.join(BASE, "deep_analysis.json")


def _read(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _stance_from_action(action: str) -> str:
    a = str(action or "")
    if a in ("加仓",):
        return "偏多"
    if a in ("减仓", "止损", "规避", "止盈"):
        return "偏空"
    return "中性"


def _nearest_below(levels, price):
    """取低于现价、且最接近现价的一档作为支撑。"""
    nums = sorted(float(x) for x in (levels or []) if x not in (None, ""))
    below = [x for x in nums if price and x <= float(price)]
    return below[-1] if below else (nums[0] if nums else None)


def _nearest_above(levels, price):
    """取高于现价、且最接近现价的一档作为压力。"""
    nums = sorted(float(x) for x in (levels or []) if x not in (None, ""))
    above = [x for x in nums if price and x >= float(price)]
    return above[0] if above else (nums[-1] if nums else None)


def _zones(levels, price):
    """把关键位数组转成告警引擎期望的 zones 结构（low/high/center）。"""
    out = []
    for x in sorted(float(v) for v in (levels or []) if v not in (None, "")):
        band = max(x * 0.003, 0.01)
        out.append({"low": round(x - band, 3), "high": round(x + band, 3), "center": x})
    return out


def build_alerts_payload() -> dict:
    """合成告警 payload：客观量价来自实时报价，研判结论来自 LLM 落盘。"""
    quotes_doc = _read(QUOTES_PATH, {})
    deep_doc = _read(DEEP_PATH, {})
    quotes = quotes_doc.get("quotes") or {}
    signals = deep_doc.get("signals") or {}

    views = {}
    for key, q in quotes.items():
        sig = signals.get(key)
        if not sig:
            continue  # 没有大模型研判的标的不做研判类告警（仍可被纯客观告警覆盖见下）
        price = q.get("price")
        try:
            price = float(price)
        except (TypeError, ValueError):
            price = 0.0
        kl = sig.get("key_levels") or {}
        sup_low = _nearest_below(kl.get("support"), price)
        res_high = _nearest_above(kl.get("resistance"), price)
        inv = kl.get("invalidation")
        conf = sig.get("confidence")
        try:
            score = round(float(conf) * 100, 1)
        except (TypeError, ValueError):
            score = 0
        stance = _stance_from_action(sig.get("action"))

        view = {
            "key": key, "name": q.get("name") or sig.get("name") or key,
            "market": q.get("market") or "A股", "market_id": q.get("market_id") or "cn",
            "price": price, "pct": q.get("pct"), "open": q.get("open"),
            "high": q.get("high"), "low": q.get("low"),
            "day_high": q.get("high"), "day_low": q.get("low"),
            "prev_close": q.get("prev_close"), "amplitude": q.get("amplitude"),
            "vol_ratio_15m": q.get("vol_ratio"), "asof": q.get("asof") or quotes_doc.get("updated_at"),
            "quote_stale": bool(q.get("quote_stale")),
            "decision_gate": {"actionable": not bool(q.get("quote_stale")),
                              "quality": "高" if not q.get("quote_stale") else "低"},
            # ---- 研判结论：全部来自大模型 ----
            "view": {
                "stance": stance, "score": score,
                "confidence": conf, "action": sig.get("action"),
                "headline": sig.get("trend") or "",
                "reasoning": sig.get("reasoning") or "",
                "target": (_nearest_above(kl.get("resistance"), price) or ""),
            },
            "levels": {
                "support_low": sup_low, "resistance_high": res_high,
                "invalidation": inv, "targets": kl.get("resistance") or [],
                "support": sup_low, "resistance": res_high,
            },
            "zones": {
                "supports": _zones(kl.get("support"), price),
                "resistances": _zones(kl.get("resistance"), price),
            },
            "structure": {"trend": sig.get("trend") or ""},
        }
        views[key] = view

    # 没有 LLM 研判但仍在报价池里的标的：给一份纯客观 view，让 fast_move / 量价 / 振幅
    # 这类不依赖研判的告警仍然工作（研判字段留空，相关规则自然跳过）。
    for key, q in quotes.items():
        if key in views:
            continue
        views[key] = {
            "key": key, "name": q.get("name") or key,
            "market": q.get("market") or "A股", "market_id": q.get("market_id") or "cn",
            "price": q.get("price"), "pct": q.get("pct"), "open": q.get("open"),
            "high": q.get("high"), "low": q.get("low"),
            "day_high": q.get("high"), "day_low": q.get("low"),
            "prev_close": q.get("prev_close"), "amplitude": q.get("amplitude"),
            "vol_ratio_15m": q.get("vol_ratio"), "asof": q.get("asof") or quotes_doc.get("updated_at"),
            "quote_stale": bool(q.get("quote_stale")),
            "decision_gate": {"actionable": not bool(q.get("quote_stale"))},
            "view": {}, "levels": {}, "zones": {},
        }

    # updated_at 用 LLM 落盘时间 + 报价时间组合：任一更新都触发新一轮评估
    updated = f"{deep_doc.get('updated_at', '')}|{quotes_doc.get('updated_at', '')}"
    return {"updated_at": updated, "quote_time": quotes_doc.get("updated_at"),
            "deep_updated_at": deep_doc.get("updated_at"), "views": views, "count": len(views)}


if __name__ == "__main__":
    p = build_alerts_payload()
    print("updated_at", p["updated_at"], "views", p["count"])
    for k, v in list(p["views"].items())[:2]:
        print(k, v.get("name"), "stance", (v.get("view") or {}).get("stance"),
              "score", (v.get("view") or {}).get("score"),
              "levels", v.get("levels"))
