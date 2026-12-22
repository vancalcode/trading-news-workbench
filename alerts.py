#!/usr/bin/env python3
"""
个股预警引擎 —— 挂在每轮个股研判之后运行

设计原则：
  · 只在状态变化时触发（不重复报同一个压力位）
  · 阈值按 ATR 校准（A股 / 加密 / 美股，由 markets 适配器区分）
  · 每条规则独立冷却，状态落盘，重启不重复报
  · 触发后汇总成一封邮件，避免每 5 分钟一封

规则：
  P0 失效          价格反向穿过 invalidation
  P1 关键位突破    价格穿过最近支撑/压力（带缓冲）
  P1 触发位        价格触及 5 分钟触发位
  P1 目标到达      价格到达第一目标
  P1 快速波动      1/3/5 分钟涨跌超过 ATR 阈值
  P1 研判翻转      立场类别变化且净分变化足够大
  P2 量价异常      15 分钟量比相对上一轮轮询上穿阈值且当日波动达标
  P2 均线失守      价格穿过 15 分 EMA10 / 60 分 MA20
"""
import os
import json
import time
import queue
import threading
from datetime import datetime

import subs
import cost_store
import markets
import runlog
import position_advice

BASE = os.path.dirname(os.path.abspath(__file__))
VIEW_PATH = os.path.join(BASE, "watchlist_view.json")
QUOTES_PATH = os.path.join(BASE, "watchlist_quotes.json")
STATE_PATH = os.path.join(BASE, "watchlist_alert_state.json")
HISTORY_PATH = os.path.join(BASE, "watchlist_alert_history.json")

with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)
CFG = RULES.get("watchlist_alerts", {})

_lock = threading.RLock()
_q = queue.Queue()
_worker = None
_worker_lock = threading.Lock()

RULE_LABEL = {
    "invalidation": "失效",
    "zone_break": "关键位突破",
    "trigger_hit": "触发位",
    "target_hit": "目标到达",
    "fast_move": "快速波动",
    "volume_price": "量价异常",
    "amplitude_gap": "振幅/跳空",
    "ma_break_m15": "15分均线",
    "ma_break_m60": "60分均线",
    "stance_flip": "研判翻转",
}
LEVEL_RANK = {"P0": 0, "P1": 1, "P2": 2}


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _cfg(name, defaults):
    out = dict(defaults)
    out.update(CFG.get(name) or {})
    return out


def _stance_cat(stance):
    if "偏多" in (stance or ""):
        return "bull"
    if "偏空" in (stance or ""):
        return "bear"
    return "neutral"


def _cn_session(now=None):
    """A股连续竞价时段（统一走 trading_session，含交易日/节假日判断）。"""
    import trading_session
    return trading_session.is_continuous(now or datetime.now())


def _in_session(key, a_stale=False):
    """A股只在连续竞价时段评估；加密/美股由报价新鲜度（quote_stale）把关。"""
    adapter = markets.for_key(key)
    if adapter is None:
        return False
    if adapter.id == "cn":
        return (not a_stale) and _cn_session()
    return True


def _fmt(x):
    try:
        return f"{float(x):g}"
    except (TypeError, ValueError):
        return "—"


def _can_fire(st, rule, cooldown):
    last = (st.get("fired") or {}).get(rule)
    return not last or (time.time() - float(last) >= cooldown)


def _mark(st, rule):
    st.setdefault("fired", {})[rule] = time.time()


def _add_history(st, ts, price):
    hist = [x for x in (st.get("history") or []) if ts - float(x[0]) <= 900]
    hist.append([ts, price])
    st["history"] = hist[-40:]


def _move(hist, ts, price, window):
    if not hist:
        return None
    cutoff = ts - window
    older = [x for x in hist if float(x[0]) >= cutoff]
    if not older:
        return None
    first = older[0]
    if ts - float(first[0]) < window * 0.6:
        return None
    base = float(first[1])
    return (price - base) / base * 100 if base else None


def _fast_move(v, st):
    c = _cfg("fast_move", {
        "window_seconds": 300, "atr_mult": 1.5, "min_pct": 1.0,
        "active_atr_mult": 2.0, "active_min_pct": 1.5,
        # 兼容旧配置名（okx_* → active_*，覆盖加密与美股等非A股市场）
        "okx_atr_mult": 2.0, "okx_min_pct": 1.5,
        "cooldown_seconds": 600,
    })
    price = float(v.get("price") or 0)
    if price <= 0:
        return None
    hist = st.get("history") or []
    ts = time.time()
    best = None
    for window in (60, 180, int(c["window_seconds"])):
        mv = _move(hist, ts, price, window)
        if mv is not None and (best is None or abs(mv) > abs(best[1])):
            best = (window, mv)
    if not best:
        return None
    window, mv = best
    mid = v.get("market_id") or markets.market_id_of(v.get("key")) or ""
    active = mid != "cn"       # 加密/美股波动天然高于A股，走宽阈值
    atr_pct = float(v.get("atr_pct") or 0)
    atr_mult = c.get("active_atr_mult", c["okx_atr_mult"]) if active else c["atr_mult"]
    min_pct = c.get("active_min_pct", c["okx_min_pct"]) if active else c["min_pct"]
    threshold = max(float(min_pct), atr_mult * atr_pct) if atr_pct > 0 else float(min_pct)
    if abs(mv) < threshold:
        return None
    if not _can_fire(st, "fast_move", c["cooldown_seconds"]):
        return None
    _mark(st, "fast_move")
    direction = "上涨" if mv > 0 else "下跌"
    return (f"{window // 60} 分钟{direction} {abs(mv):.2f}%（阈值 {threshold:.2f}%），"
            f"现价 {_fmt(price)}")


def _zone_break(v, st, levels=None):
    c = _cfg("zone_break", {"buffer_pct": 0.2, "cooldown_seconds": 900})
    levels = levels or v.get("levels") or {}
    zones = v.get("zones") or {}
    price = float(v.get("price") or 0)
    prev = st.get("last_price")
    if price <= 0 or prev is None:
        return None
    buf = price * float(c["buffer_pct"]) / 100
    sup_low = levels.get("support_low")
    res_high = levels.get("resistance_high")
    if sup_low and prev >= float(sup_low) and price < float(sup_low) - buf:
        if not _can_fire(st, "zone_break", c["cooldown_seconds"]):
            return None
        _mark(st, "zone_break")
        sups = [z for z in (zones.get("supports") or []) if float(z.get("center") or 0) < price]
        nxt = sups[0].get("center") if sups else None
        extra = f"；下一档支撑 {_fmt(nxt)}" if nxt else ""
        return f"现价 {_fmt(price)} 跌破 15 分钟支撑 {_fmt(sup_low)}（缓冲 {c['buffer_pct']}%）{extra}"
    if res_high and prev <= float(res_high) and price > float(res_high) + buf:
        if not _can_fire(st, "zone_break", c["cooldown_seconds"]):
            return None
        _mark(st, "zone_break")
        # 突破后原压力会被过滤掉，取现价上方最近的一档
        ress = [z for z in (zones.get("resistances") or []) if float(z.get("center") or 0) > price]
        nxt = ress[0].get("center") if ress else None
        extra = f"；下一档压力 {_fmt(nxt)}" if nxt else ""
        return f"现价 {_fmt(price)} 突破 15 分钟压力 {_fmt(res_high)}（缓冲 {c['buffer_pct']}%）{extra}"
    return None


def _trigger_hit(v, st):
    c = _cfg("trigger_hit", {"buffer_pct": 0.15, "max_extension_pct": 1.5, "cooldown_seconds": 900})
    levels = v.get("levels") or {}
    trig = levels.get("trigger")
    price = float(v.get("price") or 0)
    prev = st.get("last_price")
    if not trig or price <= 0 or prev is None:
        return None
    cat = _stance_cat(v.get("view", {}).get("stance"))
    if cat == "neutral":
        return None
    buf = float(trig) * float(c["buffer_pct"]) / 100
    max_ext = float(trig) * float(c["max_extension_pct"]) / 100
    if not (float(prev) < float(trig) and float(trig) + buf <= price <= float(trig) + max_ext):
        return None
    if not _can_fire(st, "trigger_hit", c["cooldown_seconds"]):
        return None
    _mark(st, "trigger_hit")
    if cat == "bull":
        return f"站上 5 分钟触发位 {_fmt(trig)}，现价 {_fmt(price)}；观察能否守住"
    return f"反抽站上 5 分钟触发位 {_fmt(trig)}，现价 {_fmt(price)}；短线规避条件失效，防转强"


def _target_hit(v, st, levels=None):
    c = _cfg("target_hit", {"cooldown_seconds": 1800})
    levels = levels or v.get("levels") or {}
    targets = levels.get("targets") or []
    price = float(v.get("price") or 0)
    prev = st.get("last_price")
    if not targets or price <= 0 or prev is None:
        return None
    target = float(targets[0])
    cat = _stance_cat(v.get("view", {}).get("stance"))
    hit = (cat == "bull" and float(prev) < target <= price) or \
          (cat == "bear" and float(prev) > target >= price)
    if not hit:
        return None
    if not _can_fire(st, "target_hit", c["cooldown_seconds"]):
        return None
    _mark(st, "target_hit")
    side = "上涨目标" if cat == "bull" else "下跌目标"
    hint = "触及上涨目标，考虑分批止盈/上移保护" if cat == "bull" else "触及下跌目标，考虑减仓/规避"
    return f"现价 {_fmt(price)} 到达{side} {_fmt(target)}；{hint}"


def _invalidation(v, st, levels=None):
    c = _cfg("invalidation", {"cooldown_seconds": 1800})
    levels = levels or v.get("levels") or {}
    inv = levels.get("invalidation")
    price = float(v.get("price") or 0)
    prev = st.get("last_price")
    if not inv or price <= 0 or prev is None:
        return None
    cat = _stance_cat(v.get("view", {}).get("stance"))
    hit = (cat == "bull" and float(prev) > float(inv) >= price) or \
          (cat == "bear" and float(prev) < float(inv) <= price)
    if not hit:
        return None
    if not _can_fire(st, "invalidation", c["cooldown_seconds"]):
        return None
    _mark(st, "invalidation")
    side = "跌破" if cat == "bull" else "站上"
    return f"现价 {_fmt(price)} {side}失效位 {_fmt(inv)}，原{'偏多' if cat == 'bull' else '偏空'}研判失效"


def _vol_ratio_of(v):
    """取本轮 15 分钟量比（缺省回退到行情量比），返回 float 或 None。"""
    vr = v.get("vol_ratio_15m")
    if vr is None:
        vr = (v.get("metrics") or {}).get("vol_ratio")
    try:
        return float(vr) if vr is not None else None
    except (TypeError, ValueError):
        return None


def _volume_price(v, st):
    """15 分钟量比「上穿」阈值才报：对比上一轮轮询，上一轮 ≤ 阈值、这一轮 > 阈值。

    不是「量比一直高于阈值就反复报」；同时要求当日波动 |pct| ≥ min_pct。
    """
    c = _cfg("volume_price", {"vol_ratio": 2.0, "min_pct": 1.0, "cooldown_seconds": 1800})
    vr = _vol_ratio_of(v)
    if vr is None:
        return None
    prev_vr = st.get("last_vol_ratio")
    st["last_vol_ratio"] = vr            # 每轮都推进，供下一轮对比
    if prev_vr is None:
        return None                      # 首轮只记基线
    line = float(c["vol_ratio"])
    if not (float(prev_vr) <= line < vr):
        return None
    pct = float(v.get("pct") or 0)
    if abs(pct) < float(c["min_pct"]):
        return None
    if not _can_fire(st, "volume_price", c["cooldown_seconds"]):
        return None
    _mark(st, "volume_price")
    kind = "放量下跌" if pct < 0 else "放量上涨"
    return (f"15 分钟量比 {float(prev_vr):.2f}→{vr:.2f} 上穿 {line:g}，"
            f"当日{pct:+.2f}%，{kind}；现价 {_fmt(v.get('price'))}")


def _amplitude_gap(v, st):
    c = _cfg("amplitude_gap", {
        "amplitude_pct": 5.0, "active_amplitude_pct": 8.0,
        "okx_amplitude_pct": 8.0,   # 旧配置名，兼容
        "gap_pct": 3.0, "cooldown_seconds": 1800,
    })
    mid = v.get("market_id") or markets.market_id_of(v.get("key")) or ""
    active = mid != "cn"       # 加密/美股走高波动阈值，A股另判跳空
    amp = v.get("amplitude")
    threshold = float(c.get("active_amplitude_pct", c["okx_amplitude_pct"])
                      if active else c["amplitude_pct"])
    prev_amp = st.get("last_amplitude")
    text = None
    # 只在振幅从阈值下方首次上穿时报；非A股的 amplitude 是 24h 口径，
    # 否则服务一启动就会把所有高波动标的重复报一遍。
    if amp is not None:
        if prev_amp is not None and float(amp) >= threshold and float(prev_amp) < threshold:
            if _can_fire(st, "amplitude_gap", c["cooldown_seconds"]):
                _mark(st, "amplitude_gap")
                text = f"日内振幅 {float(amp):.2f}%（阈值 {threshold:.1f}%），现价 {_fmt(v.get('price'))}"
        st["last_amplitude"] = float(amp)
    if text:
        return text

    if not active:
        op, pc = v.get("open"), v.get("prev_close")
        try:
            gap = (float(op) - float(pc)) / float(pc) * 100
        except (TypeError, ValueError, ZeroDivisionError):
            gap = None
        today = str(v.get("asof") or "")[:10] or datetime.now().strftime("%Y-%m-%d")
        if gap is not None and abs(gap) >= float(c["gap_pct"]) and st.get("gap_date") != today:
            if _can_fire(st, "amplitude_gap", c["cooldown_seconds"]):
                _mark(st, "amplitude_gap")
                st["gap_date"] = today
                kind = "高开" if gap > 0 else "低开"
                return f"跳空{kind} {abs(gap):.2f}%（阈值 {c['gap_pct']}%），现价 {_fmt(v.get('price'))}"
    return None


def _ma_break(v, st, which, label):
    c = _cfg("ma_break", {"buffer_pct": 0.25, "cooldown_seconds": 1800})
    ma = ((v.get("ma") or {}).get(which) or {})
    line = ma.get("slow_val")
    price = float(v.get("price") or 0)
    prev = st.get("last_price")
    if not line or price <= 0 or prev is None:
        return None
    line = float(line)
    buf = line * float(c["buffer_pct"]) / 100
    rule = f"ma_break_{which}"
    if float(prev) >= line and price < line - buf:
        if not _can_fire(st, rule, c["cooldown_seconds"]):
            return None
        _mark(st, rule)
        return f"现价 {_fmt(price)} 跌破 {label} {_fmt(line)}（缓冲 {c['buffer_pct']}%）"
    if float(prev) <= line and price > line + buf:
        if not _can_fire(st, rule, c["cooldown_seconds"]):
            return None
        _mark(st, rule)
        return f"现价 {_fmt(price)} 站上 {label} {_fmt(line)}（缓冲 {c['buffer_pct']}%）"
    return None


def _stance_flip(v, st):
    c = _cfg("stance_flip", {"min_score_delta": 3, "cooldown_seconds": 1800})
    old = st.get("stance")
    if not old:
        return None
    new = (v.get("view") or {}).get("stance") or "中性"
    old_score = float(st.get("score") or 0)
    new_score = float((v.get("view") or {}).get("score") or 0)
    if _stance_cat(old) == _stance_cat(new):
        return None
    if abs(new_score - old_score) < float(c["min_score_delta"]):
        return None
    if not _can_fire(st, "stance_flip", c["cooldown_seconds"]):
        return None
    _mark(st, "stance_flip")
    return f"立场由 {old} → {new}（净分 {old_score:g} → {new_score:g}），现价 {_fmt(v.get('price'))}"


def _short_align(x):
    """把均线状态压成两三个字，避免预警消息被长文字占满。"""
    s = str(x or "")
    if not s or s == "—":
        return "—"
    if "多头" in s and "回踩" in s:
        return "多头回踩"
    if "空头" in s and "回踩" in s:
        return "空头反弹"
    if "空头" in s:
        return "空头"
    if "多头" in s:
        return "多头"
    if "纠缠" in s:
        return "纠缠"
    if "交织" in s:
        return "交织"
    return s[:6]


def _short_trend(x):
    """市场结构压成短标签。"""
    s = str(x or "")
    if "下降" in s:
        return "下降结构"
    if "上升" in s:
        return "上升结构"
    if "震荡" in s or "区间" in s:
        return "震荡"
    return _short_align(s)


def _stance_tag(stance):
    s = str(stance or "")
    if "偏多" in s:
        return "看多"
    if "偏空" in s:
        return "看空"
    return "中性"


def _make_alert(v, rule, level, text):
    vw = v.get("view") or {}
    ma = v.get("ma") or {}
    lv = v.get("levels") or {}
    st = v.get("structure") or {}
    ref_map = {
        "invalidation": lv.get("invalidation"),
        "trigger_hit": lv.get("trigger"),
        "target_hit": (lv.get("targets") or [None])[0],
        "zone_break": lv.get("resistance") or lv.get("support"),
    }

    # 卡片同款字段：微信通知按卡片内容渲染
    stance_txt = vw.get("stance", "")
    bull, bear = "偏多" in stance_txt, "偏空" in stance_txt
    price = v.get("price")
    cost = 0.0
    rec = cost_store.load().get(v.get("key", "")) or {}
    if isinstance(rec, dict):
        try:
            cost = float(rec.get("cost") or 0)
        except (TypeError, ValueError):
            cost = 0
        direction = -1 if rec.get("side") == "short" else 1
    else:
        try:
            cost = float(rec or 0)
        except (TypeError, ValueError):
            cost = 0
        direction = 1                      # 旧记录默认做多
    pnl = rr = None
    rr_label = None
    if cost > 0 and price:
        pnl = (float(price) - cost) / cost * 100 * direction
        tgt, inv = (lv.get("targets") or [None])[0], lv.get("invalidation")
        if tgt and inv:
            reward, risk = direction * (float(tgt) - cost), direction * (cost - float(inv))
            rr_label = "到目标" if reward <= 0 else ("破失效" if risk <= 0 else f"{reward / risk:.2f}")
            if risk > 0 and reward > 0:
                rr = reward / risk

    # 目标到达要写明方向，避免「目标是下跌目标吗」的歧义
    rule_label = RULE_LABEL.get(rule, rule)
    if rule == "target_hit":
        rule_label = "上涨目标" if bull else ("下跌目标" if bear else "目标到达")

    zones = v.get("zones") or {}
    sup = (zones.get("supports") or [None])[0]
    res = (zones.get("resistances") or [None])[0]
    chips = []
    if sup:
        chips.append(f"支撑 {_fmt(sup.get('low'))}–{_fmt(sup.get('high'))}")
    if res:
        chips.append(f"压力 {_fmt(res.get('low'))}–{_fmt(res.get('high'))}")
    if v.get("day_high") is not None and v.get("day_low") is not None:
        chips.append(f"当日 {_fmt(v['day_low'])}–{_fmt(v['day_high'])}")
    if (v.get("structure") or {}).get("trend"):
        chips.append(f"结构 {_short_trend(v['structure']['trend'])}")

    if bull:
        trade = f"回踩 {_fmt(sup.get('low')) if sup else '关键支撑'} 企稳可关注做多；{vw.get('target') or '上看压力'}。跌破失效放弃。"
    elif bear:
        mid = v.get("market_id") or markets.market_id_of(v.get("key")) or ""
        adapter = markets.get(mid)
        act = "做空/减仓" if adapter and adapter.supports_short else "减仓/规避"
        trade = f"反弹至 {_fmt(res.get('high')) if res else '关键压力'} 受阻可关注{act}；{vw.get('target') or '下看支撑'}。站上失效放弃。"
    else:
        trade = ""

    try:
        import ai_advice
        ai_text = ""
        if ai_advice.load_config().get("enabled", True):
            ai_text = (ai_advice.get(v.get("key", "")) or {}).get("text", "") or ""
    except Exception:
        ai_text = ""

    return {
        "key": v.get("key", ""), "name": v.get("name", v.get("key", "")),
        "market": v.get("market", ""),
        "market_id": v.get("market_id") or markets.market_id_of(v.get("key")) or "",
        "rule": rule,
        "label": rule_label, "level": level,
        "text": text, "price": v.get("price"), "pct": v.get("pct"),
        "stance": vw.get("stance", ""), "score": vw.get("score", 0),
        "stance_tag": _stance_tag(vw.get("stance")),
        "bg": f"日线{_short_align((ma.get('daily') or {}).get('align'))} / 60分{_short_align((ma.get('m60') or {}).get('align'))}",
        "trend": f"15分{_short_align((ma.get('m15') or {}).get('align'))} / 5分{_short_align((v.get('entry') or {}).get('align'))} / {_short_trend(st.get('trend'))}",
        "ref": ref_map.get(rule),
        "lv_target": (lv.get("targets") or [None])[0],
        "lv_inv": lv.get("invalidation"),
        "headline": vw.get("headline", ""),
        "cost": cost, "pnl": pnl, "rr": rr, "rr_label": rr_label,
        "ai_advice": ai_text,
        "chips": " ｜ ".join(chips), "trade": trade,
        "reasoning": vw.get("reasoning", ""), "trigger": vw.get("trigger", ""),
        "target": vw.get("target", ""), "invalidation": vw.get("invalidation", ""),
    }


def evaluate(payload=None):
    """评估一轮研判并记录运行日志（外层包装，逻辑在 _evaluate）。

    payload 为空时，自动用融合层构建：客观量价取实时报价，研判结论（立场/关键位/
    目标/失效位/结构）取大模型落盘结果 deep_analysis.json。这样告警结论全部来自
    LLM，规则引擎 ictpa 不再参与研判类告警。
    """
    if not payload:
        try:
            import llm_alert_view
            payload = llm_alert_view.build_alerts_payload()
        except Exception as e:
            print(f"[个股预警] 融合层构建失败，退回读快照: {type(e).__name__} {e}")
            payload = _load_json(VIEW_PATH, {})
    views = (payload or {}).get("views") or {}
    with runlog.trace("alerts", "evaluate", trigger="event",
                      input={"updated_at": (payload or {}).get("updated_at"),
                             "views": len(views),
                             "source": "llm" if payload.get("deep_updated_at") else "snapshot"}) as t:
        if not CFG.get("enabled", True):
            t.set_status("skipped"); t.set_detail("个股预警已关闭")
            t.set_output({"alerts": 0, "pushes": 0})
            return []
        if not views:
            t.set_status("skipped"); t.set_detail("无研判数据")
            t.set_output({"alerts": 0, "pushes": 0})
            return []
        res = _evaluate(payload)
        if res is None:
            t.set_status("skipped"); t.set_detail("同一快照已评估，跳过")
            t.set_output({"alerts": 0, "pushes": 0})
            return []
        alerts, reports = res
        t.set_output({
            "alerts": [{"key": a.get("key"), "name": a.get("name"), "rule": a.get("rule"),
                        "level": a.get("level"), "label": a.get("label"),
                        "text": str(a.get("text") or "")[:80]} for a in alerts],
            "pushes": len(reports),
            "push_titles": [r.get("title") for r in reports],
        })
        return alerts


def _evaluate(payload):
    """评估一轮研判，返回本轮触发的 alerts；持仓动作变化时异步推送。

    推送口径（持仓盯盘）：
      · 只有记录了成本（持仓）的标的才推；
      · 每轮把技术面翻译成 6 档动作（止损/恐慌/减仓/加仓/做T/持有），
        关键位带滞回、动作走状态机：更紧急才立即切，降级要连续 3 轮 + 驻留 30 分钟；
      · 「继续持有」不单独推送，风险档回落时改推一条「风险解除」；
      · 止损当日锁定，不再推送任何动作；低成交量时段暂停加减仓/做T；
      · 开盘/跨日第一轮只记基线。
    """
    views = (payload or {}).get("views") or {}

    reports = []
    with _lock:
        state = _load_json(STATE_PATH, {"symbols": {}})
        if state.get("last_view_updated_at") == payload.get("updated_at"):
            return None

        quotes = _load_json(QUOTES_PATH, {})
        a_stale = bool(quotes.get("a_stale"))
        sub_data = subs.load()          # 订阅开关：未订阅的标的只推进状态，不评估不发邮件
        holdings = cost_store.load()    # 持仓记录（成本/股数/方向）
        capital = cost_store.load_capital()
        now = time.time()
        alerts = []
        symbols = state.setdefault("symbols", {})

        for key, v in views.items():
            price = float(v.get("price") or 0)
            gate = v.get("decision_gate") or {}
            usable = (price > 0 and not v.get("quote_stale")
                      and gate.get("actionable", False)
                      and _in_session(key, a_stale))
            st = symbols.get(key)
            if not usable:
                # 质量中断期间不比较价格。恢复后的首轮只重建基线，避免把整段断档误判成短时异动。
                if st is not None:
                    st["quality_paused"] = True
                    st["last_ts"] = now
                    st["history"] = []
                    st["fired"] = {}
                    st["candidate_action"] = None
                    st["candidate_rounds"] = 0
                continue
            if st is None:
                symbols[key] = {
                    "last_price": price, "last_ts": now, "history": [[now, price]],
                    "stance": (v.get("view") or {}).get("stance", ""),
                    "score": (v.get("view") or {}).get("score", 0),
                    "last_levels": v.get("levels") or {}, "fired": {},
                    "last_vol_ratio": _vol_ratio_of(v),
                    "last_action_push": 0, "action_state": None, "candidate_action": None,
                    "candidate_rounds": 0, "stable_levels": {}, "stop_locked": False,
                }
                continue

            if st.pop("quality_paused", False):
                st.update({
                    "last_price": price, "last_ts": now, "history": [[now, price]],
                    "stance": (v.get("view") or {}).get("stance", ""),
                    "score": (v.get("view") or {}).get("score", 0),
                    "last_levels": v.get("levels") or {}, "fired": {},
                    "last_vol_ratio": _vol_ratio_of(v), "candidate_action": None,
                    "candidate_rounds": 0,
                })
                continue

            last_ts = float(st.get("last_ts") or 0)
            # 断档重置：轮询间隔 300 秒，给足 2 倍容差，避免刷新稍慢就把整轮评估跳过
            if now - last_ts > 600:
                st.update({
                    "last_price": price, "last_ts": now, "history": [[now, price]],
                    "stance": (v.get("view") or {}).get("stance", ""),
                    "score": (v.get("view") or {}).get("score", 0),
                    "last_levels": v.get("levels") or {}, "fired": {},
                    "last_vol_ratio": _vol_ratio_of(v),
                    "last_action_push": 0, "action_state": None, "candidate_action": None,
                    "candidate_rounds": 0, "stable_levels": {}, "stop_locked": False,
                })
                continue

            # 未订阅：状态照常推进（价格/时间戳/点位/量比基线），但不评估规则、不发通知。
            # 这样重新打开订阅时不会因为 prev 价格过期而误报。
            if not subs.is_on("watchlist", key, sub_data):
                st.update({
                    "last_price": price, "last_ts": now,
                    "stance": (v.get("view") or {}).get("stance", ""),
                    "score": (v.get("view") or {}).get("score", 0),
                    "last_levels": v.get("levels") or {},
                })
                vr = _vol_ratio_of(v)
                if vr is not None:
                    st["last_vol_ratio"] = vr
                _add_history(st, now, price)
                continue

            # 用上一轮的点位判断"穿越"：突破后原压力会从当前 zones 消失，
            # 只看当前点位会永远漏掉压力突破。
            prev_levels = st.get("last_levels") or (v.get("levels") or {})
            events = []
            for rule, level, fn in (
                ("invalidation", "P0", lambda vv, ss: _invalidation(vv, ss, prev_levels)),
                ("zone_break", "P1", lambda vv, ss: _zone_break(vv, ss, prev_levels)),
                ("trigger_hit", "P1", _trigger_hit),
                ("target_hit", "P1", lambda vv, ss: _target_hit(vv, ss, prev_levels)),
                ("fast_move", "P1", _fast_move),
                ("stance_flip", "P1", _stance_flip),
                ("volume_price", "P2", _volume_price),
                ("amplitude_gap", "P2", _amplitude_gap),
            ):
                text = fn(v, st)
                if text:
                    events.append(_make_alert(v, rule, level, text))
            for which, label, rule in (("m15", "15分EMA10", "ma_break_m15"),
                                       ("m60", "60分MA20", "ma_break_m60")):
                text = _ma_break(v, st, which, label)
                if text:
                    events.append(_make_alert(v, rule, "P2", text))

            # ---------- 持仓动作：状态机 + 滞回 + 当日止损锁 ----------
            holding = holdings.get(key)
            act_cfg = position_advice._cfg()
            today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            if st.get("action_date") != today:
                # OKX 7×24 没有收盘断档，按本地日切重置动作状态与止损锁
                st.update({"action_date": today, "action_state": None,
                           "candidate_action": None, "candidate_rounds": 0,
                           "last_action_push": 0, "stop_locked": False,
                           "stable_levels": {}, "last_risk_push": 0,
                           "last_report_text": "", "last_report_ts": 0})
            # 建议层已交 LLM（position_advice.enabled=false）：关闭时只记基线，不生成/推送动作
            if act_cfg.get("enabled", True):
                adv = position_advice.advise(v, holding, capital, events, state={
                    "action": st.get("action_state"),
                    "stable_levels": st.get("stable_levels") or {},
                })
                st["stable_levels"] = adv.get("stable_levels") or {}
                st["last_advice"] = {"action": adv["action"], "label": adv["label"],
                                     "headline": adv["headline"]}
    
                if holding and holding.get("cost") and not st.get("stop_locked"):
                    committed = st.get("action_state")
                    if committed is None:
                        st["action_state"] = adv["action"]
                        st["candidate_action"] = None
                        st["candidate_rounds"] = 0
                    elif adv["action"] != committed:
                        rank_new = position_advice.ACTION_RANK.get(adv["action"], 9)
                        rank_old = position_advice.ACTION_RANK.get(committed, 9)
                        escalate = rank_new < rank_old
                        severe = escalate and adv["action"] in ("stop", "panic")
                        need = 1 if severe else int(act_cfg.get("entry_confirm_rounds", 3))
                        rounds = (int(st.get("candidate_rounds") or 0) + 1
                                  if st.get("candidate_action") == adv["action"] else 1)
                        st["candidate_action"] = adv["action"]
                        st["candidate_rounds"] = rounds
                        dwell_ok = severe or (now - float(st.get("last_action_push") or 0)
                                              >= float(act_cfg.get("min_dwell_seconds", 1800)))
                        if rounds >= need and dwell_ok:
                            # 「持有」不单独推送：风险档回落时改推一条「风险解除」
                            reportable = (not adv.get("liquidity_paused")
                                          and adv["action"] != "observe"
                                          and (adv["action"] != "hold"
                                               or committed in position_advice.RISK_ACTIONS))
                            push_adv = adv
                            if reportable and adv["action"] in ("hold", "add", "t") \
                                    and committed in position_advice.RISK_ACTIONS \
                                    and st.get("last_risk_push"):
                                push_adv = dict(adv)
                                stop_at = (adv.get("levels") or {}).get("stop")
                                tail = f"跌破 {_fmt(stop_at)} 再处理" if stop_at else "继续看关键位"
                                push_adv.update({
                                    "action": "relief", "label": position_advice.ACTION_LABEL["relief"],
                                    "tone": position_advice.ACTION_TONE["relief"],
                                    "headline": (f"风险信号已解除（此前：{position_advice.ACTION_LABEL.get(committed, committed)}），"
                                                 f"走势回到正常区间；继续持有，{tail}"),
                                })
                            # 基线档位的风险没有被真正推送过，回落时也不该推「风险解除」
                            if adv["action"] == "hold" and not st.get("last_risk_push"):
                                reportable = False
                            headline = push_adv["headline"]
                            duplicate = (headline == st.get("last_report_text")
                                         and now - float(st.get("last_report_ts") or 0) < 14400)
                            if reportable and not duplicate:
                                reports.append(position_advice.to_report(push_adv))
                                alerts.append({
                                    "key": key, "name": push_adv["name"], "market": push_adv["market"],
                                    "market_id": push_adv.get("market_id") or markets.market_id_of(key) or "",
                                    "rule": "action_" + push_adv["action"], "label": push_adv["label"],
                                    "level": {"stop": "P0", "panic": "P1", "trim": "P1",
                                              "add": "P1", "t": "P2", "relief": "P2",
                                              "hold": "P2", "observe": "P2"}[push_adv["action"]],
                                    "text": push_adv["headline"], "price": push_adv["price"],
                                    "pct": push_adv["pct"], "stance": push_adv["stance"],
                                    "score": push_adv["score"],
                                })
                                st["last_action_push"] = now
                                st["last_report_text"] = headline
                                st["last_report_ts"] = now
                                if adv["action"] in position_advice.RISK_ACTIONS:
                                    st["last_risk_push"] = now
                                if adv["action"] == "stop":
                                    st["stop_locked"] = True   # 当日不再推送任何动作
                            st["action_state"] = adv["action"]
                            st["candidate_action"] = None
                            st["candidate_rounds"] = 0
                    else:
                        st["candidate_action"] = None
                        st["candidate_rounds"] = 0

            st.update({
                "last_price": price, "last_ts": now,
                "stance": (v.get("view") or {}).get("stance", ""),
                "score": (v.get("view") or {}).get("score", 0),
                "last_levels": v.get("levels") or {},
            })
            _add_history(st, now, price)

        state["last_view_updated_at"] = payload.get("updated_at")
        state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save_json(STATE_PATH, state)

    if alerts:
        _append_history(alerts)
    if reports and CFG.get("email", True):
        for rep in reports:
            _enqueue(rep)
    return alerts, reports


def _tone(a):
    """A股习惯：红=上涨/突破，绿=下跌/跌破。"""
    if a["level"] == "P0":
        return "orange"
    text = a.get("text", "")
    if any(x in text for x in ("下跌", "跌破", "弱于", "失守")):
        return "green"
    if any(x in text for x in ("上涨", "突破", "站上", "强于", "领涨")):
        return "red"
    return "blue"


def _report(alerts):
    alerts = sorted(alerts, key=lambda a: (LEVEL_RANK.get(a["level"], 9), a["key"]))
    p0 = any(a["level"] == "P0" for a in alerts)
    groups = {}
    for a in alerts:
        groups.setdefault(a["key"], []).append(a)
    title = ("P0 " if p0 else "") + f"个股预警 · {len(groups)} 只 / {len(alerts)} 条"
    blocks = []
    for items in groups.values():
        first = items[0]
        rules = " / ".join(f"{x['level']}-{x['label']}" for x in items)
        lines = [f"[{x['level']}-{x['label']}] {x['text']}" for x in items]
        stance = first.get("stance") or "中性"
        try:
            score = f"{float(first.get('score') or 0):g}"
        except (TypeError, ValueError):
            score = "—"
        meta = f"研判 {stance}（净分 {score}）"
        if first.get("price") is not None:
            meta += f" · 现价 {_fmt(first['price'])}"
            if first.get("pct") is not None:
                meta += f"（{float(first['pct']):+.2f}%）"
        lines.append(meta)
        if first.get("reasoning"):
            lines.append(f"依据：{first['reasoning']}")
        if first.get("trigger"):
            label = "机会" if "偏多" in stance else "风险提示"
            lines.append(f"{label}：{first['trigger']}")
        tail = []
        if first.get("target"):
            tail.append(f"目标：{first['target']}")
        if first.get("invalidation"):
            tail.append(f"失效：{first['invalidation']}")
        if tail:
            lines.append(" ｜ ".join(tail))
        blocks.append({
            "name": f"{first['name']} · {rules}",
            "text": "\n".join(lines), "tone": _tone(first),
            # 微信精简版用的结构化字段（邮件仍用上面的 text）
            "code": first.get("key", ""),
            "stock_name": first.get("name", ""),
            "stance_tag": first.get("stance_tag") or _stance_tag(stance),
            "score": score,
            "bg": first.get("bg", ""), "trend": first.get("trend", ""),
            "price": first.get("price"), "pct": first.get("pct"),
            "lv_target": first.get("lv_target"), "lv_inv": first.get("lv_inv"),
            "headline": first.get("headline", ""),
            "cost": first.get("cost"), "pnl": first.get("pnl"), "rr": first.get("rr"),
            "rr_label": first.get("rr_label"),
            "ai_advice": first.get("ai_advice", ""),
            "chips": first.get("chips", ""), "trade": first.get("trade", ""),
            "reasoning": first.get("reasoning", ""), "trigger": first.get("trigger", ""),
            "events": [{"level": x["level"], "label": x["label"],
                        "ref": x.get("ref"), "text": x["text"]} for x in items],
        })
    return {
        "title": title,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "mode": "个股盯盘 · 预警",
        "blocks": blocks,
    }


def _append_history(alerts):
    try:
        hist = _load_json(HISTORY_PATH, [])
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for a in alerts:
            hist.append({**a, "time": ts})
        _save_json(HISTORY_PATH, hist[-200:])
    except Exception as e:
        print(f"[个股预警] 写历史失败: {type(e).__name__} {e}")


def _ensure_worker():
    global _worker
    with _worker_lock:
        if _worker and _worker.is_alive():
            return
        _worker = threading.Thread(target=_mail_worker, daemon=True, name="watchlist-alert-mail")
        _worker.start()


def _mail_worker():
    import notify
    while True:
        report = _q.get()
        with runlog.trace("alerts", "push", trigger="event",
                          input={"title": report.get("title"),
                                 "mode": report.get("mode"),
                                 "blocks": len(report.get("blocks") or []),
                                 "keys": [b.get("code") for b in (report.get("blocks") or [])]}) as t:
            try:
                r = notify.send(report)
                wx, mail = r.get("wecom") or {}, r.get("mail") or {}
                print(f"[个股预警] 企业微信 {wx.get('mode')} ok={wx.get('ok')} - {wx.get('reason', '')}"
                      f" | 邮件 {mail.get('mode')} ok={mail.get('ok')}")
                t.set_output({"wecom": {"ok": wx.get("ok"), "mode": wx.get("mode"), "reason": wx.get("reason")},
                              "mail": {"ok": mail.get("ok"), "mode": mail.get("mode"), "reason": mail.get("reason")}})
            except Exception as e:
                print(f"[个股预警] 邮件发送失败: {type(e).__name__} {e}")
            finally:
                _q.task_done()


def _enqueue(report):
    if os.environ.get("WB_ALERTS_DRY_RUN") == "1":
        print(f"[个股预警][dry-run] {report['title']}: " +
              " | ".join(b["text"] for b in report["blocks"]))
        runlog.log_event("alerts", "enqueue", event="skip", status="dry-run", trigger="event",
                         input={"title": report.get("title")},
                         detail="WB_ALERTS_DRY_RUN=1，仅打印不发送")
        return
    _ensure_worker()
    _q.put(report)


if __name__ == "__main__":
    p = _load_json(VIEW_PATH, {})
    print(f"views={len(p.get('views') or {})} updated_at={p.get('updated_at')}")
    out = evaluate(p)
    for a in out:
        print(a["level"], a["name"], a["label"], a["text"])
