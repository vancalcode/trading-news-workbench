#!/usr/bin/env python3
"""
持仓记录（页面卡片填写，持久化）

记录格式（watchlist_costs.json）：
  {key: {"cost": 159.726, "side": "long"|"short", "shares": 200}}
  · cost   成本价（必填，>0 才算持仓）
  · shares 持仓股数/张数（可空；填了才能算浮亏金额、做T收益、仓位占比）
  · side   方向：A股只能做多，默认 long；OKX 合约可切 short
旧版纯数字记录会在读取时自动升级为 long。

总资金单独存 portfolio.json：{"total_capital": 100000}，用于算仓位占比与加减仓到几成。
"""
import os
import json
import threading

BASE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(BASE, "watchlist_costs.json")
PORTFOLIO_PATH = os.path.join(BASE, "portfolio.json")
_lock = threading.Lock()


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def load():
    try:
        with open(PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, val in raw.items():
        if isinstance(val, dict):
            cost = _to_float(val.get("cost") or 0)
            side = "short" if val.get("side") == "short" else "long"
            shares = _to_float(val.get("shares") or 0)
        else:
            cost = _to_float(val or 0)
            side = "long"
            shares = 0.0
        if cost > 0:
            out[key] = {"cost": round(cost, 6), "side": side,
                        "shares": round(shares, 4) if shares > 0 else None}
    return out


def _save(data):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)


def set_cost(key, cost, side=None, shares=None):
    """设置/清除持仓。cost 为空/非法时清除；side/shares 不传则保留原值。"""
    key = str(key or "").strip()
    if not key:
        return False, "缺少标的"
    with _lock:
        d = load()
        c = _to_float(cost) if cost not in (None, "") else 0
        if c > 0:
            old = d.get(key) or {}
            s = side if side in ("long", "short") else old.get("side", "long")
            if shares is not None:
                sh = _to_float(shares) if shares not in ("",) else 0
            else:
                sh = _to_float(old.get("shares") or 0)
            d[key] = {"cost": round(c, 6), "side": s,
                      "shares": round(sh, 4) if sh > 0 else None}
            msg = f"已记录成本 {c:g}（{'做多' if s == 'long' else '做空'}）"
            if sh > 0:
                msg += f"，持仓 {sh:g} 股"
        else:
            d.pop(key, None)
            msg = "已清除持仓"
        _save(d)
    return True, msg


# ---------- 总资金 ----------

def load_capital():
    """读取总资金；未设置为 0。"""
    try:
        with open(PORTFOLIO_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return _to_float(d.get("total_capital") or 0)
    except Exception:
        return 0.0


def set_capital(value):
    """设置总资金（<=0 视为清除）。"""
    v = _to_float(value)
    tmp = PORTFOLIO_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"total_capital": round(v, 2) if v > 0 else 0}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PORTFOLIO_PATH)
    return True, (f"总资金已设为 {v:,.0f}" if v > 0 else "已清除总资金")
