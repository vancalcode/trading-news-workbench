#!/usr/bin/env python3
"""
PA + 多周期均线研判引擎 —— 盯盘助手的"大脑"

已移除 ICT 专属概念（BSL/SSL 流动性池、FVG、斐波那契溢价折价），
保留通用价格行为内核，并用 MA/EMA 双均线替代：

分析维度：
  1. 支撑/压力【区间】：摆动高低点聚类而成，标注测试次数
  2. 市场结构：高点/低点抬高或降低、突破前高/跌破前低、趋势反转确认
  3. 价格行为反应：影线拒绝、吞没、收盘位置(CLV)——判断"到位后有没有反应"
  4. ★多周期均线：
       趋势层  日线     MA5/MA20   中期背景（当日波动超 3% 时降级）
               60分钟   MA5/MA20   短线趋势定调，逆向信号降级
       入场层  15分钟   EMA5/EMA10 主判方向
               5分钟    EMA5/EMA10 仅定触发/失效点位，不参与打分
  5. 区间位置：价格处于近 N 根 K 线区间的位置（纯 PA 概念，非斐波那契）

输出：{key: analysis}，每个 analysis 含 zones / structure / ma / entry /
     reaction / view(研判)。美股日K可用时走完整分析，否则降级 limited。

技术指标是概率语言，不是确定性预言。所有 view 均为规则推断，非投资建议。
"""
import os
import json
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

CFG = RULES.get("ictpa", {})
INTRADAY_CFG = CFG.get("intraday", {})
MA_CFG = CFG.get("ma", {})

MA_FAST = MA_CFG.get("fast", 5)
MA_SLOW = MA_CFG.get("slow", 20)
ENTRY_FAST = MA_CFG.get("entry_fast", 5)
ENTRY_SLOW = MA_CFG.get("entry_slow", 10)
RANGE_LOOKBACK = MA_CFG.get("range_lookback", 20)

TF_LABEL = {240: "日线", 60: "60分钟", 30: "30分钟", 15: "15分钟", 5: "5分钟"}


def _num(x, default=0.0):
    try:
        return float(x)
    except (ValueError, TypeError):
        return default


def _pct(a, b):
    return (a - b) / b * 100 if b else 0.0


def _uniq_near(vals, tol=0.002):
    """去掉彼此过近的价位（如支撑中心 141.015 与前低 141.01），避免目标写成两句同义。"""
    out = []
    for v in vals:
        if v is None:
            continue
        if not out or abs(v - out[-1]) / max(abs(out[-1]), 1e-9) > tol:
            out.append(v)
    return out


# ---------- 美股日K（保留原有双源拉取） ----------
def _us_symbol(key):
    return "us" + key.replace("gb_", "").upper()


def fetch_us_kline(key, datalen=40):
    code = key.replace("gb_", "").upper()
    url = (f"https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_k=/"
           f"US_MinKService.getDailyK?symbol={code}")
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
        raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        js = raw[raw.find("=(") + 2: raw.rfind(")")]
        arr = json.loads(js)
        bars = [{"day": r.get("d", ""), "open": _num(r.get("o")), "close": _num(r.get("c")),
                 "high": _num(r.get("h")), "low": _num(r.get("l")), "volume": _num(r.get("v"))}
                for r in arr]
        return bars[-datalen:] if bars else _fetch_us_kline_tencent(key, datalen)
    except Exception:
        return _fetch_us_kline_tencent(key, datalen)


def _fetch_us_kline_tencent(key, datalen=40):
    sym = _us_symbol(key)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={sym},day,,,{datalen},qfq"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
        raw = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", errors="ignore")
        node = json.loads(raw).get("data", {}).get(sym, {})
        arr = node.get("day") or node.get("qfqday") or []
        bars = [{"day": r[0], "open": _num(r[1]), "close": _num(r[2]),
                 "high": _num(r[3]), "low": _num(r[4]), "volume": _num(r[5])} for r in arr]
        return bars[-datalen:] if len(bars) >= 10 else []
    except Exception as e:
        print(f"  [PA] 美股日K {key} 双源均失败: {type(e).__name__}")
        return []


_US_KL_CACHE = {}


def fetch_us_kline_cached(key, datalen=40, ttl=None):
    import time
    ttl = ttl if ttl is not None else RULES.get("refresh", {}).get("daily_kline_ttl_seconds", 1800)
    now = time.time()
    hit = _US_KL_CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    bars = fetch_us_kline(key, datalen)
    if bars:
        _US_KL_CACHE[key] = (now, bars)
        return bars
    return hit[1] if hit else bars


# ---------- 1. 摆动点（纯 PA） ----------
def find_swings(bars, order=2):
    highs, lows = [], []
    n = len(bars)
    for i in range(order, n - order):
        hi, lo = bars[i]["high"], bars[i]["low"]
        win = bars[i - order:i + order + 1]
        if hi == max(b["high"] for b in win):
            highs.append({"idx": i, "price": hi, "day": bars[i]["day"]})
        if lo == min(b["low"] for b in win):
            lows.append({"idx": i, "price": lo, "day": bars[i]["day"]})
    return highs, lows


# ---------- 2. 支撑/压力区间（纯 PA） ----------
def cluster_zones(points, tolerance_pct, price, side):
    if not points:
        return []
    tol = price * tolerance_pct / 100
    pts = sorted(points, key=lambda x: x["price"])
    groups, cur = [], [pts[0]]
    for p in pts[1:]:
        if p["price"] - cur[-1]["price"] <= tol:
            cur.append(p)
        else:
            groups.append(cur)
            cur = [p]
    groups.append(cur)

    zones = []
    for g in groups:
        lo = min(p["price"] for p in g)
        hi = max(p["price"] for p in g)
        min_w = price * 0.0015
        if hi - lo < min_w:
            mid = (hi + lo) / 2
            lo, hi = mid - min_w / 2, mid + min_w / 2
        center = (hi + lo) / 2
        if side == "support" and center > price:
            continue
        if side == "resistance" and center < price:
            continue
        zones.append({
            "low": round(lo, 4), "high": round(hi, 4), "center": round(center, 4),
            "touches": len(g), "days": [p["day"] for p in g],
            "dist_pct": round(_pct(price, center), 2),
        })
    zones.sort(key=lambda z: abs(z["dist_pct"]))
    return zones[:4]


# ---------- 3. 市场结构（道氏定义，措辞中性化） ----------
def detect_structure(bars, swing_h, swing_l, price):
    out = {"trend": "震荡", "event": "无明显结构突破", "detail": ""}
    if len(swing_h) < 2 or len(swing_l) < 2:
        out["detail"] = "摆动点不足，结构待确认"
        return out

    hh = swing_h[-1]["price"] > swing_h[-2]["price"]
    hl = swing_l[-1]["price"] > swing_l[-2]["price"]
    lh = swing_h[-1]["price"] < swing_h[-2]["price"]
    ll = swing_l[-1]["price"] < swing_l[-2]["price"]

    if hh and hl:
        out["trend"] = "上升(HH/HL)"
    elif lh and ll:
        out["trend"] = "下降(LH/LL)"
    elif hh or hl:
        out["trend"] = "偏多震荡"
    elif lh or ll:
        out["trend"] = "偏空震荡"

    last_close = bars[-1]["close"]
    prev_sh, prev_sl = swing_h[-2]["price"], swing_l[-2]["price"]
    last_sh, last_sl = swing_h[-1]["price"], swing_l[-1]["price"]

    if last_close > last_sh:
        out["event"] = "向上突破前高"
        out["detail"] = "收盘站上最近摆动高点，多头结构延续或转强"
        if out["trend"].startswith("下降"):
            out["event"] = "趋势反转确认(转多)"
            out["detail"] = "下降结构中首次强势突破前高，趋势可能反转，需回踩确认"
            out["trend"] = "转多(原下降)·待确认"
    elif last_close < last_sl:
        out["event"] = "向下跌破前低"
        out["detail"] = "收盘跌破最近摆动低点，空头结构延续或转强"
        if out["trend"].startswith("上升"):
            out["event"] = "趋势反转确认(转空)"
            out["detail"] = "上升结构中首次强势跌破前低，趋势可能反转，反抽是减仓点"
            out["trend"] = "转空(原上升)·待确认"
    else:
        out["event"] = "结构内运行"
        out["detail"] = f"价格在 前低{prev_sl:.4g} — 前高{prev_sh:.4g} 区间内，等待方向选择"
    return out


# ---------- 4. 均线系统：MA / EMA ----------
def _sma_series(vals, n):
    if len(vals) < n:
        return []
    return [sum(vals[i - n + 1:i + 1]) / n for i in range(n - 1, len(vals))]


def _ema_series(vals, n):
    if len(vals) < n:
        return []
    k = 2.0 / (n + 1)
    out = [sum(vals[:n]) / n]
    for v in vals[n:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def ma_state(bars, fast=MA_FAST, slow=MA_SLOW, kind="ma", weight=1, label=""):
    """单周期均线状态。kind='ma' 用 SMA，'ema' 用 EMA；weight 控制打分权重。"""
    closes = [b["close"] for b in bars]
    if len(closes) < slow + 2:
        return None
    calc = _sma_series if kind == "ma" else _ema_series
    fs, ss = calc(closes, fast), calc(closes, slow)
    if len(fs) < 2 or len(ss) < 2:
        return None
    fv, sv, pf, ps = fs[-1], ss[-1], fs[-2], ss[-2]
    price = closes[-1]

    if fv > sv and price > fv:
        align, sc = "多头排列", 1
    elif fv < sv and price < fv:
        align, sc = "空头排列", -1
    elif fv > sv:
        align, sc = "均线多头(价格回踩)", 0
    else:
        align, sc = "均线空头(价格反抽)", 0

    if pf <= ps and fv > sv:
        cross = "金叉"
    elif pf >= ps and fv < sv:
        cross = "死叉"
    elif fv > sv:
        cross = "多头持续"
    else:
        cross = "空头持续"

    return {
        "label": label, "kind": kind.upper(), "fast": fast, "slow": slow,
        "fast_val": round(fv, 4), "slow_val": round(sv, 4),
        "align": align, "cross": cross,
        "price_pos": "上方" if price > fv else "下方",
        "slow_dev": round((price - sv) / sv * 100, 2),
        "score": sc * weight,
    }


def build_ma_states(daily, m60, m15):
    """趋势层用 MA，入场层用 EMA。返回各周期状态 dict。"""
    return {
        "daily": ma_state(daily, MA_FAST, MA_SLOW, "ma", 1, "日线MA"),
        "m60": ma_state(m60, MA_FAST, MA_SLOW, "ma", 2, "60分MA"),
        "m15": ma_state(m15, ENTRY_FAST, ENTRY_SLOW, "ema", 2, "15分EMA"),
    }


def range_position(bars, price, lookback=None):
    """价格在近期区间的位置（纯 PA，非斐波那契均衡位）。"""
    lookback = lookback or RANGE_LOOKBACK
    win = bars[-lookback:]
    if len(win) < 5:
        return None
    hi = max(b["high"] for b in win)
    lo = min(b["low"] for b in win)
    if hi <= lo:
        return None
    pos = (price - lo) / (hi - lo) * 100
    if pos >= 75:
        zone, sc = "区间上沿", -1
    elif pos <= 25:
        zone, sc = "区间下沿", 1
    else:
        zone, sc = "区间中轴", 0
    return {"pos": round(pos, 1), "zone": zone,
            "high": round(hi, 4), "low": round(lo, 4), "score": sc}


def entry_points(bars5):
    """5 分钟级别只提供触发/失效的参考价位，不参与方向打分。"""
    if not bars5 or len(bars5) < 20:
        return None
    sh, sl = find_swings(bars5, order=2)
    rh = max(p["price"] for p in sh[-3:]) if sh else None
    rl = min(p["price"] for p in sl[-3:]) if sl else None
    st = ma_state(bars5, ENTRY_FAST, ENTRY_SLOW, "ema", 0, "5分EMA")
    return {
        "tf": "5分钟",
        "recent_high": round(rh, 4) if rh else None,
        "recent_low": round(rl, 4) if rl else None,
        "ema_fast": round(st["fast_val"], 4) if st else None,
        "ema_slow": round(st["slow_val"], 4) if st else None,
        "align": st["align"] if st else "数据不足",
    }


# ---------- 5. 价格行为反应（纯 PA） ----------
def analyze_reaction(bars, supports, resistances, price, tf=15):
    if len(bars) < 2:
        return {"at": "数据不足", "signals": [], "verdict": "中性"}
    last, prev = bars[-1], bars[-2]
    k_label = "当日" if tf >= 240 else "最新K线"
    body = abs(last["close"] - last["open"])
    rng = last["high"] - last["low"]
    clv = (last["close"] - last["low"]) / rng if rng else 0.5
    lower_wick = min(last["open"], last["close"]) - last["low"]
    upper_wick = last["high"] - max(last["open"], last["close"])

    near = None
    at = "区间中运行(无明显支撑压力)"
    for z in supports:
        if last["low"] <= z["high"] * 1.002 and last["low"] >= z["low"] * 0.998:
            near, at = z, "支撑区"
            break
    if not near:
        for z in resistances:
            if last["high"] >= z["low"] * 0.998 and last["high"] <= z["high"] * 1.002:
                near, at = z, "压力区"
                break

    signals, verdict = [], "中性"
    day_move = _pct(last["close"], prev["close"])
    if day_move <= -2:
        signals.append(f"{k_label}大阴线({day_move:+.1f}%)，空头动能主导")
        if clv < 0.4:
            signals.append("收盘位于K线下半部，卖方掌控")
    elif day_move >= 2:
        signals.append(f"{k_label}大阳线({day_move:+.1f}%)，多头动能主导")
        if clv > 0.6:
            signals.append("收盘位于K线上半部，买方掌控")

    if at == "支撑区" and near:
        if lower_wick > body * 1.5 and clv > 0.5:
            signals.append("长下影线拒绝下跌(锤子线)")
        if clv > 0.6:
            signals.append("收盘位于K线上半部，买方承接")
        if last["close"] > prev["close"] and prev["close"] < prev["open"] and body > 0:
            if last["open"] < prev["close"] and last["close"] > prev["open"]:
                signals.append("看涨吞没")
        if any("下影" in s or "承接" in s or "吞没" in s for s in signals):
            verdict = "支撑有效/多头防守"
        else:
            verdict = "支撑区反应平淡，观望"
    elif at == "压力区" and near:
        if upper_wick > body * 1.5 and clv < 0.5:
            signals.append("长上影线拒绝上涨(流星线)")
        if clv < 0.4:
            signals.append("收盘位于K线下半部，卖方压制")
        if signals:
            verdict = "压力有效/空头防守"
        else:
            verdict = "压力区反应平淡，观望"
    else:
        if clv > 0.65:
            signals.append("收盘偏强，但不在关键位(信号弱)")
        elif clv < 0.35:
            signals.append("收盘偏弱，但不在关键位(信号弱)")

    return {"at": at, "zone": near, "clv": round(clv, 2),
            "lower_wick": round(lower_wick, 4), "upper_wick": round(upper_wick, 4),
            "signals": signals, "verdict": verdict}


# ---------- 6. 综合研判 ----------
def _levels(stance, sup, res, supports, resistances, ef, eh, el, ups, downs):
    """给预警引擎用的结构化点位，避免从中文 trigger/target 里反解数字。"""
    def r(x):
        try:
            return round(float(x), 4)
        except (TypeError, ValueError):
            return None

    out = {
        "support": r(sup), "support_low": r(supports[0]["low"]) if supports else None,
        "resistance": r(res), "resistance_high": r(resistances[0]["high"]) if resistances else None,
        "trigger": None, "invalidation": None, "targets": [],
    }
    if stance.startswith("偏多"):
        out["trigger"] = r(ef) or r(sup)
        out["invalidation"] = r(el) or r(sup)
        out["targets"] = [r(x) for x in ups if r(x)]
    elif stance.startswith("偏空"):
        out["trigger"] = r(ef) or r(res)
        out["invalidation"] = r(eh) or r(res)
        out["targets"] = [r(x) for x in downs if r(x)]
    return out


def build_view(name, price, pct, structure, reaction, supports, resistances,
               tf_label="15分钟", day_high=None, day_low=None,
               ma_states=None, range_pos=None, entry=None, daily_structure=None):
    """把 PA 结构 + 多周期均线 + 价格行为揉成有观点的研判。"""
    reason_parts, notes = [], []
    ms = ma_states or {}
    dm, m60, m15 = ms.get("daily"), ms.get("m60"), ms.get("m15")

    score = 0
    fresh_down = structure.get("event", "").startswith("向下跌破")
    fresh_up = structure.get("event", "").startswith("向上突破")

    # 趋势层：日线 MA ±1（当日波动超 3% 不作对冲）
    if dm:
        if abs(pct) >= 3:
            notes.append("当日波动已超 3%，日线均线背景不作对冲")
        else:
            score += dm["score"]
    # 趋势层：60 分钟 MA ±2
    if m60:
        score += m60["score"]
    # 入场层：15 分钟 EMA ±2
    if m15:
        score += m15["score"]

    # PA 结构 ±1
    if structure["trend"].startswith(("上升", "转多")):
        score += 1
    elif structure["trend"].startswith(("下降", "转空")):
        score -= 1

    # 价格行为反应 ±2
    if reaction["verdict"].startswith("支撑有效"):
        score += 2
    elif reaction["verdict"].startswith("压力有效"):
        score -= 2

    # 当日动能 ±3（必须用报价 pct，不能用最后一根分钟 K）
    day_txt = ""
    if pct <= -3:
        score -= 3
        day_txt = f"当日大跌 {abs(pct):.1f}%，空头动能主导"
    elif pct <= -2:
        score -= 2
        day_txt = f"当日下跌 {abs(pct):.1f}%，空头占优"
    elif pct >= 3:
        score += 3
        day_txt = f"当日大涨 {pct:.1f}%，多头动能主导"
    elif pct >= 2:
        score += 2
        day_txt = f"当日上涨 {pct:.1f}%，多头占优"

    # 区间位置 ±1（替代原斐波那契溢价折价）
    if range_pos:
        score += range_pos["score"]

    # 60 分钟否决权：短线看多但 60 分均线空头排列 → 文字降级提示
    if score > 0 and m60 and m60["align"] == "空头排列":
        notes.append("逆 60 分钟均线趋势，属反弹，降低预期")
    if score < 0 and m60 and m60["align"] == "多头排列":
        notes.append("逆 60 分钟均线趋势，属回调，不宜追空")

    if score >= 3:
        stance, conf = "偏多", "中高"
    elif score >= 1:
        stance, conf = "偏多(弱)", "中"
    elif score <= -3:
        stance, conf = "偏空", "中高"
    elif score <= -1:
        stance, conf = "偏空(弱)", "中"
    else:
        stance, conf = "中性", "中低"

    # ---- 文字依据 ----
    reason_parts.append(f"{tf_label}结构处于{structure['trend']}，{structure['event']}——{structure['detail']}")
    if daily_structure:
        reason_parts.append(f"大级别（日线）{daily_structure.get('trend', '—')}")
    for key, label in (("m60", "60分钟MA"), ("m15", "15分钟EMA"), ("daily", "日线MA")):
        s = ms.get(key)
        if s:
            reason_parts.append(f"{label} {s['kind']}{s['fast']}/{s['slow']} {s['align']}，{s['cross']}，价格在均线{s['price_pos']}")
    if range_pos:
        reason_parts.append(f"价格处于近 {RANGE_LOOKBACK} 根K线的{range_pos['zone']}({range_pos['pos']}%)")
    if day_txt:
        reason_parts.append(day_txt)
    if reaction["signals"]:
        reason_parts.append(f"价格行为：{reaction['at']}，" + "、".join(reaction["signals"]) + f" → {reaction['verdict']}")
    else:
        reason_parts.append(f"价格在{reaction['at']}，缺少明确的价格行为信号")
    reason_parts.extend(notes)

    # ---- 关键点位（已无 BSL/SSL 流动性池） ----
    sup = supports[0]["center"] if supports else None
    res = resistances[0]["center"] if resistances else None
    dh = _num(day_high, 0) or None
    dl = _num(day_low, 0) or None
    up_anchor = dh if (dh and dh > price and (not res or dh < res)) else None
    down_anchor = dl if (dl and dl < price and (not sup or dl > sup)) else None
    ef = (entry or {}).get("ema_fast")
    eh = (entry or {}).get("recent_high")
    el = (entry or {}).get("recent_low")
    ups, downs = [], []

    if stance.startswith("偏多"):
        trigger = (f"5分钟站上 {ef:g} 并守住 {sup:g} 为做多触发" if ef and sup else
                   f"守住 {sup:g} 支撑、或其上方企稳为多单触发" if sup else "等待回踩支撑企稳")
        invalidation = (f"5分钟跌破 {el:g}（或15分钟跌破 {sup:g}）则研判失效" if el and sup else
                        f"15分钟有效跌破 {sup:g} 则研判失效" if sup else "跌破近期前低则失效")
        # 5 分钟点位只定触发/失效，不进目标位（目标用 15 分结构与当日高低）
        ups = _uniq_near(sorted({x for x in (up_anchor, res) if x}))
        target = ("上看 " + "，再到 ".join(f"{x:g}" for x in ups)) if ups else "上方空间看前高"
    elif stance.startswith("偏空"):
        # A股个股以做多为主，偏空时给风险规避提示，不写「空单触发」
        trigger = (f"受压于 {res:g} 阻力，5分钟反抽 {ef:g} 未站上则短线规避" if ef and res else
                   f"受压于 {res:g} 阻力、或其下方承压，短线规避" if res else "反抽受压，短线规避")
        invalidation = (f"5分钟站上 {eh:g}（或15分钟站上 {res:g}）则研判失效" if eh and res else
                        f"15分钟站上 {res:g} 则研判失效" if res else "站上近期前高则失效")
        downs = _uniq_near(sorted({x for x in (down_anchor, sup) if x}, reverse=True))
        target = ("下看 " + "，再到 ".join(f"{x:g}" for x in downs)) if downs else "下方看前低"
    else:
        trigger = f"在 {sup:g}—{res:g} 区间内高抛低吸，等结构突破定方向" if sup and res else "等待结构突破给出方向"
        invalidation = "区间边界被有效突破则转为趋势思路"
        target = f"上有 {res:g} 压力、下有 {sup:g} 支撑" if sup and res else "关注前高前低"

    # ---- 精简依据：大白话短句用于展示；完整推理保留到 reasoning_detail ----
    short = []
    tr = structure.get("trend", "")
    ev = structure.get("event", "")
    if ev.startswith("向下跌破"):
        short.append("15分钟跌破前低，空头延续" if tr.startswith("下降") else "15分钟转弱，警惕反转")
    elif ev.startswith("向上突破"):
        short.append("15分钟站上前高，多头延续" if tr.startswith("上升") else "15分钟转强，或已反转")
    elif tr.startswith("下降"):
        short.append("15分钟高点降低，空头结构")
    elif tr.startswith("上升"):
        short.append("15分钟高点抬高，多头结构")
    else:
        short.append("15分钟区间震荡，方向不明")

    def _align_tag(s):
        if not s:
            return None
        a = s.get("align", "")
        if a == "多头排列":
            return "多"
        if a == "空头排列":
            return "空"
        return "纠缠"

    a60, a15 = _align_tag(m60), _align_tag(m15)
    if a60 and a15:
        if a60 == a15 == "空":
            short.append("60分与15分均线都空头")
        elif a60 == a15 == "多":
            short.append("60分与15分均线都多头")
        else:
            short.append(f"60分均线{a60}、15分均线{a15}，信号不一")
    elif a15:
        short.append(f"15分均线{a15}")

    if pct <= -3:
        short.append(f"当日跌{abs(pct):.1f}%，卖方主导")
    elif pct <= -2:
        short.append(f"当日跌{abs(pct):.1f}%，略偏弱")
    elif pct >= 3:
        short.append(f"当日涨{pct:.1f}%，买方主导")
    elif pct >= 2:
        short.append(f"当日涨{pct:.1f}%，略偏强")

    if range_pos:
        short.append(f"处于近期区间{range_pos['zone'].replace('区间', '')}")

    sig = " ".join(reaction.get("signals") or [])
    if reaction["verdict"].startswith("支撑有效"):
        short.append("支撑位有承接")
    elif reaction["verdict"].startswith("压力有效"):
        short.append("压力位受阻")
    elif "大阴" in sig:
        short.append("收出大阴线")
    elif "大阳" in sig:
        short.append("收出大阳线")

    if score > 0 and m60 and m60["align"] == "空头排列":
        short.append("逆60分趋势，当反弹看")
    if score < 0 and m60 and m60["align"] == "多头排列":
        short.append("逆60分趋势，当回调看")

    short_txt = "；".join(short)

    headline_map = {
        "偏多": f"{name} 到支撑有承接，短线偏多看待",
        "偏多(弱)": f"{name} 结构偏多但动能不足，谨慎看多",
        "偏空": f"{name} 压力位承压，短线偏空对待",
        "偏空(弱)": f"{name} 结构偏弱，反抽不宜追高",
        "中性": f"{name} 处于区间震荡，等待方向选择",
    }

    return {
        "stance": stance, "confidence": conf, "tf": tf_label,
        "headline": headline_map.get(stance, f"{name} 方向待定"),
        "reasoning": short_txt,
        "reasoning_detail": "；".join(reason_parts),
        "trigger": trigger, "invalidation": invalidation, "target": target,
        "levels": _levels(stance, sup, res, supports, resistances, ef, eh, el, ups, downs),
        "day_high": dh, "day_low": dl, "score": score,
    }


# ---------- 7. 单标的研判 ----------
def analyze_symbol(sym, quote, kline, tf=15, multi=None):
    """
    kline: 主研判周期 K 线（默认 15 分钟）
    multi: {"ma": {...}, "entry": {...}, "daily_bars": [...]} 多周期附加数据
    """
    multi = multi or {}
    key = sym["key"]
    name = sym.get("name", key)
    price = _num(quote.get("price"))
    pct = _num(quote.get("pct"))
    tf_label = TF_LABEL.get(tf, "15分钟")
    base = {"key": key, "name": name, "price": price, "pct": round(pct, 2),
            "tf": tf, "tf_label": tf_label,
            "asof": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "session": quote.get("session", ""), "session_label": quote.get("session_label", ""),
            "price_source": quote.get("price_source", ""), "quote_time": quote.get("quote_time", "")}

    if len(kline) < 12:
        base.update({"data_level": "limited", "view": {
            "stance": "样本不足", "confidence": "低", "tf": tf_label,
            "headline": f"{name} K线样本不足，暂不研判",
            "reasoning": f"{tf_label}K线不足12根，无法可靠识别支撑压力与结构",
            "trigger": "—", "invalidation": "—", "target": "—", "score": 0}})
        return base

    bars = kline[-INTRADAY_CFG.get("bars", 120):] if tf < 240 else kline[-CFG.get("kline_bars", 40):]
    swing_h, swing_l = find_swings(bars, order=CFG.get("swing_order", 2))
    tol = INTRADAY_CFG.get("zone_tolerance_pct", 0.35) if tf < 240 else CFG.get("zone_tolerance_pct", 0.5)

    supports = cluster_zones([p for p in swing_l], tol, price, "support")
    resistances = cluster_zones([p for p in swing_h], tol, price, "resistance")
    structure = detect_structure(bars, swing_h, swing_l, price)
    reaction = analyze_reaction(bars, supports, resistances, price, tf=tf)
    ma_states = multi.get("ma") or {}
    entry = multi.get("entry")
    rp = range_position(bars, price)
    daily_structure = None
    dbars = multi.get("daily_bars") or []
    if len(dbars) >= 12:
        dh_, dl_ = find_swings(dbars[-CFG.get("kline_bars", 40):], order=CFG.get("swing_order", 2))
        ds = detect_structure(dbars[-CFG.get("kline_bars", 40):], dh_, dl_, price)
        daily_structure = {"trend": ds["trend"], "event": ds["event"]}

    view = build_view(name, price, pct, structure, reaction, supports, resistances,
                      tf_label=tf_label, day_high=quote.get("high"), day_low=quote.get("low"),
                      ma_states=ma_states, range_pos=rp, entry=entry,
                      daily_structure=daily_structure)

    base.update({
        "data_level": "intraday" if tf < 240 else "daily",
        "day_high": _num(quote.get("high"), 0) or None,
        "day_low": _num(quote.get("low"), 0) or None,
        "zones": {"supports": supports, "resistances": resistances},
        "structure": structure, "ma": ma_states, "entry": entry,
        "range_pos": rp, "reaction": reaction,
        "levels": view.get("levels") or {}, "view": view,
    })
    return base


def analyze_limited(sym, quote):
    """美股无可用日K时的降级研判（已去除 ICT 措辞）。"""
    key, name = sym["key"], sym.get("name", sym["key"])
    price, pct = _num(quote.get("price")), _num(quote.get("pct"))
    high, low = _num(quote.get("high")), _num(quote.get("low"))
    w52h, w52l = _num(quote.get("week52_h")), _num(quote.get("week52_l"))
    pos52 = _num(quote.get("week52_pos"), 50)

    if pos52 >= 80:
        stance, zone = "偏多(高位)", "52周高位区，追高性价比低，注意上方抛压"
    elif pos52 <= 20:
        stance, zone = "偏空(低位)", "52周低位区，等待下探后企稳信号"
    else:
        stance, zone = "中性", "52周区间中枢，方向未明"

    rng = high - low
    clv = ((price - low) / rng) if rng else 0.5
    pa = "当日收盘偏强" if clv > 0.6 else ("当日收盘偏弱" if clv < 0.4 else "当日多空均衡")

    return {
        "key": key, "name": name, "price": price, "pct": round(pct, 2),
        "data_level": "limited",
        "zones": {
            "supports": [{"low": low, "high": round(low + rng * 0.2, 4), "center": round(low + rng * 0.1, 4),
                          "touches": 1, "dist_pct": round(_pct(price, low), 2)}] if low else [],
            "resistances": [{"low": round(high - rng * 0.2, 4), "high": high, "center": round(high - rng * 0.1, 4),
                             "touches": 1, "dist_pct": round(_pct(price, high), 2)}] if high else [],
        },
        "ma": {}, "entry": None, "range_pos": None,
        "structure": {"trend": "数据受限", "event": "无多周期K线",
                      "detail": "行情接口未提供可用K线，仅用52周区间+当日高低做粗略定位"},
        "reaction": {"at": "52周区间定位(非精确支撑压力)", "zone": None,
                     "signals": [f"52周位置{pos52}%", pa], "verdict": "数据受限"},
        "view": {
            "stance": stance, "confidence": "低",
            "headline": f"{name} {stance}（数据受限）",
            "reasoning": f"52周位置{pos52}%——{zone}；{pa}。因缺少可用K线，多周期均线与精确支撑压力暂无法计算，研判仅供参考",
            "trigger": "需接入可用K线数据源后才能给出精确点位",
            "invalidation": "—", "target": f"52周区间 {w52l:g} — {w52h:g}" if w52h and w52l else "—",
            "score": 0,
        },
        "asof": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def build_view_all(a_quotes, us_quotes, fetch_kline_fn, fetch_quotes_fn=None,
                   fetch_intraday_fn=None, fetch_multi_fn=None, intra_tf=None):
    """
    构建全部标的技术研判。返回 {key: analysis}。

    A股：优先多周期（日线 + 60分 + 15分 + 5分），fetch_multi_fn(key) 返回
         {"daily": [...], "m60": [...], "m15": [...], "m5": [...]}；
         未传时退回旧的 fetch_kline_fn / fetch_intraday_fn 组合。
    美股：日K可用走完整分析，否则降级 limited。
    """
    tf = intra_tf or INTRADAY_CFG.get("tf", 15)
    use_intra = bool(fetch_intraday_fn or fetch_multi_fn) and INTRADAY_CFG.get("enabled", True)
    out = {}

    for sym in RULES.get("symbols", []):
        key = sym["key"]
        q = a_quotes.get(key)
        if not q and fetch_quotes_fn:
            try:
                q = (fetch_quotes_fn() or {}).get(key)
            except Exception:
                q = None
        if not q:
            continue
        try:
            price = _num(q.get("price"))
            multi = {}
            if fetch_multi_fn:
                m = fetch_multi_fn(key) or {}
                daily, m60, m15, m5 = (m.get("daily") or [], m.get("m60") or [],
                                       m.get("m15") or [], m.get("m5") or [])
            else:
                daily = fetch_kline_fn(key) or []
                m15 = fetch_intraday_fn(key) if use_intra and fetch_intraday_fn else []
                m60, m5 = [], []
            if m15 and len(m15) >= 20:
                multi = {
                    "ma": build_ma_states(daily, m60, m15),
                    "entry": entry_points(m5),
                    "daily_bars": daily,
                }
                out[key] = analyze_symbol(sym, q, m15, tf=tf, multi=multi)
            else:
                # 分钟K拿不到 → 退回日线，均线状态仍按日线算一份
                multi = {"ma": {"daily": ma_state(daily, MA_FAST, MA_SLOW, "ma", 1, "日线MA")},
                         "daily_bars": daily}
                out[key] = analyze_symbol(sym, q, daily, tf=240, multi=multi)
        except Exception as e:
            print(f"  [PA] {sym['name']} 失败: {type(e).__name__} {str(e)[:60]}")

    for sym in RULES.get("us_symbols", []):
        key = sym["key"]
        q = us_quotes.get(key)
        if not q:
            continue
        try:
            kline = fetch_us_kline_cached(key)
            if kline:
                multi = {"ma": {"daily": ma_state(kline, MA_FAST, MA_SLOW, "ma", 2, "日线MA")},
                         "daily_bars": kline}
                out[key] = analyze_symbol(sym, q, kline, tf=240, multi=multi)
                continue
        except Exception as e:
            print(f"  [PA] 美股研判 {sym['name']} 失败: {type(e).__name__} {str(e)[:60]}")
        out[key] = analyze_limited(sym, q)
    return out


if __name__ == "__main__":
    import technical
    a = technical.fetch_quotes()
    us = technical.fetch_us_quotes()
    views = build_view_all(a, us, lambda k: technical.fetch_kline(k))
    for key, v in views.items():
        view = v["view"]
        print(f"\n{'=' * 60}")
        print(f"{v['name']}  现价{v['price']:g} ({v['pct']:+.2f}%)  [{v['data_level']}]")
        print(f"  研判: {view['stance']} · {view['headline']} · 得分 {view['score']}")
        print(f"  理由: {view['reasoning']}")
        print(f"  触发: {view['trigger']}")
        print(f"  失效: {view['invalidation']}")
        if v.get("zones"):
            print(f"  支撑区: {[(z['low'], z['high']) for z in v['zones']['supports']]}")
            print(f"  压力区: {[(z['low'], z['high']) for z in v['zones']['resistances']]}")
