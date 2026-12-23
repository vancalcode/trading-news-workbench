"""个股筛选：情绪 gate → 主线题材（概念/主题，或申万一级行业）→ 池内载体，输出 3~5 只候选与入场/止损/止盈。

三层漏斗（概念与行业两套口径共用同一套规则，只是"池子"的数据源不同）：
1. 情绪 gate：市场阶段属于 主升/发酵/修复，且盘面脉冲未给出可执行的减仓信号。
2. 主线层：当日主力 > 0、3 日主力 > 前 3 日主力（趋势未减弱）、位置分位 < 75、生命周期不在
   高潮/退潮、拥挤度 < 8、20 日宽度 >= 45；按主线评分取前 3 个。
   - 行业池：31 个申万一级行业（行业资金流 + 成分股等权合成）。
   - 概念池：同花顺热门概念（概念板块资金流/涨跌家数 + 概念成分股等权合成，成分不足时从
     同花顺概念页补全并缓存）。
3. 池内载体：复用 board_metrics.sector_stock_rank 的综合打分与硬门槛（非封板、5 日主力 > 0、
   流入 >= 3 日、5 日资金占成交 >= 3%、5 日强于板块），再叠加：当日涨幅 -2%~6%、5 日涨幅 < 15%、
   成交额 >= 2 亿、20 日位置 < 75；每个主线最多 2 只（最高分 + 首个不同角色），总计最多 5 只。

关键位（两种口径一致）：
- 止损位 = min(EMA20, 近 20 日最低收盘)（收盘跌破即逻辑失效）
- 入场位 = max(EMA20, MA5)（回踩参考，高于现价时取现价）
- 止盈位 = 近 20 日最高收盘；若现价已是 20 日高点，则取 1R 目标（2×现价 − 止损位）
"""
from __future__ import annotations

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA_DIR = Path("/Users/yans67/Documents/小盘量化/data")
MEMBERS_CACHE = BASE / "concept_members_cache.json"

_CACHE = {"ts": 0.0, "key": "", "data": None}
_CACHE_TTL = 60

STAGE_PASS = ("主升", "发酵", "修复")
PULSE_STOP = ("减仓", "大幅减仓")

THS_LIST_URL = "https://q.10jqka.com.cn/gn/detail/code/{code}/"
THS_PAGE_URL = "https://q.10jqka.com.cn/gn/detail/page/{page}/code/{code}/"
THS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://q.10jqka.com.cn/gn/",
}


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)


def _clamp(v, lo=0.0, hi=100.0, default=0.0):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _norm(code):
    s = str(code or "").strip().lower()
    if s.startswith(("sh", "sz", "bj")):
        return s
    if len(s) == 6 and s.isdigit():
        return ("sh" if s[0] == "6" else "bj" if s[0] in ("4", "8", "9") else "sz") + s
    return s


# ---------- 第1层：市场情绪 ----------

def _market(sentiment_db, pulse, cutoff):
    market = {
        "date": "", "stage": "情绪数据缺失", "strength": None, "effect": None,
        "position_cap": None, "confidence": "低", "actionable": False,
        "pending_switch": False, "breadth": {}, "pulse": None, "reason": "情绪数据未同步",
    }
    if not Path(sentiment_db).exists():
        return market
    conn = _ro(sentiment_db)
    try:
        breadth_row = conn.execute(
            "SELECT trade_date,limit_up_cnt,limit_down_cnt,broken_rate,max_boards,"
            "ladder_thickness,promote_rate,yest_limit_ret,first_board_prem "
            "FROM market_breadth_daily WHERE trade_date<=? ORDER BY trade_date DESC LIMIT 1",
            (cutoff,),
        ).fetchone()
        score_row = conn.execute(
            "SELECT trade_date,strength,effect,stage,position_cap,confidence,pending_switch "
            "FROM sentiment_score_daily WHERE trade_date<=? ORDER BY trade_date DESC LIMIT 1",
            (cutoff,),
        ).fetchone()
    finally:
        conn.close()
    if breadth_row:
        market["breadth"] = {
            "limit_up": breadth_row[1], "limit_down": breadth_row[2],
            "broken_rate": round((breadth_row[3] or 0) * 100, 1), "max_boards": breadth_row[4],
            "ladder_thickness": round((breadth_row[5] or 0) * 100, 1),
            "promote_rate": round((breadth_row[6] or 0) * 100, 1),
            "yest_limit_ret": round((breadth_row[7] or 0) * 100, 2),
            "first_board_prem": round((breadth_row[8] or 0) * 100, 2),
        }
    if score_row:
        ctx_date = str(score_row[0] or "")
        market.update({
            "date": ctx_date, "strength": score_row[1], "effect": score_row[2],
            "stage": score_row[3] or "情绪数据缺失", "position_cap": score_row[4],
            "confidence": score_row[5] or "低", "pending_switch": bool(score_row[6]),
            "actionable": True, "reason": "",
        })
        if cutoff and ctx_date != cutoff:
            market["reason"] = f"情绪数据日期为 {ctx_date}，落后于数据日 {cutoff}"
    pulse_sig = pulse.get("signal") or {}
    pulse_date = str(pulse.get("flow_time") or pulse.get("updated_at") or "")[:10]
    if pulse_sig and (not cutoff or pulse_date == cutoff):
        market["pulse"] = {
            "signal": pulse_sig.get("signal"), "actionable": bool(pulse_sig.get("actionable")),
            "reasons": pulse_sig.get("reasons") or [],
        }
    return market


def _gate(market):
    stage = market.get("stage") or ""
    if stage not in STAGE_PASS:
        return False, f"市场阶段「{stage}」不在可出手区间"
    pulse = market.get("pulse") or {}
    if pulse.get("actionable") and str(pulse.get("signal") or "") in PULSE_STOP:
        return False, f"盘面脉冲触发「{pulse.get('signal')}」"
    return True, ""


# ---------- 公共：个股关键位（入场 / 止损 / 止盈） ----------

def _ema(vals, n):
    if len(vals) < n:
        return None
    e = sum(vals[:n]) / n
    k = 2.0 / (n + 1)
    for v in vals[n:]:
        e = v * k + e * (1.0 - k)
    return e


def _price_ctx(code, day, max_bars=60):
    cc = code[2:] if code[:2].lower() in ("sh", "sz", "bj") else code
    db = DATA_DIR / "a_share_history.sqlite3"
    if not db.exists():
        return None
    conn = _ro(db)
    try:
        rows = conn.execute(
            "SELECT trade_date,qfq_close FROM stock_daily "
            "WHERE code=? AND trade_date<=? AND qfq_close IS NOT NULL AND qfq_close>0 "
            "ORDER BY trade_date DESC LIMIT ?", (cc, day, max_bars),
        ).fetchall()
    finally:
        conn.close()
    closes = [float(r[1]) for r in reversed(rows)]
    if len(closes) < 10:
        return None
    recent = closes[-20:]
    lo, hi = min(recent), max(recent)
    price = closes[-1]
    pos_pct = round((price - lo) / (hi - lo) * 100, 1) if hi > lo else 50.0
    ema20 = _ema(closes, 20)
    ma5 = sum(closes[-5:]) / min(5, len(closes))
    support = round(lo, 2)
    resistance = round(hi, 2)
    stop_loss = round(min(x for x in (ema20, support) if x is not None), 2)
    entry_candidates = [x for x in (ema20, ma5) if x is not None]
    entry = round(min(max(entry_candidates), price), 2) if entry_candidates else round(price, 2)
    take_profit = resistance if resistance > price * 1.005 else round(2 * price - stop_loss, 2)
    return {
        "pos_pct": pos_pct, "support": support, "resistance": resistance,
        "invalidation": stop_loss, "stop_loss": stop_loss, "entry": entry,
        "take_profit": take_profit, "ema20": round(ema20, 2) if ema20 else None,
        "ma5": round(ma5, 2), "price": round(price, 2),
    }


# ---------- 第2层A：主线行业 ----------

def _main_sectors(sectors, board_scores, llm):
    llm_rank = {str(x.get("name")): x.get("llm_rank") for x in (llm.get("rankings") or [])}
    ranked = sorted(
        sectors,
        key=lambda s: (
            0 if isinstance(llm_rank.get(s.get("name")), (int, float)) else 1,
            llm_rank.get(s.get("name")) if isinstance(llm_rank.get(s.get("name")), (int, float)) else 999,
            -(float(s.get("opportunity_score") or 0)),
        ),
    )
    main = []
    for s in ranked:
        nm = str(s.get("name") or "")
        p = s.get("position") or {}
        b = (board_scores or {}).get(nm) or {}
        if not nm:
            continue
        if float(s.get("today_main") or 0) <= 0:
            continue
        if "减弱" in str(s.get("trend") or ""):
            continue
        try:
            pos_pct = float(p.get("pos_pct"))
        except (TypeError, ValueError):
            continue
        if pos_pct >= 75:
            continue
        if str(p.get("action") or "") in ("减仓警惕", "规避"):
            continue
        if str(b.get("lifecycle") or "") in ("高潮", "退潮"):
            continue
        if float(b.get("crowding") or 0) >= 8:
            continue
        b20 = b.get("breadth_ma20")
        if b20 is None or float(b20) < 45:
            continue
        main.append({
            "kind": "industry", "name": nm, "llm_rank": llm_rank.get(nm),
            "rule_score": s.get("opportunity_score"), "score": b.get("score_v2"),
            "today_main_yi": round(float(s.get("today_main") or 0), 2),
            "trend": s.get("trend") or "", "pos_pct": round(pos_pct, 1),
            "action": p.get("action") or "", "breadth_ma20": b20,
            "breadth_ma60": b.get("breadth_ma60"), "crowding": b.get("crowding"),
            "lifecycle": b.get("lifecycle") or "",
            "five_day_flow_yi": b.get("five_day_flow_yi"),
            "flow_pos_days": b.get("flow_pos_days"),
        })
    return main[:3]


# ---------- 池内载体选择（行业 / 概念共用） ----------

def _carrier_row(code, name, theme, role, board_rank, score, change, ret5, main_yi, main_ratio,
                 flow5_yi, pos_days, amount_yi, turnover, sector_score, ctx, reasons):
    return {
        "code": code, "name": name, "industry": theme, "role": role, "sector_rank": board_rank,
        "score": score, "price": ctx["price"], "change": round(float(change or 0), 2),
        "return_5d": round(float(ret5), 2) if ret5 is not None else None,
        "main_net_yi": main_yi, "main_ratio": main_ratio, "flow5_yi": flow5_yi,
        "pos_days": pos_days, "pos_pct": ctx["pos_pct"],
        "amount_yi": amount_yi, "turnover": turnover, "sector_score": sector_score,
        "ema20": ctx["ema20"], "ma5": ctx["ma5"],
        "support": ctx["support"], "resistance": ctx["resistance"],
        "invalidation": ctx["invalidation"], "stop_loss": ctx["stop_loss"],
        "entry": ctx["entry"], "take_profit": ctx["take_profit"],
        "status": "主线候选", "watch_only": True, "concepts": [theme],
        "reasons": reasons + [f"5日主力 {float(flow5_yi or 0):+.2f}亿 · 流入 {pos_days} 日",
                              f"当日 {float(change or 0):+.2f}% · 5日 {float(ret5 or 0):+.2f}%"],
        "risks": [f"收盘跌破止损位 {ctx['stop_loss']} 视为逻辑失效"],
    }


def _select_from_leaders(leaders, theme, theme_score, day):
    pool = []
    for r in leaders or []:
        code = str(r.get("code") or "")
        if not code or r.get("sealed"):
            continue
        if float(r.get("flow5_yi") or 0) <= 0 or int(r.get("pos_days") or 0) < 3:
            continue
        chg = float(r.get("change") or 0)
        if not (-2.0 <= chg <= 6.0):
            continue
        ret5 = r.get("ret5")
        if ret5 is not None and float(ret5) >= 15.0:
            continue
        if float(r.get("amount_yi") or 0) < 2.0:
            continue
        ctx = _price_ctx(code, day)
        if not ctx or ctx["pos_pct"] >= 75:
            continue
        pool.append(_carrier_row(
            code, r.get("name") or "", theme, r.get("role") or "", r.get("rank"), r.get("score"),
            r.get("change"), ret5, r.get("main_yi"), r.get("main_ratio"), r.get("flow5_yi"),
            r.get("pos_days"), r.get("amount_yi"), r.get("turnover"), theme_score, ctx,
            [f"{theme} 主线（{theme_score} 分）", f"池内{r.get('role') or ''} #{r.get('rank')}（{r.get('score')} 分）"],
        ))
    if not pool:
        return []
    sel = [pool[0]]
    other = [x for x in pool if x.get("role") != sel[0].get("role")]
    if other:
        sel.append(other[0])
    return sel


def _sector_carriers(main_sectors, board_leaders, day):
    out = []
    for sec in main_sectors:
        out.extend(_select_from_leaders((board_leaders or {}).get(sec["name"]) or [],
                                        sec["name"], sec.get("score"), day))
    out.sort(key=lambda x: (-float(x.get("score") or 0), -float(x.get("main_net_yi") or 0)))
    seen = set()
    uniq = []
    for x in out:
        if x["code"] in seen:
            continue
        seen.add(x["code"])
        uniq.append(x)
        if len(uniq) >= 5:
            break
    for i, x in enumerate(uniq, 1):
        x["rank"] = i
    return uniq


# ---------- 第2层B / 第3层：主线概念（同花顺热门概念，规则镜像行业） ----------

def _concept_members(sentiment_db, snap_day):
    """概念 -> 成分股集合：DB 快照 + 本地缓存（同花顺概念页补全）。"""
    db_members = {}
    if Path(sentiment_db).exists():
        conn = _ro(sentiment_db)
        try:
            for bc, code in conn.execute(
                "SELECT board_code,code FROM concept_member WHERE snapshot_date=?", (snap_day,)
            ):
                db_members.setdefault(str(bc), set()).add(str(code))
        finally:
            conn.close()
    cache = _read_json(MEMBERS_CACHE, {})
    out = {}
    for bc, codes in db_members.items():
        extra = (cache.get(str(bc)) or {}).get("codes") or []
        out[str(bc)] = set(codes) | {str(c) for c in extra}
    return out, cache


def _concept_snapshot(sentiment_db, cutoff):
    if not Path(sentiment_db).exists():
        return [], ""
    conn = _ro(sentiment_db)
    try:
        day = conn.execute(
            "SELECT MAX(trade_date) FROM concept_board_daily WHERE trade_date<=?", (cutoff,)
        ).fetchone()[0]
        if not day:
            return [], ""
        rows = conn.execute(
            "SELECT board_code,board_name,pct_change,up_cnt,down_cnt,main_net_yi,turnover_yi,"
            "leader_code,leader_name,leader_pct FROM concept_board_daily "
            "WHERE trade_date=? ORDER BY pct_change DESC", (day,),
        ).fetchall()
    finally:
        conn.close()
    boards = [{
        "board_code": str(r[0]), "name": str(r[1]), "pct_change": float(r[2] or 0),
        "up": int(r[3] or 0), "down": int(r[4] or 0),
        "board_main_yi": float(r[5] or 0), "board_turnover_yi": float(r[6] or 0),
        "leader_code": str(r[7] or ""), "leader_name": str(r[8] or ""),
        "leader_pct": float(r[9] or 0),
    } for r in rows]
    return boards, str(day)


def _concept_pos(mem, bars, bar_dates, day, n=20):
    """概念等权指数近 n 日位置分位（0-100）。"""
    if day not in bar_dates:
        return None
    idx = bar_dates.index(day)
    dates = bar_dates[idx: idx + n + 1]
    if len(dates) < 5:
        return None
    dates = list(reversed(dates))
    nav = [1.0]
    for i in range(1, len(dates)):
        prev, cur = dates[i - 1], dates[i]
        rets = []
        for c in mem:
            ser = bars.get(c) or {}
            a = (ser.get(prev) or {}).get("close")
            b = (ser.get(cur) or {}).get("close")
            if a and b and float(a) > 0:
                rets.append(float(b) / float(a) - 1.0)
        r = sum(rets) / len(rets) if rets else 0.0
        nav.append(nav[-1] * (1.0 + r))
    lo, hi = min(nav), max(nav)
    return round((nav[-1] - lo) / (hi - lo) * 100, 1) if hi > lo else 50.0


def _concept_metrics(boards, members_map, raw, day):
    """按行业同一套口径计算概念指标（等权指数 + 成分资金 + 宽度 + 生命周期 + 拥挤 + 评分）。"""
    import board_metrics as bm

    bars, flow, bar_dates, fdates = raw["bars"], raw["flow"], raw["bar_dates"], raw["flow_dates"]
    limit_day = raw["limit_day"]
    if not fdates or day not in bar_dates:
        return []
    base = {}
    for b in boards:
        nm = b["name"]
        mem = {_norm(c) for c in (members_map.get(b["board_code"]) or set())}
        if len(mem) < 10:
            continue
        fm = bm._sector_flow_rank_metrics(mem, flow, fdates)
        main_day = [sum((flow.get(c) or {}).get(d, {}).get("main", 0.0) for c in mem) / 1e8
                    for d in fdates[:6]]
        while len(main_day) < 6:
            main_day.append(0.0)
        d3 = sum(main_day[:3])
        p3 = sum(main_day[3:6])
        b20, b60, valid = bm._ma_breadth(mem, bars, bar_dates, day)
        idx = bar_dates.index(day)
        prev_b20 = bm._ma_breadth(mem, bars, bar_dates, bar_dates[idx + 3])[0] if idx + 3 < len(bar_dates) else None
        ret3 = bm._sector_ret(mem, bars, bar_dates, day, 3)
        ret5 = bm._sector_ret(mem, bars, bar_dates, day, 5)
        ret20 = bm._sector_ret(mem, bars, bar_dates, day, 20)
        pct1 = bm._sector_daily_pct(mem, bars, bar_dates, day)
        pos = _concept_pos(mem, bars, bar_dates, day, 20)
        coef, stage, age = bm._lifecycle(nm, mem, limit_day, fdates, pos)
        base[nm] = {
            "kind": "concept", "board_code": b["board_code"], "name": nm, "members": mem,
            "today_main_yi": round(main_day[0], 2), "d3_yi": round(d3, 2),
            "d5_yi": round(sum(main_day[:5]), 2), "prev3_yi": round(p3, 2),
            "trend": "增强" if d3 > p3 else "减弱",
            "fm": fm, "b20": b20, "b60": b60, "valid": valid, "prev_b20": prev_b20,
            "ret3": ret3, "ret5": ret5, "ret20": ret20, "pct1": pct1,
            "pos_pct": pos, "coef": coef, "lifecycle": stage, "theme_age": age,
            "board_pct": b["pct_change"], "up": b["up"], "down": b["down"],
            "board_turnover_yi": b["board_turnover_yi"],
            "leader_name": b["leader_name"], "leader_pct": b["leader_pct"],
            "member_count": len(mem),
        }
    if not base:
        return []
    vals = list(base.values())
    d3_vals = [v["d3_yi"] for v in vals]
    d5_vals = [v["d5_yi"] for v in vals]
    r3_vals = [v["ret3"] for v in vals if v["ret3"] is not None]
    r5_vals = [v["ret5"] for v in vals if v["ret5"] is not None]
    amt_vals = [v["fm"]["amount_yi"] for v in vals]
    lu_all = limit_day.get(day) or {}
    lu_total = max(1, len(lu_all))
    bd = raw.get("breadth") or {}
    for nm, v in base.items():
        flow_score = 0.5 * bm._pct_rank(v["d3_yi"], d3_vals) + 0.5 * bm._pct_rank(v["d5_yi"], d5_vals)
        breadth_score = 0.5 * bm._clamp(v["b20"], default=50.0) + 0.5 * bm._clamp(v["b60"], default=50.0)
        mom_score = 0.5 * bm._pct_rank(v["ret3"], r3_vals) + 0.5 * bm._pct_rank(v["ret5"], r5_vals)
        flow_delta = bm._clamp(50 + (v["d3_yi"] - v["prev3_yi"]) / (abs(v["prev3_yi"]) + 10.0) * 50, default=50.0)
        p_delta = bm._clamp(50 + (v["pct1"] or 0) * 12, default=50.0)
        b_delta = bm._clamp(50 + ((v["b20"] or 50) - (v["prev_b20"] if v["prev_b20"] is not None else 50)) * 2.5, default=50.0)
        delta_score = (flow_delta + p_delta + b_delta) / 3.0
        quality = 10.0 * min(1.0, len(v["members"]) / 20.0) * (1.0 if v["fm"]["pos_days"] >= 3 else 0.75)
        base_score = (0.30 * flow_score + 0.30 * breadth_score + 0.15 * mom_score
                      + 0.15 * delta_score + quality)
        crowd = (bm._clamp(v["pos_pct"], default=40.0) / 100.0 * 4.0
                 + bm._pct_rank(v["fm"]["amount_yi"], amt_vals) / 100.0 * 3.0
                 + min(1.0, sum(1 for c in v["members"] if c in lu_all) / lu_total) * 3.0)
        overnight = (bm._clamp(bd.get("broken_rate"), default=0.0) / 100.0 * 5.0
                     + (2.0 if (bd.get("max_boards") or 0) >= 6 else 0.0)
                     + (3.0 if (v["pos_pct"] or 0) >= 85 else 0.0))
        v["score"] = round(bm._clamp((base_score - crowd - overnight) * v["coef"]), 1)
        v["crowding"] = round(crowd, 1)
        v["overnight"] = round(overnight, 1)
        v["breadth_ma20"] = v["b20"]
        v["breadth_ma60"] = v["b60"]
        v["five_day_flow_yi"] = round(v["fm"]["main5_yi"], 2)
        v["flow_pos_days"] = v["fm"]["pos_days"]
        v["flow_streak"] = v["fm"]["streak"]
        v["pct_change"] = v["board_pct"]
        v["main_net_yi"] = v["today_main_yi"]
        v["flow_ratio"] = (round(v["today_main_yi"] / v["board_turnover_yi"] * 100, 1)
                           if v["board_turnover_yi"] else None)
        v["score_v2"] = v["score"]
        fails = []
        if v["today_main_yi"] <= 0:
            fails.append(f"主力{v['today_main_yi']:+.1f}亿<=0")
        if v["trend"] == "减弱":
            fails.append("趋势减弱")
        if v["pos_pct"] is None or v["pos_pct"] >= 75:
            fails.append(f"位置{v['pos_pct']}>=75")
        if v["lifecycle"] in ("高潮", "退潮"):
            fails.append(f"生命周期{v['lifecycle']}")
        if v["crowding"] >= 8:
            fails.append(f"拥挤{v['crowding']}>=8")
        if v["b20"] is None or v["b20"] < 45:
            fails.append(f"20日宽度{v['b20']}<45")
        v["fails"] = fails
        v["passed"] = not fails
    return sorted(base.values(), key=lambda x: -(x["score"] or 0))


def _truncate_raw(raw, day):
    """把全量 raw 截断到指定交易日（用于历史回放）。"""
    out = dict(raw)
    out["flow_dates"] = [d for d in raw["flow_dates"] if d <= day]
    out["bar_dates"] = [d for d in raw["bar_dates"] if d <= day]
    out["bars"] = {c: {d: v for d, v in ser.items() if d <= day} for c, ser in raw["bars"].items()}
    out["flow"] = {c: {d: v for d, v in ser.items() if d <= day} for c, ser in raw["flow"].items()}
    return out


def _concept_carriers(main_concepts, raw, day):
    import board_metrics as bm

    out = []
    for sec in main_concepts:
        nm = sec["name"]
        mem = sec["members"]
        sub = dict(raw)
        sub["sw"] = {c: nm for c in mem}
        sub["names"] = [nm]
        leaders = bm.sector_stock_rank(nm, raw=sub, scores={nm: {"score_v2": sec["score"]}}, top_n=10)
        out.extend(_select_from_leaders(leaders, nm, sec["score"], day))
    out.sort(key=lambda x: (-float(x.get("score") or 0), -float(x.get("main_net_yi") or 0)))
    seen = set()
    uniq = []
    for x in out:
        if x["code"] in seen:
            continue
        seen.add(x["code"])
        uniq.append(x)
        if len(uniq) >= 5:
            break
    for i, x in enumerate(uniq, 1):
        x["rank"] = i
    return uniq


# ---------- 概念成分补全（同花顺概念页） ----------

def _fetch_text(url):
    import requests
    r = requests.get(url, headers=THS_HEADERS, timeout=8)
    r.encoding = "gbk"
    return r.text


def _parse_members(html):
    import re
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) >= 6 and cells[0].isdigit():
            code = re.sub(r"\D", "", cells[1])
            if len(code) == 6:
                rows.append(code)
    return rows


def _fetch_concept_members(board_code, max_pages=40):
    """抓取某个同花顺概念的全部分页成分（涨幅降序）。"""
    import re
    first = _fetch_text(THS_LIST_URL.format(code=board_code))
    total = 1
    m = re.search(r"page_info[^>]*>\s*\d+\s*/\s*(\d+)", first)
    if m:
        total = min(max_pages, int(m.group(1)))
    codes = _parse_members(first)
    pages = list(range(2, total + 1))
    if pages:
        def one(p):
            return _parse_members(_fetch_text(THS_PAGE_URL.format(page=p, code=board_code)))
        with ThreadPoolExecutor(max_workers=4) as ex:
            for part in ex.map(one, pages):
                codes.extend(part)
    seen = []
    for c in codes:
        if c not in seen:
            seen.append(c)
    return seen, total


def sync_concept_members(board_codes=None, force=False):
    """补全概念成分并写入本地缓存（按概念代码保存最新全量成分）。"""
    boards, _ = _concept_snapshot(DATA_DIR / "sentiment_history.sqlite3", "9999-12-31")
    cache = _read_json(MEMBERS_CACHE, {})
    targets = [b for b in boards if not board_codes or b["board_code"] in board_codes]
    if board_codes:
        known = {b["board_code"] for b in targets}
        for c in board_codes:
            if c not in known:
                targets.append({"board_code": c, "name": (cache.get(c) or {}).get("name") or c})
    done = []
    for b in targets:
        code = b["board_code"]
        have = (cache.get(code) or {}).get("codes") or []
        if have and len(have) > 30 and not force:
            continue
        try:
            codes, pages = _fetch_concept_members(code)
            if len(codes) >= 10:
                cache[code] = {"name": b["name"], "codes": codes,
                               "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                done.append({"code": code, "name": b["name"], "members": len(codes), "pages": pages})
        except Exception as exc:
            done.append({"code": code, "name": b["name"], "error": f"{type(exc).__name__}: {exc}"})
    try:
        MEMBERS_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return done


# ---------- 组装 ----------

def build(force=False, mode="concept", day=None, sync=False):
    mode = "industry" if str(mode).lower() in ("industry", "sector", "行业") else "concept"
    cache_key = f"{mode}|{day or ''}"
    now = time.time()
    if not force and _CACHE["data"] is not None and _CACHE["key"] == cache_key and now - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["data"]

    ff = _read_json(BASE / "fund_flow.json", {})
    llm = _read_json(BASE / "sector_llm.json", {})
    pulse = _read_json(BASE / "market_pulse.json", {})
    sentiment_db = DATA_DIR / "sentiment_history.sqlite3"

    data_date = str(day or ff.get("data_date") or "")
    if not data_date:
        conn = _ro(DATA_DIR / "a_share_history.sqlite3")
        try:
            data_date = str(conn.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()[0] or "")
        finally:
            conn.close()

    market = _market(sentiment_db, pulse, data_date)
    gate_ok, gate_reason = _gate(market)

    warnings = []
    main_list = []
    theme_board = []
    candidates = []

    if mode == "concept":
        import board_metrics as bm
        raw_all = bm._load_raw()
        boards, snap_day = _concept_snapshot(sentiment_db, data_date)
        cutoff = snap_day or data_date
        raw = _truncate_raw(raw_all, cutoff)
        members_map, cache = _concept_members(sentiment_db, snap_day)
        if sync and boards:
            sync_concept_members([b["board_code"] for b in boards])
            members_map, cache = _concept_members(sentiment_db, snap_day)
        if snap_day and snap_day != data_date:
            warnings.append(f"概念快照日期为 {snap_day}，落后于数据日 {data_date}")
        if day:
            approx = [b["name"] for b in boards
                      if str((cache.get(b["board_code"]) or {}).get("fetched_at") or "")[:10] not in ("", snap_day)
                      and len(members_map.get(b["board_code"]) or []) > 30]
            if approx:
                warnings.append(f"{len(approx)} 个概念成分用最新全量快照近似")
        ups = _concept_metrics(boards, members_map, raw, cutoff)
        theme_board = [{k: b.get(k) for k in ("name", "score", "board_pct", "pct_change",
                                              "today_main_yi", "main_net_yi", "flow_ratio",
                                              "up", "down", "leader_name", "leader_pct", "trend",
                                              "pos_pct", "lifecycle", "crowding", "breadth_ma20",
                                              "five_day_flow_yi", "member_count", "passed", "fails")}
                       for b in ups]
        if gate_ok:
            picked = [b for b in ups if b["passed"]][:3]
            main_list = picked
            if picked:
                candidates = _concept_carriers(picked, raw, cutoff)
            elif ups and all(b.get("member_count", 0) <= 50 for b in ups):
                pos_killed = [b for b in ups if any(str(f).startswith("位置") for f in b.get("fails") or [])]
                if pos_killed:
                    warnings.append(
                        "概念成分目前只取到同花顺前 50 只（按当日涨幅降序），20 日位置自然贴在 100，"
                        f"{len(pos_killed)}/{len(ups)} 个概念因此被位置条件否掉；补全全量成分后口径才真正等同行业"
                    )
    else:
        import board_metrics
        sectors = ff.get("sectors") or []
        board = board_metrics.build_all() if sectors else {}
        board_scores = board.get("sectors") or {}
        board_leaders = board.get("leaders") or {}
        if gate_ok:
            main_list = _main_sectors(sectors, board_scores, llm)
            if main_list:
                candidates = _sector_carriers(main_list, board_leaders, data_date)
        if not data_date:
            data_date = str(board.get("data_date") or "")

    if not market.get("actionable"):
        warnings.append(market.get("reason") or "市场情绪数据缺失")
    elif market.get("reason"):
        warnings.append(market["reason"])
    if mode == "industry" and ff.get("stale"):
        warnings.append("板块资金流数据有延迟")
    if gate_ok and not main_list:
        warnings.append("情绪放行，但当日没有满足条件的主线" + ("概念" if mode == "concept" else "行业"))
    if gate_ok and main_list and not candidates:
        warnings.append("主线已出，但池内没有满足位置/涨幅/成交额条件的载体")

    out = {
        "ok": True, "mode": mode,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_date": data_date,
        "market": market,
        "gate": {"ok": gate_ok, "stage": market.get("stage"), "reason": gate_reason},
        "mood_restrict": not gate_ok,
        "main_sectors": main_list,
        "main_concepts": main_list if mode == "concept" else [],
        "theme_board": theme_board,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "watch_only": True,
        "warnings": list(dict.fromkeys(w for w in warnings if w)),
        "data_quality": {
            "market": "fresh" if market.get("actionable") else "stale",
            "fund_flow": "stale" if ff.get("stale") else "fresh",
            "sentiment_date": market.get("date"),
            "data_date": data_date,
        },
        "method": "情绪 gate → 主线（主力>0、3日>前3日、位置<75、非高潮退潮、拥挤<8、20日宽度≥45）"
                  "→ 池内载体（非封板、5日资金>0且流入≥3日、当日-2%~6%、5日<15%、成交≥2亿、20日位置<75）"
                  "；关键位：止损=min(EMA20,20日低点)、入场=max(EMA20,MA5)、止盈=20日高点或1R目标",
    }
    _CACHE.update(ts=now, key=cache_key, data=out)
    return out


if __name__ == "__main__":
    import sys as _sys
    _mode, _day, _sync, _codes = "concept", None, False, None
    for i, a in enumerate(_sys.argv[1:], 1):
        if a in ("--mode", "-m") and i < len(_sys.argv) - 1:
            _mode = _sys.argv[i + 1]
        if a in ("--day", "-d") and i < len(_sys.argv) - 1:
            _day = _sys.argv[i + 1]
        if a == "--sync":
            _sync = True
        if a == "--sync-codes" and i < len(_sys.argv) - 1:
            _codes = _sys.argv[i + 1].split(",")
    if _codes is not None:
        print(json.dumps(sync_concept_members(_codes), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(build(force=True, mode=_mode, day=_day, sync=_sync), ensure_ascii=False, indent=2))
