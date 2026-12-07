#!/usr/bin/env python3
"""
自选股持仓成本（页面卡片填写，持久化）

成本只用于卡片显示浮动盈亏与盈亏比，不参与任何研判/预警计算。
状态落 watchlist_costs.json，运行生成、已 gitignore。

记录格式：{key: {"cost": 159.726, "side": "long"|"short"}}
旧版纯数字记录会在读取时自动升级为 long（A股默认做多）。
"""
import os
import json
import threading

BASE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(BASE, "watchlist_costs.json")
_lock = threading.Lock()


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
            try:
                cost = float(val.get("cost") or 0)
            except (TypeError, ValueError):
                cost = 0
            side = "short" if val.get("side") == "short" else "long"
        else:
            try:
                cost = float(val or 0)
            except (TypeError, ValueError):
                cost = 0
            side = "long"
        if cost > 0:
            out[key] = {"cost": round(cost, 6), "side": side}
    return out


def _save(data):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)


def set_cost(key, cost, side=None):
    """设置/清除成本。cost 为空/非法时清除；side 不传则保留原值，默认 long。"""
    key = str(key or "").strip()
    if not key:
        return False, "缺少标的"
    with _lock:
        d = load()
        try:
            c = float(cost) if cost not in (None, "") else 0
        except (TypeError, ValueError):
            c = 0
        if c > 0:
            old = d.get(key) or {}
            s = side if side in ("long", "short") else old.get("side", "long")
            d[key] = {"cost": round(c, 6), "side": s}
            msg = f"已记录成本 {c:g}（{'做多' if s == 'long' else '做空'}）"
        else:
            d.pop(key, None)
            msg = "已清除成本"
        _save(d)
    return True, msg
