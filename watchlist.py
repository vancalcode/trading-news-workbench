#!/usr/bin/env python3
"""个股盯盘 —— 自选股清单与行情层（当前仅 A 股）。

范围说明
--------
自选股模块当前只服务 A 股（sh/sz/bj + 6 位代码）：
  · 行情：新浪（主）+ 腾讯补充（换手/量比/PE）
  · 定时刷新：交易日活跃窗口（09:15-15:05）每 5 分钟一轮
  · OKX（加密货币）/ 美股等非 A 股请求已抽离到 watchlist_other.py，
    不参与本模块的定时调度、研判、预警与 AI 建议，后续由独立板块接入。

watchlist.json 中历史遗留的非 A 股 key 会保留在文件里（不删除用户数据），
但本模块所有读写/调度入口都会过滤，只处理 A 股。
"""
import os
import json
import time
import threading
from datetime import datetime

import technical
import history_store
import markets
import trading_session
import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
WL_PATH = os.path.join(BASE, "watchlist.json")
QUOTES_PATH = os.path.join(BASE, "watchlist_quotes.json")

RULES = technical.RULES
_lock = threading.Lock()


def is_cn_key(key):
    """是否为 A 股标的 key（sh/sz/bj + 6 位数字）。"""
    return markets.market_id_of(key) == "cn"


def cn_stocks():
    """自选股中的 A 股清单（过滤历史遗留的 okx_/us_ 等非 A 股 key）。"""
    return [s for s in load().get("stocks", []) if is_cn_key(s.get("key"))]


def normalize_code(raw):
    """返回 (key, error)。当前自选股仅支持 A 股：sh600519 / sz000001 / bj430047。"""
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
    """添加自选股（仅 A 股）。返回 (ok, message, data)。

    输入支持：6 位代码（600519 / sh600519 / 600519.SH），
    或股票名称/拼音/关键词（贵州茅台 / 茅台 / gzmt），名称由 markets 适配器解析。
    """
    with runlog.trace("watchlist", "add", trigger="api",
                      input={"code": raw_code, "name": name}) as t:
        def _done(ok, msg, data, key=""):
            t.set_status("ok" if ok else "skipped")
            t.set_output({"ok": ok, "message": msg, "key": key,
                          "stocks": len((data or {}).get("stocks") or [])})
            return ok, msg, data

        key, err = normalize_code(raw_code)
        resolved_name = ""
        if err:
            # 不是代码：按名称/拼音解析（唯一命中才添加；多条匹配提示用户从下拉建议里选）
            key, resolved_name, hint = markets.get("cn").resolve_name(raw_code)
            if not key:
                return _done(False, hint or err, None)
        adapter = markets.for_key(key)
        if adapter is None:
            return _done(False, f"无法识别市场：{raw_code}", None)
        if adapter.id != "cn":
            return _done(False, "自选股当前仅支持 A 股；美股/加密后续在独立板块开放", load())
        ok_key, why = adapter.validate_key(key)
        if not ok_key:
            return _done(False, why or f"{key} 无效", None)
        # 用户填了备注名用备注名；没填则用解析出的股票中文名（按代码添加时为空，保持原行为）
        note = str(name or "").strip() or resolved_name
        # 之前添加过、后来删除的标的，本地库仍有历史；重新添加时强制刷新补齐，
        # 避免只靠增量同步留下删除期间的缺口。
        had_history = history_store.has_data(key, 20)
        with _lock:
            data = load()
            stocks = data.get("stocks", [])
            if any(s["key"] == key for s in stocks):
                return _done(False, "该股票已在自选列表中", data, key)
            if len([s for s in stocks if is_cn_key(s.get("key"))]) >= 30:
                return _done(False, "自选股上限 30 只", data, key)
            stocks.append({"key": key, "name": note, "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")})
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
        return _done(True, msg, data, key)


def remove(key):
    """删除自选股（允许删除历史遗留的非 A 股 key，便于清理）。"""
    with runlog.trace("watchlist", "remove", trigger="api", input={"key": key}) as t:
        with _lock:
            data = load()
            before = len(data.get("stocks", []))
            data["stocks"] = [s for s in data.get("stocks", []) if s["key"] != key]
            if len(data["stocks"]) == before:
                t.set_status("skipped")
                t.set_output({"ok": False, "message": "未找到该股票", "key": key})
                return False, "未找到该股票", data
            _save(data)
        # 只从清单移除，不删 history_store 的 K 线：以后重新添加可直接续用
        msg = f"已删除 {key}（本地 K 线已保留）"
        t.set_output({"ok": True, "message": msg, "key": key,
                      "stocks": len(data.get("stocks") or [])})
        return True, msg, data


def fetch_all(keys=None):
    """拉 A 股自选股行情。返回 {key: quote}。非 A 股 key 一律忽略。"""
    if keys is None:
        keys = [s["key"] for s in cn_stocks()]
    keys = [k for k in keys if is_cn_key(k)]
    if not keys:
        return {}
    adapter = markets.get("cn")
    try:
        got = adapter.fetch_quotes(keys) or {}
        return {k: adapter.stamp(q) for k, q in got.items()}
    except Exception as e:
        print(f"[个股] A股行情失败: {type(e).__name__} {e}")
        return {}


def load_quotes():
    """读取最近一次 A 股自选股报价并重算新鲜度。"""
    try:
        with open(QUOTES_PATH, encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return None
    now = datetime.now()
    trading_day, reason = trading_session.is_trading_day(now)
    adapter = markets.get("cn")
    keys = [s.get("key") for s in cn_stocks() if s.get("key")]
    quotes_all = payload.get("quotes") or {}
    quotes = {}
    fresh = delayed = missing = 0
    fresh_times = []
    for key in keys:
        q = quotes_all.get(key)
        if not q:
            missing += 1
            continue
        asof = str(q.get("asof") or _quote_time(q, payload.get("data_time") or payload.get("updated_at") or ""))
        age = _quote_age(asof, now)
        stale = (bool(q.get("quote_stale")) or age is None or age > adapter.quote_max_age
                 or not (trading_day and adapter.is_market_open(now)))
        q = dict(q)
        q.update({"asof": asof, "age_seconds": age, "quote_stale": stale,
                  "quote_status": "延迟" if stale else "实时",
                  "market_id": "cn", "market": adapter.label,
                  "stale_reason": (adapter.session_reason(now) or reason or "非连续竞价时段")
                  if stale else ""})
        quotes[key] = q
        if stale:
            delayed += 1
        else:
            fresh += 1
            fresh_times.append(asof)
    payload["quotes"] = quotes
    payload["count"] = len(quotes)
    payload["stale"] = fresh == 0
    payload["a_stale"] = delayed > 0 or missing > 0
    payload["by_market"] = {"cn": {"label": adapter.label, "total": len(keys), "fresh": fresh,
                                   "delayed": delayed, "missing": missing}}
    payload["quote_quality"] = {"total": len(keys), "fresh": fresh,
                                "delayed": delayed, "missing": missing}
    payload["data_time"] = max(fresh_times) if fresh_times else max(
        (str(q.get("asof") or "") for q in quotes.values()), default="")
    payload["age_seconds"] = max((q.get("age_seconds") or 0 for q in quotes.values()), default=0)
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


def _quote_age(asof, now):
    try:
        parsed = datetime.strptime(asof, "%Y-%m-%d %H:%M:%S")
        return max(0, int((now - parsed).total_seconds()))
    except (TypeError, ValueError):
        return None


def refresh(force=False, trigger="auto"):
    """拉一次 A 股自选股报价并落盘（仅 A 股，不触碰 OKX/美股）。"""
    with _lock:
        with runlog.trace("watchlist", "refresh", trigger=trigger,
                          input={"force": force, "stocks": len(cn_stocks())}) as t:
            now = datetime.now()
            now_text = now.strftime("%Y-%m-%d %H:%M:%S")
            ok, reason = trading_session.is_trading_day(now)
            adapter = markets.get("cn")
            prev = load_quotes() or {}
            prev_q = prev.get("quotes", {})
            keys = [s["key"] for s in cn_stocks()]

            fetched = {}
            fetch_err = ""
            if keys and (force or (ok and adapter.is_market_open(now))):
                try:
                    fetched = adapter.fetch_quotes(keys) or {}
                except Exception as e:
                    fetch_err = f"{type(e).__name__}: {e}"
                    print(f"[个股] A股行情失败: {type(e).__name__} {e}")
                    runlog.log_exception("watchlist", "fetch_quotes", e, trigger=trigger)

            # 逐标的保留最后一份有效报价。接口局部失败时不清空卡片，也不把旧价标成新价。
            quotes = {}
            fresh_count = delayed_count = missing_count = 0
            source_times = []
            for key in keys:
                candidate = fetched.get(key)
                old = prev_q.get(key) or {}
                q = dict(candidate or old)
                if not q or float(q.get("price") or 0) <= 0:
                    missing_count += 1
                    continue
                received_at = now_text if candidate else str(old.get("received_at") or old.get("asof") or now_text)
                asof = _quote_time(q, received_at) if candidate else str(old.get("asof") or _quote_time(q, received_at))
                age = _quote_age(asof, now)
                source_stale = age is None or age > adapter.quote_max_age
                source_stale = source_stale or not (ok and adapter.is_market_open(now))
                stale = bool(source_stale or not candidate)
                q.update({
                    "market_id": "cn", "market": adapter.label,
                    "quote_source": adapter.quote_source,
                    "asof": asof, "received_at": received_at, "age_seconds": age,
                    "quote_stale": stale, "quote_status": "延迟" if stale else "实时",
                    "stale_reason": (adapter.session_reason(now) or reason or "非连续竞价时段")
                    if stale else "",
                })
                quotes[key] = q
                if stale:
                    delayed_count += 1
                else:
                    fresh_count += 1
                    source_times.append(asof)

            payload = {
                "updated_at": now_text,
                "data_time": max(source_times) if source_times else max(
                    (q.get("asof", "") for q in quotes.values()), default=""),
                "stale": fresh_count == 0,
                "a_stale": delayed_count > 0 or missing_count > 0,
                "trading_day": ok, "reason": reason,
                "quotes": quotes, "count": len(quotes),
                "by_market": {"cn": {"label": adapter.label, "total": len(keys), "fresh": fresh_count,
                                     "delayed": delayed_count, "missing": missing_count}},
                "quote_quality": {"total": len(keys), "fresh": fresh_count,
                                  "delayed": delayed_count, "missing": missing_count},
                "data_contract": {
                    "asof": max(source_times) if source_times else max(
                        (q.get("asof", "") for q in quotes.values()), default=""),
                    "quality": "低" if fresh_count == 0 else "高",
                    "source": adapter.quote_source,
                },
            }
            tmp = QUOTES_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, QUOTES_PATH)
            t.set_output({"updated_at": now_text, "data_time": payload["data_time"],
                          "count": len(quotes), "fresh": fresh_count, "delayed": delayed_count,
                          "missing": missing_count, "stale": payload["stale"],
                          "trading_day": ok, "keys": keys})
            if fetch_err:
                t.add(fetch_error=fetch_err)
            return payload


def start_scheduler(interval=300, on_refresh=None):
    """报价线程（仅 A 股）：交易日活跃窗口（09:15-15:05）每 interval 秒刷新；
    非交易时段休眠，不发 OKX/美股请求。on_refresh 在报价落盘后同步调用。"""
    def loop():
        print(f"[个股] A股报价线程启动，交易时段每 {interval} 秒刷新" +
              ("（研判同步）" if on_refresh else ""))
        runlog.log_event("watchlist", "scheduler", event="startup", trigger="startup",
                         input={"interval_seconds": interval, "window": "09:15-15:05",
                                "on_refresh": bool(on_refresh)})
        sleeping = False
        while True:
            try:
                now = datetime.now()
                if not trading_session.is_active_window(now):
                    target = trading_session.next_window_start(now)
                    if not sleeping:
                        sleeping = True
                        runlog.log_event("watchlist", "scheduler", event="sleep", status="skipped",
                                         trigger="scheduler", detail=f"非活跃窗口，休眠至 {target:%Y-%m-%d %H:%M}")
                    wait = max(1.0, (target - datetime.now()).total_seconds())
                    time.sleep(min(wait, 30))
                    continue
                if sleeping:
                    sleeping = False
                    runlog.log_event("watchlist", "scheduler", event="wake", trigger="scheduler",
                                     detail="进入活跃窗口，开始轮询")
                started = time.time()
                try:
                    payload = refresh(trigger="scheduler")
                    if on_refresh and payload.get("quotes"):
                        on_refresh()
                except Exception as e:
                    print(f"[个股] 刷新失败: {type(e).__name__} {e}")
                    runlog.log_exception("watchlist", "scheduler_round", e, trigger="scheduler")
                time.sleep(max(1, interval - (time.time() - started)))
            except Exception as e:
                print(f"[个股] 调度异常: {type(e).__name__} {e}")
                runlog.log_exception("watchlist", "scheduler", e, trigger="scheduler")
                time.sleep(30)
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
