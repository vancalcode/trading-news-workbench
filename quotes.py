#!/usr/bin/env python3
"""
报价线程 —— 盘中准实时的"眼睛"

只做一件事：交易时段每 60 秒拉 A股报价，原子写 quotes.json。
研判、异常检测、邮件全部由别的线程读这份文件，互不阻塞。
"""
import os
import json
import time
import threading
from datetime import datetime

import technical
import trading_session
import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
QUOTES_PATH = os.path.join(BASE, "quotes.json")

with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

REFRESH = RULES.get("refresh", {})
INTERVAL = max(5, int(REFRESH.get("quote_seconds", 60)))

_lock = threading.Lock()


def load():
    """读取最近一次报价。返回 dict 或 None。"""
    try:
        with open(QUOTES_PATH, encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return None
    now = datetime.now()
    trading_day, reason = technical.is_trading_day()
    active_session = bool(trading_day and _market_open(now))
    quotes = payload.get("a") or {}
    fresh = delayed = missing = 0
    fresh_times = []
    for sym in [s["key"] for s in technical.SYMBOLS]:
        q = quotes.get(sym)
        if not q:
            missing += 1
            continue
        fallback = payload.get("data_time") or payload.get("updated_at") or ""
        asof = str(q.get("asof") or _source_time(q, fallback))
        try:
            age = max(0, int((now - datetime.strptime(asof, "%Y-%m-%d %H:%M:%S")).total_seconds()))
        except ValueError:
            age = None
        stale = bool(q.get("quote_stale")) or not active_session or age is None or age > 180
        q.update({"asof": asof, "age_seconds": age,
                  "quote_stale": stale, "quote_status": "延迟" if stale else "实时",
                  "stale_reason": (reason or "非连续竞价时段") if stale else ""})
        if stale:
            delayed += 1
        else:
            fresh += 1
            fresh_times.append(asof)
    payload["stale"] = fresh == 0
    payload["a_stale"] = delayed > 0 or missing > 0
    payload["quote_quality"] = {"total": len(technical.SYMBOLS), "fresh": fresh,
                                "delayed": delayed, "missing": missing}
    payload["data_time"] = max(fresh_times) if fresh_times else max(
        (str(q.get("asof") or "") for q in quotes.values()), default="")
    payload["a"] = quotes
    return payload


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


def _market_open(now):
    """A股连续竞价时段（统一走 trading_session，含交易日/节假日判断）。"""
    return trading_session.is_continuous(now)


def _source_time(q, fallback):
    qdate, qtime = str(q.get("quote_date") or "").strip(), str(q.get("quote_time") or "").strip()
    if qdate and qtime:
        try:
            return datetime.strptime(qdate + " " + qtime[:8], "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return fallback


def _atomic_write(payload):
    tmp = QUOTES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, QUOTES_PATH)


def refresh(force=False, trigger="auto"):
    """拉一次报价并落盘。返回 payload。"""
    with _lock:
        with runlog.trace("quotes", "refresh", trigger=trigger,
                          input={"force": force, "interval_seconds": INTERVAL}) as t:
            now = datetime.now()
            now_text = now.strftime("%Y-%m-%d %H:%M:%S")
            ok, reason = technical.is_trading_day()
            prev = load() or {}

            # A股：非交易日沿用上次结果，避免周末反复打接口
            fetch_err = ""
            if ok or force or not prev.get("a"):
                try:
                    fetched = technical.fetch_quotes()
                except Exception as e:
                    fetch_err = f"{type(e).__name__}: {e}"
                    print(f"[报价] A股拉取失败: {type(e).__name__} {e}")
                    runlog.log_exception("quotes", "fetch_quotes", e, trigger=trigger)
                    fetched = {}
            else:
                fetched = {}

            # 逐标的合并最后有效快照，避免单个代码缺行情时整组消失。
            old_quotes = prev.get("a") or {}
            a, source_times = {}, []
            fresh_count = delayed_count = missing_count = 0
            in_session = bool(ok and _market_open(now))
            for sym in [s["key"] for s in technical.SYMBOLS]:
                candidate = fetched.get(sym)
                old = old_quotes.get(sym) or {}
                q = dict(candidate or old)
                if not q or float(q.get("price") or 0) <= 0:
                    missing_count += 1
                    continue
                fallback = now_text if candidate else str(old.get("asof") or prev.get("data_time") or prev.get("updated_at") or now_text)
                asof = _source_time(q, fallback)
                try:
                    age = max(0, int((now - datetime.strptime(asof, "%Y-%m-%d %H:%M:%S")).total_seconds()))
                except ValueError:
                    age = None
                stale_q = not candidate or not in_session or age is None or age > 180
                q.update({"asof": asof, "age_seconds": age,
                          "quote_stale": bool(stale_q),
                          "quote_status": "延迟" if stale_q else "实时",
                          "stale_reason": (reason or "非连续竞价时段") if stale_q else ""})
                a[sym] = q
                if stale_q:
                    delayed_count += 1
                else:
                    fresh_count += 1
                    source_times.append(asof)

            a_stale = delayed_count > 0 or missing_count > 0
            stale = fresh_count == 0
            data_time = max(source_times) if source_times else max((q.get("asof", "") for q in a.values()), default="")

            th = RULES.get("thresholds", {})
            live_alerts = []
            live_quotes = [q for q in a.values() if not q.get("quote_stale")]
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
                "updated_at": now_text,
                "data_time": data_time,
                "stale": stale,
                "a_stale": a_stale,
                "a": a,
                "a_trading_day": ok, "a_reason": reason,
                "live_alerts": live_alerts,
                "count": len(a),
                "quote_quality": {"total": len(technical.SYMBOLS), "fresh": fresh_count,
                                  "delayed": delayed_count, "missing": missing_count},
                "data_contract": {"asof": data_time, "quality": "低" if stale else "高",
                                  "source": "新浪行情"},
            }
            _atomic_write(payload)
            t.set_output({"updated_at": now_text, "data_time": data_time,
                          "count": len(a), "fresh": fresh_count, "delayed": delayed_count,
                          "missing": missing_count, "stale": stale, "in_session": in_session,
                          "live_alerts": len(live_alerts),
                          "symbols": list(a.keys())})
            if fetch_err:
                t.add(fetch_error=fetch_err)
            return payload


def start_scheduler(on_refresh=None):
    """后台线程：A股活跃窗口（交易日 09:15-15:05）每 INTERVAL 秒刷新报价；
    on_refresh 在报价落盘后同步调用（与报价同一时点）。非交易时段休眠，不打上游。"""
    def loop():
        print(f"[报价] 线程启动，交易时段每 {INTERVAL} 秒刷新" +
              ("（研判同步）" if on_refresh else ""))
        runlog.log_event("quotes", "scheduler", event="startup", trigger="startup",
                         input={"interval_seconds": INTERVAL, "window": "09:15-15:05",
                                "on_refresh": bool(on_refresh)})
        sleeping = False
        while True:
            try:
                now = datetime.now()
                if not trading_session.is_active_window(now):
                    target = trading_session.next_window_start(now)
                    if not sleeping:
                        sleeping = True
                        runlog.log_event("quotes", "scheduler", event="sleep", status="skipped",
                                         trigger="scheduler", detail=f"非活跃窗口，休眠至 {target:%Y-%m-%d %H:%M}")
                    wait = max(1.0, (target - datetime.now()).total_seconds())
                    time.sleep(min(wait, 30))
                    continue
                if sleeping:
                    sleeping = False
                    runlog.log_event("quotes", "scheduler", event="wake", trigger="scheduler",
                                     detail="进入活跃窗口，开始轮询")
                started = time.time()
                try:
                    p = refresh(trigger="scheduler")
                    if p.get("count", 0) == 0:
                        print("[报价] 本轮无数据（接口异常或非交易时段）")
                    if on_refresh:
                        on_refresh()
                except Exception as e:
                    print(f"[报价] 刷新失败: {type(e).__name__} {e}")
                    runlog.log_exception("quotes", "scheduler_round", e, trigger="scheduler")
                # 扣掉本轮耗时，保持固定节奏，不把抓取时间累加进周期
                time.sleep(max(1, INTERVAL - (time.time() - started)))
            except Exception as e:
                print(f"[报价] 调度异常: {type(e).__name__} {e}")
                runlog.log_exception("quotes", "scheduler", e, trigger="scheduler")
                time.sleep(30)

    t = threading.Thread(target=loop, daemon=True, name="quote-loop")
    t.start()
    return t


if __name__ == "__main__":
    print(json.dumps(refresh(force=True), ensure_ascii=False, indent=2)[:800])
