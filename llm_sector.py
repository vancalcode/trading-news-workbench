#!/usr/bin/env python3
"""板块 AI 排序研判（DeepSeek）。

输入：统一输入快照 sector_input_snapshot（由 sector_snapshot.py 一轮采集写入），
包含 31 个申万一级行业资金/位置/趋势（不含成分股 Top5）+ 同轮回采的板块新闻
（同花顺 7x24 带行业/概念标签、东财快讯）+ 当日盘中涨停原因与个股，
并由新闻关联个股和涨停名单构造候选池 stock_candidates。研判只读 aligned=1 快照，
不再现场抓新闻，保证三类数据时点对齐。
输出：LLM 对 31 个行业的完整排序（rank 1-31）、方向、置信度、催化、理由、风险，
以及全局 top5_stocks（从候选池中选关联度最高的 5 只，带 code/name/sector/relevance/role/why）。
个股候选不来自行业成分股 Top5，模型不得编造代码、名称或行业。

口径与约束
----------
- 所有数字来自规则层，LLM 只做综合判断与排序，不得编造数据。
- 输出严格 JSON；校验失败/调用失败时降级为规则排序（fallback=true），不写跟踪库。
- 成功结果写入 data-infra 的 sector_tracking.sqlite3（只追加快照），
  供后续 T+1/3/5 回填评估 AI 排序相对规则排序的命中率。
- 缓存 sector_llm.json；同一数据日 30 分钟内不重复调用，force 穿透。
- 调度：sector_schedule.json 的固定时点由 server 线程采集+研判；快照超龄跳过。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

import runlog

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "ai_config.local.json"
OUT_PATH = BASE / "sector_llm.json"
CACHE_TTL = 1800

_SECTOR_SRC = None
_refresh_lock = threading.Lock()


def _sector_module():
    """加载 data-infra 的 quantdata.sector（新闻 / 快照 / 跟踪库）。

    返回 (config, news, snapshot, tracking)，与 sector_snapshot.py 解包顺序一致。
    """
    global _SECTOR_SRC
    if _SECTOR_SRC is not None:
        return _SECTOR_SRC
    src = os.environ.get("QUANTDATA_SRC", "/Users/yans67/Documents/小盘量化/data-infra/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from quantdata import config as qconfig
    from quantdata.sector import news as sector_news
    from quantdata.sector import snapshot as sector_snapshot
    from quantdata.sector import tracking as sector_tracking
    _SECTOR_SRC = (qconfig, sector_news, sector_snapshot, sector_tracking)
    return _SECTOR_SRC


def _read(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_config():
    cfg = _read(CONFIG_PATH, {})
    return {
        "api_key": str(cfg.get("api_key") or "").strip(),
        "base_url": str(cfg.get("base_url") or "https://api.deepseek.com").rstrip("/"),
        "model": str(cfg.get("sector_model") or cfg.get("model") or "deepseek-chat"),
        "timeout": int(cfg.get("sector_timeout") or 180),
        "max_tokens": int(cfg.get("sector_max_tokens") or 8000),
    }


# ---------- 数据收集 ----------

def _sector_payload(ff, board=None):
    """板块输入。board=board_metrics.sector_scores() 的客观增强评分（失败时为 None）。"""
    out = []
    for s in ff.get("sectors") or []:
        pos = s.get("position") or {}
        nm = s.get("name")
        bm = (board or {}).get(nm) or {}
        item = {
            "name": nm, "change": s.get("change"), "main_yi": s.get("today_main"),
            "d3": (s.get("d3") or {}).get("recent"), "d5": (s.get("d5") or {}).get("recent"),
            "trend": s.get("trend"), "score": s.get("opportunity_score"),
            "status": (s.get("opportunity") or {}).get("status"),
            "pos_pct": pos.get("pos_pct"), "pos_action": pos.get("action"),
            "hist5": [h.get("main") for h in (s.get("history_5d") or [])],
        }
        if bm:
            # 图1 客观评分：广度是防「少数股拉指数」的核心；拥挤/生命周期用于降级高位主线
            item["board_score"] = bm.get("score_v2")
            item["breadth_ma20"] = bm.get("breadth_ma20")
            item["breadth_ma60"] = bm.get("breadth_ma60")
            item["crowding"] = bm.get("crowding")
            item["lifecycle"] = bm.get("lifecycle")
            item["theme_age"] = bm.get("theme_age")
            item["overnight"] = bm.get("overnight")
            item["five_day_flow_yi"] = bm.get("five_day_flow_yi")
            item["five_day_main_ratio"] = bm.get("five_day_main_ratio")
        out.append(item)
    return out


def _limit_up_context():
    """最近交易日的涨停原因与题材词频（来自 data-infra 情绪流库）。"""
    try:
        qconfig, _, _, _ = _sector_module()
        p = qconfig.default_sentiment_database()
        if not Path(p).exists():
            return {}
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("SELECT MAX(trade_date) FROM limit_up_reason").fetchone()
            day = row[0] if row else None
            if not day:
                return {}
            reasons = conn.execute(
                "SELECT reason, COUNT(*) FROM limit_up_reason WHERE trade_date=? "
                "GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 30", (day,)
            ).fetchall()
            stock_rows = conn.execute(
                "SELECT code, reason FROM limit_up_reason WHERE trade_date=? "
                "ORDER BY reason LIMIT 120", (day,)
            ).fetchall()
        finally:
            conn.close()
        tags = {}
        for reason, _ in reasons:
            for token in str(reason or "").split("+"):
                token = token.strip()
                if token:
                    tags[token] = tags.get(token, 0) + 1
        hot = sorted(tags.items(), key=lambda x: -x[1])[:25]
        stocks = [[str(r[0]), str(r[1] or "")[:40]] for r in stock_rows]
        return {"trade_date": day, "reasons": [[r[0], r[1]] for r in reasons],
                "hot_tags": [[k, v] for k, v in hot], "stocks": stocks}
    except Exception:
        return {}


def _news_context(rows=None):
    """把新闻行转成 Prompt 用的紧凑结构。rows 来自统一快照；不指定时只读库（不再现场抓取）。

    抓取职责已移到 sector_snapshot 采集器，研判阶段只读，避免时点错配。
    """
    if rows is None:
        _, sector_news, _, _ = _sector_module()
        rows = sector_news.recent(hours=48, limit=160)
    news = []
    for r in rows:
        item = {"t": (r.get("time") or "")[5:16], "title": (r.get("title") or "")[:110]}
        fields = [f.get("name") for f in (r.get("fields") or []) if f.get("name")]
        stocks = [{"name": s.get("name"), "code": s.get("code")}
                  for s in (r.get("stocks") or []) if s.get("name")]
        if fields:
            item["fields"] = fields
        if stocks:
            item["stocks"] = stocks[:3]
        news.append(item)
    return news


def _load_snapshot(max_age_min=20, aligned_tol_min=3):
    """读取最新 aligned=1 统一输入快照，校验未超龄。

    返回 (payload, snap_meta, error)。payload 含 fund_flow/news_rows/limit_up。
    超龄或缺失返回 error，调用方据此跳过本轮，不用过期数据研判。
    """
    _, _, sector_snapshot, _ = _sector_module()
    snap = sector_snapshot.latest(aligned_only=True)
    if not snap:
        return None, None, "无对齐快照（aligned=1）"
    try:
        age = (datetime.now() - datetime.strptime(snap["asof"], "%Y-%m-%d %H:%M:%S")).total_seconds()
    except (ValueError, TypeError, KeyError):
        age = 1e9
    if age > max_age_min * 60:
        return None, snap, f"快照超龄（{int(age / 60)} 分钟 > {max_age_min}）"
    payload = snap.get("payload") or {}
    if not (payload.get("fund_flow") or {}).get("sectors"):
        return None, snap, "快照内资金流数据缺失"
    return payload, snap, ""


def _norm_code(raw):
    """把裸 6 位代码补齐市场前缀；非 A 股代码返回空。"""
    code = re.sub(r"\D", "", str(raw or ""))
    if len(code) != 6:
        return ""
    if code[0] == "6":
        return "sh" + code
    if code[0] in ("0", "3"):
        return "sz" + code
    if code[0] in ("4", "8"):
        return "bj" + code
    return ""


def _stock_candidates(news, limit_up, ff):
    """个股候选池：只来自新闻关联个股与涨停名单，绝不喂行业成分股 Top。

    返回按「出现次数 + 新闻优先」排序的候选，最多 80 只；名称与所属行业用
    fund_flow 全量成分股映射内部补全（不进入 Prompt 的 sectors 字段）。
    """
    code_to_name = {}
    code_to_sector = {}
    for s in ff.get("sectors") or []:
        for x in ((s.get("stocks") or {}).get("top") or []):
            c = str(x.get("code") or "")
            if c:
                code_to_name[c] = str(x.get("name") or "")
                code_to_sector[c] = s.get("name")

    pool = {}
    for n in news:
        title = str(n.get("title") or "")[:36]
        for st in n.get("stocks") or []:
            code = _norm_code(st.get("code"))
            if not code:
                continue  # 剔除非 A 股（如 NIO）
            cur = pool.setdefault(code, {"code": code, "name": "", "source": "news",
                                          "hint": title, "hits": 0})
            cur["hits"] += 1
            if st.get("name"):
                cur["name"] = str(st["name"]).strip()
    # 涨停 reason 盘中为空时，用当日真实题材词频 hot_tags 兜底（不编造：来自其它涨停股的原因）
    hot_hint = "+".join(str(t[0]) for t in (limit_up.get("hot_tags") or [])[:3])[:36]
    for code, reason in (limit_up.get("stocks") or []):
        code = _norm_code(code)
        if not code:
            continue
        hint = str(reason or "").strip() or hot_hint
        cur = pool.setdefault(code, {"code": code, "name": "", "source": "limit_up",
                                      "hint": hint[:36], "hits": 0})
        cur["hits"] += 1

    out = []
    for c in pool.values():
        c["name"] = c["name"] or code_to_name.get(c["code"], "")
        c["sector"] = code_to_sector.get(c["code"], "")
        out.append(c)
    out.sort(key=lambda x: (-x["hits"], x["source"] != "news", x["code"]))
    return out[:80]


# ---------- Prompt ----------

SYSTEM_PROMPT = """你是A股板块轮动分析师。输入：31个申万一级行业截至最近收盘的资金流、价格、位置、趋势数据（sectors，不含成分股），最近48小时A股新闻（news，带行业/概念标签 fields 与关联个股 stocks），最近交易日涨停原因（limit_up：reasons 原文、hot_tags 题材词频、stocks 涨停个股），以及个股候选池 stock_candidates（只来自新闻关联个股与涨停名单，code 为带市场前缀的完整代码）。

请综合资金持续性、价格位置、新闻与涨停催化，对31个行业排序，再从候选池中挑出与主线关联度最高的5只个股。重点判断：哪些板块有真实催化且资金与催化共振；哪些只是无催化的资金流入（持续性存疑）；哪些有催化但资金未动（潜伏）。

硬性要求：
1. 只能引用输入中出现的事实与数字，不得编造新闻、涨跌幅、个股代码或名称。catalyst 无新闻/涨停依据时写"无公开催化"。
2. rankings 必须覆盖输入的全部31个行业，name 必须与输入完全一致，rank 为 1-31 不重复（1=最看好）；rankings 内不再输出个股字段。
3. top5_stocks 的 code 必须逐字取自 stock_candidates[].code，name 取自同一条候选（候选 name 为空时才依据 hint 补全），每只只出现一次，最多5只。候选不足5只时给全部。
4. 每只个股给 sector（31个行业名之一，优先用候选自带的 sector）、relevance（0-100，与当前主线的关联度）、role（龙头/中军/弹性/其他）、why（<=28字，必须引用该股对应新闻标题、涨停原因或候选 hint 中的词）。
5. 盘中涨停原因（limit_up.reasons）可能为空：此时个股候选的 hint 已用新闻行业标签（fields）兜底，why 必须引用该 hint 或新闻标题，不得编造涨停原因。
6. 不要简单照抄 score：新闻催化、涨停梯队、位置高低都应影响排名；与规则分差异大的要在 reason 里说明依据。
7. board_score 是独立的客观评分（满分100），breadth_ma20/ma60 是成分股站上均线的比例。若 board_score 高但 breadth_ma20 或 ma60 低于 30，说明只有少数股拉指数、主线基础不牢，应下调排名并在 reason 说明；若两者都在 60 以上，说明板块普涨、基础扎实。crowding 越高越拥挤（>6 明显拥挤）、lifecycle 为题材阶段（启动/发酵/高潮/退潮）、theme_age 为题材持续天数，高潮/退潮阶段或拥挤度高时应更谨慎，不要在 reason 里推荐追高。
8. 只输出 JSON，不要 markdown 代码块。格式：
{"main_line":"一句话主线判断，<=40字","rankings":[{"name":"行业名","rank":1,"direction":"看多|中性|谨慎","confidence":0-100,"catalyst":"催化摘要或'无公开催化'","reason":"<=60字，引用数字或新闻","risk":"<=30字"}],"top5_stocks":[{"code":"sh600000","name":"浦发银行","sector":"银行","relevance":85,"role":"龙头","why":"<=28字"}],"avoid":[{"name":"行业名","reason":"<=30字"}],"summary":"<=80字"}

direction 口径：看多=资金/催化/位置综合占优；中性=有亮点但需确认；谨慎=资金流出或位置过高或缺乏支撑。"""


def build_prompt(ff, sectors, news, limit_up, candidates):
    user = json.dumps({
        "data_date": ff.get("data_date"), "sectors": sectors, "news": news,
        "limit_up": limit_up, "stock_candidates": candidates,
    }, ensure_ascii=False, separators=(",", ":"))
    return SYSTEM_PROMPT, user


# ---------- 调用 ----------

def call_llm(system, user):
    cfg = load_config()
    if not cfg["api_key"]:
        return None, "未配置 DeepSeek API Key"
    url = cfg["base_url"] + "/chat/completions"
    body = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.2,
        "max_tokens": cfg["max_tokens"],
        "response_format": {"type": "json_object"},
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + cfg["api_key"]})
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="ignore"))
        text = (d.get("choices") or [{}])[0].get("message", {}).get("content", "")
        usage = d.get("usage") or {}
        return {"text": text, "usage": usage, "model": cfg["model"]}, ""
    except Exception as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:120]}"


# ---------- 校验与归一化 ----------

def _clamp(v, lo=0.0, hi=100.0, default=50.0):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _board_fields(board, name):
    """把 board_metrics 的客观评分字段透传给前端（不存在时返回空 dict）。"""
    b = (board or {}).get(name) or {}
    keys = ("score_v2", "breadth_ma20", "breadth_ma60", "crowding", "overnight",
            "lifecycle", "theme_age", "lifecycle_coef", "five_day_flow_yi",
            "five_day_main_ratio", "five_day_ret", "three_day_ret", "sub")
    return {k: b.get(k) for k in keys if k in b}


def _top5_stocks(raw_stocks, candidates, ff):
    """个股只接受候选池内的代码；名称与行业以候选池/成分股映射为准。"""
    by_code = {str(c.get("code") or ""): c for c in candidates}
    by_name = {}
    for c in candidates:
        nm = str(c.get("name") or "").strip()
        if nm:
            by_name.setdefault(nm, c)
    valid = {s.get("name") for s in ff.get("sectors") or []}
    out, used = [], set()
    for st in raw_stocks or []:
        if not isinstance(st, dict):
            continue
        code = str(st.get("code") or "").strip()
        name = str(st.get("name") or "").strip()
        hit = by_code.get(code) or by_name.get(name)
        if not hit or hit["code"] in used:
            continue  # 候选池外 = 编造，直接丢弃
        used.add(hit["code"])
        role = str(st.get("role") or "其他")
        if role not in ("龙头", "中军", "弹性", "其他"):
            role = "其他"
        sector = str(st.get("sector") or "") or str(hit.get("sector") or "")
        if sector not in valid:
            sector = str(hit.get("sector") or "")
        if sector not in valid:
            sector = "未归类"
        out.append({
            "code": hit["code"], "name": str(hit.get("name") or name),
            "sector": sector, "relevance": round(_clamp(st.get("relevance"), default=60.0), 1),
            "role": role, "why": str(st.get("why") or "")[:40],
            "source": str(hit.get("source") or ""), "hint": str(hit.get("hint") or ""),
        })
        if len(out) >= 5:
            break
    return out


def normalize(raw_text, ff, candidates, board=None):
    """校验 LLM 输出；个股只在候选池内选，缺失行业按规则顺序补在末尾。"""
    data = json.loads(raw_text)
    if not isinstance(data, dict) or not isinstance(data.get("rankings"), list):
        raise ValueError("rankings 缺失")
    sectors = ff.get("sectors") or []
    by_name = {s["name"]: s for s in sectors}
    rule_rank = {s["name"]: i + 1 for i, s in enumerate(sectors)}
    llm_items = {}
    for it in data["rankings"]:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if name in by_name and name not in llm_items:
            llm_items[name] = it
    if len(llm_items) < max(1, len(sectors) // 2):
        raise ValueError(f"行业覆盖不足（{len(llm_items)}/{len(sectors)}）")

    top5 = _top5_stocks(data.get("top5_stocks"), candidates, ff)
    stocks_by_sector = {}
    for x in top5:
        stocks_by_sector.setdefault(x["sector"], []).append(x)

    ranked = []
    for name, it in llm_items.items():
        try:
            r = int(it.get("rank"))
        except (TypeError, ValueError):
            r = 999
        ranked.append((r, name, it))
    ranked.sort(key=lambda x: (x[0], rule_rank[x[1]]))
    rankings = []
    for i, (_, name, it) in enumerate(ranked, 1):
        s = by_name[name]
        pos = s.get("position") or {}
        direction = str(it.get("direction") or "中性")
        if direction not in ("看多", "中性", "谨慎"):
            direction = "中性"
        conf = round(_clamp(it.get("confidence"), default=50.0), 1)
        rankings.append({
            "name": name, "llm_rank": i, "rule_rank": rule_rank[name],
            "adjust": i - rule_rank[name],
            "direction": direction, "confidence": conf,
            "catalyst": str(it.get("catalyst") or "无公开催化")[:80],
            "reason": str(it.get("reason") or "")[:120],
            "risk": str(it.get("risk") or "")[:60],
            "stocks": stocks_by_sector.get(name, []),
            "rule_score": s.get("opportunity_score"),
            "rule_status": (s.get("opportunity") or {}).get("status"),
            "main_yi": s.get("today_main"), "change": s.get("change"),
            "trend": s.get("trend"), "pos_pct": pos.get("pos_pct"),
            "final_rank": i, "final_score": conf,
            **_board_fields(board, name),
        })
    missing = [s["name"] for s in sectors if s["name"] not in llm_items]
    for name in missing:
        s = by_name[name]
        pos = s.get("position") or {}
        rankings.append({
            "name": name, "llm_rank": len(rankings) + 1, "rule_rank": rule_rank[name],
            "adjust": len(rankings) + 1 - rule_rank[name],
            "direction": "中性", "confidence": 0.0, "catalyst": "模型未覆盖",
            "reason": "模型输出缺失，按规则分补位", "risk": "",
            "stocks": [], "rule_score": s.get("opportunity_score"),
            "rule_status": (s.get("opportunity") or {}).get("status"),
            "main_yi": s.get("today_main"), "change": s.get("change"),
            "trend": s.get("trend"), "pos_pct": pos.get("pos_pct"),
            "final_rank": len(rankings) + 1, "final_score": 0.0,
            **_board_fields(board, name),
        })
    avoid = []
    for a in data.get("avoid") or []:
        if isinstance(a, dict) and str(a.get("name") or "") in by_name:
            avoid.append({"name": str(a["name"]), "reason": str(a.get("reason") or "")[:60]})
    return {
        "main_line": str(data.get("main_line") or "")[:80],
        "summary": str(data.get("summary") or "")[:160],
        "avoid": avoid[:8], "rankings": rankings, "missing": missing,
        "top5_stocks": top5,
    }


def _fallback(ff, error, board=None):
    sectors = ff.get("sectors") or []
    rankings = []
    for i, s in enumerate(sectors, 1):
        pos = s.get("position") or {}
        opp = s.get("opportunity") or {}
        name = s.get("name")
        rankings.append({
            "name": name, "llm_rank": i, "rule_rank": i, "adjust": 0,
            "direction": "看多" if opp.get("status") == "重点观察" else ("谨慎" if opp.get("status") == "风险规避" else "中性"),
            "confidence": None, "catalyst": "规则降级（AI 不可用）",
            "reason": "；".join(opp.get("reasons") or [])[:120], "risk": opp.get("risk") or "",
            "stocks": [],
            "rule_score": s.get("opportunity_score"), "rule_status": opp.get("status"),
            "main_yi": s.get("today_main"), "change": s.get("change"),
            "trend": s.get("trend"), "pos_pct": pos.get("pos_pct"),
            "final_rank": i, "final_score": s.get("opportunity_score"),
            **_board_fields(board, name),
        })
    return {
        "ok": False, "fallback": True, "error": error,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_date": ff.get("data_date"), "model": None,
        "main_line": "AI 排序不可用，当前按规则观察分排序",
        "summary": "", "avoid": [], "rankings": rankings, "top5_stocks": [], "news_count": 0,
    }


# ---------- 主入口 ----------

def load_cached():
    d = _read(OUT_PATH, {})
    return d if isinstance(d, dict) and d.get("rankings") else None


def _judge_from_snapshot(payload, snap, degrade_note=""):
    """用统一快照里的数据执行研判（不含采集），返回 out。"""
    import sector_schedule
    cfg = sector_schedule.load()

    ff = payload.get("fund_flow") or {}
    news = _news_context(payload.get("news_rows"))
    limit_up = payload.get("limit_up") or {}
    news_status = payload.get("news_status") or {}
    candidates = _stock_candidates(news, limit_up, ff)
    # 图1 客观评分增强：失败时降级为原输入，不影响研判主链路
    try:
        import board_metrics
        board = board_metrics.sector_scores()
    except Exception as exc:
        board = {}
        runlog.log_event("sector", "board_metrics", event="skip", status="error",
                         detail=f"{type(exc).__name__}: {str(exc)[:120]}")
    sectors = _sector_payload(ff, board)
    system, user = build_prompt(ff, sectors, news, limit_up, candidates)
    _llm_t0 = time.time()
    res, err = call_llm(system, user)
    runlog.log_event("sector", "llm_call", event="run",
                     status="ok" if res else "error",
                     input={"snapshot_id": (snap or {}).get("snapshot_id"),
                            "sectors": len(sectors), "news": len(news),
                            "candidates": len(candidates), "prompt_chars": len(user or "")},
                     output={"ok": bool(res), "model": (res or {}).get("model"),
                             "text_chars": len((res or {}).get("text") or ""),
                             "usage": (res or {}).get("usage")},
                     duration_ms=int((time.time() - _llm_t0) * 1000),
                     error=str(err or "")[:200])
    if not res:
        out = _fallback(ff, err or "LLM 调用失败", board=board)
        out["snapshot_id"] = snap.get("snapshot_id") if snap else None
        _write(OUT_PATH, out)
        return out
    try:
        norm = normalize(res["text"], ff, candidates, board=board)
    except Exception as exc:
        runlog.log_exception("sector", "normalize", exc, trigger="event",
                             input={"snapshot_id": (snap or {}).get("snapshot_id")})
        out = _fallback(ff, f"输出校验失败: {type(exc).__name__}: {str(exc)[:80]}", board=board)
        out["snapshot_id"] = snap.get("snapshot_id") if snap else None
        _write(OUT_PATH, out)
        return out
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = {
        "ok": True, "fallback": False, "updated_at": now,
        "data_date": ff.get("data_date"), "trade_date": ff.get("data_date"),
        "asof": (snap or {}).get("asof"),
        "snapshot_id": (snap or {}).get("snapshot_id"),
        "degraded": list((snap or {}).get("degraded") or []),
        "model": res.get("model"), "main_line": norm["main_line"], "summary": norm["summary"],
        "avoid": norm["avoid"], "rankings": norm["rankings"],
        "top5_stocks": norm["top5_stocks"], "candidate_count": len(candidates),
        "news_count": len(news), "news_sources": news_status,
        "limit_up": {"trade_date": limit_up.get("trade_date"), "hot_tags": limit_up.get("hot_tags") or []},
        "usage": res.get("usage") or {}, "missing": norm["missing"],
    }
    # 落库到 data-infra（失败不影响返回）
    try:
        _, _, _, tracking = _sector_module()
        rec = tracking.record_judgement({
            "trade_date": out["trade_date"], "asof": now, "data_date": out["data_date"],
            "model": out["model"], "main_line": out["main_line"], "summary": out["summary"],
            "news_count": out["news_count"], "usage": out["usage"], "rankings": out["rankings"],
            "top5_stocks": out["top5_stocks"],
        })
        out["track"] = rec
        try:
            out["track"]["evaluate"] = tracking.evaluate()
        except Exception as exc:
            out["track"]["evaluate_error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
    except Exception as exc:
        out["track"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
    _write(OUT_PATH, out)
    return out


def refresh(force=False, collect_first=False, trigger="auto"):
    """生成一次 AI 排序研判（单飞锁：并发调用返回 busy，避免重复调用 DeepSeek）。"""
    if not _refresh_lock.acquire(blocking=False):
        runlog.log_event("sector", "llm_refresh", event="skip", status="busy", trigger=trigger,
                         input={"force": force, "collect_first": collect_first},
                         detail="上一轮研判仍在进行")
        return {"ok": False, "fallback": False, "skipped": True, "busy": True,
                "error": "上一轮研判仍在进行", "snapshot_id": None}
    try:
        with runlog.trace("sector", "llm_refresh", trigger=trigger,
                          input={"force": force, "collect_first": collect_first}) as t:
            out = _refresh_inner(force=force, collect_first=collect_first, trigger=trigger)
            rankings = out.get("rankings") or []
            t.set_output({
                "ok": out.get("ok"), "fallback": out.get("fallback"),
                "skipped": out.get("skipped"), "busy": out.get("busy"),
                "snapshot_id": out.get("snapshot_id"), "data_date": out.get("data_date"),
                "asof": out.get("asof"), "model": out.get("model"),
                "main_line": out.get("main_line"),
                "rankings": len(rankings),
                "top5_rank": [f"{r.get('llm_rank')}.{r.get('name')}" for r in rankings[:5]],
                "top5_stocks": [f"{s.get('name')}({s.get('code')})" for s in (out.get("top5_stocks") or [])],
                "candidate_count": out.get("candidate_count"), "news_count": out.get("news_count"),
                "usage": out.get("usage"), "degraded": out.get("degraded"),
                "error": out.get("error"),
                "track_ok": (out.get("track") or {}).get("ok") if isinstance(out.get("track"), dict) else None,
            })
            if out.get("busy"):
                t.set_status("busy")
            elif out.get("fallback"):
                t.set_status("degraded")
            elif out.get("skipped"):
                t.set_status("skipped")
            elif not out.get("ok"):
                t.set_status("error")
            return out
    finally:
        _refresh_lock.release()


def _refresh_inner(force=False, collect_first=False, trigger="auto"):
    """生成一次 AI 排序研判。

    - collect_first=True：手动入口——先采一轮统一快照再研判（穿透缓存）。
    - 否则：读最新 aligned=1 快照研判；超龄跳过并写降级结果，不用错配数据。
    - 同一数据日且同一快照（snapshot_id 相同）时复用上次研判结果；force 穿透缓存。
    """
    import sector_schedule
    cfg = sector_schedule.load()

    if collect_first:
        import sector_snapshot
        col = sector_snapshot.collect(cfg=cfg, verbose=False, trigger=trigger)
        if col.get("busy"):
            return {"ok": False, "fallback": False, "skipped": True, "busy": True,
                    "error": col.get("error") or "上一轮采集仍在进行", "snapshot_id": None}
        if not col.get("aligned"):
            out = _fallback(_read(BASE / "fund_flow.json", {}),
                            f"采集未对齐: {col.get('errors') or '时点不齐'}")
            out["collect"] = col
            _write(OUT_PATH, out)
            return out

    payload, snap, err = _load_snapshot(
        max_age_min=cfg["max_snap_age_min"], aligned_tol_min=cfg["aligned_tol_min"])
    if err:
        return {"ok": False, "error": err, "fallback": True, "skipped": True,
                "snapshot_id": (snap or {}).get("snapshot_id")}

    ff = payload.get("fund_flow") or {}
    if not ff.get("sectors"):
        return {"ok": False, "error": "快照内无板块数据", "fallback": True}

    cached = load_cached()
    if not force and cached and not cached.get("fallback"):
        same_day = cached.get("data_date") == ff.get("data_date")
        same_snap = cached.get("snapshot_id") == (snap or {}).get("snapshot_id")
        if same_day and same_snap:
            return cached

    return _judge_from_snapshot(payload, snap)


def track_summary(days=60):
    try:
        _, _, _, tracking = _sector_module()
        return tracking.stats(days=days)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "refresh":
        # 手动刷新：先采一轮统一快照（--no-collect 可跳过，仅用现有快照研判）
        collect_first = "--no-collect" not in _sys.argv
        print(json.dumps(refresh(force="--force" in _sys.argv, collect_first=collect_first),
                         ensure_ascii=False, indent=2)[:4000])
    elif len(_sys.argv) > 1 and _sys.argv[1] == "track":
        print(json.dumps(track_summary(), ensure_ascii=False, indent=2))
    else:
        c = load_cached() or {}
        print(json.dumps({"ok": bool(c.get("ok")), "updated_at": c.get("updated_at"),
                          "data_date": c.get("data_date"), "main_line": c.get("main_line"),
                          "rankings": len(c.get("rankings") or []),
                          "top5_stocks": len(c.get("top5_stocks") or [])}, ensure_ascii=False))
