#!/usr/bin/env python3
"""
个股盯盘 —— 自选股清单与行情层（市场无关）

市场差异全部下沉到 markets/ 适配器：
  · A股      markets/cn.py      新浪 + 腾讯 + 新浪K线
  · 加密货币 markets/crypto.py  OKX 现货/永续，24×7
  · 美股     markets/us.py      OKX 美股永续，美东时段
  · 外汇/期货 markets/fx.py / futures.py（占位，后续接入）

本模块只负责：自选股增删、按市场分组拉报价、统一报价新鲜度口径与落盘。
"""
import os
import json
import time
import threading
from datetime import datetime

import technical
import history_store
import markets

BASE = os.path.dirname(os.path.abspath(__file__))
WL_PATH = os.path.join(BASE, "watchlist.json")
QUOTES_PATH = os.path.join(BASE, "watchlist_quotes.json")

RULES = technical.RULES
_lock = threading.Lock()


def normalize_code(raw):
    """返回 (key, error)。key 规则：
      · A股：sh600519 / sz000001 / bj430047
      · 加密货币：okx_BTC-USDT
      · 美股：okx_NVDA-USDT-SWAP
    支持 6 位代码、中文名、英文代码、OKX instId 以及 us_/crypto_ 前缀。
    """
    return markets.normalize(raw)


def load():
    try:
        with open(WL_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"stocks": [], "updated_at": ""}


def _save(data):
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tmp = WL_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, WL_PATH)


def add(raw_code, name=""):
    """添加自选股。返回 (ok, message, data)。"""
    key, err = normalize_code(raw_code)
    if err:
        return False, err, None
    adapter = markets.for_key(key)
    if adapter is None:
        return False, f"无法识别市场：{raw_code}", None
    ok_key, why = adapter.validate_key(key)
    if not ok_key:
        return False, why or f"{key} 无效", None
    # 之前添加过、后来删除的标的，本地库仍有历史；重新添加时强制刷新补齐，
    # 避免只靠增量同步留下删除期间的缺口。
    had_history = history_store.has_data(key, 20)
    with _lock:
        data = load()
        stocks = data.get("stocks", [])
        if any(s["key"] == key for s in stocks):
            return False, "该股票已在自选列表中", data
        if len(stocks) >= 30:
            return False, "自选股上限 30 只", data
        stocks.append({"key": key, "name": name.strip(), "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")})
        data["stocks"] = stocks
        _save(data)
    # 添加即补齐本地历史 K 线；重新添加时 force 刷新，覆盖删除期间的空档
    result = history_store.backfill(key, key, force=had_history)
    ok_periods = [p for p, n in result.items() if n >= 20]
    msg = f"已重新添加 {key}" if had_history else f"已添加 {key}"
    if ok_periods:
        msg += f"（历史已{'刷新' if had_history else '补齐'} {len(ok_periods)}/4 个周期）"
    else:
        msg += "（历史刷新失败，将用实时行情兜底）"
    return True, msg, data


def remove(key):
    """删除自选股。"""
    with _lock:
        data = load()
        before = len(data.get("stocks", []))
        data["stocks"] = [s for s in data.get("stocks", []) if s["key"] != key]
        if len(data["stocks"]) == before:
            return False, "未找到该股票", data
        _save(data)
    # 只从清单移除，不删 history_store 的 K 线：以后重新添加可直接续用
    return True, f"已删除 {key}（本地 K 线已保留）", data


def fetch_all(keys=None):
    """按市场分组拉自选股行情。返回 {key: quote}"""
    if keys is None:
        keys = [s["key"] for s in load().get("stocks", [])]
    if not keys:
        return {}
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
            print(f"[个股] {a.label} 行情失败: {type(e).__name__} {e}")
    return quotes


def load_quotes():
    try:
        with open(QUOTES_PATH, encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return None
    now = datetime.now()
    trading_day, reason = technical.is_trading_day()
    quotes = payload.get("quotes") or {}
    keys = [s.get("key") for s in load().get("stocks", []) if s.get("key")]
    fresh = delayed = missing = 0
    fresh_times = []
    by_market = {}
    for key in keys:
        adapter = markets.for_key(key)
        if adapter is None:
            missing += 1
            continue
        stat = by_market.setdefault(adapter.id, {"label": adapter.label, "total": 0, "fresh": 0,
                                                 "delayed": 0, "missing": 0})
        stat["total"] += 1
        q = quotes.get(key)
        if not q:
            missing += 1
            stat["missing"] += 1
            continue
        asof = str(q.get("asof") or _quote_time(q, payload.get("data_time") or payload.get("updated_at") or ""))
        age = _quote_age(asof, now)
        stale = bool(q.get("quote_stale")) or age is None or age > adapter.quote_max_age
        if adapter.id == "cn":
            stale = stale or not adapter.is_market_open(now)
        q.update({"asof": asof, "age_seconds": age, "quote_stale": stale,
                  "quote_status": "延迟" if stale else "实时",
                  "market_id": adapter.id, "market": adapter.label,
                  "stale_reason": (adapter.session_reason(now) or reason or "非连续竞价时段")
                  if stale and adapter.id == "cn"
                  else ("行情源时间过旧或本轮未更新" if stale else "")})
        if stale:
            delayed += 1
            stat["delayed"] += 1
        else:
            fresh += 1
            stat["fresh"] += 1
            fresh_times.append(asof)
    a_keys = [k for k in keys if markets.market_id_of(k) == "cn"]
    payload["stale"] = fresh == 0
    payload["a_stale"] = any(not quotes.get(k) or quotes[k].get("quote_stale") for k in a_keys)
    payload["quote_quality"] = {"total": len(keys), "fresh": fresh,
                                "delayed": delayed, "missing": missing}
    payload["by_market"] = by_market
    payload["data_time"] = max(fresh_times) if fresh_times else max(
        (str(q.get("asof") or "") for q in quotes.values()), default="")
    payload["age_seconds"] = max((q.get("age_seconds") or 0 for q in quotes.values()), default=0)
    payload["quotes"] = quotes
    return payload


def _quote_time(q, received_at):
    """返回行情源时间。接口缺少日期时退回本轮接收时间。"""
    qdate = str(q.get("quote_date") or "").strip()
    qtime = str(q.get("quote_time") or "").strip()
    if qdate and qtime:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(qdate + " " + qtime[:8], fmt).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
    return received_at


def _market_open(now):
    """A股连续竞价时段（兼容旧调用）。"""
    return markets.get("cn").is_market_open(now)


def _quote_age(asof, now):
    try:
        parsed = datetime.strptime(asof, "%Y-%m-%d %H:%M:%S")
        return max(0, int((now - parsed).total_seconds()))
    except (TypeError, ValueError):
        return None


def refresh(force=False):
    """拉一次自选股报价并落盘。
    A股按交易日/连续竞价时段判断；加密货币 24×7 始终拉；美股按自身时段拉。
    """
    with _lock:
        now = datetime.now()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        ok, reason = technical.is_trading_day()
        prev = load_quotes() or {}
        prev_q = prev.get("quotes", {})
        keys = [s["key"] for s in load().get("stocks", [])]

        groups = {}
        for k in keys:
            a = markets.for_key(k)
            if a is None:
                continue
            groups.setdefault(a.id, (a, []))[1].append(k)

        fetched = {}
        for a, ks in groups.values():
            if a.id == "cn":
                if force or (ok and a.is_market_open(now)):
                    fetched.update(a.fetch_quotes(ks))
            else:
                fetched.update(a.fetch_quotes(ks))

        # 逐标的保留最后一份有效报价。接口局部失败时不清空卡片，也不把旧价标成新价。
        quotes = {}
        fresh_count = delayed_count = missing_count = 0
        source_times = []
        by_market = {}
        for key in keys:
            adapter = markets.for_key(key)
            if adapter is None:
                missing_count += 1
                continue
            stat = by_market.setdefault(adapter.id, {"label": adapter.label, "total": 0, "fresh": 0,
                                                     "delayed": 0, "missing": 0})
            stat["total"] += 1
            candidate = fetched.get(key)
            old = prev_q.get(key) or {}
            q = dict(candidate or old)
            if not q or float(q.get("price") or 0) <= 0:
                missing_count += 1
                stat["missing"] += 1
                continue
            received_at = now_text if candidate else str(old.get("received_at") or old.get("asof") or now_text)
            asof = _quote_time(q, received_at) if candidate else str(old.get("asof") or _quote_time(q, received_at))
            age = _quote_age(asof, now)
            source_stale = age is None or age > adapter.quote_max_age
            if adapter.id == "cn":
                source_stale = source_stale or not (ok and adapter.is_market_open(now))
            stale = bool(source_stale or not candidate)
            q.update({
                "market_id": adapter.id,
                "market": adapter.label,
                "quote_source": adapter.quote_source,
                "asof": asof,
                "received_at": received_at,
                "age_seconds": age,
                "quote_stale": stale,
                "quote_status": "延迟" if stale else "实时",
                "stale_reason": (adapter.session_reason(now) or reason or "非连续竞价时段")
                if stale and adapter.id == "cn"
                else ("行情接口未返回新报价" if stale else ""),
            })
            quotes[key] = q
            if stale:
                delayed_count += 1
                stat["delayed"] += 1
            else:
                fresh_count += 1
                stat["fresh"] += 1
                source_times.append(asof)

        a_keys = [k for k in keys if markets.market_id_of(k) == "cn"]
        a_stale = any(bool(quotes.get(k, {}).get("quote_stale")) for k in a_keys) or any(k not in quotes for k in a_keys)
        stale = fresh_count == 0
        data_time = max(source_times) if source_times else max(
            (q.get("asof", "") for q in quotes.values()), default="")
        payload = {
            "updated_at": now_text,
            "data_time": data_time,
            "stale": stale, "a_stale": a_stale,
            "trading_day": ok, "reason": reason,
            "quotes": quotes, "count": len(quotes),
            "by_market": by_market,
            "quote_quality": {"total": len(keys), "fresh": fresh_count,
                              "delayed": delayed_count, "missing": missing_count},
        }
        tmp = QUOTES_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, QUOTES_PATH)
        return payload


def start_scheduler(interval=30, on_refresh=None):
    """报价线程。on_refresh 在每次报价落盘后同步调用（用于即时重算研判）。"""
    def loop():
        print(f"[个股] 报价线程启动，每 {interval} 秒刷新" +
              ("（研判同步）" if on_refresh else ""))
        while True:
            started = time.time()
            try:
                payload = refresh()
                if on_refresh and payload.get("quotes"):
                    on_refresh()
            except Exception as e:
                print(f"[个股] 刷新失败: {type(e).__name__} {e}")
            # 扣掉本轮耗时，保持 30 秒节奏
            time.sleep(max(1, interval - (time.time() - started)))
    t = threading.Thread(target=loop, daemon=True, name="watchlist-quote-loop")
    t.start()
    return t


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "add":
        print(add(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "")[1])
    elif len(sys.argv) > 1 and sys.argv[1] == "rm":
        print(remove(sys.argv[2])[1])
    else:
        print(json.dumps(refresh(force=True), ensure_ascii=False, indent=2)[:1200])
