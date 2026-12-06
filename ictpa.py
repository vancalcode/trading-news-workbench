#!/usr/bin/env python3
"""
ICT + PA 技术分析引擎 —— 盯盘助手的"大脑"

不是复述行情，而是给出带观点的研判。分析维度：
  1. 支撑/压力【区间】（不是一条线）：由摆动高低点聚类而成，标注测试次数
  2. 流动性点位：BSL(买侧/前高上方)、SSL(卖侧/前低下方)、等高/等低池
  3. 市场结构：HH/HL 上升、LH/LL 下降、BOS(结构突破)、CHoCH(性格转换/MSS)
  4. FVG 公允价值缺口(失衡区)、溢价/折价(斐波那契均衡位)
  5. ★价格行为反应：价格进入支撑/压力区后，看影线拒绝、收盘位置、
     流动性下扫后收回(sweep)、pin bar/吞没 —— 判断"到位后有没有反应"

输出：每个标的的 zones / liquidity / structure / fvg / reaction / view(研判)
美股无日K → 降级为 52周区间 + 当日高低的粗略分析，并标注 data_level=limited。

技术指标是概率语言，不是确定性预言。所有 view 均基于 ICT/PA 规则推断，非投资建议。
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

# 周期标注：240=日线，60/15/5=分钟级。盘中研判用分钟级，日线只作大级别背景。
TF_LABEL = {240: "日线", 60: "60分钟", 30: "30分钟", 15: "15分钟", 5: "5分钟"}


def _num(x, default=0.0):
    try:
        return float(x)
    except (ValueError, TypeError):
        return default


def _us_symbol(key):
    """新浪 gb_nvda -> 腾讯 usNVDA"""
    return "us" + key.replace("gb_", "").upper()


def fetch_us_kline(key, datalen=40):
    """
    拉美股日K（新浪 US_MinKService.getDailyK，纯代码如 NVDA）。
    返回最近 datalen 根 [{day, open, close, high, low, volume}]，失败返回 []。
    """
    code = key.replace("gb_", "").upper()
    url = f"https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20_k=/US_MinKService.getDailyK?symbol={code}"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
        raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        # 形如: /*...*/var _k=([{...},{...}]);
        js = raw[raw.find("=(") + 2: raw.rfind(")")]
        arr = json.loads(js)
        bars = []
        for row in arr:
            # {"d":"1999-01-22","o":..,"h":..,"l":..,"c":..,"v":..}
            bars.append({"day": row.get("d", ""), "open": _num(row.get("o")),
                         "close": _num(row.get("c")), "high": _num(row.get("h")),
                         "low": _num(row.get("l")), "volume": _num(row.get("v"))})
        if bars:
            return bars[-datalen:]
        return _fetch_us_kline_tencent(key, datalen)
    except Exception:
        return _fetch_us_kline_tencent(key, datalen)


def _fetch_us_kline_tencent(key, datalen=40):
    """腾讯兜底（指数 SOX/IXIC/INX 新浪接口不支持，腾讯可用）"""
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
        print(f"  [ICT/PA] 美股日K {key} 双源均失败: {type(e).__name__}")
        return []


_US_KL_CACHE = {}


def fetch_us_kline_cached(key, datalen=40, ttl=None):
    """带缓存的美股日K。9 个标的一次要发 9 个请求，不缓存会把每轮研判拖到 15 秒。"""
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


def _pct(a, b):
    """a 相对 b 的百分比"""
    return (a - b) / b * 100 if b else 0.0


# ---------- 1. 摆动点(分形) ----------
def find_swings(bars, order=2):
    """找摆动高点/低点。order=左右各几根K线确认。"""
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


# ---------- 2. 支撑/压力区间 ----------
def cluster_zones(points, tolerance_pct, price, side):
    """把相近的摆动点聚成【区间】。tolerance_pct 按现价算容差。"""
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
        # 区间太窄就给个最小宽度，避免变成一条线
        min_w = price * 0.0015
        if hi - lo < min_w:
            mid = (hi + lo) / 2
            lo, hi = mid - min_w / 2, mid + min_w / 2
        # 只保留现价下方(支撑)或上方(压力)
        center = (hi + lo) / 2
        if side == "support" and center > price:
            continue
        if side == "resistance" and center < price:
            continue
        zones.append({
            "low": round(lo, 4), "high": round(hi, 4),
            "center": round(center, 4), "touches": len(g),
            "days": [p["day"] for p in g],
            "dist_pct": round(_pct(price, center), 2),
        })
    # ★ 按【绝对距离】排序：dist_pct 对支撑为正、对压力为负，
    #   直接排序会把压力按"最远在前"排反 —— 结果就是卡片拿了最远、
    #   测试次数最少的区间当触发位，而忽略最近且被反复测试的那个。
    zones.sort(key=lambda z: abs(z["dist_pct"]))
    return zones[:4]


# ---------- 3. 流动性点位 ----------
def detect_liquidity(bars, swing_h, swing_l, price):
    """BSL=买侧流动性(前高上方,空头止损)，SSL=卖侧流动性(前低下方,多头止损)。"""
    eq_tol = price * CFG.get("equal_tolerance_pct", 0.3) / 100
    bsl, ssl = [], []

    # 等高池：相近摆动高点 (CTF 流动性)
    highs = sorted([p["price"] for p in swing_h])
    i = 0
    while i < len(highs):
        j = i
        while j + 1 < len(highs) and highs[j + 1] - highs[i] <= eq_tol:
            j += 1
        if j > i:
            bsl.append({"price": round(highs[i], 4), "type": "等高池", "touches": j - i + 1})
        i = j + 1

    # 等低池
    lows = sorted([p["price"] for p in swing_l])
    i = 0
    while i < len(lows):
        j = i
        while j + 1 < len(lows) and lows[j + 1] - lows[i] <= eq_tol:
            j += 1
        if j > i:
            ssl.append({"price": round(lows[i], 4), "type": "等低池", "touches": j - i + 1})
        i = j + 1

    # 明显前高/前低(最近一根摆动点) —— 最重要
    if swing_h:
        rh = max(p["price"] for p in swing_h[-3:])
        if rh > price * 1.0005:
            bsl.append({"price": round(rh, 4), "type": "前高", "touches": 1})
    if swing_l:
        rl = min(p["price"] for p in swing_l[-3:])
        if rl < price * 0.9995:
            ssl.append({"price": round(rl, 4), "type": "前低", "touches": 1})

    # 去重 + 排序
    # ★ 必须按现价过滤：BSL(买侧流动性)只能在现价上方，SSL 只能在现价下方。
    #   等高池是"所有相近摆动高点"聚类，不筛现价就会出现"买侧流动性在下方"的价格倒挂，
    #   进而让目标价写成"上看 0.715 压力，再到 0.695 买侧流动性"这种反序。
    bsl = [x for x in bsl if x["price"] > price * 1.0005]
    ssl = [x for x in ssl if x["price"] < price * 0.9995]

    bsl = sorted({round(x["price"], 4): x for x in bsl}.values(), key=lambda x: x["price"])[:3]
    ssl = sorted({round(x["price"], 4): x for x in ssl}.values(), key=lambda x: x["price"], reverse=True)[:3]
    return {"bsl": bsl, "ssl": ssl}


# ---------- 4. 市场结构 ----------
def detect_structure(bars, swing_h, swing_l, price):
    """HH/HL 上升、LH/LL 下降、BOS 结构突破、CHoCH 性格转换。"""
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

    # 最近一根收盘 vs 前一个摆动点 → BOS / CHoCH
    last_close = bars[-1]["close"]
    prev_sh = swing_h[-2]["price"]
    prev_sl = swing_l[-2]["price"]
    last_sh = swing_h[-1]["price"]
    last_sl = swing_l[-1]["price"]

    if last_close > last_sh:
        out["event"] = "BOS 向上突破前高"
        out["detail"] = "收盘站上最近摆动高点，多头结构延续或转强"
        if out["trend"].startswith("下降"):
            out["event"] = "CHoCH 性格转多(MSS)"
            out["detail"] = "下降结构中首次强势突破前高，趋势可能反转，需回踩确认"
            out["trend"] = "转多(原下降)·待确认"  # CHoCH 后趋势状态更新，避免自相矛盾
    elif last_close < last_sl:
        out["event"] = "BOS 向下跌破前低"
        out["detail"] = "收盘跌破最近摆动低点，空头结构延续或转强"
        if out["trend"].startswith("上升"):
            out["event"] = "CHoCH 性格转空(MSS)"
            out["detail"] = "上升结构中首次强势跌破前低，趋势可能反转，反抽是减仓点"
            out["trend"] = "转空(原上升)·待确认"
    else:
        out["event"] = "结构内运行"
        out["detail"] = f"价格在 前低{prev_sl:.4g} — 前高{prev_sh:.4g} 结构区间内，等待方向选择"
    return out


# ---------- 5. FVG 公允价值缺口 ----------
def detect_fvg(bars):
    """三根K线失衡区：第1根与第3根影线不重叠。"""
    out = []
    for i in range(1, len(bars) - 1):
        a, b, c = bars[i - 1], bars[i], bars[i + 1]
        gap_hi = min(c["high"], a["high"])
        gap_lo = max(c["low"], a["low"])
        # bullish FVG: 中间K线低点 高于 前一根高点
        if b["low"] > a["high"] + 1e-9:
            out.append({"type": "bull", "low": round(a["high"], 4), "high": round(b["low"], 4), "day": b["day"]})
        elif b["high"] < a["low"] - 1e-9:
            out.append({"type": "bear", "low": round(b["high"], 4), "high": round(a["low"], 4), "day": b["day"]})
    # 只留最近几个
    return out[-3:]


# ---------- 6. 溢价/折价 ----------
def premium_discount(bars, price):
    """取最近区间的斐波那契均衡位(50%)。上方=溢价(偏卖)，下方=折价(偏买)。"""
    win = bars[-CFG.get("premium_lookback", 20):]
    hi = max(b["high"] for b in win)
    lo = min(b["low"] for b in win)
    if hi <= lo:
        return None
    eq = (hi + lo) / 2
    pos = (price - lo) / (hi - lo) * 100
    if pos >= 61.8:
        zone = "深度溢价(卖方区)"
    elif pos >= 50:
        zone = "溢价区"
    elif pos >= 38.2:
        zone = "折价区"
    else:
        zone = "深度折价(买方区)"
    return {"pos": round(pos, 1), "equilibrium": round(eq, 4), "zone": zone,
            "range_high": round(hi, 4), "range_low": round(lo, 4)}


# ---------- 7. ★价格行为反应 ----------
def analyze_reaction(bars, supports, resistances, price, tf=240):
    """
    价格进入支撑/压力区后的反应 —— 这是研判的核心。
    看：影线拒绝、收盘位置(CLV)、流动性下扫后收回(sweep)、pin bar。
    tf: 周期。分钟级时"最后一根K"只是 15 分钟，不能叫"当日"，措辞要区分。
    """
    if len(bars) < 2:
        return {"at": "数据不足", "signals": [], "verdict": "中性"}
    last = bars[-1]
    prev = bars[-2]
    k_label = "当日" if tf >= 240 else "最新K线"
    body = abs(last["close"] - last["open"])
    rng = last["high"] - last["low"]
    clv = (last["close"] - last["low"]) / rng if rng else 0.5  # 收盘位置 0=最低 1=最高
    lower_wick = min(last["open"], last["close"]) - last["low"]
    upper_wick = last["high"] - max(last["open"], last["close"])

    # 找价格当前所处/最近触及的区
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

    signals = []
    verdict = "中性"

    # 当日动能(大阳/大阴) —— 无论是否到位都要纳入，避免"大跌却判偏多"的自相矛盾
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
            signals.append("长下影线拒绝下跌(PA 锤子线)")
        if last["low"] < near["low"] and last["close"] > near["low"]:
            signals.append("下扫支撑后收回(ICT 流动性抓取 SSL sweep)")
        if clv > 0.6:
            signals.append("收盘位于K线上半部，买方承接")
        if last["close"] > prev["close"] and prev["close"] < prev["open"] and body > 0:
            if last["open"] < prev["close"] and last["close"] > prev["open"]:
                signals.append("看涨吞没(PA)")
        if any("下影" in s or "下扫" in s or "承接" in s or "吞没" in s for s in signals):
            verdict = "支撑有效/多头防守"
        else:
            verdict = "支撑区反应平淡，观望"

    elif at == "压力区" and near:
        if upper_wick > body * 1.5 and clv < 0.5:
            signals.append("长上影线拒绝上涨(PA 流星线)")
        if last["high"] > near["high"] and last["close"] < near["high"]:
            signals.append("上破压力后回落(ICT 买侧流动性 BSL sweep)")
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

    return {
        "at": at, "zone": near, "clv": round(clv, 2),
        "lower_wick": round(lower_wick, 4), "upper_wick": round(upper_wick, 4),
        "signals": signals, "verdict": verdict,
    }


# ---------- 8. 综合研判(带观点) ----------
def _uniq_near(vals, tol=0.002):
    """去掉彼此太近的价位（如支撑中心 2182.48 与 SSL 2181.37），避免目标写成两句同义。"""
    out = []
    for v in vals:
        if not out or abs(v - out[-1]) / max(abs(out[-1]), 1e-9) > tol:
            out.append(v)
    return out


def build_view(name, price, pct, structure, premium, reaction, supports, resistances, liquidity,
               tf_label="日线", daily_ctx=None, day_high=None, day_low=None):
    """把以上信号揉成一段【有观点】的研判，而不是复述事实。

    tf_label:  本次研判所用周期（15分钟 / 60分钟 / 日线）
    daily_ctx: 大级别（日线）背景 {trend, event}，用于顺势/逆势修正
    day_high/day_low: 当日最高/最低（来自报价）。盘中已验证的真实价位，
        比聚类区间更贴近现价，作为更近的目标/失效锚点，避免"大跌后上看 +8% 压力"。
    """
    reason_parts = []

    ev = structure.get("event", "") or ""
    fresh_down = ev.startswith("BOS 向下") or ev.startswith("CHoCH 性格转空")
    fresh_up = ev.startswith("BOS 向上") or ev.startswith("CHoCH 性格转多")

    # 方向分：结构 + 溢价折价 + 反应
    score = 0
    if structure["trend"].startswith("上升") or structure["trend"].startswith("转多"):
        score += 2
    elif structure["trend"].startswith("下降") or structure["trend"].startswith("转空"):
        score -= 2

    # 溢价/折价：刚向下破位时"折价"不是买点而是破位，不能给多头加分（反之亦然）
    if premium:
        if "折价" in premium["zone"] and not fresh_down:
            score += 1
        elif "溢价" in premium["zone"] and not fresh_up:
            score -= 1

    # 价格行为反应：到位的影线/吞没信号
    rs = " ".join(reaction.get("signals", []))
    if reaction["verdict"].startswith("支撑有效"):
        score += 2
    elif reaction["verdict"].startswith("压力有效"):
        score -= 2

    # ★ 当日涨跌幅必须用报价里的 pct，而不是"最后一根K线的涨跌"。
    #   换成分钟周期后，最后一根只是 15 分钟；用它判断"当日大阴线"会漏掉全天跌幅，
    #   导致 -4.5% 的标的被判成"偏多"。这是分周期改造必须同步修正的地方。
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

    # 日线周期下，反应模块的"大阴/大阳"与 pct 是同一件事，只计一次避免重复
    if tf_label == "日线":
        if "大阴线" in rs and pct > -2:
            score -= 2
        elif "大阳线" in rs and pct < 2:
            score += 2

    # ★ 大级别背景：盘中周期与日线同向则顺势加分，逆向则降级（避免逆势追单）。
    #   但当日已是 3% 以上的单边行情时，日线背景不足以对冲，只做文字提示。
    align = ""
    if daily_ctx and abs(pct) < 3:
        dt = daily_ctx.get("trend", "") or ""
        d_up = dt.startswith("上升") or dt.startswith("转多")
        d_dn = dt.startswith("下降") or dt.startswith("转空")
        if score > 0 and d_up:
            score += 1
            align = "与日线同向，属顺势"
        elif score < 0 and d_dn:
            score -= 1
            align = "与日线同向，属顺势"
        elif score > 0 and d_dn:
            score -= 1
            align = "逆日线方向，属反弹，降低预期"
        elif score < 0 and d_up:
            score += 1
            align = "逆日线方向，属回调，不宜追空"
    elif daily_ctx:
        align = "当日波动已超 3%，日线背景不再作对冲"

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

    # 结构语言
    reason_parts.append(f"{tf_label}结构处于{structure['trend']}，{structure['event']}——{structure['detail']}")
    if daily_ctx:
        reason_parts.append(f"大级别（日线）{daily_ctx.get('trend', '—')}" + (f"，{align}" if align else ""))
    if premium:
        reason_parts.append(f"当前位于{premium['zone']}(区间{premium['pos']}%)，均衡位{premium['equilibrium']:g}")
    if day_txt:
        reason_parts.append(day_txt)
    if reaction["signals"]:
        reason_parts.append(f"价格行为：{reaction['at']}，" + "、".join(reaction["signals"]) + f" → {reaction['verdict']}")
    else:
        reason_parts.append(f"价格在{reaction['at']}，缺少明确的价格行为信号")

    # 关键点位
    sup = supports[0]["center"] if supports else None
    res = resistances[0]["center"] if resistances else None
    bsl = liquidity["bsl"][0]["price"] if liquidity["bsl"] else None
    ssl = liquidity["ssl"][0]["price"] if liquidity["ssl"] else None

    # ★ 当日高低是盘中已验证的真实价位，比聚类区间更近。
    #   只在"比区间锚点更贴近现价"时纳入，避免 duplicates 或价格倒挂。
    dh = _num(day_high, 0) or None
    dl = _num(day_low, 0) or None
    # 上方候选：当日高点若低于最近压力，则是更近的第一目标
    up_anchor = dh if (dh and dh > price and (not res or dh < res)) else None
    # 下方候选：当日低点若高于最近支撑，则是更近的第一目标
    down_anchor = dl if (dl and dl < price and (not sup or dl > sup)) else None

    if stance.startswith("偏多"):
        trigger = f"守住 {sup:g} 支撑、或其上方企稳为多单触发" if sup else "等待回踩支撑企稳"
        invalidation = f"{tf_label}有效跌破 {sup:g}（或 {ssl:g} 卖侧流动性被扫）则研判失效" if sup else "跌破近期前低则失效"
        # 目标按"由近及远"排，否则会写成"上看 2556 压力，再到 2493 流动性"这种反序
        ups = _uniq_near(sorted({round(x, 4) for x in (up_anchor, res, bsl) if x}))
        target = ("上看 " + "，再到 ".join(f"{x:g}" for x in ups)) if ups else "上方空间看前高流动性"
        if up_anchor and (not res or up_anchor < res):
            reason_parts.append(f"当日高点 {up_anchor:g} 是更近的反抽目标，先看此处能否收复")
    elif stance.startswith("偏空"):
        trigger = f"受压于 {res:g} 阻力、或其下方承压为空单触发" if res else "等待反抽压力受压"
        invalidation = f"{tf_label}站上 {res:g}（或 {bsl:g} 买侧流动性被扫）则研判失效" if res else "站上近期前高则失效"
        downs = _uniq_near(sorted({round(x, 4) for x in (down_anchor, sup, ssl) if x}, reverse=True))
        target = ("下看 " + "，再到 ".join(f"{x:g}" for x in downs)) if downs else "下方看前低流动性"
        if down_anchor and (not sup or down_anchor > sup):
            reason_parts.append(f"当日低点 {down_anchor:g} 是更近的下探锚点，先看此处能否守住")
    else:
        trigger = f"在 {sup:g}—{res:g} 区间内高抛低吸，等 BOS 定方向" if sup and res else "等待结构突破(BOS)给出方向"
        invalidation = "区间边界被有效突破则转为趋势思路"
        target = f"上有 {res:g} 压力、下有 {sup:g} 支撑" if sup and res else "关注前高前低"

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
        "reasoning": "；".join(reason_parts),
        "trigger": trigger, "invalidation": invalidation, "target": target,
        "day_high": dh, "day_low": dl,
        "score": score,
    }


# ---------- 主分析 ----------
def analyze_symbol(sym, quote, kline, tf=240, daily_ctx=None):
    """分析单个标的，返回完整研判 dict。

    tf:        本次分析所用 K 线周期（240=日线，15/60=分钟级）
    daily_ctx: 大级别（日线）结构背景，仅用于顺势/逆势修正
    """
    key = sym["key"]
    name = sym.get("name", key)
    price = _num(quote.get("price"))
    pct = _num(quote.get("pct"))
    tf_label = TF_LABEL.get(tf, "日线")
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

    if tf < 240:
        bars = kline[-INTRADAY_CFG.get("bars", 120):]
    else:
        bars = kline[-CFG.get("kline_bars", 40):]

    swing_h, swing_l = find_swings(bars, order=CFG.get("swing_order", 2))

    # 盘中周期用更窄的聚类容差：分钟级波动区间天然比日线小
    tol = CFG.get("zone_tolerance_pct", 0.5)
    if tf < 240:
        tol = INTRADAY_CFG.get("zone_tolerance_pct", tol)

    supports = cluster_zones([p for p in swing_l], tol, price, "support")
    resistances = cluster_zones([p for p in swing_h], tol, price, "resistance")
    liquidity = detect_liquidity(bars, swing_h, swing_l, price)
    structure = detect_structure(bars, swing_h, swing_l, price)
    fvg = detect_fvg(bars)
    premium = premium_discount(bars, price)
    reaction = analyze_reaction(bars, supports, resistances, price, tf=tf)
    view = build_view(name, price, pct, structure, premium, reaction,
                      supports, resistances, liquidity,
                      tf_label=tf_label, daily_ctx=daily_ctx,
                      day_high=quote.get("high"), day_low=quote.get("low"))

    base.update({
        "data_level": "intraday" if tf < 240 else "daily",
        "day_high": _num(quote.get("high"), 0) or None,
        "day_low": _num(quote.get("low"), 0) or None,
        "zones": {"supports": supports, "resistances": resistances},
        "liquidity": liquidity, "structure": structure, "fvg": fvg,
        "premium": premium, "reaction": reaction, "view": view,
    })
    return base


def daily_context(daily_bars, price):
    """用日线算一个轻量背景（只要趋势与结构事件），供盘中研判做顺势修正。"""
    if len(daily_bars) < 12:
        return None
    bars = daily_bars[-CFG.get("kline_bars", 40):]
    sh, sl = find_swings(bars, order=CFG.get("swing_order", 2))
    st = detect_structure(bars, sh, sl, price)
    return {"trend": st["trend"], "event": st["event"]}


def analyze_limited(sym, quote):
    """美股：无日K，用52周区间 + 当日高低做粗略研判，明确标注受限。"""
    key = sym["key"]
    name = sym.get("name", key)
    price = _num(quote.get("price"))
    pct = _num(quote.get("pct"))
    high, low = _num(quote.get("high")), _num(quote.get("low"))
    w52h, w52l = _num(quote.get("week52_h")), _num(quote.get("week52_l"))
    pos52 = _num(quote.get("week52_pos"), 50)

    if pos52 >= 80:
        stance, zone = "偏多(高位)", "52周高位区，追多性价比低，注意 BSL 上方流动性"
    elif pos52 <= 20:
        stance, zone = "偏空(低位)", "52周低位区，可能有 SSL 流动性，等待下扫后企稳信号"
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
        "liquidity": {
            "bsl": [{"price": w52h, "type": "52周高", "touches": 1}] if w52h else [],
            "ssl": [{"price": w52l, "type": "52周低", "touches": 1}] if w52l else [],
        },
        "structure": {"trend": "数据受限", "event": "无日K，无法判定BOS/CHoCH",
                      "detail": "美股K线接口不可用，仅用52周区间+当日高低做粗略定位"},
        "fvg": [], "premium": None,
        "reaction": {"at": "52周区间定位(非精确支撑压力)", "zone": None,
                     "signals": [f"52周位置{pos52}%", pa], "verdict": "数据受限"},
        "view": {
            "stance": stance, "confidence": "低",
            "headline": f"{name} {stance}（美股数据受限）",
            "reasoning": f"52周位置{pos52}%——{zone}；{pa}。因美股无可用日K，ICT结构/FVG/精确支撑压力暂无法计算，研判仅供参考",
            "trigger": "需接入美股日K数据源后才能给出精确点位",
            "invalidation": "—", "target": f"52周区间 {w52l:g} — {w52h:g}" if w52h and w52l else "—",
            "score": 0,
        },
        "asof": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def build_view_all(a_quotes, us_quotes, fetch_kline_fn, fetch_quotes_fn=None,
                   fetch_intraday_fn=None, intra_tf=None):
    """
    构建全部标的技术研判。返回 {key: analysis}。

    多周期策略（盘中准实时的关键）：
      · A股：优先用分钟级 K（默认 15 分钟）算结构/支撑压力/价格行为，
              日线只作为大级别背景做顺势修正 → 点位可当天用。
      · 美股：新浪/腾讯均无分钟K，保留日线（data_level=daily），拿不到则降级 limited。
    ★A股研判不依赖"是否交易日"——非交易日也会拉最新行情+日K生成研判，
    否则周五收盘后到周一开盘前，用户打开页面看不到任何支撑/压力研判。
    """
    tf = intra_tf or INTRADAY_CFG.get("tf", 15)
    use_intra = bool(fetch_intraday_fn) and INTRADAY_CFG.get("enabled", True)
    out = {}

    for sym in RULES.get("symbols", []):
        key = sym["key"]
        q = a_quotes.get(key)
        # 非交易日 a_quotes 可能为空 -> 主动拉最新行情兜底
        if not q and fetch_quotes_fn:
            try:
                q = (fetch_quotes_fn() or {}).get(key)
            except Exception:
                q = None
        if not q:
            continue
        try:
            daily = fetch_kline_fn(key) or []
            intra = fetch_intraday_fn(key) if use_intra else []
            price = _num(q.get("price"))
            if intra and len(intra) >= 20:
                ctx = daily_context(daily, price)
                out[key] = analyze_symbol(sym, q, intra, tf=tf, daily_ctx=ctx)
            else:
                # 分钟K拿不到（开盘前/接口异常）→ 退回日线，不降低可用性
                out[key] = analyze_symbol(sym, q, daily, tf=240)
        except Exception as e:
            print(f"  [ICT/PA] {sym['name']} 失败: {type(e).__name__} {str(e)[:50]}")

    for sym in RULES.get("us_symbols", []):
        key = sym["key"]
        q = us_quotes.get(key)
        if not q:
            continue
        try:
            kline = fetch_us_kline_cached(key)   # 腾讯日K -> 走完整 ICT/PA 分析
            if kline:
                out[key] = analyze_symbol(sym, q, kline)
                continue
        except Exception as e:
            print(f"  [ICT/PA] 美股日K研判 {sym['name']} 失败: {type(e).__name__} {str(e)[:50]}")
        out[key] = analyze_limited(sym, q)   # 拉不到才降级
    return out


if __name__ == "__main__":
    import technical
    a = technical.fetch_quotes()
    us = technical.fetch_us_quotes()
    views = build_view_all(a, us, lambda k: technical.fetch_kline(k))
    for key, v in views.items():
        view = v["view"]
        print(f"\n{'='*60}")
        print(f"{v['name']}  现价{v['price']:g} ({v['pct']:+.2f}%)  [{v['data_level']}]")
        print(f"  研判: {view['stance']} · {view['headline']}")
        print(f"  理由: {view['reasoning']}")
        print(f"  触发: {view['trigger']}")
        print(f"  失效: {view['invalidation']}")
        if v.get("zones"):
            sup = v["zones"]["supports"]
            res = v["zones"]["resistances"]
            print(f"  支撑区: {[(z['low'],z['high']) for z in sup]}")
            print(f"  压力区: {[(z['low'],z['high']) for z in res]}")
