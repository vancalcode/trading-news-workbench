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
from datetime import datetime, date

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


def fetch_us_quotes():
    """
    拉美股行情（新浪 gb_ 前缀）。
    美股字段：[0]名称 [1]现价 [2]涨跌幅% [3]时间 [4]涨跌额 [5]开盘
              [6]最高 [7]最低 [8]52周高 [9]52周低 [10]成交量
    注意：美股接口为延迟行情，非实时逐笔。
    """
    if not US_SYMBOLS:
        return {}
    keys = [s["key"] for s in US_SYMBOLS]
    url = "https://hq.sinajs.cn/list=" + ",".join(keys)
    try:
        raw = _fetch(url, encoding="gbk")
    except Exception:
        return {}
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
                "amount": 0, "quote_time": vals[3] if len(vals) > 3 else "",
                "amplitude": (high - low) / prev_close * 100 if prev_close else 0,
                "week52_pos": round(pos52, 1),
                "market": "美股",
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


def is_trading_day():
    """是否交易日：跳过周末 + 节假日列表"""
    cfg = RULES.get("trade_calendar", {})
    today = date.today()
    if cfg.get("skip_weekend", True) and today.weekday() >= 5:
        return False, "周末"
    if today.strftime("%Y-%m-%d") in cfg.get("holidays", []):
        return False, "节假日"
    return True, ""


def analyze(prev_state=None):
    """
    主分析入口。
    prev_state: 上次巡检的快照 {key: {price, time}}，用于算快捷变动
    返回: {"quotes": {...}, "anomalies": [...], "alerts": [...]}
    """
    ok, reason = is_trading_day()

    # A股行情：非交易日跳过（但美股照常拉，因时差原因周末凌晨仍可能是美股交易时段）
    quotes = fetch_quotes() if ok else {}
    anomalies = []
    analyze._klines = {}   # 缓存本轮日K，供 ICT+PA 研判复用，避免重复请求

    for s in SYMBOLS:
        key = s["key"]
        q = quotes.get(key)
        if not q:
            continue
        kline = fetch_kline(key)
        analyze._klines[key] = kline   # 供 ICT+PA 复用
        closes = [k["close"] for k in kline]
        volumes = [k["volume"] for k in kline]

        # 均线
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else None
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else None
        q["ma5"] = round(ma5, 4) if ma5 else None
        q["ma20"] = round(ma20, 4) if ma20 else None

        # 量能：当前量 vs 近5日均量（用日K的成交量基准，粗略）
        avg_vol5 = sum(volumes[-5:]) / 5 if len(volumes) >= 5 else None
        q["vol_ratio"] = round(q["volume"] / avg_vol5, 2) if avg_vol5 and avg_vol5 > 0 else None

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

    # ICT+PA 技术研判（基于已拉的日K，带观点而非复述行情）
    views = {}
    if RULES.get("ictpa", {}).get("enabled", True):
        try:
            import ictpa
            stock_klines = getattr(analyze, "_klines", {})  # analyze 内用局部缓存
            views = ictpa.build_view_all(quotes, us_quotes,
                                         lambda k: stock_klines.get(k, []) or fetch_kline(k),
                                         fetch_quotes_fn=fetch_quotes)
        except Exception as e:
            print(f"  [ICT/PA] 研判生成失败: {type(e).__name__} {e}")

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
