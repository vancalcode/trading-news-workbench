#!/usr/bin/env python3
"""
技术面分析模块 - 盯盘助手的眼睛

功能：
  1. 拉6个标的的实时行情（新浪）+ 历史日K（算均线、量能基准）
  2. 计算涨跌幅、振幅、量能、均线偏离、板块背离、关键位
  3. 按敏感阈值检测异常，返回异常列表

数据源：新浪行情 hq.sinajs.cn + 新浪日K（均为公开接口，无需Key）
"""
import os
import json
import urllib.request
from datetime import datetime, date, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

SYMBOLS = RULES["symbols"]
US_SYMBOLS = RULES.get("us_symbols", [])
TH = RULES["thresholds"]


def _fetch(url, referer="https://finance.sina.com.cn/", encoding="utf-8", retries=3):
    """带重试的HTTP请求，应对新浪偶发的403/连接抖动"""
    import time
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": referer,
                "Accept": "*/*",
            })
            with urllib.request.urlopen(req, timeout=12) as r:
                return r.read().decode(encoding, errors="ignore")
        except Exception as e:
            last_err = e
            time.sleep(0.8 * (i + 1))
    raise last_err


def fetch_quotes():
    """拉实时行情。返回 {key: {...}}"""
    keys = [s["key"] for s in SYMBOLS]
    url = "https://hq.sinajs.cn/list=" + ",".join(keys)
    raw = _fetch(url, encoding="gbk")
    out = {}
    for line in raw.split(";"):
        line = line.strip()
        if '="' not in line:
            continue
        key = line.split("=")[0].replace("var hq_str_", "").strip()
        vals = line.split('"')[1].split(",")
        if len(vals) < 6:
            continue
        try:
            # 指数与ETF字段结构一致：
            # [0]名称 [1]今开 [2]昨收 [3]现价 [4]最高 [5]最低 [8]成交量 [9]成交额
            name = vals[0]
            prev_close = float(vals[2]) if vals[2] else 0
            price = float(vals[3]) if vals[3] else 0
            high = float(vals[4]) if vals[4] else price
            low = float(vals[5]) if vals[5] else price
            volume = float(vals[8]) if len(vals) > 8 and vals[8] else 0
            amount = float(vals[9]) if len(vals) > 9 and vals[9] else 0
            change = price - prev_close
            pct = (change / prev_close * 100) if prev_close else 0
            out[key] = {
                "key": key, "name": name, "price": price, "prev_close": prev_close,
                "change": change, "pct": pct, "high": high, "low": low,
                "volume": volume, "amount": amount,
                "amplitude": (high - low) / prev_close * 100 if prev_close else 0,
            }
        except (ValueError, IndexError):
            continue
    return out


def _et_now(now=None):
    """把北京时间（naive datetime）转成美东时间（tz-aware）。
    zoneinfo 不可用时按固定 -5 兜底（冬令时偏移，仅降级用）。"""
    local = now or datetime.now()
    try:
        from zoneinfo import ZoneInfo
        return local.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return (local - timedelta(hours=13)).replace(tzinfo=None)


def et_to_local(et_date, et_hhmm):
    """把美东某日的 HH:MM 转成北京时间 naive datetime。
    供调度器把美股时点（按 ET 定义）换算成北京时间。"""
    hh, mm = [int(x) for x in et_hhmm.split(":")]
    try:
        from zoneinfo import ZoneInfo
        et = datetime(et_date.year, et_date.month, et_date.day, hh, mm,
                      tzinfo=ZoneInfo("America/New_York"))
        return et.astimezone().replace(tzinfo=None)
    except Exception:
        return datetime(et_date.year, et_date.month, et_date.day, hh, mm) + timedelta(hours=13)


def is_us_trading_day(at=None):
    """判断美股当前（或指定 ET 日期）是否交易日，跳过周末 + 官方休市日。

    at: 可选。
      · None        → 取当前北京时间的 ET 日期（常规用法）
      · date 对象   → 直接视为【美东日期】（调度器换算时点时用，避免二次转换）
      · datetime    → 按北京时间转 ET 日期

    返回 (bool, reason)。★必须用美东日期判断——北京时间 11-27 凌晨
    02:00 实为美东 11-26 感恩节，用北京日期查表会漏判。
    """
    from datetime import date as _date
    if isinstance(at, _date) and not isinstance(at, datetime):
        et_date = at
    elif at is not None:
        et_date = _et_now(at).date()
    else:
        et_date = _et_now().date()
    d = et_date.strftime("%Y-%m-%d")
    cal = RULES.get("trade_calendar", {})
    if et_date.weekday() >= 5:
        return False, "美股周末休市"
    if d in cal.get("us_holidays", []):
        return False, "美股节假日休市"
    return True, ""


def _us_session(now=None):
    """按美东时间判定当前所处交易时段。

    常规时段 09:30-16:00 ET；盘前 04:00-09:30；盘后 16:00-20:00；其余为休市。
    返回 (code, label)：code ∈ pre / regular / post / closed。
    用 zoneinfo 自动处理夏令时（EDT/EST），不可用时按固定 -5 兜底。
    ★ 休市日（含官方节假日）一律 closed，避免休市日仍拉行情被误判异动。
    """
    et = _et_now(now)
    ok, _reason = is_us_trading_day(now)
    if not ok:
        return "closed", "休市"
    t = et.hour * 60 + et.minute
    if 4 * 60 <= t < 9 * 60 + 30:
        return "pre", "盘前"
    if 9 * 60 + 30 <= t < 16 * 60:
        return "regular", "盘中"
    if 16 * 60 <= t < 20 * 60:
        return "post", "盘后"
    return "closed", "休市"


def _parse_ext_time(s):
    """解析新浪扩展时段时间串，如 'Dec 04 07:59PM EST' → (hour24, minute)。

    只取时分与 AM/PM，日期仅用于校验是否当日；解析失败返回 None。
    """
    import re
    m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", s or "", re.I)
    if not m:
        return None
    h = int(m.group(1)) % 12
    if m.group(3).upper() == "PM":
        h += 12
    return h, int(m.group(2))


def fetch_us_quotes():
    """
    拉美股行情（新浪 gb_ 前缀），并按美东时段取对应价格：
      盘中 → 常规价([1][2][4])；盘前/盘后 → 扩展时段价([22][23][24])仅在
              扩展时间确属当日且落在对应时段时才采用，否则回退常规价；
              休市 → 常规收盘价。
    常规字段：[0]名称 [1]现价 [2]涨跌幅% [3]时间 [4]涨跌额 [5]开盘
              [6]最高 [7]最低 [8]52周高 [9]52周低 [10]成交量
    扩展字段：[21]盘前/盘后价 [22]盘前/盘后涨跌幅 [23]盘前/盘后涨跌额
              [24]盘前/盘后时间(如 'Dec 04 07:59PM EST') [25]收盘时间
    注意：新浪为延迟行情，非实时逐笔；指数通常无扩展时段数据。
    """
    if not US_SYMBOLS:
        return {}
    keys = [s["key"] for s in US_SYMBOLS]
    url = "https://hq.sinajs.cn/list=" + ",".join(keys)
    try:
        raw = _fetch(url, encoding="gbk")
    except Exception:
        return {}
    sess, sess_label = _us_session()
    out = {}
    for line in raw.split(";"):
        line = line.strip()
        if '="' not in line:
            continue
        key = line.split("=")[0].replace("var hq_str_", "").strip()
        vals = line.split('"')[1].split(",")
        if len(vals) < 10 or not vals[0]:
            continue
        try:
            price = float(vals[1]) if vals[1] else 0
            pct = float(vals[2]) if vals[2] else 0          # 美股直接给涨跌幅
            change = float(vals[4]) if vals[4] else 0        # 涨跌额
            quote_time = vals[3] if len(vals) > 3 else ""
            price_source = "常规"

            # 盘前/盘后：仅在扩展价有效且时间确属对应时段时切换
            # 索引经真实接口核对：[21]扩展价 [22]扩展涨跌幅 [23]扩展涨跌额 [24]扩展时间
            if sess in ("pre", "post") and len(vals) > 24:
                ext_price = float(vals[21]) if vals[21] else 0
                ext_time = vals[24] or ""
                ext_hm = _parse_ext_time(ext_time)
                if ext_price > 0 and ext_hm:
                    h, _mi = ext_hm
                    in_window = (h < 9) if sess == "pre" else (h >= 16 or h < 4)
                    if in_window:
                        price = ext_price
                        pct = float(vals[22]) if vals[22] else 0
                        change = float(vals[23]) if vals[23] else 0
                        quote_time = ext_time
                        price_source = sess_label

            prev_close = price - change if change else price
            high = float(vals[6]) if vals[6] else price
            low = float(vals[7]) if vals[7] else price
            week52_h = float(vals[8]) if vals[8] else 0
            week52_l = float(vals[9]) if vals[9] else 0
            # 相对52周区间位置（0=最低，100=最高）
            pos52 = ((price - week52_l) / (week52_h - week52_l) * 100) if week52_h > week52_l else 50
            out[key] = {
                "key": key, "name": vals[0], "price": price, "prev_close": prev_close,
                "change": change, "pct": pct, "high": high, "low": low,
                "volume": float(vals[10]) if len(vals) > 10 and vals[10] else 0,
                "amount": 0, "quote_time": quote_time,
                "amplitude": (high - low) / prev_close * 100 if prev_close else 0,
                "week52_pos": round(pos52, 1),
                "week52_h": week52_h, "week52_l": week52_l,
                "market": "美股", "session": sess, "session_label": sess_label,
                "price_source": price_source,
            }
        except (ValueError, IndexError):
            continue
    return out


def fetch_kline(key, datalen=30):
    """拉日K线（算均线和量能基准）。返回 list of dict"""
    url = (f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           f"?symbol={key}&scale=240&ma=no&datalen={datalen}")
    try:
        raw = _fetch(url)
        data = json.loads(raw)
        return [{"day": d["day"], "open": float(d["open"]), "high": float(d["high"]),
                 "low": float(d["low"]), "close": float(d["close"]),
                 "volume": float(d.get("volume", 0))} for d in data]
    except Exception:
        return []


# ---------- K线 TTL 缓存 ----------
# 日K一天只变一次、分钟K每根只变一次，但盘中每轮研判都要用。
# 不做缓存的话每轮 15+ 个 HTTP 请求，既慢又容易被限流。
_KL_CACHE = {}   # (kind, key, scale) -> (ts, bars)


def _cached(kind, key, scale, ttl, fetcher):
    import time
    ck = (kind, key, scale)
    now = time.time()
    hit = _KL_CACHE.get(ck)
    if hit and now - hit[0] < ttl:
        return hit[1]
    bars = fetcher()
    if bars:
        _KL_CACHE[ck] = (now, bars)
    elif hit:
        return hit[1]          # 拉取失败时退回上一次结果，避免研判突然空白
    return bars


def fetch_kline_cached(key, datalen=30, ttl=None):
    """带缓存的日K。默认缓存 30 分钟（日K盘中不变）。"""
    ttl = ttl if ttl is not None else RULES.get("refresh", {}).get("daily_kline_ttl_seconds", 1800)
    return _cached("daily", key, datalen, ttl, lambda: fetch_kline(key, datalen))


def fetch_intraday_kline(key, scale=15, datalen=120):
    """拉分钟级 K 线（scale=5/15/30/60）。盘中结构研判用，日线只作大级别背景。"""
    url = (f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           f"?symbol={key}&scale={scale}&ma=no&datalen={datalen}")
    try:
        raw = _fetch(url)
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        return [{"day": d["day"], "open": float(d["open"]), "high": float(d["high"]),
                 "low": float(d["low"]), "close": float(d["close"]),
                 "volume": float(d.get("volume", 0))} for d in data]
    except Exception:
        return []


def fetch_intraday_cached(key, scale=15, datalen=120):
    """带缓存的分钟K。TTL 按周期分级：一根 K 线的生长周期决定缓存时长。
    5分钟 20s / 15分钟 45s / 60分钟 300s，避免四周期拉取把每轮研判拖慢。"""
    rf = RULES.get("refresh", {})
    ttl_map = rf.get("kline_ttl_by_scale", {})
    ttl = ttl_map.get(str(scale), rf.get("intraday_kline_ttl_seconds", 45))
    return _cached("intra", key, scale, ttl, lambda: fetch_intraday_kline(key, scale, datalen))


def _session_elapsed_minutes(now=None):
    """返回当前 A股连续竞价已进行的分钟数（0~240）。
    9:30-11:30 共120分钟，13:00-15:00 共120分钟。用于把盘中累计量折算成全天估算量。"""
    now = now or datetime.now()
    t = now.hour * 60 + now.minute
    am_open, am_close = 9 * 60 + 30, 11 * 60 + 30
    pm_open, pm_close = 13 * 60, 15 * 60
    minutes = 0
    if am_open < t <= am_close:
        minutes = t - am_open
    elif t > am_close and t < pm_open:
        minutes = am_close - am_open  # 午休：上午已满
    elif pm_open <= t <= pm_close:
        minutes = (am_close - am_open) + (t - pm_open)
    elif t > pm_close:
        minutes = 240
    return max(0, min(240, minutes))


def is_trading_day():
    """是否交易日：跳过周末 + 节假日列表"""
    cfg = RULES.get("trade_calendar", {})
    today = date.today()
    if cfg.get("skip_weekend", True) and today.weekday() >= 5:
        return False, "周末"
    if today.strftime("%Y-%m-%d") in cfg.get("holidays", []):
        return False, "节假日"
    return True, ""


def analyze(prev_state=None, quotes=None, us_quotes=None):
    """
    主分析入口。
    prev_state: 上次巡检的快照 {key: {price, time}}，用于算快捷变动
    quotes / us_quotes: 外部传入的最新报价（由报价线程统一维护）。
        传 None 时自行拉取，保持脚本单跑兼容。
    返回: {"quotes": {...}, "anomalies": [...], "views": {...}}
    """
    ok, reason = is_trading_day()

    # A股行情：非交易日跳过（但美股照常拉，因时差原因周末凌晨仍可能是美股交易时段）
    if quotes is None:
        quotes = fetch_quotes() if ok else {}
    elif not ok:
        # 非交易日：报价只用于研判兜底（下面 build_view_all 会自行拉取），
        # 不能进入异动检测，否则周末会用周五的收盘数据反复报"日内异动"。
        quotes = {}
    anomalies = []
    analyze._klines = {}   # 缓存本轮日K，供 ICT+PA 研判复用，避免重复请求

    for s in SYMBOLS:
        key = s["key"]
        q = quotes.get(key)
        if not q:
            continue
        kline = fetch_kline_cached(key)
        analyze._klines[key] = kline   # 供 ICT+PA 复用
        closes = [k["close"] for k in kline]
        volumes = [k["volume"] for k in kline]

        # 均线
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else None
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else None
        q["ma5"] = round(ma5, 4) if ma5 else None
        q["ma20"] = round(ma20, 4) if ma20 else None

        # 量能：盘中累计量必须先按交易时段进度折算成"全天估算量"，再与近5日全天均量比较。
        # 否则早盘累计量天然很小、尾盘天然很大，1.6倍阈值会被时间系统性污染。
        avg_vol5 = sum(volumes[-5:]) / 5 if len(volumes) >= 5 else None
        elapsed = _session_elapsed_minutes()
        if avg_vol5 and avg_vol5 > 0 and elapsed >= 15:
            est_full_day = q["volume"] * 240.0 / elapsed
            q["vol_ratio"] = round(est_full_day / avg_vol5, 2)
        else:
            q["vol_ratio"] = None  # 开盘前15分钟样本不足，不做量能判断

        symbol_anomalies = []

        # ① 日内涨跌幅异常（跌幅>0.7% / 涨幅>0.7% 触发）
        drop_th = TH["intraday_drop_pct"]
        rise_th = TH["intraday_rise_pct"]
        if q["pct"] <= -drop_th or q["pct"] >= rise_th:
            is_big = abs(q["pct"]) >= 2.0
            symbol_anomalies.append({
                "type": "日内异动", "level": "high" if is_big else "mid",
                "desc": f"{s['name']} 日内{'涨' if q['pct']>0 else '跌'} {abs(q['pct']):.2f}%"
                        f"（阈值{'跌' if q['pct']<0 else '涨'}{drop_th if q['pct']<0 else rise_th}%）",
                "value": q["pct"],
            })

        # ② 相对上次巡检的浮动：>0.3%重异常；<0.3%的上下浮动也记录为micro
        if prev_state and key in prev_state:
            p0 = prev_state[key].get("price", q["price"])
            if p0:
                quick = (q["price"] - p0) / p0 * 100
                q["quick_pct"] = round(quick, 3)
                micro_min = TH.get("micro_min_pct", 0.01)
                if abs(quick) >= TH["quick_move_pct"]:
                    symbol_anomalies.append({
                        "type": "急涨急跌", "level": "high",
                        "desc": f"{s['name']} 较上次巡检{'涨' if quick>0 else '跌'} {abs(quick):.2f}%",
                        "value": quick,
                    })
                elif TH.get("record_micro") and abs(quick) >= micro_min:
                    # 小于0.3%的浮动也记录，标记为 micro（微幅，不算严重）
                    symbol_anomalies.append({
                        "type": "微幅波动", "level": "micro",
                        "desc": f"{s['name']} 较上次微{'涨' if quick>0 else '跌'} {abs(quick):.3f}%",
                        "value": quick,
                    })

        # ③ 振幅异常
        amp_th = TH["amplitude_pct_high"] if key in TH.get("high_vol_symbols", []) else TH["amplitude_pct"]
        if q["amplitude"] >= amp_th:
            symbol_anomalies.append({
                "type": "振幅异常", "level": "mid",
                "desc": f"{s['name']} 日内振幅 {q['amplitude']:.2f}%（阈值{amp_th}%）",
                "value": q["amplitude"],
            })

        # ④ 量能突变
        if q["vol_ratio"] and q["vol_ratio"] >= TH["volume_surge_ratio"]:
            symbol_anomalies.append({
                "type": "量能突变", "level": "mid",
                "desc": f"{s['name']} 量能放大至近5日 {q['vol_ratio']:.1f} 倍",
                "value": q["vol_ratio"],
            })

        # ⑤ 均线破位
        if ma5:
            dev = (q["price"] - ma5) / ma5 * 100
            q["ma5_dev"] = round(dev, 3)
            if abs(dev) >= TH["ma_break_pct"]:
                symbol_anomalies.append({
                    "type": "均线偏离", "level": "mid",
                    "desc": f"{s['name']} {'上穿' if dev>0 else '跌破'}5日均线（偏离{dev:+.2f}%）",
                    "value": dev,
                })

        # ⑥ 关键整数位（仅上证）
        if key == "sh000001":
            for lv in TH.get("key_level_round", []):
                if abs(q["price"] - lv) / lv * 100 < 0.3:
                    symbol_anomalies.append({
                        "type": "关键位", "level": "low",
                        "desc": f"上证指数逼近整数关口 {lv}（现价{q['price']:.1f}）",
                        "value": lv,
                    })
                    break

        for a in symbol_anomalies:
            a["symbol"] = key
            a["symbol_name"] = s["name"]
            a["keywords"] = s["keywords"]
            anomalies.append(a)

    # ⑦ 板块背离：大盘涨但板块大跌（或反之）
    sh = quotes.get("sh000001")
    if sh:
        for s in SYMBOLS:
            if s["type"] != "sector":
                continue
            sec = quotes.get(s["key"])
            if not sec:
                continue
            gap = sh["pct"] - sec["pct"]
            if abs(gap) >= TH["divergence_pct"] and sh["pct"] * sec["pct"] < 0:
                anomalies.append({
                    "type": "板块背离", "level": "high", "symbol": s["key"],
                    "symbol_name": s["name"], "keywords": s["keywords"],
                    "desc": f"大盘{'涨' if sh['pct']>0 else '跌'}{abs(sh['pct']):.2f}% 但{s['name']}{'跌' if sec['pct']<0 else '涨'}{abs(sec['pct']):.2f}%，资金切换明显",
                    "value": gap,
                })

    # ===== 美股标的 =====
    # 美股不受A股交易日历限制，独立拉取与检测
    if us_quotes is None:
        us_quotes = fetch_us_quotes()
    us_anomalies = []
    for s in US_SYMBOLS:
        key = s["key"]
        uq = us_quotes.get(key)
        if not uq:
            continue
        sym_anoms = []

        # 美股日内涨跌（阈值同A股，但指数与个股分开看）
        drop_th = TH["intraday_drop_pct"]
        rise_th = TH["intraday_rise_pct"]
        if uq["pct"] <= -drop_th or uq["pct"] >= rise_th:
            sym_anoms.append({
                "type": "美股异动", "level": "high" if abs(uq["pct"]) >= 3 else "mid",
                "desc": f"{s['name']} 日内{'涨' if uq['pct']>0 else '跌'} {abs(uq['pct']):.2f}%",
                "value": uq["pct"],
            })

        # 相对上次巡检（美股快照独立）
        if prev_state and key in prev_state:
            p0 = prev_state[key].get("price", uq["price"])
            if p0:
                quick = (uq["price"] - p0) / p0 * 100
                uq["quick_pct"] = round(quick, 3)
                if abs(quick) >= TH["quick_move_pct"]:
                    sym_anoms.append({
                        "type": "美股急涨跌", "level": "high",
                        "desc": f"{s['name']} 较上次巡检{'涨' if quick>0 else '跌'} {abs(quick):.2f}%",
                        "value": quick,
                    })
                elif TH.get("record_micro") and abs(quick) >= TH.get("micro_min_pct", 0.01):
                    sym_anoms.append({
                        "type": "美股微幅", "level": "micro",
                        "desc": f"{s['name']} 较上次微{'涨' if quick>0 else '跌'} {abs(quick):.3f}%",
                        "value": quick,
                    })

        # 振幅：美股个股通常波动更大，用高阈值
        if uq["amplitude"] >= TH["amplitude_pct_high"] * 1.5:
            sym_anoms.append({
                "type": "美股振幅", "level": "mid",
                "desc": f"{s['name']} 日内振幅 {uq['amplitude']:.2f}%",
                "value": uq["amplitude"],
            })

        # 52周位置极端（逼近新高/新低）
        if uq.get("week52_pos", 50) >= 95:
            sym_anoms.append({
                "type": "52周高位", "level": "low",
                "desc": f"{s['name']} 逼近52周新高（当前处于区间 {uq['week52_pos']}%）",
                "value": uq["week52_pos"],
            })
        elif uq.get("week52_pos", 50) <= 5:
            sym_anoms.append({
                "type": "52周低位", "level": "low",
                "desc": f"{s['name']} 逼近52周新低（当前处于区间 {uq['week52_pos']}%）",
                "value": uq["week52_pos"],
            })

        for a in sym_anoms:
            a["symbol"] = key
            a["symbol_name"] = s["name"]
            a["keywords"] = s["keywords"]
            a["market"] = "美股"
            us_anomalies.append(a)

    # 生成快照（A股+美股合并，美股key带前缀避免冲突）
    snapshot = {k: {"price": v["price"], "time": datetime.now().strftime("%H:%M:%S")}
                for k, v in quotes.items()}
    snapshot.update({k: {"price": v["price"], "time": datetime.now().strftime("%H:%M:%S")}
                     for k, v in us_quotes.items()})

    # PA + 多周期均线研判（日线/60分定趋势，15分定方向，5分定点位）
    views = {}
    if RULES.get("ictpa", {}).get("enabled", True):
        try:
            import ictpa
            stock_klines = getattr(analyze, "_klines", {})  # analyze 内用局部缓存
            intra_cfg = RULES.get("ictpa", {}).get("intraday", {})
            intra_tf = intra_cfg.get("tf", 15)
            intra_bars = intra_cfg.get("bars", 120)
            ma_cfg = RULES.get("ictpa", {}).get("ma", {})
            use_multi = bool(ma_cfg.get("enabled", True) and intra_cfg.get("enabled", True))

            def _fetch_multi(k):
                return {
                    "daily": fetch_kline_cached(k, datalen=65),
                    "m60": fetch_intraday_cached(k, 60, 120),
                    "m15": fetch_intraday_cached(k, intra_tf, intra_bars),
                    "m5": fetch_intraday_cached(k, 5, 120),
                }

            views = ictpa.build_view_all(
                quotes, us_quotes,
                lambda k: stock_klines.get(k, []) or fetch_kline_cached(k),
                fetch_quotes_fn=fetch_quotes,
                fetch_intraday_fn=(lambda k: fetch_intraday_cached(k, intra_tf, intra_bars))
                                  if intra_cfg.get("enabled", True) else None,
                fetch_multi_fn=_fetch_multi if use_multi else None,
                intra_tf=intra_tf,
            )
        except Exception as e:
            print(f"  [PA] 研判生成失败: {type(e).__name__} {e}")

    return {"trading_day": ok, "a_share_reason": reason,
            "quotes": quotes, "anomalies": anomalies,
            "us_quotes": us_quotes, "us_anomalies": us_anomalies,
            "views": views,
            "snapshot": snapshot, "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


if __name__ == "__main__":
    ok, reason = is_trading_day()
    print(f"交易日: {ok} {reason}")
    if ok:
        r = analyze()
        print(f"拉到 {len(r['quotes'])} 个标的行情")
        for k, q in r["quotes"].items():
            print(f"  {q['name']:<10} 现价{q['price']:>10.3f}  涨跌{q['pct']:>+6.2f}%  振幅{q['amplitude']:.2f}%  MA5={q['ma5']}  量比={q['vol_ratio']}")
        print(f"\n异常 {len(r['anomalies'])} 条:")
        for a in r["anomalies"]:
            print(f"  [{a['level']}] {a['type']}: {a['desc']}")
