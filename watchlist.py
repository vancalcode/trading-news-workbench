#!/usr/bin/env python3
"""
个股盯盘 —— 自选股清单与行情层

与盯盘中心的区别：
  · 盯盘中心是固定的 6 指数/ETF + 9 美股，配置在 monitor_rules.json
  · 个股盯盘是用户【自己在页面上增删】的个股，配置在 watchlist.json

技术面复用 ictpa.analyze_symbol（支撑压力/市场结构/多周期均线/价格行为），
另外叠加个股特有指标：均线系统、量价配合、相对大盘强弱、换手率。

数据源：
  · A股：新浪 hq.sinajs.cn（主）+ 腾讯 qt.gtimg.cn（补换手率/量比/市盈率）
  · OKX（BTC/ETH/NVDA/SOXL 等）：OKX V5 公开行情，key 形如 okx_BTC-USDT

key 规则：A股沿用 sh600519；OKX 标的以 okx_ 前缀区分。
"""
import os
import re
import json
import time
import threading
import urllib.request
from datetime import datetime

import technical
import okx
import history_store

BASE = os.path.dirname(os.path.abspath(__file__))
WL_PATH = os.path.join(BASE, "watchlist.json")
QUOTES_PATH = os.path.join(BASE, "watchlist_quotes.json")

RULES = technical.RULES
_lock = threading.Lock()

def _is_okx_key(key):
    return bool(key and key.startswith("okx_"))


def _normalize_a_share(s):
    """A股代码规范化：600519 / sh600519 / 600519.SH -> sh600519。"""
    s = s.replace(".sh", "").replace(".sz", "").replace(".bj", "")
    s = re.sub(r"^(sh|sz|bj)", "", s)
    if not re.fullmatch(r"\d{6}", s):
        return None
    if s.startswith(("6", "9")):
        return "sh" + s
    if s.startswith(("0", "3")):
        return "sz" + s
    if s.startswith(("4", "8")):
        return "bj" + s
    return None


def normalize_code(raw):
    """
    返回 (key, error)。
      · A股：sh600519 / sz000001 / bj430047
      · OKX：okx_BTC-USDT / okx_NVDA-USDT-SWAP
    用户输入支持 6 位代码、中文名（英伟达/比特币）、英文代码、OKX instId。
    """
    s = str(raw or "").strip().lower().replace(" ", "")
    if not s:
        return None, "请输入标的代码或名称"
    if s.startswith("okx_"):
        s = s[4:]
        inst, err = okx.normalize(s)
        return (("okx_" + inst) if inst else None), err

    a_key = _normalize_a_share(s)
    if a_key:
        return a_key, None

    inst, err = okx.normalize(s)
    if inst:
        return "okx_" + inst, None
    return None, err + "；A股请输入 6 位代码（如 600519）"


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


def _parse_sina(raw):
    """解析新浪 A 股行情（个股字段与指数一致，多出五档盘口）。"""
    out = {}
    for line in raw.split(";"):
        if '="' not in line:
            continue
        key = line.split("=")[0].replace("var hq_str_", "").strip()
        vals = line.split('"')[1].split(",")
        if len(vals) < 32:
            continue
        try:
            prev = float(vals[2]) if vals[2] else 0
            price = float(vals[3]) if vals[3] else 0
            if price <= 0:
                continue
            high = float(vals[4]) or price
            low = float(vals[5]) or price
            out[key] = {
                "key": key, "name": vals[0], "price": price, "prev_close": prev,
                "pct": ((price - prev) / prev * 100) if prev else 0,
                "high": high, "low": low,
                "open": float(vals[1]) if vals[1] else 0,
                "volume": float(vals[8]) if vals[8] else 0,
                "amount": float(vals[9]) if vals[9] else 0,
                "amplitude": ((high - low) / prev * 100) if prev else 0,
                "quote_date": vals[30] if len(vals) > 30 else "",
                "quote_time": vals[31] if len(vals) > 31 else "",
            }
        except (ValueError, IndexError):
            continue
    return out


def _parse_tencent_extra(raw):
    """腾讯行情补充：换手率、量比、市盈率、流通市值。返回 {key: {...}}"""
    out = {}
    for line in raw.split(";"):
        # 腾讯格式：v_sh688018="1~名称~代码~..." —— 用 v_ 前缀预筛，
        # 不能用 '~"'（真实串里是 =\"1~，没有 ~" 组合）
        if 'v_' not in line or '="' not in line:
            continue
        m = re.search(r'v_(\w+)="([^"]+)"', line)
        if not m:
            continue
        key = m.group(1)
        f = m.group(2).split("~")
        try:
            def num(i, d=0):
                return float(f[i]) if len(f) > i and f[i] else d
            out[key] = {
                "turnover": num(38),      # 换手率 %
                "pe": num(39),            # 市盈率 TTM
                "vol_ratio": num(49),     # 量比
                "float_mv": num(44),      # 流通市值(亿)
            }
        except (ValueError, IndexError):
            continue
    return out


def _fetch(url, referer, encoding="utf-8", timeout=10):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": referer})
    return urllib.request.urlopen(req, timeout=timeout).read().decode(encoding, errors="ignore")


def fetch_all(keys=None):
    """拉自选股行情：A股走新浪+腾讯，OKX 走 OKX V5。返回 {key: quote}"""
    if keys is None:
        keys = [s["key"] for s in load().get("stocks", [])]
    if not keys:
        return {}
    quotes = {}

    a_keys = [k for k in keys if not _is_okx_key(k)]
    okx_ids = [k[4:] for k in keys if _is_okx_key(k)]

    if a_keys:
        try:
            raw = _fetch("https://hq.sinajs.cn/list=" + ",".join(a_keys),
                         "https://finance.sina.com.cn/", encoding="gbk")
            quotes.update(_parse_sina(raw))
        except Exception as e:
            print(f"[个股] 新浪行情失败: {type(e).__name__} {e}")

        if quotes:
            try:
                extra = _fetch("https://qt.gtimg.cn/q=" + ",".join(a_keys), "https://gu.qq.com/", encoding="gbk")
                ex = _parse_tencent_extra(extra)
                for k, q in quotes.items():
                    q.update(ex.get(k, {}))
            except Exception as e:
                print(f"[个股] 腾讯补充失败: {type(e).__name__} {e}")

    if okx_ids:
        try:
            quotes.update(okx.fetch_quotes(okx_ids))
        except Exception as e:
            print(f"[个股] OKX 行情失败: {type(e).__name__} {e}")
    return quotes


def load_quotes():
    try:
        with open(QUOTES_PATH, encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return None
    now = datetime.now()
    trading_day, reason = technical.is_trading_day()
    active_session = bool(trading_day and _market_open(now))
    quotes = payload.get("quotes") or {}
    keys = [s.get("key") for s in load().get("stocks", []) if s.get("key")]
    fresh = delayed = missing = 0
    fresh_times = []
    for key in keys:
        q = quotes.get(key)
        if not q:
            missing += 1
            continue
        asof = str(q.get("asof") or _quote_time(q, payload.get("data_time") or payload.get("updated_at") or ""))
        age = _quote_age(asof, now)
        stale = bool(q.get("quote_stale")) or age is None or age > (120 if _is_okx_key(key) else 180)
        if not _is_okx_key(key):
            stale = stale or not active_session
        q.update({"asof": asof, "age_seconds": age, "quote_stale": stale,
                  "quote_status": "延迟" if stale else "实时",
                  "stale_reason": (reason or "非连续竞价时段") if stale and not _is_okx_key(key)
                                  else ("行情源时间过旧或本轮未更新" if stale else "")})
        if stale:
            delayed += 1
        else:
            fresh += 1
            fresh_times.append(asof)
    a_keys = [k for k in keys if not _is_okx_key(k)]
    payload["stale"] = fresh == 0
    payload["a_stale"] = any(not quotes.get(k) or quotes[k].get("quote_stale") for k in a_keys)
    payload["quote_quality"] = {"total": len(keys), "fresh": fresh,
                                "delayed": delayed, "missing": missing}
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
    """A股连续竞价时段；午休和收盘后的快照不能当作可交易报价。"""
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return 9 * 60 + 30 <= hm <= 11 * 60 + 30 or 13 * 60 <= hm <= 15 * 60


def _quote_age(asof, now):
    try:
        parsed = datetime.strptime(asof, "%Y-%m-%d %H:%M:%S")
        return max(0, int((now - parsed).total_seconds()))
    except (TypeError, ValueError):
        return None


def refresh(force=False):
    """拉一次自选股报价并落盘。A股按交易日判断，OKX（含加密与股票永续）始终实时拉。"""
    with _lock:
        now = datetime.now()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        ok, reason = technical.is_trading_day()
        prev = load_quotes() or {}
        prev_q = prev.get("quotes", {})
        keys = [s["key"] for s in load().get("stocks", [])]
        a_keys = [k for k in keys if not _is_okx_key(k)]
        okx_keys = [k for k in keys if _is_okx_key(k)]

        fetched = {}
        if a_keys:
            if force or (ok and _market_open(now)):
                fetched.update(fetch_all(a_keys))
        if okx_keys:
            fetched.update(fetch_all(okx_keys))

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
            source_stale = age is None or age > (180 if not _is_okx_key(key) else 120)
            if not _is_okx_key(key):
                source_stale = source_stale or not (ok and _market_open(now))
            stale = bool(source_stale or not candidate)
            q.update({
                "quote_source": "OKX V5" if _is_okx_key(key) else "新浪行情",
                "asof": asof,
                "received_at": received_at,
                "age_seconds": age,
                "quote_stale": stale,
                "quote_status": "延迟" if stale else "实时",
                "stale_reason": (reason or "非连续竞价时段") if stale and not _is_okx_key(key)
                                else ("行情接口未返回新报价" if stale else ""),
            })
            quotes[key] = q
            if stale:
                delayed_count += 1
            else:
                fresh_count += 1
                source_times.append(asof)

        a_stale = any(bool(quotes.get(k, {}).get("quote_stale")) for k in a_keys) or any(k not in quotes for k in a_keys)
        stale = fresh_count == 0
        data_time = max(source_times) if source_times else max(
            (q.get("asof", "") for q in quotes.values()), default="")
        payload = {
            "updated_at": now_text,
            "data_time": data_time,
            "stale": stale, "a_stale": a_stale, "okx_count": len(okx_keys),
            "trading_day": ok, "reason": reason,
            "quotes": quotes, "count": len(quotes),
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
