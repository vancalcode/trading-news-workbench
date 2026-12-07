#!/usr/bin/env python3
"""
自选股持仓成本（页面卡片填写，持久化）

成本只用于卡片显示浮动盈亏与盈亏比，不参与任何研判/预警计算。
状态落 watchlist_costs.json，运行生成、已 gitignore。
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
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(data):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)


def set_cost(key, cost):
    """设置/清除成本。cost 为 None / 0 / 非法值时清除。返回 (ok, message)。"""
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
            d[key] = round(c, 6)
            msg = f"已记录成本 {c:g}"
        else:
            d.pop(key, None)
            msg = "已清除成本"
        _save(d)
    return True, msg
