#!/usr/bin/env python3
"""
报价线程 —— 盘中准实时的"眼睛"

只做一件事：按固定间隔（默认 15 秒）拉 A股 + 美股报价，原子写 quotes.json。
研判、异常检测、邮件全部由别的线程读这份文件，互不阻塞。

为什么要单独拆出来：
  旧版把"拉报价"绑死在"跑完整 ICT/PA 研判"里，一次巡检要串行发 15+ 个 HTTP 请求，
  导致报价刷新粒度被迫等于巡检粒度（最长 30 分钟）。拆开后报价 15 秒一刷，
  研判按自己的节奏（默认 60 秒）跑，两者互不拖累。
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
INTERVAL = max(5, int(REFRESH.get("quote_seconds", 15)))
US_QUOTES_TTL = int(REFRESH.get("us_quote_ttl_seconds", 60))

_state = {"us": {}, "us_ts": 0.0}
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

        # 美股：新浪延迟行情，60 秒内不重复拉（A股 15 秒一刷时没必要跟着打美股接口）
        now = time.time()
        if force or now - _state["us_ts"] >= US_QUOTES_TTL or not _state["us"]:
            try:
                us = technical.fetch_us_quotes()
                if us:
                    _state["us"] = us
                    _state["us_ts"] = now
            except Exception as e:
                print(f"[报价] 美股拉取失败: {type(e).__name__} {e}")
        us = _state["us"] or (prev.get("us") or {})

        us_sess = ""
        for q in us.values():
            if q.get("session_label"):
                us_sess = q["session_label"]
                break

        payload = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "a": a, "us": us,
            "a_trading_day": ok, "a_reason": reason,
            "us_session": us_sess,
            "count": len(a) + len(us),
        }
        _atomic_write(payload)
        return payload


def start_scheduler():
    """后台线程：每 INTERVAL 秒刷新一次报价。"""
    def loop():
        print(f"[报价] 线程启动，每 {INTERVAL} 秒刷新")
        while True:
            try:
                p = refresh()
                if p.get("count", 0) == 0:
                    print("[报价] 本轮无数据（接口异常或非交易时段）")
            except Exception as e:
                print(f"[报价] 刷新失败: {type(e).__name__} {e}")
            time.sleep(INTERVAL)

    t = threading.Thread(target=loop, daemon=True, name="quote-loop")
    t.start()
    return t


if __name__ == "__main__":
    print(json.dumps(refresh(force=True), ensure_ascii=False, indent=2)[:800])
