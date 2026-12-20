#!/usr/bin/env python3
"""板块 AI 排序研判（DeepSeek）。

输入：fund_flow.json 的 31 个申万一级行业快照（不含成分股 Top5）+ data-infra 的板块新闻
（同花顺 7x24 带行业/概念标签、东财快讯）+ 最近交易日涨停原因与个股，
并由新闻关联个股和涨停名单构造候选池 stock_candidates。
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
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "ai_config.local.json"
OUT_PATH = BASE / "sector_llm.json"
CACHE_TTL = 1800

_SECTOR_SRC = None


def _sector_module():
    """加载 data-infra 的 quantdata.sector（新闻 / 跟踪库）。"""
    global _SECTOR_SRC
    if _SECTOR_SRC is not None:
        return _SECTOR_SRC
    src = os.environ.get("QUANTDATA_SRC", "/Users/yans67/Documents/小盘量化/data-infra/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from quantdata import config as qconfig
    from quantdata.sector import news as sector_news
    from quantdata.sector import tracking as sector_tracking
    _SECTOR_SRC = (qconfig, sector_news, sector_tracking)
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

def _sector_payload(ff):
    out = []
    for s in ff.get("sectors") or []:
        pos = s.get("position") or {}
        out.append({
            "name": s.get("name"), "change": s.get("change"), "main_yi": s.get("today_main"),
            "d3": (s.get("d3") or {}).get("recent"), "d5": (s.get("d5") or {}).get("recent"),
            "trend": s.get("trend"), "score": s.get("opportunity_score"),
            "status": (s.get("opportunity") or {}).get("status"),
            "pos_pct": pos.get("pos_pct"), "pos_action": pos.get("action"),
            "hist5": [h.get("main") for h in (s.get("history_5d") or [])],
        })
    return out


def _limit_up_context():
    """最近交易日的涨停原因与题材词频（来自 data-infra 情绪流库）。"""
    try:
        qconfig, _, _ = _sector_module()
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


def _news_context():
    """刷新并读取最近 48 小时 A 股板块新闻（失败时读库内已有）。"""
    _, sector_news, _ = _sector_module()
    status = {}
    try:
        res = sector_news.refresh(pages_ths=3, pages_em=2)
        status = res.get("sources") or {}
    except Exception as exc:
        status = {"error": f"{type(exc).__name__}: {str(exc)[:80]}"}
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
    return news, status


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
    for code, reason in (limit_up.get("stocks") or []):
        code = _norm_code(code)
        if not code:
            continue
        cur = pool.setdefault(code, {"code": code, "name": "", "source": "limit_up",
                                      "hint": str(reason or "")[:36], "hits": 0})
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
4. 每只个股给 sector（31个行业名之一，优先用候选自带的 sector）、relevance（0-100，与当前主线的关联度）、role（龙头/中军/弹性/其他）、why（<=28字，必须引用该股对应新闻标题或涨停原因中的词）。
5. 不要简单照抄 score：新闻催化、涨停梯队、位置高低都应影响排名；与规则分差异大的要在 reason 里说明依据。
6. 只输出 JSON，不要 markdown 代码块。格式：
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


def normalize(raw_text, ff, candidates):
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


def _fallback(ff, error):
    sectors = ff.get("sectors") or []
    rankings = []
    for i, s in enumerate(sectors, 1):
        pos = s.get("position") or {}
        opp = s.get("opportunity") or {}
        rankings.append({
            "name": s["name"], "llm_rank": i, "rule_rank": i, "adjust": 0,
            "direction": "看多" if opp.get("status") == "重点观察" else ("谨慎" if opp.get("status") == "风险规避" else "中性"),
            "confidence": None, "catalyst": "规则降级（AI 不可用）",
            "reason": "；".join(opp.get("reasons") or [])[:120], "risk": opp.get("risk") or "",
            "stocks": [],
            "rule_score": s.get("opportunity_score"), "rule_status": opp.get("status"),
            "main_yi": s.get("today_main"), "change": s.get("change"),
            "trend": s.get("trend"), "pos_pct": pos.get("pos_pct"),
            "final_rank": i, "final_score": s.get("opportunity_score"),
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


def refresh(force=False):
    """生成一次 AI 排序研判。同一数据日 30 分钟内复用缓存（force 穿透）。"""
    ff = _read(BASE / "fund_flow.json", {})
    if not ff.get("sectors"):
        return {"ok": False, "error": "fund_flow.json 无板块数据", "fallback": True}
    cached = load_cached()
    if not force and cached and not cached.get("fallback"):
        same_day = cached.get("data_date") == ff.get("data_date")
        try:
            age = time.time() - datetime.strptime(cached.get("updated_at", ""), "%Y-%m-%d %H:%M:%S").timestamp()
        except (ValueError, TypeError):
            age = 1e9
        if same_day and age < CACHE_TTL:
            return cached

    sectors = _sector_payload(ff)
    news, news_status = _news_context()
    limit_up = _limit_up_context()
    candidates = _stock_candidates(news, limit_up, ff)
    system, user = build_prompt(ff, sectors, news, limit_up, candidates)
    res, err = call_llm(system, user)
    if not res:
        out = _fallback(ff, err or "LLM 调用失败")
        _write(OUT_PATH, out)
        return out
    try:
        norm = normalize(res["text"], ff, candidates)
    except Exception as exc:
        out = _fallback(ff, f"输出校验失败: {type(exc).__name__}: {str(exc)[:80]}")
        _write(OUT_PATH, out)
        return out
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = {
        "ok": True, "fallback": False, "updated_at": now,
        "data_date": ff.get("data_date"), "trade_date": ff.get("data_date"),
        "model": res.get("model"), "main_line": norm["main_line"], "summary": norm["summary"],
        "avoid": norm["avoid"], "rankings": norm["rankings"],
        "top5_stocks": norm["top5_stocks"], "candidate_count": len(candidates),
        "news_count": len(news), "news_sources": news_status,
        "limit_up": {"trade_date": limit_up.get("trade_date"), "hot_tags": limit_up.get("hot_tags") or []},
        "usage": res.get("usage") or {}, "missing": norm["missing"],
    }
    # 落库到 data-infra（失败不影响返回）
    try:
        _, _, tracking = _sector_module()
        rec = tracking.record_judgement({
            "trade_date": out["trade_date"], "asof": now, "data_date": out["data_date"],
            "model": out["model"], "main_line": out["main_line"], "summary": out["summary"],
            "news_count": out["news_count"], "usage": out["usage"], "rankings": out["rankings"],
            "top5_stocks": out["top5_stocks"],
        })
        out["track"] = rec
        # 顺手回填历史快照的 T+1/3/5 收益（派生数据，可重复计算）
        try:
            out["track"]["evaluate"] = tracking.evaluate()
        except Exception as exc:
            out["track"]["evaluate_error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
    except Exception as exc:
        out["track"] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
    _write(OUT_PATH, out)
    return out


def track_summary(days=60):
    try:
        _, _, tracking = _sector_module()
        return tracking.stats(days=days)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) > 1 and _sys.argv[1] == "refresh":
        print(json.dumps(refresh(force="--force" in _sys.argv), ensure_ascii=False, indent=2)[:4000])
    elif len(_sys.argv) > 1 and _sys.argv[1] == "track":
        print(json.dumps(track_summary(), ensure_ascii=False, indent=2))
    else:
        c = load_cached() or {}
        print(json.dumps({"ok": bool(c.get("ok")), "updated_at": c.get("updated_at"),
                          "data_date": c.get("data_date"), "main_line": c.get("main_line"),
                          "rankings": len(c.get("rankings") or []),
                          "top5_stocks": len(c.get("top5_stocks") or [])}, ensure_ascii=False))
