#!/usr/bin/env python3
"""
板块位置研判模块（盘后确认 → 次日执行）

对资金流看板的每个板块，用其代理 ETF 的 60 分钟 K 线判断"当前位置能不能追、
要不要减仓"；60 分钟 K 线缺失或不足时自动降级用日 K，并在结果里标注实际周期。

数据源：
  - 板块代理 = monitor_rules.json 里 sectors[].key（ETF 代码，如 sh512800）
  - 60 分钟 / 日 K：新浪（technical.fetch_intraday_cached / fetch_kline_cached）
  - 资金面：复用 fund_flow.json 每板块的 today_main / d3 / d5 / trend / change

研判维度（通俗口径，不暴露原始字段）：
  1. 位置分位：现价在近 N 根 K 的高低区间中所处位置（0=最低，100=最高）
  2. 均线结构：短/中/长三条均线的多头 / 空头 / 纠缠排列
  3. 强弱指标 RSI：>70 偏超买，<30 偏超卖
  4. 近段动能：最近 5 根 K 的累计涨跌
  5. 量能：最后一根成交量 / 近 20 根均量

输出每板块 position 字段：
  stance   方向：偏多 / 中性 / 偏空
  action   动作：可低吸 / 不追高·等回踩 / 减仓警惕 / 观望 / 规避
  pos_pct  位置分位 0-100
  ma_align 均线结构：多头 / 空头 / 纠缠
  rsi      强弱指标
  mom      近段动能 %
  vol_ratio 量能比
  tf_used  实际使用周期：60m / 1D
  asof     数据时间
  reasons  通俗依据列表

铁律：只用收盘后已定稿的 K 线，信号次日开盘执行；不依赖盘中时点优势。
"""
import os

BASE = os.path.dirname(os.path.abspath(__file__))

# 窗口参数：60 分钟 K 一根 = 1 小时，约 4 根/日；分位窗口取 60 根 ≈ 15 个交易日
CFG = {
    "pos_window_60m": 60,
    "pos_window_1d": 20,
    "ema_short": 5,
    "ema_mid": 20,
    "ema_long": 60,
    "rsi_period": 14,
    "mom_bars": 5,
    "vol_window": 20,
    "min_bars_60m": 30,   # 60 分钟少于此根数视为缺失，降级日 K
    "min_bars_1d": 25,
}


def _ema(vals, period):
    if len(vals) < period:
        return None
    k = 2.0 / (period + 1)
    e = sum(vals[:period]) / period
    for v in vals[period:]:
        e = v * k + e * (1 - k)
    return e


def _rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
    if al <= 0:
        return 100.0
    rs = ag / al
    return 100 - 100 / (1 + rs)


def _position_pct(highs, lows, last, window):
    seg_h = highs[-window:]
    seg_l = lows[-window:]
    hi, lo = max(seg_h), min(seg_l)
    if hi <= lo:
        return 50.0
    return round((last - lo) / (hi - lo) * 100, 1)


def _ma_align(closes):
    e5 = _ema(closes, CFG["ema_short"])
    e20 = _ema(closes, CFG["ema_mid"])
    e60 = _ema(closes, CFG["ema_long"])
    if e5 is None or e20 is None:
        return "纠缠", None
    last = closes[-1]
    if e60 is not None and e5 > e20 > e60 and last >= e5:
        return "多头", e5
    if e60 is not None and e5 < e20 < e60 and last <= e5:
        return "空头", e5
    return "纠缠", e5


def _judge(sector, tech):
    """把技术位置 + 资金面合成为方向/动作/依据。"""
    pos = tech["pos_pct"]
    align = tech["ma_align"]
    rsi = tech["rsi"]
    mom = tech["mom"]
    vol = tech["vol_ratio"]

    main = float(sector.get("today_main") or 0)
    trend = sector.get("trend") or ""
    change = float(sector.get("change") or 0)
    money_in = main > 0 and ("增强" in trend)
    money_out = main < 0 or ("减弱" in trend)

    reasons = []
    # 位置
    if pos >= 80:
        reasons.append(f"位置偏高（近段分位 {pos:.0f}，接近区间上沿）")
    elif pos <= 25:
        reasons.append(f"位置偏低（近段分位 {pos:.0f}，靠近区间下沿）")
    else:
        reasons.append(f"位置居中（近段分位 {pos:.0f}）")
    # 均线
    if align == "多头":
        reasons.append("短中长期均线多头排列，趋势向上")
    elif align == "空头":
        reasons.append("均线空头排列，趋势向下")
    else:
        reasons.append("均线纠缠，方向未明")
    # RSI
    if rsi is not None:
        if rsi >= 70:
            reasons.append(f"强弱指标 {rsi:.0f} 偏超买，追高性价比低")
        elif rsi <= 30:
            reasons.append(f"强弱指标 {rsi:.0f} 偏超卖，杀跌空间有限")
        else:
            reasons.append(f"强弱指标 {rsi:.0f} 中性")
    # 动能 + 量能
    reasons.append(f"近段动能 {mom:+.1f}%（量能比 {vol:.1f}）")
    # 资金：方向文案必须与净额正负一致，趋势单独描述，避免"流出+47亿"这类自相矛盾
    if main > 0:
        flow_desc = f"主力净流入 {main:.2f}亿"
    elif main < 0:
        flow_desc = f"主力净流出 {abs(main):.2f}亿"
    else:
        flow_desc = "主力资金基本持平"
    reasons.append(f"{flow_desc}，趋势{trend}" if trend else flow_desc)

    # 合成：短线做低吸/反包/中军，不打板；信号次日执行
    if align == "空头" and money_out:
        stance, action = "偏空", "规避"
    elif money_out and pos >= 70:
        stance, action = "偏空", "减仓警惕"
    elif (rsi is not None and rsi >= 70) or pos >= 85:
        stance, action = "中性", "不追高·等回踩"
    elif money_in and align == "多头" and pos <= 75 and (rsi is None or rsi < 70):
        stance, action = "偏多", "可低吸"
    elif align == "多头" and pos <= 60:
        stance, action = "偏多", "可低吸"
    else:
        stance, action = "中性", "观望"

    return {
        "stance": stance,
        "action": action,
        "pos_pct": round(pos, 1),
        "ma_align": align,
        "rsi": round(rsi, 1) if rsi is not None else None,
        "mom": round(mom, 2),
        "vol_ratio": round(vol, 2),
        "tf_used": tech["tf"],
        "asof": tech["asof"],
        "reasons": reasons,
    }


def analyze_sector(key, sector):
    """单板块研判：优先 60 分钟，缺失降级日 K。"""
    import technical
    bars, tf = [], "60m"
    try:
        bars = technical.fetch_intraday_cached(key, 60, datalen=80) or []
    except Exception:
        bars = []
    if len(bars) < CFG["min_bars_60m"]:
        try:
            bars = technical.fetch_kline_cached(key, datalen=80) or []
        except Exception:
            bars = []
        tf = "1D"

    if len(bars) < CFG["min_bars_1d"]:
        return {"stance": "中性", "action": "数据不足", "pos_pct": None,
                "ma_align": "—", "rsi": None, "mom": None, "vol_ratio": None,
                "tf_used": tf, "asof": "", "reasons": ["K 线数据不足，无法研判"]}

    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    vols = [float(b.get("volume") or 0) for b in bars]
    win = CFG["pos_window_60m"] if tf == "60m" else CFG["pos_window_1d"]

    last = closes[-1]
    mom_bars = CFG["mom_bars"]
    mom = (last / closes[-1 - mom_bars] - 1) * 100 if len(closes) > mom_bars else 0.0
    vol_win = CFG["vol_window"]
    avg_vol = sum(vols[-vol_win:]) / min(len(vols), vol_win) if vols else 0
    vol_ratio = (vols[-1] / avg_vol) if avg_vol > 0 else 1.0

    tech = {
        "pos_pct": _position_pct(highs, lows, last, win),
        "ma_align": _ma_align(closes)[0],
        "rsi": _rsi(closes, CFG["rsi_period"]),
        "mom": mom,
        "vol_ratio": vol_ratio,
        "tf": tf,
        "asof": str(bars[-1].get("day") or ""),
    }
    return _judge(sector, tech)


def build_positions(sectors):
    """给 fund_flow 的 sectors 原地加 position 字段。"""
    for s in sectors:
        key = s.get("key")
        if not key:
            continue
        try:
            s["position"] = analyze_sector(key, s)
        except Exception as e:
            s["position"] = {"stance": "中性", "action": "研判失败",
                             "reasons": [f"{type(e).__name__}"]}
        p = s["position"]
        print(f"  [位置] {s['name']:<8} {p['stance']:<3} {p['action']:<10} "
              f"分位{p.get('pos_pct')} {p.get('tf_used')}")
    return sectors


if __name__ == "__main__":
    import json
    with open(os.path.join(BASE, "fund_flow.json"), encoding="utf-8") as f:
        d = json.load(f)
    build_positions(d["sectors"])
    for s in d["sectors"]:
        p = s["position"]
        print(f"\n{s['name']} [{p['stance']}/{p['action']}] {p['tf_used']} {p['asof']}")
        for r in p["reasons"]:
            print("   -", r)
