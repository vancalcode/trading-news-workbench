#!/usr/bin/env python3
"""非 A 股自选股行情（OKX 加密货币 / 美股永续等）——已从 watchlist.py 抽离。

当前不参与任何定时调度：仅保留请求实现，后续由独立的「加密/美股」板块接入并
自行管理调度、研判、预警与推送；自选股主模块只处理 A 股。

存储：watchlist.json 里非 A 股 key（okx_ 前缀）仍保留，本模块可按需读取；
行情落到独立文件 watchlist_quotes_other.json，不污染 A 股 watchlist_quotes.json。
"""
import os
import json
import threading
from datetime import datetime

import markets

BASE = os.path.dirname(os.path.abspath(__file__))
WL_PATH = os.path.join(BASE, "watchlist.json")
QUOTES_PATH = os.path.join(BASE, "watchlist_quotes_other.json")

_lock = threading.Lock()


def _load():
    try:
        with open(WL_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"stocks": [], "updated_at": ""}


def other_keys():
    """watchlist.json 中非 A 股的 key（okx_ 等）。"""
    return [s.get("key") for s in _load().get("stocks", [])
            if s.get("key") and markets.market_id_of(s.get("key")) not in ("cn", "")]


def fetch_all(keys=None):
    """按市场适配器拉非 A 股报价。返回 {key: quote}。"""
    if keys is None:
        keys = other_keys()
    keys = [k for k in keys if markets.market_id_of(k) not in ("cn", "")]
    groups = {}
    for k in keys:
        a = markets.for_key(k)
        if a is None:
            continue
        groups.setdefault(a.id, (a, []))[1].append(k)
    quotes = {}
    for a, ks in groups.values():
        try:
            got = a.fetch_quotes(ks) or {}
            for k, q in got.items():
                quotes[k] = a.stamp(q)
        except Exception as e:
            print(f"[非A股] {a.label} 行情失败: {type(e).__name__} {e}")
    return quotes


def refresh(force=False):
    """拉一次非 A 股报价并落盘到 watchlist_quotes_other.json（无定时调度）。"""
    with _lock:
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        keys = other_keys()
        if not keys:
            payload = {"updated_at": now_text, "quotes": {}, "count": 0, "reason": "无非A股自选"}
        else:
            quotes = fetch_all(keys)
            payload = {"updated_at": now_text, "quotes": quotes, "count": len(quotes),
                       "reason": "" if quotes else "行情源未返回数据"}
        tmp = QUOTES_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, QUOTES_PATH)
        return payload


if __name__ == "__main__":
    print(json.dumps(refresh(force=True), ensure_ascii=False, indent=2)[:1200])
