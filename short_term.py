"""情绪流短线候选：用市场阶段、热点概念、板块机会和个股资金筛选后排观察名单。

只读 data-infra 的 SQLite 快照和本项目 fund_flow.json；输出的是候选观察顺序，
不构成买入动作。每个候选都保留数据日期、入选理由和风险条件。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import runlog

BASE = Path(__file__).resolve().parent
_CACHE = {"ts": 0.0, "data": None}
_CACHE_TTL = 60
_SHORTTERM = None


def _shortterm_module():
    """加载 data-infra 的 quantdata.sentiment.shortterm（候选快照 / T+N 回填 / 统计）。"""
    global _SHORTTERM
    if _SHORTTERM is not None:
        return _SHORTTERM
    src = os.environ.get("QUANTDATA_SRC", "/Users/yans67/Documents/小盘量化/data-infra/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from quantdata.sentiment import shortterm
    _SHORTTERM = shortterm
    return _SHORTTERM


def _data_paths():
    src = os.environ.get("QUANTDATA_SRC", "/Users/yans67/Documents/小盘量化/data-infra/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    try:
        from quantdata.config import default_sentiment_database, default_stock_database, default_sw_industry_database, data_dir
        ddir = Path(data_dir())
        return default_sentiment_database(), default_stock_database(), default_sw_industry_database(), ddir / "fund_flow.sqlite3", ddir
    except Exception:
        ddir = Path(os.environ.get("QUANTDATA_DATA_DIR", "/Users/yans67/Documents/小盘量化/data"))
        return (ddir / "sentiment_history.sqlite3", ddir / "a_share_history.sqlite3",
                ddir / "sw_industry.sqlite3", ddir / "fund_flow.sqlite3", ddir)


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _ro(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)


def _clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(v)))


def _rows_by_code(stock_db, codes, trade_date):
    if not codes:
        return {}
    conn = _ro(stock_db)
    out = {}
    try:
        for offset in range(0, len(codes), 500):
            batch = codes[offset:offset + 500]
            marks = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT d.code,d.trade_date,d.close,d.qfq_close,d.pct_change,d.amount,d.turnover_pct,"
                f"d.high,d.low,m.name,m.listing_date,m.active,m.board "
                f"FROM stock_daily d JOIN stock_master m ON m.code=d.code "
                f"WHERE d.code IN ({marks}) AND d.trade_date<=? "
                f"ORDER BY d.code,d.trade_date DESC", (*batch, trade_date),
            ).fetchall()
            for row in rows:
                code = row[0]
                if code not in out:
                    out[code] = []
                if len(out[code]) < 6:
                    out[code].append(row)
    finally:
        conn.close()
    return out


def _market_context(sentiment_db, pulse, trade_date):
    context = {"date": "", "stage": "情绪数据缺失", "strength": None, "effect": None,
               "position_cap": None, "confidence": "低", "actionable": False,
               "breadth": {}, "pulse": None, "reason": "情绪数据未同步"}
    if not Path(sentiment_db).exists():
        return context
    conn = _ro(sentiment_db)
    try:
        breadth_row = conn.execute(
            "SELECT trade_date,limit_up_cnt,limit_down_cnt,broken_rate,max_boards,ladder_thickness,"
            "promote_rate,yest_limit_ret,first_board_prem FROM market_breadth_daily "
            "ORDER BY trade_date DESC LIMIT 1"
        ).fetchone()
        score_row = conn.execute(
            "SELECT trade_date,strength,effect,stage,position_cap,confidence,pending_switch "
            "FROM sentiment_score_daily ORDER BY trade_date DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    if breadth_row:
        context["breadth"] = {
            "limit_up": breadth_row[1], "limit_down": breadth_row[2],
            "broken_rate": round((breadth_row[3] or 0) * 100, 1), "max_boards": breadth_row[4],
            "ladder_thickness": round((breadth_row[5] or 0) * 100, 1),
            "promote_rate": round((breadth_row[6] or 0) * 100, 1),
            "yest_limit_ret": round((breadth_row[7] or 0) * 100, 2),
            "first_board_prem": round((breadth_row[8] or 0) * 100, 2),
        }
    if score_row and breadth_row and score_row[0] == breadth_row[0]:
        ctx_date = str(score_row[0] or "")
        context.update({"date": ctx_date, "strength": score_row[1], "effect": score_row[2],
                        "stage": score_row[3], "position_cap": score_row[4],
                        "confidence": score_row[5], "pending_switch": bool(score_row[6]),
                        "actionable": score_row[5] == "high", "reason": ""})
        # 时间线校验：情绪表由盘后回填，盘中通常落后于当日行情；日期不一致时只观察
        if trade_date and ctx_date != trade_date:
            context.update({"actionable": False, "confidence": "低",
                            "reason": f"情绪数据日期为 {ctx_date}，落后于当前数据日 {trade_date}，仅观察"})
    elif breadth_row:
        context.update({"date": breadth_row[0], "actionable": False,
                        "reason": "情绪评分日期落后于市场广度，先按观察处理"})
    pulse_sig = pulse.get("signal") or {}
    pulse_date = str(pulse.get("flow_time") or pulse.get("updated_at") or "")[:10]
    if pulse_sig and pulse_date == trade_date:
        context["pulse"] = {"signal": pulse_sig.get("signal"), "actionable": bool(pulse_sig.get("actionable")),
                            "reasons": pulse_sig.get("reasons") or []}
    return context


def _concepts(sentiment_db, trade_date):
    if not Path(sentiment_db).exists():
        return [], "missing", "情绪流库不存在"
    conn = _ro(sentiment_db)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(concept_board_daily)")}
        main_net_sql = "b.main_net_yi" if "main_net_yi" in columns else "NULL"
        turnover_sql = "b.turnover_yi" if "turnover_yi" in columns else "NULL"
        rows = conn.execute(
            f"SELECT b.board_code,b.board_name,b.pct_change,b.up_cnt,b.down_cnt,{main_net_sql},{turnover_sql},"
            "b.leader_code,b.leader_name,b.leader_pct "
            "FROM concept_board_daily b WHERE b.trade_date=? ORDER BY b.pct_change DESC",
            (trade_date,),
        ).fetchall()
        if not rows:
            return [], "missing", "热点概念未采集"
        result = []
        for code, name, pct, up, down, main_net_yi, turnover_yi, leader_code, leader_name, leader_pct in rows:
            total = max(1, (up or 0) + (down or 0))
            base_heat = _clamp(50 + (pct or 0) * 3.5 + ((up or 0) - (down or 0)) / total * 24)
            flow_ratio = (main_net_yi / turnover_yi * 100) if main_net_yi is not None and turnover_yi and turnover_yi > 0 else None
            flow_heat = _clamp(50 + flow_ratio * 6) if flow_ratio is not None else None
            heat = round(0.78 * base_heat + 0.22 * flow_heat) if flow_heat is not None else round(base_heat)
            result.append({"code": code, "name": name, "change": round(pct or 0, 2),
                           "up": up or 0, "down": down or 0, "heat": round(heat),
                           "main_net_yi": round(main_net_yi, 2) if main_net_yi is not None else None,
                           "turnover_yi": round(turnover_yi, 2) if turnover_yi is not None else None,
                           "flow_ratio": round(flow_ratio, 2) if flow_ratio is not None else None,
                           "leader_code": leader_code, "leader_name": leader_name,
                           "leader_pct": leader_pct})
        status = "fresh" if len(result) else "missing"
        return result, status, "" if status == "fresh" else "概念快照为空"
    finally:
        conn.close()


def _sector_map(sectors):
    result = {}
    for row in sectors:
        name = str(row.get("name") or "")
        result[name] = row
    return result


def _mood_factor(stage, market=None):
    factor = {"主升": 1.0, "发酵": 0.9, "修复": 0.78, "分化": 0.62,
              "高潮派发": 0.35, "退潮": 0.22, "冰点": 0.3}.get(stage, 0.45)
    pulse = (market or {}).get("pulse") or {}
    if pulse.get("actionable"):
        signal = str(pulse.get("signal") or "")
        factor *= {"大幅减仓": 0.62, "减仓": 0.78, "观望": 0.92,
                   "小幅加仓": 1.02, "加仓": 1.04}.get(signal, 1.0)
    return min(1.0, factor)


def _candidate_data(sentiment_db, stock_db, fund_db, sw_db, trade_date, sectors, concepts, market):
    if not concepts or not Path(fund_db).exists():
        return []
    # 图2 板内龙头评分：只作标注（不改后排观察分），失败时降级为空
    board_leaders = {}
    try:
        import board_metrics
        _bd = board_metrics.build_all()
        if str(_bd.get("data_date") or "") == str(trade_date or ""):
            for _nm, _list in (_bd.get("leaders") or {}).items():
                for _r in _list or []:
                    _bcfg = {"rank": _r.get("rank"), "score": _r.get("score"),
                             "role": _r.get("role"), "sector": _nm}
                    _code = str(_r.get("code") or "")
                    board_leaders[_code] = _bcfg
                    board_leaders[_code[2:] if _code.startswith(("sh", "sz", "bj")) else _code] = _bcfg
    except Exception:
        board_leaders = {}
    conn = _ro(sentiment_db)
    try:
        concept_rows = conn.execute(
            "SELECT DISTINCT m.code,b.board_name FROM concept_member m "
            "JOIN concept_board_daily b ON b.board_code=m.board_code AND b.trade_date=m.snapshot_date "
            "WHERE m.snapshot_date=?", (trade_date,)).fetchall()
        code_concepts = {}
        for code, name in concept_rows:
            code_concepts.setdefault(str(code), []).append(name)
        events = {str(code): {"boards": int(boards or 0), "one_word": bool(one_word), "broken": bool(broken)}
                  for code, boards, one_word, broken in conn.execute(
                      "SELECT code,consecutive_boards,is_one_word,is_broken FROM limit_up_event WHERE trade_date=?",
                      (trade_date,))}
    finally:
        conn.close()

    flow_conn = _ro(fund_db)
    try:
        latest = flow_conn.execute("SELECT MAX(date) FROM industry_flow").fetchone()[0]
        if not latest or latest != trade_date:
            return []
        flow_rows = flow_conn.execute(
            "SELECT symbol,name,main,net,amount FROM industry_flow WHERE date=?", (latest,)
        ).fetchall()
    finally:
        flow_conn.close()
    flow_map = {str(sym).lower().replace("sh", "").replace("sz", "").replace("bj", ""): {
        "name": name, "main": float(main or 0), "net": float(net or 0), "amount": float(amount or 0)
    } for sym, name, main, net, amount in flow_rows}

    all_codes = sorted(set(code_concepts) & set(flow_map))
    stock_rows = _rows_by_code(stock_db, all_codes, trade_date)
    sw_map = {}
    if Path(sw_db).exists():
        sw_conn = _ro(sw_db)
        try:
            sw_map = {str(code): str(name or "") for code, name in sw_conn.execute("SELECT code,sw_l1 FROM sw_industry_map")}
        finally:
            sw_conn.close()
    sector_by_name = _sector_map(sectors)
    concept_by_name = {x["name"]: x for x in concepts}
    ranked = []
    for code in all_codes:
        bars = stock_rows.get(code) or []
        if not bars:
            continue
        latest_bar = bars[0]
        _, day, close, qfq_close, pct, amount, turnover, high, low, name, listing, active, board = latest_bar
        if day != trade_date or not active or "ST" in str(name).upper() or close is None or amount is None:
            continue
        if len(bars) >= 6 and bars[5][3] and qfq_close:
            ret5 = (qfq_close / bars[5][3] - 1) * 100
        elif len(bars) >= 2 and bars[-1][3]:
            ret5 = (qfq_close / bars[-1][3] - 1) * 100
        else:
            ret5 = None
        listing_days = None
        try:
            listing_days = (datetime.strptime(day, "%Y-%m-%d").date() - datetime.strptime(listing, "%Y-%m-%d").date()).days
        except (TypeError, ValueError):
            pass
        if listing_days is not None and listing_days < 90:
            continue
        flow = flow_map[code]
        main = flow["main"]
        traded = flow["amount"] or float(amount or 0)
        if main <= 0 or traded < 50_000_000:
            continue
        main_ratio = main / traded * 100 if traded > 0 else 0
        if main_ratio < 1.5:
            continue
        event = events.get(code) or {}
        if event.get("boards", 0) >= 2 or event.get("one_word"):
            continue
        if pct is None or pct < -2.0 or pct > 7.5 or (ret5 is not None and (ret5 < -8 or ret5 > 18)):
            continue
        industry = sw_map.get(code, "")
        sector = sector_by_name.get(industry) or {}
        sector_score = float(sector.get("opportunity_score") or 0)
        if sector and str((sector.get("opportunity") or {}).get("status")) in ("风险规避", "数据延迟"):
            sector_score *= 0.5
        if sector_score and sector_score < 35:
            continue
        related = [concept_by_name[n] for n in code_concepts.get(code, []) if n in concept_by_name]
        if not related:
            continue
        related.sort(key=lambda c: c["heat"], reverse=True)
        lead_concept = related[0]
        theme_flow_ratio = lead_concept.get("flow_ratio")
        # 题材太弱或出现明显净流出时不把个股资金异动误报成主线机会。
        if lead_concept["heat"] < 40 or (theme_flow_ratio is not None and theme_flow_ratio <= -3):
            continue
        # 后排偏好：不是涨停/连板标的；轻微放量和正资金净流入更适合继续观察。
        flow_score = _clamp(48 + main_ratio * 4.5)
        sector_component = sector_score if sector_score else 45
        momentum = 70 - abs(float(pct) - 2.5) * 5
        if ret5 is not None:
            momentum += max(-10, min(10, ret5 * 0.35))
        momentum_score = _clamp(momentum)
        liquidity_score = _clamp(35 + math.log10(max(traded, 1) / 50_000_000 + 1) * 28)
        raw = 0.34 * flow_score + 0.28 * lead_concept["heat"] + 0.23 * sector_component + 0.10 * momentum_score + 0.05 * liquidity_score
        if theme_flow_ratio is not None:
            raw += max(-8, min(4, theme_flow_ratio * 1.1))
        score_value = round(_clamp(raw * _mood_factor(market.get("stage"), market)), 1)
        concepts_text = [x["name"] for x in related[:3]]
        reasons = [f"{lead_concept['name']}热度 {lead_concept['heat']}",
                   f"主力净流入 {main / 1e8:+.2f} 亿（占成交 {main_ratio:.1f}%）"]
        if lead_concept.get("main_net_yi") is not None:
            reasons.append(f"题材资金净流入 {lead_concept['main_net_yi']:+.2f} 亿")
        if theme_flow_ratio is not None and theme_flow_ratio >= 2:
            reasons.append(f"题材资金净流入占成交 {theme_flow_ratio:.1f}%")
        if sector:
            reasons.append(f"{industry}板块机会分 {sector_score:.0f}")
        if ret5 is not None:
            reasons.append(f"近 5 日 {ret5:+.1f}% · 当日 {float(pct):+.1f}%")
        risks = ["题材轮动快，盘中需确认资金延续"]
        if theme_flow_ratio is not None and theme_flow_ratio < 0:
            risks.append(f"题材资金占成交 {theme_flow_ratio:.1f}%，等待回流确认")
        if event.get("broken"):
            risks.append("当日曾触板后开板")
        if sector and float((sector.get("position") or {}).get("pos_pct") or 0) >= 75:
            risks.append("板块位置偏高，避免追涨")
        ranked.append({
            "code": code, "name": name or flow["name"], "score": score_value,
            "industry": industry or "行业映射缺失", "concepts": concepts_text,
            "price": round(float(close), 2), "change": round(float(pct), 2),
            "return_5d": round(float(ret5), 2) if ret5 is not None else None,
            "main_net_yi": round(main / 1e8, 2), "main_ratio": round(main_ratio, 2),
            "amount_yi": round(traded / 1e8, 2), "turnover": round(float(turnover or 0), 2),
            "sector_score": round(sector_score), "concept_heat": lead_concept["heat"],
            "status": "后排观察", "reasons": reasons, "risks": risks,
            "data_date": day, "watch_only": True,
            "limit_event": event,
            "board_rank": board_leaders.get(code),
        })
    ranked.sort(key=lambda x: (-x["score"], -x["main_ratio"], -x["concept_heat"]))
    return ranked[:40]


def build(force=False, trigger="api"):
    now = time.time()
    if not force and _CACHE["data"] is not None and now - _CACHE["ts"] < _CACHE_TTL:
        runlog.log_event("short_term", "build", event="skip", status="skipped", trigger=trigger,
                         input={"force": force},
                         output={"reason": "缓存命中", "age_seconds": round(now - _CACHE["ts"], 1),
                                 "data_date": (_CACHE["data"] or {}).get("data_date"),
                                 "candidates": (_CACHE["data"] or {}).get("candidate_count")})
        return _CACHE["data"]
    with runlog.trace("short_term", "build", trigger=trigger,
                      input={"force": force, "cache_ttl": _CACHE_TTL}) as t:
        out = _build(force=force)
        track = out.get("track") if isinstance(out.get("track"), dict) else {}
        t.set_output({
            "updated_at": out.get("updated_at"), "data_date": out.get("data_date"),
            "candidates": out.get("candidate_count"),
            "top_candidates": [{"code": c.get("code"), "name": c.get("name"), "score": c.get("score")}
                               for c in (out.get("candidates") or [])[:8]],
            "mood_restrict": out.get("mood_restrict"),
            "market_stage": (out.get("market") or {}).get("stage"),
            "concepts": len(out.get("concepts") or []),
            "warnings": out.get("warnings"),
            "data_quality": out.get("data_quality"),
            "track": {"ok": track.get("ok"), "recorded": track.get("recorded"),
                      "skipped": track.get("skipped"), "error": track.get("error")} if track else None,
            "tracking_snapshots": (out.get("tracking") or {}).get("snapshots"),
        })
        if out.get("warnings"):
            t.set_status("degraded")
        return out


def _build(force=False):
    now = time.time()
    sentiment_db, stock_db, sw_db, fund_db, data_dir = _data_paths()
    ff = _read_json(BASE / "fund_flow.json", {})
    pulse = _read_json(BASE / "market_pulse.json", {})
    sectors = ff.get("sectors") or []
    data_date = str(ff.get("data_date") or "")
    if not data_date and Path(stock_db).exists():
        conn = _ro(stock_db)
        try:
            row = conn.execute("SELECT MAX(trade_date) FROM stock_daily").fetchone()
            data_date = str(row[0] or "")
        finally:
            conn.close()
    market = _market_context(sentiment_db, pulse, data_date)
    concepts, concept_status, concept_reason = _concepts(sentiment_db, data_date)
    candidates = _candidate_data(sentiment_db, stock_db, fund_db, sw_db, data_date, sectors, concepts, market)
    pulse = market.get("pulse") or {}
    mood_restrict = (market.get("stage") in ("冰点", "退潮", "高潮派发")
                     or (pulse.get("actionable") and pulse.get("signal") in ("减仓", "大幅减仓")))
    flow_stale = bool(ff.get("stale")) or (data_date and data_date != market.get("date"))
    warnings = []
    if concept_status != "fresh": warnings.append(concept_reason)
    if not market.get("actionable"): warnings.append(market.get("reason") or "市场情绪数据仅供观察")
    if flow_stale: warnings.append("板块资金源有延迟或日期与情绪数据不一致")
    report = _read_json(data_dir / "logs" / "short_term_refresh.json", {})
    concept_report = ((report.get("steps") or {}).get("hot_concepts") or {})
    if concept_report.get("status") in ("partial", "missing", "failed"):
        warnings.append(f"概念采集状态：{concept_report.get('status')}")
    out = {
        "ok": True, "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_date": data_date, "market": market, "concepts": concepts[:12],
        "candidates": candidates, "candidate_count": len(candidates),
        "watch_only": True,
        "mood_restrict": mood_restrict,
        "warnings": list(dict.fromkeys(w for w in warnings if w)),
        "data_quality": {"market": "fresh" if market.get("actionable") else "stale",
                         "concepts": concept_status,
                         "fund_flow": "stale" if flow_stale else "fresh",
                         "data_date": data_date,
                         "concept_source": concept_report.get("source") or "同花顺概念快照"},
        "method": "主力净占成交、热点概念强度、申万板块机会分、个股位置与流动性加权；剔除二板以上/一字板/ST/过热/低流动性",
    }
    # 闭环：候选快照只追加落库（同数据日候选无变化自动跳过），并回填已到期的 T+N 收益
    if data_date and out["data_quality"]["concepts"] == "fresh" and out["data_quality"]["fund_flow"] == "fresh":
        try:
            st = _shortterm_module()
            rec = st.record_snapshot({
                "trade_date": data_date, "asof": out["updated_at"], "data_date": data_date,
                "market": market, "mood_restrict": mood_restrict,
                "warnings": out["warnings"], "data_quality": out["data_quality"],
                "concept_count": len(concepts), "candidates": candidates,
            })
            out["track"] = rec
            if rec.get("ok"):
                try:
                    out["track"]["evaluate"] = st.evaluate()
                except Exception as exc:
                    out["track"]["evaluate_error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
            tstats = st.stats(days=60, recent_limit=1)
            out["tracking"] = {
                "snapshots": tstats.get("snapshots", 0),
                "horizons": tstats.get("horizons") or {},
                "days": 60,
            }
        except Exception as exc:
            out["track"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    _CACHE.update(ts=now, data=out)
    return out


def track_summary(days=60):
    """短线候选历史快照的 T+N 回填与命中率统计（读 data-infra 情绪库）。"""
    try:
        st = _shortterm_module()
        try:
            st.evaluate()
        except Exception:
            pass
        return st.stats(days=days)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "track":
        print(json.dumps(track_summary(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(build(force=True), ensure_ascii=False, indent=2))
