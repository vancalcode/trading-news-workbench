#!/usr/bin/env python3
"""板块观察评分增强（图1 板块评分 + 图2 板内选龙头），只读 data-infra 现有 SQLite。

定位：只输出客观分数、分位、角色标签与分项数据，不生成买卖/加减仓建议。
数据源（全部已有，不新增下载）：
  - fund_flow.json                     31 个申万一级行业当日资金流、d3/d5、position
  - fund_flow.sqlite3:industry_flow    个股逐日 net/main/amount
  - a_share_history.sqlite3:stock_daily 个股逐日 qfq_close/pct_change/amount/turnover_pct
  - sw_industry.sqlite3:sw_industry_map 个股 -> 申万一级行业
  - sentiment_history.sqlite3:limit_up_event / market_breadth_daily
  - sector_tracking.sqlite3:sector_news 新闻热度修正

图1 板块评分（满分 100，再乘生命周期系数，扣拥挤/隔夜）：
  3/5日资金流强度 30 · MA20/MA60 板块广度 30 · 3/5日涨幅动量 15 ·
  资金/涨幅/广度变化 15 · 数据质量 10 · 新闻热度 ±4 · 拥挤 -10 · 隔夜 -10

图2 板内选龙头（板内分位加权，0-100）：
  5日涨幅分位 20% · 3日涨幅分位 12% · 5日净流入排名 20% ·
  净流入占成交额 12% · 成交额分位 6% + 换手分位 6% ·
  资金连续流入 8% · 主动跑赢板块 6% · 启动早晚 4% ·
  持续领涨 4% · 下跌修复 2%
  硬门槛：5日累计资金为正、至少3日资金流入、跑赢板块、强度靠前、资金领涨或容量中军。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA_DIR = Path("/Users/yans67/Documents/小盘量化/data")
_CACHE = {"date": "", "ts": 0.0, "data": None}
_TTL = 300
_lock = threading.Lock()


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)


def _norm_sym(raw):
    """统一成带市场前缀代码，与 fund_flow / 前端 K 线口径一致。"""
    s = str(raw or "").strip().lower()
    if s.startswith(("sh", "sz", "bj")):
        return s
    if len(s) == 6 and s.isdigit():
        return ("sh" if s[0] == "6" else "bj" if s[0] in ("4", "8", "9") else "sz") + s
    return s


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _pct_rank(val, values):
    """板内分位 0-100；并列取平均。"""
    if val is None or not values:
        return 50.0
    try:
        v = float(val)
    except (TypeError, ValueError):
        return 50.0
    lo = sum(1 for x in values if x < v)
    eq = sum(1 for x in values if x == v)
    n = len(values)
    return (lo + (eq - 1) / 2.0) / max(1, n - 1) * 100.0


def _clamp(v, lo=0.0, hi=100.0, default=0.0):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _load_raw():
    """一次性读出计算所需的全部原始表，按数据日缓存。"""
    ff = _read_json(BASE / "fund_flow.json", {})
    sectors = ff.get("sectors") or []
    data_date = str(ff.get("data_date") or "")
    names = [str(s.get("name") or "") for s in sectors]
    name_set = set(names)

    # 行业成分股映射
    sw = {}
    p = DATA_DIR / "sw_industry.sqlite3"
    if p.exists():
        c = _ro(p)
        try:
            for code, l1 in c.execute("SELECT code,sw_l1 FROM sw_industry_map"):
                if str(l1 or "") in name_set:
                    sw[_norm_sym(code)] = str(l1)
        finally:
            c.close()
    codes = set(sw)

    # 个股逐日资金流（最近 12 个交易日）
    flow = {}
    flow_dates = []
    p = DATA_DIR / "fund_flow.sqlite3"
    if p.exists():
        c = _ro(p)
        try:
            flow_dates = [r[0] for r in c.execute(
                "SELECT DISTINCT date FROM industry_flow ORDER BY date DESC LIMIT 12")]
            if flow_dates:
                q = ("SELECT date,symbol,name,main,net,amount FROM industry_flow "
                     "WHERE date>=? AND date<=?")
                for day, sym, name, main, net, amount in c.execute(q, (flow_dates[-1], flow_dates[0])):
                    sym = str(sym)
                    if sym not in codes:
                        continue
                    flow.setdefault(sym, {})[str(day)] = {
                        "name": name, "main": float(main or 0),
                        "net": float(net or 0), "amount": float(amount or 0),
                    }
        finally:
            c.close()

    # 个股日线（最近 70 个交易日，够算 MA60 与 5 日涨幅）
    bars = {}
    bar_dates = []
    p = DATA_DIR / "a_share_history.sqlite3"
    if p.exists():
        c = _ro(p)
        try:
            bar_dates = [r[0] for r in c.execute(
                "SELECT DISTINCT trade_date FROM stock_daily ORDER BY trade_date DESC LIMIT 70")]
            if bar_dates:
                chunk = 800
                code_list = [s[2:] if s.startswith(("sh", "sz", "bj")) else s for s in codes]
                for i in range(0, len(code_list), chunk):
                    part = code_list[i:i + chunk]
                    marks = ",".join("?" for _ in part)
                    q = (f"SELECT code,trade_date,qfq_close,pct_change,amount,turnover_pct "
                         f"FROM stock_daily WHERE trade_date>=? AND code IN ({marks})")
                    for code, day, qfq, pct, amt, turn in c.execute(q, [bar_dates[-1]] + part):
                        bars.setdefault(_norm_sym(code), {})[str(day)] = {
                            "close": qfq, "pct": pct, "amount": amt,
                            "turnover": turn,
                        }
        finally:
            c.close()

    # 涨停与情绪（启动早晚 / 拥挤度 / 隔夜风险）
    limit_day = {}
    limit_streak = {}
    breadth = {}
    p = DATA_DIR / "sentiment_history.sqlite3"
    if p.exists():
        c = _ro(p)
        try:
            for day, code, boards, one_word, broken in c.execute(
                "SELECT trade_date,code,consecutive_boards,is_one_word,is_broken "
                "FROM limit_up_event WHERE trade_date>=? ORDER BY trade_date DESC",
                (bar_dates[-12] if bar_dates else data_date,)
            ):
                d = str(day)
                sym = _norm_sym(code)
                limit_day.setdefault(d, {})[sym] = {
                    "boards": int(boards or 0), "one_word": bool(one_word), "broken": bool(broken)}
                limit_streak.setdefault(sym, []).append(d)
            row = c.execute(
                "SELECT trade_date,broken_rate,max_boards,ladder_thickness,limit_up_cnt "
                "FROM market_breadth_daily ORDER BY trade_date DESC LIMIT 1").fetchone()
            if row:
                breadth = {"trade_date": row[0], "broken_rate": row[1], "max_boards": row[2],
                           "ladder_thickness": row[3], "limit_up_cnt": row[4]}
        finally:
            c.close()

    # 新闻热度（近 48 小时，按行业名在标题/关联股行业中出现计数）
    news_hits = {}
    p = DATA_DIR / "sector_tracking.sqlite3"
    if p.exists():
        c = _ro(p)
        try:
            rows = c.execute("SELECT title,fields,stocks FROM sector_news ORDER BY ts DESC LIMIT 160").fetchall()
            for title, fields, stocks in rows:
                hit = set()
                t = str(title or "")
                for nm in name_set:
                    if nm and nm in t:
                        hit.add(nm)
                try:
                    for f in json.loads(fields or "[]"):
                        fn = str((f or {}).get("name") or "")
                        if fn in name_set:
                            hit.add(fn)
                        for nm in name_set:
                            if nm and nm in fn:
                                hit.add(nm)
                    for st in json.loads(stocks or "[]"):
                        code = str((st or {}).get("code") or "")
                        if code in sw:
                            hit.add(sw[code])
                except Exception:
                    pass
                for nm in hit:
                    news_hits[nm] = news_hits.get(nm, 0) + 1
        finally:
            c.close()

    return {
        "ff": ff, "data_date": data_date, "sectors": sectors, "names": names,
        "sw": sw, "flow": flow, "flow_dates": flow_dates,
        "bars": bars, "bar_dates": bar_dates, "limit_day": limit_day,
        "limit_streak": limit_streak, "breadth": breadth, "news_hits": news_hits,
    }


def _ret(bar_map, day, n):
    """n 日涨幅（前复权收盘）；bar_map 为 {日期: {close:...}}。"""
    ds = sorted(bar_map)
    if day not in bar_map or len(ds) < n + 1 or ds[-1] != day:
        return None
    a = (bar_map.get(ds[-n - 1]) or {}).get("close")
    b = (bar_map.get(day) or {}).get("close")
    if not a or not b:
        return None
    return (float(b) / float(a) - 1) * 100.0


def _ma_breadth(members, bars, bar_dates, day):
    """成分股站上 MA20 / MA60 的占比（0-100）。"""
    if not bar_dates or day not in bar_dates:
        return None, None, 0
    idx = bar_dates.index(day)
    above20 = above60 = valid = 0
    for code in members:
        ser = bars.get(code) or {}
        dlist = sorted(d for d in ser if d <= day)
        if len(dlist) < 20:
            continue
        closes = [float(ser[d]["close"] or 0) for d in dlist]
        if closes[-1] <= 0:
            continue
        valid += 1
        if closes[-1] > sum(closes[-20:]) / 20.0:
            above20 += 1
        if len(closes) >= 60 and closes[-1] > sum(closes[-60:]) / 60.0:
            above60 += 1
        elif len(closes) < 60:
            above60 += 1 if closes[-1] > sum(closes) / len(closes) else 0
    if not valid:
        return None, None, 0
    return round(above20 / valid * 100, 1), round(above60 / valid * 100, 1), valid


def _sector_daily_pct(members, bars, bar_dates, day):
    """板块当日等权涨跌（%）。"""
    ser = []
    for code in members:
        v = (bars.get(code) or {}).get(day, {}).get("pct")
        if v is not None:
            ser.append(float(v))
    return sum(ser) / len(ser) if ser else None


def _sector_ret(members, bars, bar_dates, day, n):
    """板块 n 日等权累计涨幅（bar_dates 倒序，最新在前）。"""
    if day not in bar_dates:
        return None
    idx = bar_dates.index(day)
    if idx + n >= len(bar_dates):
        return None
    prev = bar_dates[idx + n]
    vals = []
    for code in members:
        s = bars.get(code) or {}
        a, b = s.get(prev, {}).get("close"), s.get(day, {}).get("close")
        if a and b and float(a) > 0:
            vals.append((float(b) / float(a) - 1) * 100.0)
    return sum(vals) / len(vals) if vals else None


def _sector_flow_sum(members, flow, fdates, n):
    """板块近 n 个交易日主力净额合计（亿元）与日序列。"""
    days = fdates[:n]
    vals = []
    for d in days:
        tot = sum((flow.get(c) or {}).get(d, {}).get("main", 0.0) for c in members)
        vals.append(tot / 1e8)
    return sum(vals), vals


def _sector_flow_rank_metrics(members, flow, fdates):
    """近 5 日：资金为正天数、连续流入天数、5日累计净流入、净流入占成交额、成交额合计。"""
    days = fdates[:5]
    pos_days = 0
    streak = 0
    main5 = 0.0
    amt5 = 0.0
    for d in days:
        m = sum((flow.get(c) or {}).get(d, {}).get("main", 0.0) for c in members)
        a = sum((flow.get(c) or {}).get(d, {}).get("amount", 0.0) for c in members)
        main5 += m
        amt5 += a
        if m > 0:
            pos_days += 1
    for d in fdates:
        m = sum((flow.get(c) or {}).get(d, {}).get("main", 0.0) for c in members)
        if m > 0:
            streak += 1
        else:
            break
    return {"pos_days": pos_days, "streak": streak, "main5_yi": main5 / 1e8,
            "main_ratio": (main5 / amt5 * 100) if amt5 > 0 else 0.0,
            "amount_yi": amt5 / 1e8}


def _lifecycle(sector_name, members, limit_day, fdates, pos_pct):
    """题材年龄 -> 生命周期系数（启动 1.0 / 发酵 1.1 / 高潮 0.8 / 退潮 0.5）。"""
    days = fdates[:8]
    hot = [d for d in days if any(c in (limit_day.get(d) or {}) for c in members)]
    age = len(hot)
    if (pos_pct or 0) >= 88 and age >= 4:
        return 0.5, "退潮/高位", age
    if age <= 1:
        return 1.0, "启动", age
    if age <= 3:
        return 1.1, "发酵", age
    if age <= 6:
        return 0.8, "高潮", age
    return 0.5, "退潮", age


def sector_scores(raw=None):
    """图1：31 个行业的客观评分增强，返回 {行业名: {...}}。"""
    raw = raw or _load_raw()
    sectors, sw, bars = raw["sectors"], raw["sw"], raw["bars"]
    bar_dates, flow, fdates = raw["bar_dates"], raw["flow"], raw["flow_dates"]
    day = fdates[0] if fdates else (bar_dates[0] if bar_dates else "")
    if not day:
        return {}

    members_by = {nm: set() for nm in raw["names"]}
    for code, nm in sw.items():
        members_by.setdefault(nm, set()).add(code)

    # 先算全市场基础量，供板间分位使用
    base = {}
    for nm in raw["names"]:
        mem = members_by.get(nm) or set()
        s = next((x for x in sectors if x.get("name") == nm), {})
        d3 = (s.get("d3") or {}).get("recent")
        d5 = (s.get("d5") or {}).get("recent")
        b20, b60, valid = _ma_breadth(mem, bars, bar_dates, day)
        ret3 = _sector_ret(mem, bars, bar_dates, day, 3)
        ret5 = _sector_ret(mem, bars, bar_dates, day, 5)
        pct1 = _sector_daily_pct(mem, bars, bar_dates, day)
        fm = _sector_flow_rank_metrics(mem, flow, fdates)
        base[nm] = {"d3": d3, "d5": d5, "b20": b20, "b60": b60, "valid": valid,
                    "ret3": ret3, "ret5": ret5, "pct1": pct1, "fm": fm,
                    "sector": s, "members": mem}

    d3_vals = [v["d3"] for v in base.values() if v["d3"] is not None]
    d5_vals = [v["d5"] for v in base.values() if v["d5"] is not None]
    r3_vals = [v["ret3"] for v in base.values() if v["ret3"] is not None]
    r5_vals = [v["ret5"] for v in base.values() if v["ret5"] is not None]
    amt_vals = [v["fm"]["amount_yi"] for v in base.values()]
    lu_all = (raw["limit_day"].get(day) or {})

    out = {}
    for nm, v in base.items():
        s = v["sector"]
        pos = s.get("position") or {}
        pos_pct = pos.get("pos_pct")
        mem = v["members"]
        # 1) 3/5 日资金流强度 30 分
        flow_score = 0.5 * _pct_rank(v["d3"], d3_vals) + 0.5 * _pct_rank(v["d5"], d5_vals)
        # 2) MA20 / MA60 板块广度 30 分
        breadth_score = 0.5 * _clamp(v["b20"], default=50.0) + 0.5 * _clamp(v["b60"], default=50.0)
        # 3) 3/5 日涨幅动量 15 分
        mom_score = 0.5 * _pct_rank(v["ret3"], r3_vals) + 0.5 * _pct_rank(v["ret5"], r5_vals)
        # 4) 资金 / 涨幅 / 广度变化 15 分
        d3_chg = (s.get("d3") or {}).get("delta_pct")
        trend_bonus = 100.0 if (s.get("d3") or {}).get("trend") == "增强" else (45.0 if (s.get("d3") or {}).get("trend") == "持平" else 15.0)
        flow_delta = _clamp(50 + (float(d3_chg or 0) / 200.0) * 50, default=50.0) if d3_chg is not None else trend_bonus
        prev_breadth = None
        if day in bar_dates:
            ix = bar_dates.index(day)
            if ix + 3 < len(bar_dates):
                prev_breadth = _ma_breadth(mem, bars, bar_dates, bar_dates[ix + 3])[0]
        b_delta = _clamp(50 + ((v["b20"] or 50) - (prev_breadth or 50)) * 2.5, default=50.0)
        p_delta = _clamp(50 + (v["pct1"] or 0) * 12, default=50.0)
        delta_score = (flow_delta + p_delta + b_delta) / 3.0
        # 5) 数据质量 10 分
        cover = min(1.0, len(mem) / 20.0) if mem else 0.0
        quality = 10.0 * cover * (1.0 if v["fm"]["pos_days"] >= 3 else 0.75)
        base_score = (0.30 * flow_score + 0.30 * breadth_score
                      + 0.15 * mom_score + 0.15 * delta_score + quality)
        # 6) 新闻热度修正 ±4
        hits = raw["news_hits"].get(nm, 0)
        news_mod = min(4.0, hits * 0.8) - (2.0 if hits == 0 else 0.0)
        # 7) 人气拥挤惩罚 -10（位置 + 成交额占比 + 涨停占比）
        crowd = (_clamp(pos_pct, default=40.0) / 100.0 * 4.0
                 + _pct_rank(v["fm"]["amount_yi"], amt_vals) / 100.0 * 3.0
                 + min(1.0, sum(1 for c in mem if c in lu_all) / max(1, len(lu_all))) * 3.0)
        # 8) 隔夜风险 -10（炸板率 + 连板高度 + 高位）
        bd = raw["breadth"] or {}
        overnight = (_clamp(bd.get("broken_rate"), default=0.0) / 100.0 * 5.0
                     + (2.0 if (bd.get("max_boards") or 0) >= 6 else 0.0)
                     + (3.0 if (pos_pct or 0) >= 85 else 0.0))
        coef, stage, age = _lifecycle(nm, mem, raw["limit_day"], fdates, pos_pct)
        final = round(_clamp((base_score + news_mod - crowd - overnight) * coef), 1)
        out[nm] = {
            "score_v2": final, "base_score": round(base_score, 1),
            "sub": {
                "flow": round(0.30 * flow_score, 1), "breadth": round(0.30 * breadth_score, 1),
                "momentum": round(0.15 * mom_score, 1), "delta": round(0.15 * delta_score, 1),
                "quality": round(quality, 1), "news_mod": round(news_mod, 1),
                "crowding": round(-crowd, 1), "overnight": round(-overnight, 1),
            },
            "breadth_ma20": v["b20"], "breadth_ma60": v["b60"], "valid_stocks": v["valid"],
            "crowding": round(crowd, 1), "overnight": round(overnight, 1),
            "news_hits": hits, "lifecycle": stage, "lifecycle_coef": coef, "theme_age": age,
            "flow_pos_days": v["fm"]["pos_days"], "flow_streak": v["fm"]["streak"],
            "five_day_flow_yi": round(v["fm"]["main5_yi"], 2),
            "five_day_main_ratio": round(v["fm"]["main_ratio"], 2),
            "five_day_amount_yi": round(v["fm"]["amount_yi"], 2),
            "five_day_ret": round(v["ret5"], 2) if v["ret5"] is not None else None,
            "three_day_ret": round(v["ret3"], 2) if v["ret3"] is not None else None,
            "data_date": day,
        }
    return out


def _percentile_map(vals):
    pool = list(vals.values())
    return {k: _pct_rank(v, pool) for k, v in vals.items()}


def sector_stock_rank(sector_name, raw=None, scores=None, top_n=10):
    """图2：单个行业内部按权重打分排个股，硬门槛过滤后返回客观排名。"""
    raw = raw or _load_raw()
    scores = scores if scores is not None else sector_scores(raw)
    sw, bars, flow = raw["sw"], raw["bars"], raw["flow"]
    bar_dates, fdates = raw["bar_dates"], raw["flow_dates"]
    day = fdates[0] if fdates else ""
    if not day or day not in bar_dates:
        return []
    mem = sorted(c for c, nm in sw.items() if nm == sector_name)
    if not mem:
        return []
    sec_ret5 = _sector_ret(set(mem), bars, bar_dates, day, 5)
    sec_pct = {d: _sector_daily_pct(set(mem), bars, bar_dates, d) for d in bar_dates[:6]}
    lu_all = raw["limit_day"].get(day) or {}

    rows = {}
    for code in mem:
        ser = bars.get(code) or {}
        b = ser.get(day)
        if not b or b.get("close") is None or b.get("pct") is None:
            continue
        name = str(b.get("name") or (flow.get(code) or {}).get(day, {}).get("name") or "")
        if "ST" in name.upper() or "退" in name:
            continue
        fser = flow.get(code) or {}
        if day not in fser:
            continue
        f = fser[day]
        amount = float(f.get("amount") or b.get("amount") or 0)
        if amount < 30_000_000:
            continue
        lu = lu_all.get(code) or {}
        if lu.get("one_word") or lu.get("boards", 0) >= 2:
            continue
        ret3 = _ret(ser, day, 3)
        ret5 = _ret(ser, day, 5)
        flow5 = 0.0
        amt5 = 0.0
        pos_days = 0
        streak = 0
        for d in fdates[:5]:
            fd = fser.get(d) or {}
            m = float(fd.get("main") or 0)
            flow5 += m
            amt5 += float(fd.get("amount") or 0)
            if m > 0:
                pos_days += 1
        for d in fdates:
            if float((fser.get(d) or {}).get("main") or 0) > 0:
                streak += 1
            else:
                break
        recent5 = bar_dates[:5]  # 倒序：最近在前
        pct5 = [float(ser.get(d, {}).get("pct") or 0) for d in recent5]
        beat = [1 if pct5[i] > (sec_pct.get(recent5[i]) or 0) else 0 for i in range(5)]
        beat_days = sum(beat)
        lead_streak = 0
        for x in beat:
            if x:
                lead_streak += 1
            else:
                break
        first_beat = beat.index(1) + 1 if 1 in beat else 6  # 1=最早
        # 下跌修复能力：板块跌日里个股相对板块的抗跌/反弹
        down_rel = [pct5[i] - (sec_pct.get(recent5[i]) or 0)
                    for i in range(5) if (sec_pct.get(recent5[i]) or 0) < 0]
        repair = _clamp(50 + (sum(down_rel) / len(down_rel)) * 15, default=50.0) if down_rel else 50.0
        rows[code] = {
            "code": code, "name": name, "price": round(float(b["close"]), 2),
            "change": round(float(b["pct"]), 2), "turnover": round(float(b.get("turnover") or 0), 2),
            "amount_yi": round(amount / 1e8, 2),
            "main_yi": round(float(f.get("main") or 0) / 1e8, 3),
            "main_ratio": round(float(f.get("main") or 0) / amount * 100, 2),
            "flow5_yi": round(flow5 / 1e8, 3),
            "flow5_ratio": round(flow5 / amt5 * 100, 2) if amt5 > 0 else 0.0,
            "ret3": ret3, "ret5": ret5, "pos_days": pos_days, "streak": streak,
            "beat_days": beat_days, "lead_streak": lead_streak, "first_beat": first_beat,
            "repair": repair, "sealed": bool(lu.get("is_sealed")) or float(b["pct"]) >= 9.7,
        }

    if not rows:
        return []
    r5 = {c: r["ret5"] for c, r in rows.items() if r["ret5"] is not None}
    r3 = {c: r["ret3"] for c, r in rows.items() if r["ret3"] is not None}
    f5 = {c: r["flow5_yi"] for c, r in rows.items()}
    fr = {c: r["flow5_ratio"] for c, r in rows.items()}
    amt = {c: r["amount_yi"] for c, r in rows.items()}
    turn = {c: r["turnover"] for c, r in rows.items()}
    p5 = _percentile_map(r5)
    p3 = _percentile_map(r3)
    pf5 = _percentile_map(f5)
    pfr = _percentile_map(fr)
    pamt = _percentile_map(amt)
    pturn = _percentile_map(turn)

    n = len(rows)
    out = []
    for code, r in rows.items():
        # 硬门槛：5日累计资金为正、至少3日流入、跑赢板块、强度靠前、资金领涨或容量中军
        if r["flow5_yi"] <= 0 or r["pos_days"] < 3:
            continue
        if sec_ret5 is not None and (r["ret5"] is None or r["ret5"] <= sec_ret5):
            continue
        if max(pf5[code], p5[code]) < 70:
            continue
        if r["flow5_ratio"] < 3.0:
            continue  # 5 日净流入占成交额至少 3%，避免分位达标但资金强度太弱
        if not (pf5[code] >= 75 or (pamt[code] >= 70 and pfr[code] >= 40)):
            continue  # 资金领涨 或 容量中军
        if r["sealed"]:
            continue  # 封板标的不进观察名单（不打板）
        score = (
            0.20 * p5[code] + 0.12 * p3[code]
            + 0.20 * pf5[code] + 0.12 * pfr[code]
            + 0.06 * pamt[code] + 0.06 * pturn[code]
            + 0.08 * min(1.0, r["streak"] / 5.0) * 100
            + 0.06 * r["beat_days"] / 5.0 * 100
            + 0.04 * max(0.0, (6 - r["first_beat"]) / 5.0) * 100
            + 0.04 * r["lead_streak"] / 5.0 * 100
            + 0.02 * r["repair"]
        )
        r["score"] = round(score, 1)
        r["ret3"] = round(r["ret3"], 2) if r["ret3"] is not None else None
        r["ret5"] = round(r["ret5"], 2) if r["ret5"] is not None else None
        r["pct5_rank"] = round(p5[code], 0)
        r["pct3_rank"] = round(p3[code], 0)
        r["flow5_rank"] = round(pf5[code], 0)
        r["amount_rank"] = round(pamt[code], 0)
        out.append(r)
    out.sort(key=lambda x: (-x["score"], -x["flow5_yi"]))
    for i, r in enumerate(out, 1):
        r["rank"] = i
        if i <= 3 and pf5[r["code"]] >= 66.7:
            r["role"] = "龙头"
        elif pamt[r["code"]] >= 66.7 and r["flow5_yi"] > 0:
            r["role"] = "中军"
        elif p5[r["code"]] >= 66.7:
            r["role"] = "弹性"
        else:
            r["role"] = "其他"
        r["sector"] = sector_name
        r["sector_score_v2"] = (scores.get(sector_name) or {}).get("score_v2")
        r["data_date"] = day
    return out[:top_n]


def build_all(force=False):
    """一次算出图1 全行业评分 + 图2 各行业内个股排名。"""
    now = time.time()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _TTL:
        return _CACHE["data"]
    with _lock:
        if not force and _CACHE["data"] is not None and time.time() - _CACHE["ts"] < _TTL:
            return _CACHE["data"]
        t0 = time.time()
        raw = _load_raw()
        scores = sector_scores(raw)
        leaders = {}
        for nm in raw["names"]:
            leaders[nm] = sector_stock_rank(nm, raw=raw, scores=scores)
        out = {
            "ok": True, "data_date": raw["data_date"],
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "duration_ms": int((time.time() - t0) * 1000),
            "sectors": scores, "leaders": leaders,
        }
        _CACHE.update(date=raw["data_date"], ts=time.time(), data=out)
        return out


if __name__ == "__main__":
    d = build_all(force=True)
    print(json.dumps({
        "ok": d["ok"], "data_date": d["data_date"], "duration_ms": d["duration_ms"],
        "top_sectors": sorted(d["sectors"].items(), key=lambda x: -(x[1]["score_v2"] or 0))[:5],
        "leader_counts": {k: len(v) for k, v in d["leaders"].items() if v},
    }, ensure_ascii=False, indent=2)[:4000])
