#!/usr/bin/env python3
"""L2 外部信息缓存层：连接器取数 -> 本地缓存 -> 多模块复用。

为什么需要它
------------
WorkBuddy 的连接器（Wind / 广发证券等）只有会话侧能调，本地 stdio MCP 进程调不了。
所以流程是：
  WorkBuddy 会话用连接器取数 -> save_external_context() 写本地缓存 -> 盯盘 / 板块观察
  两个模块都读这份缓存，不重复取数。

缓存结构（external_context.json）：
  {
    "updated_at": "...",
    "stocks": {
      "<key>": {"name","sector","fundamentals","news","asof","source","ttl_minutes"}
    },
    "sectors": {
      "<行业名>": {"info","sentiment","asof","source","ttl_minutes"}
    }
  }

依赖顺序：L1 客观数据 -> L2 本层 -> 会话侧大模型评分 -> L4 输出落盘。
本层只做存取与 TTL 判定，不评分、不下结论、不调外部 API。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_FILE = PROJECT_ROOT / "external_context.json"

DEFAULT_TTL = {"stocks": 1440, "sectors": 720}  # 分钟：个股基本面 1 天，行业情绪 12 小时


def _atomic_write(data: dict) -> None:
    tmp = str(CACHE_FILE) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CACHE_FILE)


def load_all() -> dict:
    try:
        d = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(d.get("stocks"), dict) and isinstance(d.get("sectors"), dict):
            return d
    except Exception:
        pass
    return {"updated_at": "", "stocks": {}, "sectors": {}}


def _freshness(rec: dict) -> dict:
    """按 asof + ttl_minutes 判定缓存新鲜度，给会话侧决定是否重取。

    asof 允许三种写法：完整秒、到分钟、只有日期。历史缓存里后两种较多，
    旧版只认秒级格式，导致明明当天写入的数据也被判为 stale。
    只有日期时按当日 23:59:59 处理，避免当天数据一早就过期。
    """
    asof = str(rec.get("asof") or "")
    try:
        ttl = max(1, int(rec.get("ttl_minutes") or DEFAULT_TTL["stocks"]))
        parsed = None
        for fmt, is_date_only in (("%Y-%m-%d %H:%M:%S", False),
                                  ("%Y-%m-%d %H:%M", False),
                                  ("%Y-%m-%d", True)):
            try:
                parsed = datetime.strptime(asof, fmt)
                if is_date_only:
                    parsed = parsed.replace(hour=23, minute=59, second=59)
                break
            except ValueError:
                continue
        if parsed is None:
            raise ValueError("unsupported asof format")
        age = max(0.0, time.time() - parsed.timestamp())
        return {"asof": asof, "age_minutes": round(age / 60, 1),
                "ttl_minutes": ttl, "stale": age > ttl * 60}
    except (ValueError, TypeError, OverflowError):
        return {"asof": asof, "age_minutes": None, "ttl_minutes": None, "stale": True}


def save_external_context(payload: dict) -> dict:
    """会话侧用连接器取数后写入。payload 需含 scope(stock|sector)、key、asof、source。

    scope=stock: 另需 name/sector，可选 fundamentals(个股基本面)、news(相关新闻/研报)。
    scope=sector: 另需 info(行业信息)、sentiment(行业情绪),key 即行业名。
    """
    if not isinstance(payload, dict):
        return {"ok": False, "error": "payload 必须是对象"}
    scope = str(payload.get("scope") or "").strip().lower()
    key = str(payload.get("key") or "").strip()
    if scope not in ("stock", "sector") or not key:
        return {"ok": False, "error": "scope 必须是 stock/sector 且 key 不能为空"}
    if not payload.get("source") or not payload.get("asof"):
        return {"ok": False, "error": "必须带 source 与 asof（连接器来源与取数时间）"}
    bucket = "stocks" if scope == "stock" else "sectors"
    rec = {
        "asof": str(payload["asof"]),
        "source": str(payload["source"]),
        "ttl_minutes": payload.get("ttl_minutes") or DEFAULT_TTL[bucket],
    }
    if scope == "stock":
        rec["name"] = payload.get("name") or ""
        rec["sector"] = payload.get("sector") or ""
        for f in ("fundamentals", "news", "profile"):
            if payload.get(f) is not None:
                rec[f] = payload[f]
    else:
        for f in ("info", "sentiment", "catalyst", "risk"):
            if payload.get(f) is not None:
                rec[f] = payload[f]

    d = load_all()
    d[bucket][key] = rec
    d["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _atomic_write(d)
    return {"ok": True, "scope": scope, "key": key, "saved_at": d["updated_at"]}


def get_external_context(key: str = "", sector: str = "") -> dict:
    """读取缓存。key=个股代码，sector=行业名；都为空时返回全部。

    每条记录带 freshness（是否过期），供会话侧决定是否重取连接器数据。
    """
    d = load_all()
    stocks, sectors = d.get("stocks") or {}, d.get("sectors") or {}
    out = {"updated_at": d.get("updated_at", ""), "stocks": {}, "sectors": {}}

    if sector:
        sec = sectors.get(sector)
        if sec:
            out["sectors"][sector] = {**sec, "freshness": _freshness(sec)}
    elif key:
        item = stocks.get(key)
        if item:
            out["stocks"][key] = {**item, "freshness": _freshness(item)}
            sec_name = item.get("sector")
            if sec_name and sectors.get(sec_name):
                sec = sectors[sec_name]
                out["sectors"][sec_name] = {**sec, "freshness": _freshness(sec)}
    else:
        for k, v in stocks.items():
            out["stocks"][k] = {**v, "freshness": _freshness(v)}
        for name, v in sectors.items():
            out["sectors"][name] = {**v, "freshness": _freshness(v)}
    return out


def context_status() -> dict:
    """列出缓存清单与过期状态，供会话侧决定本轮要补哪些连接器数据。"""
    d = load_all()
    stocks = [{"key": k, "name": v.get("name"), "sector": v.get("sector"),
               "source": v.get("source"), **_freshness(v)}
              for k, v in (d.get("stocks") or {}).items()]
    sectors = [{"name": k, "source": v.get("source"), **_freshness(v)}
               for k, v in (d.get("sectors") or {}).items()]
    return {"updated_at": d.get("updated_at", ""), "stocks": stocks, "sectors": sectors}
