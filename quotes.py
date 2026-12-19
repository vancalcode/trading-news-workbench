#!/usr/bin/env python3
"""
报价线程 —— 盘中准实时的"眼睛"

只做一件事：每 30 秒拉 A股报价，原子写 quotes.json。
研判、异常检测、邮件全部由别的线程读这份文件，互不阻塞。
"""
import os
import json
import time
import threading
from datetime import datetime

import technical

BASE = os.path.dirname(os.path.abspath(__file__))
QUOTES_PATH = os.path.join(BASE, "quotes.json")

with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

REFRESH = RULES.get("refresh", {})
INTERVAL = max(5, int(REFRESH.get("quote_seconds", 30)))

_lock = threading.Lock()


def load():
    """读取最近一次报价。返回 dict 或 None。"""
    try:
        with open(QUOTES_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def age_seconds(payload=None):
    """报价文件距今多少秒（用于前端判断是否新鲜）。"""
    p = payload if payload is not None else load()
    if not p or not p.get("updated_at"):
        return None
    try:
        t = datetime.strptime(p["updated_at"], "%Y-%m-%d %H:%M:%S")
        return max(0, int((datetime.now() - t).total_seconds()))
    except Exception:
        return None


def _atomic_write(payload):
    tmp = QUOTES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, QUOTES_PATH)


def refresh(force=False):
    """拉一次报价并落盘。返回 payload。"""
    with _lock:
        ok, reason = technical.is_trading_day()
        prev = load() or {}

        # A股：非交易日沿用上次结果，避免周末反复打接口
        if ok or force or not prev.get("a"):
            try:
                a = technical.fetch_quotes()
            except Exception as e:
                print(f"[报价] A股拉取失败: {type(e).__name__} {e}")
                a = prev.get("a") or {}
        else:
            a = prev.get("a") or {}

        # 非交易日沿用上次收盘价时，updated_at 标为真实数据时间
        prev_ts = prev.get("updated_at")
        a_stale = (not ok) and bool(prev.get("a"))
        stale = a_stale
        fresh_ts = prev_ts if stale else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        th = RULES.get("thresholds", {})
        live_alerts = []
        live_quotes = [] if stale else list(a.values())
        for q in live_quotes:
            pct = float(q.get("pct") or 0)
            amp = float(q.get("amplitude") or 0)
            level = "high" if abs(pct) >= 2.0 else ("mid" if abs(pct) >= 0.7 else None)
            if level:
                live_alerts.append({"symbol_name": q.get("name", ""), "symbol": q.get("key", ""),
                                    "type": "日内异动", "level": level, "value": round(pct, 2),
                                    "market": "A股"})
            if amp >= th.get("amplitude_pct", 1.5):
                live_alerts.append({"symbol_name": q.get("name", ""), "symbol": q.get("key", ""),
                                    "type": "振幅异常", "level": "mid", "value": round(amp, 2),
                                    "market": "A股"})

        payload = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data_time": fresh_ts,
            "stale": stale,
            "a_stale": a_stale,
            "a": a,
            "a_trading_day": ok, "a_reason": reason,
            "live_alerts": live_alerts,
            "count": len(a),
        }
        _atomic_write(payload)
        return payload


def start_scheduler(on_refresh=None):
    """后台线程：每 INTERVAL 秒刷新一次报价；on_refresh 在报价落盘后同步调用。"""
    def loop():
        print(f"[报价] 线程启动，每 {INTERVAL} 秒刷新" +
              ("（研判同步）" if on_refresh else ""))
        while True:
            started = time.time()
            try:
                p = refresh()
                if p.get("count", 0) == 0:
                    print("[报价] 本轮无数据（接口异常或非交易时段）")
                if on_refresh:
                    on_refresh()
            except Exception as e:
                print(f"[报价] 刷新失败: {type(e).__name__} {e}")
            # 扣掉本轮耗时，保持 30 秒节奏，不把抓取时间累加进周期
            time.sleep(max(1, INTERVAL - (time.time() - started)))

    t = threading.Thread(target=loop, daemon=True, name="quote-loop")
    t.start()
    return t


if __name__ == "__main__":
    print(json.dumps(refresh(force=True), ensure_ascii=False, indent=2)[:800])
