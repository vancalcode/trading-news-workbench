#!/usr/bin/env python3
"""
板块位置研判模块（盘后确认 → 次日执行）

对资金流看板的每个行业，用**成分股等权合成的行业日 K**判断"当前位置能不能追、
要不要减仓"。合成口径与涨跌幅一致（成分股逐日收益率等权），与东财行业板块
涨跌幅对标误差 0.024pp，行业覆盖 100%，且完全本地计算、零网络依赖。

数据源：
  - 行业成分 = sector["_members"]（来自 fund_flow 的申万映射，sw_l1 一级行业）
  - 合成日 K = 本地 stock_daily 的 qfq_close，成分股逐日收益率等权累成净值曲线
  - 资金面：复用 fund_flow.json 每板块的 today_main / d3 / d5 / trend / change

研判维度（通俗口径，不暴露原始字段）：
  1. 位置分位：现价在近 N 根 K 的高低区间中所处位置（0=最低，100=最高）
  2. EMA 结构：EMA20 / EMA50 / EMA60 数值 + 现价相对位置（多头/空头/纠缠）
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
  detail   展开详情：ema 明细 / 支撑压力 / 条件式操作建议 playbook

铁律：只用收盘后已定稿的 K 线，信号次日开盘执行；不依赖盘中时点优势。
不构成投资建议，不承诺收益。
"""
import os

BASE = os.path.dirname(os.path.abspath(__file__))

# 窗口参数：合成日 K 一根 = 1 个交易日；分位窗口取 20 根 ≈ 1 个月
CFG = {
    "pos_window_1d": 20,
    "ema_fast": 20,      # 短线均线
    "ema_mid": 50,       # 中期均线
    "ema_slow": 60,      # 长期均线
    "rsi_period": 14,
    "mom_bars": 5,
    "vol_window": 20,
    "min_bars": 62,      # 需 >=60 根才能算 EMA60，留 2 根余量
    "kline_days": 120,   # 合成日 K 取最近 N 个交易日（覆盖 EMA60 + 分位窗口）
}
HISTORY_DB = "/Users/yans67/Documents/小盘量化/data/a_share_history.sqlite3"
EMA_LABEL = {"e20": "EMA20", "e50": "EMA50", "e60": "EMA60"}


_KLINE_CACHE = {}  # {(frozenset(codes), days): bars} 避免 31 个行业重复读库


def build_sector_daily(members, days=None):
    """用成分股等权收益率合成行业日 K（本地 stock_daily，零网络）。

    口径与涨跌幅一致：每日取成分股 qfq_close 相对前一日的收益率，等权平均得到
    行业当日收益率，再累成净值曲线（起点 100）。开高低用成分股 qfq_open/high/low
    相对前收的等权收益累成，量能用成分股 volume 加总（衡量板块活跃度）。

    返回按日期升序的 bars：[{day, open, high, low, close, volume}, ...]
    """
    days = days or CFG["kline_days"]
    # members 的 key 是带前缀 symbol（sh600036），stock_daily 存纯 6 位 code
    codes = sorted(k[2:] for k in (members or {}) if k and k[:2] in ("sh", "sz", "bj") and len(k) == 8)
    if not codes:
        return []
    key = (tuple(codes), days)
    if key in _KLINE_CACHE:
        return _KLINE_CACHE[key]

    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{HISTORY_DB}?mode=ro", uri=True)
        ph = ",".join("?" * len(codes))
        rows = conn.execute(
            f"SELECT code,trade_date,qfq_open,qfq_high,qfq_low,qfq_close,volume "
            f"FROM stock_daily WHERE code IN ({ph}) "
            f"AND trade_date >= date((SELECT MAX(trade_date) FROM stock_daily), '-{days * 2} day') "
            f"ORDER BY trade_date,code", codes
        ).fetchall()
        conn.close()
    except Exception:
        return []

    from collections import defaultdict
    byday = defaultdict(list)
    for code, d, o, h, l, c, v in rows:
        if c and c > 0:
            byday[d].append((code, o, h, l, c, v or 0))
    dates = sorted(byday)
    if len(dates) < 2:
        return []

    bars = []
    nav = 100.0
    prev = {c: (cl, o, h, l) for c, o, h, l, cl, v in byday[dates[0]]}
    for d in dates[1:]:
        today = {c: (cl, o, h, l, v) for c, o, h, l, cl, v in byday[d]}
        common = [c for c in today if c in prev and prev[c][0] > 0]
        if not common:
            continue
        rets = [today[c][0] / prev[c][0] - 1 for c in common]
        r = sum(rets) / len(rets)
        nav *= (1 + r)
        # 开高低：用成分股开/高/低相对前收的等权收益，累到前收净值上
        prev_nav = nav / (1 + r)
        o_r = sum(today[c][1] / prev[c][0] - 1 for c in common if today[c][1]) / len(common)
        h_r = sum(today[c][2] / prev[c][0] - 1 for c in common if today[c][2]) / len(common)
        l_r = sum(today[c][3] / prev[c][0] - 1 for c in common if today[c][3]) / len(common)
        vol = sum(today[c][4] for c in common)
        bars.append({
            "day": d,
            "open": round(prev_nav * (1 + o_r), 4),
            "high": round(prev_nav * (1 + h_r), 4),
            "low": round(prev_nav * (1 + l_r), 4),
            "close": round(nav, 4),
            "volume": vol,
        })
        prev = {c: (today[c][0], today[c][1], today[c][2], today[c][3]) for c in common}

    bars = bars[-CFG["kline_days"]:]
    _KLINE_CACHE[key] = bars
    return bars


def _ema(vals, period):
    if len(vals) < period:
        return None
    k = 2.0 / (period + 1)
    e = sum(vals[:period]) / period
    for v in vals[period:]:
        e = v * k + e * (1 - k)
    return e


def _ema_series(vals, period):
    """返回与 vals 等长的 EMA 序列，前 period-1 项为 None（供前端画均线）。"""
    out = [None] * len(vals)
    if len(vals) < period:
        return out
    k = 2.0 / (period + 1)
    e = sum(vals[:period]) / period
    out[period - 1] = e
    for i, v in enumerate(vals[period:], start=period):
        e = v * k + e * (1 - k)
        out[i] = e
    return out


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


def _emas(closes):
    return {
        "e20": _ema(closes, CFG["ema_fast"]),
        "e50": _ema(closes, CFG["ema_mid"]),
        "e60": _ema(closes, CFG["ema_slow"]),
    }


def _ma_align(closes, emas):
    e20, e50, e60 = emas["e20"], emas["e50"], emas["e60"]
    last = closes[-1]
    if None in (e20, e50, e60):
        return "纠缠"
    if e20 > e50 > e60 and last >= e20:
        return "多头"
    if e20 < e50 < e60 and last <= e20:
        return "空头"
    return "纠缠"


def _ema_lines(emas, last):
    """每条 EMA 的数值 + 现价相对位置/偏离，供展开详情与理由复用。"""
    out = []
    for k in ("e20", "e50", "e60"):
        v = emas.get(k)
        if v is None:
            continue
        dev = (last / v - 1) * 100
        out.append({"key": k, "label": EMA_LABEL[k], "val": round(v, 4),
                    "rel": "上方" if last >= v else "下方", "dev": round(dev, 2)})
    return out


def _support_resist(emas, last, hi, lo):
    """EMA 作动态支撑/压力：现价下方最近的一条=支撑，上方最近的一条=压力。"""
    below = [(k, v) for k, v in emas.items() if v and v < last]
    above = [(k, v) for k, v in emas.items() if v and v > last]
    sup = max(below, key=lambda x: x[1]) if below else None
    res = min(above, key=lambda x: x[1]) if above else None
    return (
        {"label": EMA_LABEL[sup[0]], "val": round(sup[1], 4)} if sup else {"label": "区间低点", "val": round(lo, 4)},
        {"label": EMA_LABEL[res[0]], "val": round(res[1], 4)} if res else {"label": "区间高点", "val": round(hi, 4)},
    )


def _playbook(action, sup, res, emas, ma_align):
    """条件式操作建议：若…则…否则…。只用已收盘数据，次日执行。"""
    s = f"{sup['label']} {sup['val']:.3f}" if sup else "关键支撑"
    r = f"{res['label']} {res['val']:.3f}" if res else "关键压力"
    e50 = f"EMA50 {emas['e50']:.3f}" if emas.get("e50") else "中期均线"
    e20 = f"EMA20 {emas['e20']:.3f}" if emas.get("e20") else "短线均线"
    if action == "可低吸":
        return [
            f"若次日回踩 {s} 不破、且主力资金延续净流入 → 可低吸，先小仓试探",
            f"若直接高开冲高 → 不追，等回踩 {e20} 企稳再看",
            f"若跌破 {e50} → 逻辑失效，放弃或减仓",
        ]
    if action == "不追高·等回踩":
        return [
            f"现价已近区间上沿，若回踩 {e20} 企稳 → 再评估低吸",
            f"若继续冲高但量能萎缩 → 量价背离，规避追高",
            f"若放量突破 {r} → 不追当日，等次日站稳确认",
        ]
    if action == "减仓警惕":
        return [
            f"若次日跌破 {e20} → 减仓/止盈，落袋为安",
            f"若守住 {e20} 且主力资金回流 → 持有观察，不新增",
            f"若反弹至 {e50} 附近滞涨 → 优先减仓",
        ]
    if action == "规避":
        return [
            f"均线{ma_align}，站上 {e20} 之前不参与",
            f"若连续两根日 K 站稳 {e50} 且资金转正 → 才重新评估",
            "持仓者反弹至短线均线附近 → 降低仓位，不恋战",
        ]
    return [
        "方向未明，等待均线由纠缠转多头 + 资金转正",
        f"若站上 {e20} 且回踩不破 → 列入关注",
        "若跌破区间低点 → 转为规避",
    ]


def _judge(sector, tech):
    """把技术位置 + 资金面合成为方向/动作/依据/详情。"""
    pos = tech["pos_pct"]
    align = tech["ma_align"]
    rsi = tech["rsi"]
    mom = tech["mom"]
    vol = tech["vol_ratio"]
    emas = tech["emas"]
    last = tech["last"]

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
        reasons.append("EMA20/50/60 多头排列，趋势向上")
    elif align == "空头":
        reasons.append("EMA20/50/60 空头排列，趋势向下")
    else:
        reasons.append("EMA20/50/60 纠缠，方向未明")
    for ln in tech["ema_lines"]:
        reasons.append(f"现价在 {ln['label']}({ln['val']:.3f}) {ln['rel']} {ln['dev']:+.1f}%")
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

    sup, res = tech["support"], tech["resistance"]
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
        "detail": {
            "price": round(last, 4),
            "ema": tech["ema_lines"],
            "support": sup,
            "resistance": res,
            "range": {"high": round(tech["hi"], 4), "low": round(tech["lo"], 4)},
            "playbook": _playbook(action, sup, res, emas, align),
            "chart": tech.get("chart"),
        },
    }


def analyze_sector(key, sector):
    """单行业研判：用成分股等权合成的行业日 K（本地，零网络）。"""
    tf = "合成日K"
    bars = build_sector_daily(sector.get("_members") or {})

    if len(bars) < CFG["min_bars"]:
        return {"stance": "中性", "action": "数据不足", "pos_pct": None,
                "ma_align": "—", "rsi": None, "mom": None, "vol_ratio": None,
                "tf_used": tf, "asof": str(bars[-1].get("day") or "") if bars else "",
                "reasons": ["合成日 K 数据不足，无法研判"],
                "detail": {"playbook": ["数据不足，暂无操作建议"]}}

    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    vols = [float(b.get("volume") or 0) for b in bars]
    win = CFG["pos_window_1d"]
    last = closes[-1]
    hi, lo = max(highs[-win:]), min(lows[-win:])
    mom_bars = CFG["mom_bars"]
    mom = (last / closes[-1 - mom_bars] - 1) * 100 if len(closes) > mom_bars else 0.0
    vol_win = CFG["vol_window"]
    avg_vol = sum(vols[-vol_win:]) / min(len(vols), vol_win) if vols else 0
    vol_ratio = (vols[-1] / avg_vol) if avg_vol > 0 else 1.0

    emas = _emas(closes)
    sup, res = _support_resist(emas, last, hi, lo)
    # 图表数据：最近 60 根合成日 K + 三条 EMA 序列（供前端 LightweightCharts 绘制）
    chart_n = 60
    cb = bars[-chart_n:]
    cc = closes[-chart_n:]
    chart = {
        "bars": [{"d": b["day"], "o": round(b["open"], 4), "h": round(b["high"], 4),
                  "l": round(b["low"], 4), "c": round(b["close"], 4)} for b in cb],
        "ema": {
            "e20": [round(v, 4) if v is not None else None for v in _ema_series(closes, CFG["ema_fast"])][-chart_n:],
            "e50": [round(v, 4) if v is not None else None for v in _ema_series(closes, CFG["ema_mid"])][-chart_n:],
            "e60": [round(v, 4) if v is not None else None for v in _ema_series(closes, CFG["ema_slow"])][-chart_n:],
        },
        "support": sup, "resistance": res,
    }
    tech = {
        "chart": chart,
        "pos_pct": _position_pct(highs, lows, last, win),
        "ma_align": _ma_align(closes, emas),
        "rsi": _rsi(closes, CFG["rsi_period"]),
        "mom": mom,
        "vol_ratio": vol_ratio,
        "tf": tf,
        "asof": str(bars[-1].get("day") or ""),
        "emas": emas,
        "ema_lines": _ema_lines(emas, last),
        "support": sup,
        "resistance": res,
        "last": last,
        "hi": hi,
        "lo": lo,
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
                             "reasons": [f"{type(e).__name__}"],
                             "detail": {"playbook": ["研判失败，暂无操作建议"]}}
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
        print("   [操作]")
        for x in p.get("detail", {}).get("playbook", []):
            print("     *", x)
