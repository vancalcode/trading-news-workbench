#!/usr/bin/env python3
"""
持仓动作建议 —— 把技术面研判翻译成「持仓者该干什么」

输入：watchlist_view.analyze_one 产出的单只 view + 持仓记录（成本/股数/方向）+ 总资金
输出：6 档动作之一 + 一句话结论 + 为什么 + 关键价位 + 盈亏/仓位

动作档位（优先级从高到低）：
  stop   止损/清仓   跌破失效位，持有理由不成立
  panic  恐慌警惕     放量急跌（当日跌幅大 + 量比高），别追杀别补仓
  trim   减仓/止盈   到目标了 / 跌破 15 分 EMA10 或 60 分 MA20 转弱 / 研判转空
  add    可加仓       偏多 + 回踩支撑附近没破
  t      可做T        震荡区间里冲到上沿(高抛)或回落到下沿(低吸)，振幅要够
  hold   继续持有     无以上情况
  observe 暂停判断     报价/样本质量不足、低流动性，或个股加仓与大盘风险信号冲突
  relief  风险解除     仅用于推送：风险档回落时替代「继续持有」，不单独推持有
"""
import os
import json
from datetime import datetime

import markets

BASE = os.path.dirname(os.path.abspath(__file__))

ACTION_LABEL = {
    "stop": "止损/清仓",
    "panic": "恐慌警惕",
    "trim": "减仓/止盈",
    "add": "可加仓",
    "t": "可做T",
    "hold": "继续持有",
    "relief": "风险解除",   # 仅用于推送：风险档回落时不推「继续持有」
    "observe": "暂停判断",
}
ACTION_TONE = {
    "stop": "info",       # A股习惯：风险/下跌用绿
    "panic": "info",
    "trim": "info",
    "add": "warning",     # 机会/上涨用红
    "t": "warning",
    "hold": "comment",
    "relief": "comment",
    "observe": "comment",
}
# 数字越小越紧急；状态机只允许「更紧急」立即切换，降级要连续确认 + 满足驻留时间
ACTION_RANK = {"stop": 0, "panic": 1, "trim": 2, "add": 3, "t": 4, "hold": 5,
               "relief": 5, "observe": 6}
RISK_ACTIONS = ("stop", "panic", "trim")


def _num(x):
    try:
        if x is None or x == "":
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def _p(x):
    """价格显示：按量级取 2~3 位小数，去掉多余的 0。"""
    x = _num(x)
    if x is None:
        return "—"
    s = f"{x:.3f}" if abs(x) < 10 else f"{x:.2f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _cfg():
    try:
        with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
            return (json.load(f).get("position_advice") or {})
    except Exception:
        return {}


def _stable(prev_levels, key, val, tol):
    """关键位滞回：新旧值差异在容差内时沿用上一轮的值，防止止损线自己跑。"""
    prev = _num((prev_levels or {}).get(key))
    if prev is not None and val is not None and abs(val - prev) <= max(abs(prev), 1e-9) * tol:
        return prev
    return val


def _market_filter():
    """只读取盘中有效的A股大盘信号；收盘或数据不完整时不参与持仓动作。"""
    try:
        with open(os.path.join(BASE, "market_pulse.json"), encoding="utf-8") as f:
            data = json.load(f)
        with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
            rules = json.load(f)
        signal = data.get("signal") or {}
        updated_at = datetime.strptime(data.get("updated_at", ""), "%Y-%m-%d %H:%M:%S")
        max_age = int((rules.get("market_pulse") or {}).get("interval_seconds", 180)) * 2 + 30
        if (data.get("stale") or not signal.get("actionable")
                or (datetime.now() - updated_at).total_seconds() > max_age):
            return None
        return signal
    except Exception:
        return None


def advise(v, holding=None, capital=0, events=None, state=None):
    """对单只持仓给出动作建议；v 为 analyze_one 的结果。

    state 可选，来自预警引擎的持久化状态：{"action": 上一档动作,
    "stable_levels": 上一轮关键位}。传入后启用滞回与关键位平滑，
    避免价格贴着滚动阈值抖动时动作来回翻。页面展示不传 state，仍给出当下原始结论。
    """
    c = _cfg()
    state = state or {}
    prev_action = state.get("action")
    prev_levels = state.get("stable_levels") or {}
    holding = holding or {}
    vw = v.get("view") or {}
    lv = v.get("levels") or {}
    zones = v.get("zones") or {}
    ma = v.get("ma") or {}
    m = v.get("metrics") or {}
    rp = v.get("range_pos") or {}
    st = v.get("structure") or {}

    price = _num(v.get("price")) or 0
    pct = _num(v.get("pct")) or 0
    amplitude = _num(v.get("amplitude")) or 0
    stance = vw.get("stance") or "中性"
    score = _num(vw.get("score")) or 0
    trend = st.get("trend") or ""
    pos = _num(rp.get("pos"))
    vr15 = _num(v.get("vol_ratio_15m"))
    vr = _num(m.get("vol_ratio"))
    vr_max = max([x for x in (vr15, vr) if x is not None], default=None)
    cost = _num(holding.get("cost")) or 0
    short = holding.get("side") == "short"
    market_id = v.get("market_id") or markets.market_id_of(v.get("key")) or ""

    tol = float(c.get("stable_level_tolerance_pct", 0.4)) / 100
    hyst = float(c.get("hysteresis_pct", 0.5)) / 100
    if prev_action in RISK_ACTIONS:
        hyst *= 0.5   # 已在风险档时更容易维持，降级需要更深的价格确认

    inv = _stable(prev_levels, "invalidation", _num(lv.get("invalidation")), tol)
    tgts = lv.get("targets") or []
    tgt = _stable(prev_levels, "target", _num(tgts[0]) if tgts else None, tol)
    sup = (zones.get("supports") or [None])[0] or {}
    res = (zones.get("resistances") or [None])[0] or {}
    sup_lo = _stable(prev_levels, "support_low", _num(sup.get("low")), tol)
    sup_hi = _stable(prev_levels, "support_high", _num(sup.get("high")), tol)
    res_lo, res_hi, res_c = _num(res.get("low")), _num(res.get("high")), _num(res.get("center"))
    m15 = ma.get("m15") or {}
    m60 = ma.get("m60") or {}
    daily = ma.get("daily") or {}
    m15_line = _stable(prev_levels, "m15", _num(m15.get("slow_val")), tol)
    m60_line = _stable(prev_levels, "m60", _num(m60.get("slow_val")), tol)
    d_align = daily.get("align") or ""
    m15_align = m15.get("align") or ""
    m60_align = m60.get("align") or ""

    stable_levels = {"invalidation": inv, "target": tgt, "support_low": sup_lo,
                     "support_high": sup_hi, "m15": m15_line, "m60": m60_line}

    # ---------- 动作判定 ----------
    action = "hold"
    headline = ""
    risk = ""

    # 1) 止损：只有「偏多研判 + 跌破失效位」才算多头持仓的止损。
    #    偏空研判时 invalidation 是上方压力位（站上才失效），不能拿它当止损线。
    #    加 0.2% 穿透容差，避免价格贴线就报止损。
    bull_view = "偏多" in stance
    bear_view = "偏空" in stance
    stop_line = inv * (1 - hyst / 2) if (inv and not short) else (inv * (1 + hyst / 2) if inv else None)
    if stop_line and ((not short and bull_view and price < stop_line)
                      or (short and bear_view and price > stop_line)):
        action = "stop"
        headline = (f"跌破 {_p(inv)} 失效位，持有理由不成立，建议清仓或只留观察仓"
                    if not short else f"站上 {_p(inv)} 失效位，空头理由不成立，建议平仓")
        risk = f"止损后别急着抄底，等重新站回 {_p(inv)} 上方再考虑" if not short else ""

    # 2) 恐慌出逃：放量急跌 / 单边深跌
    panic_pct = float(c.get("panic_pct", -3.0))
    panic_vr = float(c.get("panic_vr", 1.5))
    deep_pct = float(c.get("panic_deep_pct", -6.0))
    crash_pct = float(c.get("panic_crash_pct", -8.0))
    fast_down = any("快速波动" in str((e or {}).get("label", "")) and "下跌" in str((e or {}).get("text", ""))
                    for e in (events or []))
    panic_now = False
    if pct <= panic_pct and vr_max is not None and vr_max >= panic_vr:
        panic_now = True
    elif pct <= deep_pct and (vr_max is not None and vr_max >= 1.0 or fast_down):
        panic_now = True
    elif pct <= crash_pct:
        panic_now = True
    if action == "hold" and panic_now:
        action = "panic"
        rebound = m15_line or res_lo or (price * 1.02)
        vr_txt = f"，量比 {vr_max:.1f}" if vr_max is not None else ""
        headline = (f"放量急跌（今日 {pct:+.1f}%{vr_txt}），有恐慌出逃迹象："
                    f"别追杀、别补仓，等反抽到 {_p(rebound)} 附近再处理")
        risk = "这种位置割肉容易割在最低点；但反抽无力就还是要减"

    # 3) 减仓/止盈：到目标 / 跌破短均线转弱 / 研判转空
    #    方向修正：ictpa 在「偏空」研判下给的 targets 是下方支撑，
    #    对多头持仓不能当成止盈目标；只有位于持仓盈利方向的目标才算「到目标」。
    if action == "hold":
        upside_tgt = tgt and tgt > price * (1 + hyst) and (not cost or tgt > cost)
        downside_tgt = tgt and tgt < price * (1 - hyst) and (not cost or tgt < cost)
        hit_target = ((upside_tgt and not short) or (downside_tgt and short)) and score >= -1
        if hit_target:
            action = "trim"
            nxt = res_hi or m15_line
            headline = (f"到目标 {_p(tgt)} 了，先落袋一部分（1/3~1/2），"
                        f"剩下的看 {_p(nxt) if nxt else '能否站稳'} 再决定")
            risk = f"若重新站稳 {_p(res_hi or tgt)}，余仓可以继续拿"
        elif m15_line and price < m15_line * (1 - hyst) and score <= 0 and "偏多" not in stance:
            action = "trim"
            hold_at = sup_lo or inv
            headline = (f"跌破 15 分均线 {_p(m15_line)} 转弱，先减一半，"
                        f"剩下的看 {_p(hold_at) if hold_at else '前低'} 能不能守住")
            risk = f"若重新站回 {_p(m15_line)} 上方，可以再看多"
        elif m60_line and price < m60_line * (1 - hyst) and score <= -2:
            action = "trim"
            hold_at = sup_lo or inv
            headline = (f"跌破 60 分 MA20 {_p(m60_line)}，中期走弱，建议减仓，"
                        f"剩下的看 {_p(hold_at) if hold_at else '前低'}")
            risk = f"站回 {_p(m60_line)} 上方才算修复"
        elif ("偏空" in stance and score <= -4
              and (not m15_line or price <= m15_line * 1.002)
              and (not m60_line or price <= m60_line * 1.002)):
            action = "trim"
            hold_at = sup_lo or tgt
            headline = (f"研判转空（净分 {score:g}），反弹到 {_p(res_hi or m15_line)} 附近"
                        f"受阻就减，下方看 {_p(hold_at) if hold_at else '前低'}")
            risk = "别在急跌里追着卖，等反抽处理更好"

    # 4) 可加仓：偏多 + 回踩支撑附近没破（区间收紧，不再把整个宽区间当回踩）
    if action == "hold" and "偏多" in stance and score >= 3 and sup_lo and price > (inv or 0):
        near_sup = (sup_hi and price <= sup_hi * (1 + hyst / 2)
                    and price >= sup_lo * (1 - hyst))
        if near_sup:
            action = "add"
            stop_at = inv or sup_lo * 0.98
            headline = (f"回踩 {_p(sup_lo)}~{_p(sup_hi)} 支撑企稳，可以小仓补一点；"
                        f"跌破 {_p(stop_at)} 就停")
            risk = f"加仓部分单独设止损 {_p(stop_at)}，别一次性加满"

    # 5) 可做T：震荡 + 振幅够 + 在区间上下沿；新进入比已在 T 档更严格
    if action == "hold" and pos is not None and amplitude >= float(c.get("t_min_amplitude", 3.0)) \
            and ("震荡" in trend or abs(score) <= 3):
        hi_edge = 70 if prev_action == "t" else 75
        lo_edge = 30 if prev_action == "t" else 25
        if pos >= hi_edge:
            action = "t"
            low_at = sup_lo or rp.get("low")
            headline = (f"冲到区间上沿 {_p(res_hi or rp.get('high'))}，可卖一部分做T，"
                        f"回落到 {_p(low_at)} 附近再接回")
            risk = "做T只动底仓的一部分，卖飞了别追高"
        elif pos <= lo_edge:
            action = "t"
            high_at = res_hi or rp.get("high")
            headline = (f"回落到区间下沿 {_p(sup_lo or rp.get('low'))}，可低吸回补，"
                        f"反弹到 {_p(high_at)} 附近再T出")
            risk = "低吸只在没破失效位时做，跌破就停"

    # 6) 默认：继续持有
    if action == "hold":
        stop_at = inv or sup_lo or m15_line
        headline = (f"走势正常，继续持有；跌破 {_p(stop_at)} 再处理" if stop_at
                    else "暂无风险信号，继续持有，等关键位给出方向")

    # 数据质量门槛优先于方向判断。旧行情或多周期样本不足时，不给出加减仓结论。
    gate = v.get("decision_gate") or {}
    if not gate.get("actionable", False):
        action = "observe"
        why_text = "、".join(gate.get("reasons") or []) or "策略样本不足"
        headline = f"{why_text}，暂缓动作判断；等待数据恢复后再评估"
        risk = "此状态不代表继续持有或立即卖出，请先核对最新行情与持仓风险"

    # 个股技术面出现加仓点，但全市场宽度/资金处于减仓档时，暂不扩大A股风险敞口。
    # A股大盘信号只适用于A股：加密/美股/未来的外汇期货不得被该过滤器拦截。
    market_filter = _market_filter() if c.get("market_filter_enabled", True) and market_id == "cn" else None
    if action == "add" and market_filter and market_filter.get("signal") in ("减仓", "大幅减仓"):
        action = "observe"
        reasons = "、".join((market_filter.get("reasons") or [])[:2]) or market_filter.get("signal")
        headline = f"个股满足回踩条件，但全市场偏防守（{reasons}），暂缓加仓"
        risk = "等大盘宽度和资金信号改善后再评估，避免逆势扩大仓位"

    # 7) 低流动性降频：7×24 的加密/美股合约在周末地量时段，
    #    加减仓/做T 的价格噪声没有参考价值；只保留止损与恐慌等风险信号。
    liquidity_paused = False
    min_liq = float(c.get("min_liquidity_ratio", 0.5))
    if (market_id in ("us", "crypto") and vr15 is not None and vr15 < min_liq
            and action in ("add", "t", "trim")):
        liquidity_paused = True
        action = "observe"
        headline = f"当前 15 分钟量比仅 {vr15:.2f}，成交偏淡，暂不新增加减仓/做T 判断"
        risk = "低流动性下价格容易假突破，等成交量恢复后再评估"

    # ---------- 为什么（短标签，最多 4 个） ----------
    why = []
    vp = m.get("vol_price")
    if vp:
        why.append(str(vp).split("，")[0])
    elif vr_max is not None:
        why.append(f"量比 {vr_max:.1f}")
    if d_align:
        why.append(f"日线{d_align}")
    if m15_align:
        why.append(f"15分{m15_align}")
    elif m60_align:
        why.append(f"60分{m60_align}")
    if trend:
        why.append(f"{trend}结构")
    if rp.get("zone"):
        why.append(str(rp["zone"]))
    rel = m.get("relative")
    if rel and ("领涨" in str(rel) or "弱于" in str(rel)):
        why.append(str(rel))
    why = why[:4]

    # ---------- 持仓盈亏 / 仓位 ----------
    shares = _num(holding.get("shares")) or 0
    capital = _num(capital) or 0
    d = -1 if short else 1
    pnl_pct = pnl_amt = today_amt = position_pct = risk_to_invalidation = risk_pct_capital = None
    if cost > 0 and price > 0:
        pnl_pct = (price - cost) / cost * 100 * d
        if shares > 0:
            pnl_amt = (price - cost) * shares * d
            prev_close = _num(v.get("prev_close"))
            if prev_close:
                today_amt = (price - prev_close) * shares * d
            if capital > 0:
                position_pct = shares * price / capital * 100
    if shares > 0 and price > 0 and inv is not None:
        risk_per_share = max(0.0, (price - inv) * d)
        risk_to_invalidation = risk_per_share * shares
        if capital > 0:
            risk_pct_capital = risk_to_invalidation / capital * 100
            risk_limit = float(c.get("risk_budget_pct", 1.0))
            if risk_pct_capital > risk_limit:
                risk = (risk + "；" if risk else "") + (
                    f"按当前价到失效位估算风险约占账户 {risk_pct_capital:.2f}%，"
                    f"高于 {risk_limit:.2f}% 参考线")

    # 操作建议总开关（2026-12-22）：规则引擎退出操作建议层，只保留客观数据/key levels。
    # 关闭后 action 归为 observe、headline 置空：前端 advBlock 不渲染，推送侧 observe 档不推送。
    # 买卖/加减仓/做T/持有等操作建议一律交给 LLM（WorkBuddy）给出。
    if not c.get("enabled", True):
        action = "observe"
        headline = ""
        why = []
        risk = ""

    return {
        "key": v.get("key", ""), "name": v.get("name", ""),
        "market": v.get("market", ""), "market_id": market_id,
        "price": price, "pct": round(pct, 2),
        "action": action, "label": ACTION_LABEL[action], "tone": ACTION_TONE[action],
        "headline": headline, "why": why, "risk": risk,
        "levels": {
            "stop": inv, "add": sup_lo, "target": tgt,
            "t_high": res_hi or _num(rp.get("high")),
            "t_low": sup_lo or _num(rp.get("low")),
        },
        "cost": cost or None, "shares": shares or None, "capital": capital or None,
        "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
        "pnl_amt": round(pnl_amt, 2) if pnl_amt is not None else None,
        "today_pct": round(pct, 2), "today_amt": round(today_amt, 2) if today_amt is not None else None,
        "position_pct": round(position_pct, 1) if position_pct is not None else None,
        "risk_to_invalidation": round(risk_to_invalidation, 2) if risk_to_invalidation is not None else None,
        "risk_pct_capital": round(risk_pct_capital, 2) if risk_pct_capital is not None else None,
        "decision_gate": gate,
        "market_filter": market_filter.get("signal") if market_filter else None,
        "stance": stance, "score": score,
        "asof": v.get("asof", ""),
        "stable_levels": stable_levels,
        "liquidity_paused": liquidity_paused,
        "raw_action": action,
    }


def to_report(adv):
    """把一条动作建议包装成 notify/wecom 可发的 report。"""
    return {
        "title": f"持仓盯盘 · {adv['name']} · {adv['label']}",
        "time": adv.get("asof") or "",
        "mode": "持仓盯盘",
        "blocks": [{
            "name": f"{adv['name']} · {adv['label']}",
            "text": adv["headline"],
            "tone": adv["tone"],
            "position": adv,
        }],
    }
