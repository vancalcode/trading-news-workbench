#!/usr/bin/env python3
"""
报价线程 —— 盘中准实时的"眼睛"

只做一件事：每 30 秒拉 A股 + 美股报价，原子写 quotes.json。
研判、异常检测、邮件全部由别的线程读这份文件，互不阻塞。

为什么要单独拆出来：
  旧版把"拉报价"绑死在"跑完整 ICT/PA 研判"里，一次巡检要串行发 15+ 个 HTTP 请求，
  导致报价刷新粒度被迫等于巡检粒度（最长 30 分钟）。拆开后报价 30 秒一刷，
  研判紧随报价落盘后计算，两者共用同一份报价。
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

        # 美股：新浪延迟行情，60 秒内不重复拉（与 A股 30 秒节奏解耦，避免重复打接口）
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

        # 数据新鲜度：A股非交易日沿用上次收盘价、美股休市沿用上次收盘价时，
        # 必须把 updated_at 标为真实数据时间，而不是"刚刚刷新"的时间。
        # 否则周末打开页面会显示"报价 N 秒前"，误导为实时行情。
        prev_ts = prev.get("updated_at")
        a_stale = (not ok) and bool(prev.get("a"))
        us_stale = (us_sess in ("", "休市")) and bool(prev.get("us"))
        stale = a_stale and us_stale
        fresh_ts = prev_ts if stale else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # ★ 轻量实时异动：只依据当前报价的日内涨跌幅/振幅，不依赖 K 线，
        #   随 30 秒报价一起更新。让顶部异动条与报价同步，而不是等研判。
        #   完整异动（量能/均线/背离）由 technical.analyze 紧随报价计算，两者合并展示。
        #   ★ 非交易时段沿用收盘价，绝不能当"实时异动"上报（否则周末满屏周五的异动）。
        th = RULES.get("thresholds", {})
        live_alerts = []
        live_quotes = [] if stale else (list(a.values()) + list(us.values()))
        for q in live_quotes:
            pct = float(q.get("pct") or 0)
            amp = float(q.get("amplitude") or 0)
            is_us = "market" in q and q.get("market") == "美股"
            level = "high" if abs(pct) >= 2.0 else ("mid" if abs(pct) >= 0.7 else None)
            if level:
                live_alerts.append({"symbol_name": q.get("name", ""), "symbol": q.get("key", ""),
                                    "type": "日内异动", "level": level, "value": round(pct, 2),
                                    "market": "美股" if is_us else "A股"})
            amp_th = (th.get("amplitude_pct_high", 2.0) * 1.5) if is_us else th.get("amplitude_pct", 1.5)
            if amp >= amp_th:
                live_alerts.append({"symbol_name": q.get("name", ""), "symbol": q.get("key", ""),
                                    "type": "振幅异常", "level": "mid", "value": round(amp, 2),
                                    "market": "美股" if is_us else "A股"})

        payload = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),  # 刷新动作时刻
            "data_time": fresh_ts,              # ★ 数据真实时刻（前端应显示这个）
            "stale": stale,                      # True=沿用的收盘数据，非实时
            "a_stale": a_stale, "us_stale": us_stale,
            "a": a, "us": us,
            "a_trading_day": ok, "a_reason": reason,
            "us_session": us_sess,
            "live_alerts": live_alerts,
            "count": len(a) + len(us),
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
