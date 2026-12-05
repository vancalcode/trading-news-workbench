#!/usr/bin/env python3
"""
盯盘调度主模块 - 盘中交易辅助助手的大脑

链路：定时巡检 → 技术面异常检测 → 追查触发消息 → 影响面判断 → 买卖参考 → 邮件推送 → 写日志

调度：
  - 固定时点（monitor_rules.json checkpoints）：09:25/09:35/09:40/10:00 + 每半小时
  - 事件触发：两次巡检间急动超阈值时插入临时巡检
"""
import os
import json
import time
import threading
from datetime import datetime, timedelta

import technical
import mailer
import fetch_news

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

LOG_PATH = os.path.join(BASE, "monitor_log.json")
US_QUOTES_PATH = os.path.join(BASE, "us_quotes.json")
SNAPSHOT_PATH = os.path.join(BASE, ".monitor_snapshot.json")
TECH_VIEW_PATH = os.path.join(BASE, "technical_view.json")   # ICT+PA 技术研判落盘

# 消息检索关键词：按异常类型补充通用词
EXTRA_KEYWORDS = ["突发", "紧急", "大涨", "大跌", "拉升", "跳水", "政策", "监管"]
NEWS_CACHE = {"data": None, "time": None}
ED_CFG = RULES.get("event_driven", {})
EVENT_PATTERNS = [p.lower() for p in ED_CFG.get("event_patterns", [])]


def parse_msg_time(t):
    """解析消息时间戳 'YYYY-MM-DD HH:MM:SS' -> datetime；失败返回 None"""
    if not t:
        return None
    try:
        return datetime.strptime(str(t)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def is_event_message(msg, ref_time, symbol_keywords):
    """
    判定一条消息是否为『明确催化事件』。
    三要素：① 事件动词 ② 时间戳在窗口内 ③ 主体与异动标的相关
    返回 (bool, reason)
    """
    text = (msg.get("title", "") + " " + msg.get("desc", "")).lower()

    # ① 事件动词
    event_hits = [p for p in EVENT_PATTERNS if p in text]
    if len(event_hits) < ED_CFG.get("min_hits", 1):
        return False, "无事件动词"

    # ② 时间戳窗口（明确消息时间戳是用户强调的）
    mt = parse_msg_time(msg.get("time"))
    if ED_CFG.get("require_time_match", True):
        if not mt:
            return False, "消息无有效时间戳"
        if ref_time:
            delta = abs((ref_time - mt).total_seconds()) / 60
            if delta > ED_CFG.get("time_window_minutes", 90):
                return False, f"时间差{delta:.0f}分超窗口"

    # ③ 主体相关：标题命中标的关键词
    title = (msg.get("title", "")).lower()
    hit_symbols = [k for k in (symbol_keywords or []) if k.lower() in title]
    if not hit_symbols:
        # 标题没命中但描述命中且是S级，也放行
        if msg.get("level") == "S" and any(k.lower() in text for k in (symbol_keywords or [])):
            hit_symbols = ["S级强相关"]
        else:
            return False, "主体与异动标的不相关"

    return True, f"命中事件[{','.join(event_hits[:3])}] 标的[{','.join(hit_symbols[:2])}]"


# ---------- 日志 ----------

def load_log():
    if os.path.exists(LOG_PATH):
        try:
            with open(LOG_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_log_entry(entry):
    log = load_log()
    log.insert(0, entry)          # 最新在前
    log = log[:200]               # 保留最近200次巡检
    tmp = LOG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LOG_PATH)


def load_snapshot():
    if os.path.exists(SNAPSHOT_PATH):
        try:
            with open(SNAPSHOT_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None


def save_snapshot(snap):
    with open(SNAPSHOT_PATH, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)


# ---------- 消息追查 ----------

def get_news():
    """拉最新消息并缓存60秒，避免重复抓取"""
    now = time.time()
    if NEWS_CACHE["data"] and NEWS_CACHE["time"] and (now - NEWS_CACHE["time"] < 60):
        return NEWS_CACHE["data"]
    try:
        # write=False：只拿消息不落盘，避免覆盖工作台的 news.json（含评分/刷新提示）
        news = fetch_news.run(verbose=False, do_score=False, write=False)
        NEWS_CACHE["data"] = news
        NEWS_CACHE["time"] = now
        return news
    except Exception as e:
        print(f"  [消息追查] 抓取失败: {e}")
        return NEWS_CACHE["data"] or {"messages": []}


def find_related_news(anomalies, ref_time=None, event_driven=True):
    """
    检索能解释异动的『明确催化事件』消息。
    event_driven=True 时只返回通过 is_event_message 校验的消息（用户要求的事件驱动策略）；
    纯市场行为（无明确事件）返回空 → 上层不记录、不发邮件。
    """
    news = get_news()
    messages = news.get("messages", []) if news else []
    if not messages:
        return []

    # 收集异动标的的关键词（去重）
    kws = set()
    for a in anomalies:
        for k in a.get("keywords", []):
            kws.add(k)

    related = []
    for m in messages:
        text = (m.get("title", "") + " " + m.get("desc", "")).lower()
        hits = [k for k in kws if k.lower() in text]
        if not hits:
            continue
        if event_driven and ED_CFG.get("enabled", True):
            ok, why = is_event_message(m, ref_time, list(kws))
            if not ok:
                continue
        else:
            why = "关键词命中"
        related.append({"msg": m, "hits": hits, "reason": why})

    # 排序：S级 > 命中多 > 时间近
    level_rank = {"S": 3, "A": 2, "B": 1}
    def sort_key(x):
        mt = parse_msg_time(x["msg"].get("time"))
        recency = -abs((ref_time - mt).total_seconds()) if (mt and ref_time) else -1e9
        return (level_rank.get(x["msg"].get("level"), 0), len(x["hits"]), recency)
    related.sort(key=sort_key, reverse=True)
    return related[:8]


# ---------- 影响面与买卖参考 ----------

def judge_impact(anomalies, related_news, liquidity, us_anomalies=None):
    """四维影响面判断 + 买卖参考（A股与美股方向合并）"""
    us_anomalies = us_anomalies or []
    # 方向：按标的去重后统计（同一标的的多条异常只算一次方向）
    # 避免"日内跌+振幅+均线"三条把方向计数放大3倍
    def tally(items, types):
        d = {}
        for a in items:
            if a["type"] in types and a.get("value") is not None:
                sym = a.get("symbol")
                if sym not in d or abs(a["value"]) > abs(d[sym]):
                    d[sym] = a["value"]
        return sum(1 for v in d.values() if v > 0), sum(1 for v in d.values() if v < 0), d

    cn_up, cn_down, cn_dir = tally(anomalies, ("日内异动", "急涨急跌"))
    us_up, us_down, us_dir = tally(us_anomalies, ("美股异动", "美股急涨跌"))
    # 美股权重0.8（与A股接近但略低，因是延迟行情）
    ups = cn_up + us_up * 0.8
    downs = cn_down + us_down * 0.8

    # 消息面方向
    news_bull = sum(1 for r in related_news if any(d.get("d") == "up" for d in r["msg"].get("dirs", [])))
    news_bear = sum(1 for r in related_news if any(d.get("d") == "down" for d in r["msg"].get("dirs", [])))
    s_news = [r["msg"] for r in related_news if r["msg"].get("level") == "S"]

    # 流动性背景（A股 + SOX 两条线）
    liq_a = 50
    liq_sox = 50
    if liquidity and "lines" in liquidity:
        liq_a = liquidity["lines"].get("A股", {}).get("score", 50)
        liq_sox = liquidity["lines"].get("SOX", {}).get("score", 50)

    # 打分：技术40% + 消息40% + 流动性20%
    tech_score = 50 + (ups - downs) * 12
    news_score = 50 + (news_bull - news_bear) * 12
    liq_score = (liq_a + liq_sox) / 2
    total = tech_score * 0.4 + news_score * 0.4 + liq_score * 0.2
    total = max(0, min(100, total))

    w = RULES.get("judgement", {})
    if total >= w.get("bull_threshold", 65):
        signal, tone = "偏多关注", "red"
        action = "技术面与消息面共振向上，可关注买点，但注意追高风险与仓位控制"
    elif total <= w.get("bear_threshold", 35):
        signal, tone = "偏空警惕", "green"
        action = "技术面走弱且消息面偏空，注意减仓或规避，防范继续下探"
    elif abs(news_bull - news_bear) > 0 and abs(ups - downs) > 0 and (ups - downs) * (news_bull - news_bear) < 0:
        signal, tone = "观望", "orange"
        action = "技术面与消息面信号矛盾，等待方向明确，不急于动手"
    else:
        signal, tone = "中性震荡", "blue"
        action = "无显著共振信号，按原计划执行，无需特别操作"

    # 范围：A股+美股标的
    symbols = [a.get("symbol_name") for a in anomalies + us_anomalies if a.get("symbol_name")]
    symbols = list(dict.fromkeys(symbols))  # 去重保序
    scope = f"涉及 {len(symbols)} 个标的：{'、'.join(symbols[:4])}" if symbols else "全局市场"

    # 时效：S级消息偏持续，纯技术偏脉冲
    timing = "持续性（有政策/重大消息催化）" if s_news else "脉冲式（技术面/资金行为为主）"

    return {
        "signal": signal, "tone": tone, "action": action,
        "score": round(total), "scope": scope, "timing": timing,
        "tech_score": round(tech_score), "news_score": round(news_score), "liq_score": round(liq_score),
        "liq_a": liq_a, "liq_sox": liq_sox,
        "s_news": [m.get("title") for m in s_news],
    }


# ---------- 报告生成 ----------

def _fmt_num(v):
    """点位格式化：大数保留1位，小数多留几位。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    return f"{v:.1f}" if abs(v) >= 100 else f"{v:.3f}" if abs(v) < 10 else f"{v:.2f}"


def _view_brief(v):
    """把某标的的 ICT/PA 研判浓缩成一段可操作的话：方向 + 支撑/压力区间 + 触发 + 失效 + 目标。"""
    if not v:
        return ""
    vw = v.get("view", {}) or {}
    stance = vw.get("stance", "中性")
    color = "var(--red)" if "偏多" in stance else ("var(--green)" if "偏空" in stance else "#64748b")
    parts = [f"<b style='color:{color}'>{v.get('name','')} · {stance}</b>"]
    headline = vw.get("headline", "")
    if headline:
        parts[0] += f"（{headline}）"
    z = v.get("zones", {}) or {}
    sup = (z.get("supports") or [])[:2]
    res = (z.get("resistances") or [])[:2]
    if sup:
        parts.append("支撑 " + " / ".join(f"{_fmt_num(x.get('low'))}–{_fmt_num(x.get('high'))}" for x in sup))
    if res:
        parts.append("压力 " + " / ".join(f"{_fmt_num(x.get('low'))}–{_fmt_num(x.get('high'))}" for x in res))
    reason = vw.get("reasoning", "")
    if reason:
        parts.append(f"依据：{reason}")
    for k, label in (("trigger", "机会/触发"), ("target", "目标"), ("invalidation", "失效")):
        txt = vw.get(k, "")
        if txt:
            parts.append(f"{label}：{txt}")
    return "<br>　".join(parts)


def _view_item(v):
    """把研判整理成前端结构化卡片所需的数据（纯 dict，便于前端按卡片渲染）。"""
    vw = v.get("view", {}) or {}
    st = v.get("structure", {}) or {}
    stance = vw.get("stance", "中性")
    # 方向归类：偏多/偏空/中性（用于配色）
    if "偏多" in stance:
        stance_cls = "bull"
    elif "偏空" in stance:
        stance_cls = "bear"
    else:
        stance_cls = "neutral"
    # 支撑/压力/BSL/SSL 不再下发：价位已在 trigger/target/invalidation 文字中说明，
    # 独立 chip 与文字重复且「×命中次数」不易理解。邮件正文 _view_brief 仍保留完整描述。
    return {
        "key": v.get("key", ""),
        "name": v.get("name", ""),
        "price": _fmt_num(v.get("price")),
        "pct": round(float(v.get("pct") or 0), 2),
        "asof": v.get("asof", ""),
        "session": v.get("session", ""),
        "session_label": v.get("session_label", ""),
        "price_source": v.get("price_source", ""),
        "limited": v.get("data_level") != "daily",
        "stance": stance, "stance_cls": stance_cls,
        "confidence": vw.get("confidence", ""),
        "headline": vw.get("headline", ""),
        "reasoning": vw.get("reasoning", ""),
        "structure": st.get("trend", ""),
        "trigger": vw.get("trigger", ""),
        "target": vw.get("target", ""),
        "invalidation": vw.get("invalidation", ""),
    }


# 研判卡片展示分组：A股大盘 → 半导体 → 消费 → 银行 → 美股 → 其他。
# 用 key 精确映射（名称可能含"半导体"等词导致误判，如科创50/费城半导体）。
_VIEW_GROUP = {
    "sh000001": 0, "sh000688": 0, "sz399006": 0,   # A股大盘：上证/科创50/创业板
    "sh512480": 1,                                  # 半导体ETF
    "sz159928": 2,                                  # 消费ETF
    "sh512800": 3,                                  # 银行ETF
}


def _view_sort_key(item):
    """组内按异动幅度降序，同幅度按名称稳定排序；仅调整展示顺序，不影响研判内容。"""
    key = (item.get("key") or "") if isinstance(item, dict) else ""
    name = (item.get("name") or "") if isinstance(item, dict) else ""
    group = _VIEW_GROUP.get(key, 4 if key.startswith("gb_") else 5)
    pct = abs(float((item.get("pct") or 0) if isinstance(item, dict) else 0))
    return (group, -pct, name)


def build_report(result, anomalies, related, judgement, trigger, us_anomalies=None):
    """生成巡检报告（同时用于邮件和日志）"""
    now = datetime.now()
    ts = now.strftime("%Y-%m-%d %H:%M")
    us_anomalies = us_anomalies or []
    # 标题：A股+美股取最严重的异常
    level_order = {"high": 3, "mid": 2, "low": 1, "micro": 0}
    all_anoms = list(anomalies) + list(us_anomalies)
    top = max(all_anoms, key=lambda a: level_order.get(a.get("level"), 0)) if all_anoms else None
    if top:
        mkt = "美股" if top.get("market") == "美股" else "A股"
        title = f"{mkt}异动提醒 · {top['symbol_name']} {top['type']}"
    else:
        title = "盘中巡检 · 无异常"

    blocks = []

    # 技术面：列出全部异常，不再截断（同一标的的多条异常合并展示，避免刷屏但信息完整）
    def _group_anoms(items):
        grouped = {}
        for a in items:
            key = a.get("symbol_name") or a.get("symbol") or "?"
            grouped.setdefault(key, []).append(a)
        lines = []
        for sym, arr in grouped.items():
            # 高级别在前；同标的异常用顿号连成一条
            arr.sort(key=lambda a: {"high": 3, "mid": 2, "low": 1, "micro": 0}.get(a.get("level"), 0), reverse=True)
            details = "；".join(a["desc"] for a in arr)
            lines.append(f"• {sym}（{len(arr)}项）：{details}")
        return lines

    tech_lines = _group_anoms(anomalies)
    blocks.append({"name": "技术面", "text": "<br>".join(tech_lines) if tech_lines else "各标的运行平稳，未触发异常阈值。",
                   "tone": "red" if any(a["level"] == "high" for a in anomalies) else "gray"})

    # ★ ICT+PA 技术研判（带观点 + 支撑压力区间 + 机会/失效/目标）—— 覆盖全部异动标的
    views = (result.get("views") or {})
    if views:
        focus_keys = list(dict.fromkeys([a.get("symbol") for a in anomalies + us_anomalies if a.get("symbol")]))
        # ★ 按指定顺序展示：A股大盘 → 半导体 → 消费 → 银行 → 美股；组内异动幅度降序。
        # 用户反馈"最新巡检的跑最后"——根因是这里按 anomalies 检测顺序（A股异常在前、
        # 美股在后）拼接，导致刚巡检出的美股/后来者沉底。改为稳定分组排序。
        focus_keys.sort(key=lambda k: _view_sort_key({"key": k, "name": (views.get(k) or {}).get("name", ""),
                                                      "pct": (views.get(k) or {}).get("pct", 0)}))
        view_lines, view_items = [], []
        for key in focus_keys:  # 不再截断到3个，全部异动标的都给研判
            v = views.get(key)
            brief = _view_brief(v)
            if brief:
                view_lines.append("• " + brief)
            if v:
                view_items.append(_view_item(v))
        if view_lines:
            # kind=techview 让前端用结构化卡片渲染；text 仍保留纯文本供邮件兼容
            blocks.append({"name": "技术研判·机会与风险", "text": "<br>".join(view_lines),
                           "tone": "orange", "kind": "techview", "items": view_items})

    # 事件驱动（带明确时间戳）
    if related:
        news_lines = []
        for r in related[:5]:
            m = r["msg"]
            badge = f"[{m.get('level','B')}级]" if m.get("level") else ""
            news_lines.append(f"• {badge} {m.get('time','')} · {m.get('title','')}")
        blocks.append({"name": "催化事件", "text": "<br>".join(news_lines), "tone": "orange"})
    else:
        blocks.append({"name": "事件驱动", "text": "未找到明确催化事件（市场自身行为），按策略不记录。", "tone": "gray"})

    # 美股（独立区块）：全部列出，按标的合并，不再"…另有 N 条"
    us_quotes = result.get("us_quotes", {})
    if us_quotes:
        us_lines = _group_anoms(us_anomalies)
        if not us_lines:
            us_lines.append("• 美股各标的运行平稳")
        blocks.append({"name": "美股", "text": "<br>".join(us_lines),
                       "tone": "red" if any(a["level"] == "high" for a in us_anomalies) else "blue"})

    # 影响面
    blocks.append({"name": "影响面", "text": f"方向信号：{judgement['signal']}<br>范围：{judgement['scope']}<br>时效：{judgement['timing']}",
                   "tone": judgement["tone"]})

    # 大盘环境
    blocks.append({"name": "大盘环境", "text": f"流动性评分 A股 {judgement['liq_a']} / 半导体 {judgement['liq_sox']}（背景分，满分100）",
                   "tone": "blue"})

    # 买卖参考
    blocks.append({"name": "买卖参考", "text": f"<b>{judgement['signal']}</b> — {judgement['action']}<br><span style='color:#94a3b8'>依据：技术面{judgement['tech_score']} + 消息面{judgement['news_score']} + 流动性{judgement['liq_score']}（40%/40%/20%）</span>",
                   "tone": judgement["tone"]})

    return {
        "title": title, "time": ts, "mode": trigger,
        "blocks": blocks,
        "summary": {"signal": judgement["signal"], "score": judgement["score"],
                    "anomaly_count": len(anomalies), "news_count": len(related)},
    }


# ---------- 主巡检流程 ----------

def inspect(trigger="自动巡检", send_mail=True, verbose=True):
    """执行一次完整巡检"""
    if verbose:
        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 开始巡检（{trigger}）")

    # 1. 技术面（带重试保护）
    prev = load_snapshot()
    try:
        result = technical.analyze(prev_state=prev)
    except Exception as e:
        if verbose:
            print(f"  行情拉取失败: {type(e).__name__} {e}")
        # 用上次快照兜底，避免整个巡检崩掉
        return {"skipped": True, "reason": f"行情拉取失败: {type(e).__name__}: {e}"}

    us_anomalies = result.get("us_anomalies", [])
    us_quotes = result.get("us_quotes", {})
    # 非A股交易日：只要美股有数据就继续，否则跳过
    if not result.get("trading_day") and not us_quotes:
        if verbose:
            print(f"  非交易日且无美股数据（{result.get('a_share_reason')}），跳过")
        return {"skipped": True, "reason": result.get("a_share_reason")}

    save_snapshot(result.get("snapshot", {}))
    # 美股行情落盘，供前端看板读取（原子写入）
    if us_quotes:
        _sess = next((q.get("session_label", "") for q in us_quotes.values() if q.get("session_label")), "")
        uq_payload = {"updated_at": result["checked_at"], "quotes": us_quotes,
                      "anomalies": us_anomalies, "session_label": _sess}
        tmp = US_QUOTES_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(uq_payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, US_QUOTES_PATH)

    # ICT+PA 技术研判落盘，供前端盯盘中心展示（原子写入）
    views = result.get("views", {})
    if views:
        tv_payload = {"updated_at": result["checked_at"], "views": views}
        tmp = TECH_VIEW_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tv_payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TECH_VIEW_PATH)
        if verbose:
            print(f"  技术研判：{len(views)} 个标的已生成 ICT/PA 研判")

    anomalies = result.get("anomalies", [])
    if verbose:
        print(f"  技术面：A股{len(result['quotes'])}标的/{len(anomalies)}异常，美股{len(us_quotes)}标的/{len(us_anomalies)}异常")

    # 2. 无异常：只记日志，不发邮件
    if not anomalies and not us_anomalies:
        entry = {"time": result["checked_at"], "trigger": trigger, "anomalies": 0,
                 "signal": "中性震荡", "report": None, "mail": None}
        save_log_entry(entry)
        return {"anomalies": 0, "mail": None}

    # 3. 事件驱动判定：找能解释异动的『明确催化事件』消息
    ref_time = parse_msg_time(result.get("checked_at"))
    try:
        related = find_related_news(anomalies + us_anomalies, ref_time=ref_time, event_driven=True)
    except Exception as e:
        related = []
        if verbose:
            print(f"  消息追查失败（降级为空）: {type(e).__name__} {e}")
    if verbose:
        print(f"  事件追查：命中 {len(related)} 条明确催化事件")

    # ★ 核心策略：有异动但找不到明确事件 → 判定为市场自身行为，不发邮件。
    # 但保留一条精简审计记录，让前端能确认巡检确实跑过（否则日志空窗，无法判断系统在不在工作）。
    if ED_CFG.get("enabled", True) and not related:
        if verbose:
            print("  未找到明确事件驱动（市场自身行为），按策略不发邮件")
        save_log_entry({
            "time": result["checked_at"], "trigger": trigger,
            "anomalies": len(anomalies), "us_anomalies": len(us_anomalies),
            "event_driven": False, "event_count": 0,
            "signal": "纯技术异动", "report": None, "mail": None,
            "note": "检测到异动但无明确催化事件，按策略静默（市场自身行为）",
        })
        return {"anomalies": len(anomalies), "us_anomalies": len(us_anomalies),
                "event_driven": False, "skipped_reason": "市场自身行为，无明确事件驱动",
                "signal": "无事件", "mail": None}

    # 4. 影响面 + 买卖参考
    news_data = get_news() or {}
    liquidity = news_data.get("liquidity")
    judgement = judge_impact(anomalies, related, liquidity, us_anomalies)

    # 5. 生成报告（带事件时间戳与判定依据）
    report = build_report(result, anomalies, related, judgement, trigger, us_anomalies)
    # 把事件判定信息写进报告
    report["event_driven"] = True
    report["events"] = [{
        "title": r["msg"].get("title", ""),
        "time": r["msg"].get("time", ""),
        "reason": r.get("reason", ""),
        "level": r["msg"].get("level", "B"),
        "url": r["msg"].get("url", ""),
    } for r in related[:5]]

    # 6. 邮件推送：仅自动巡检(send_mail=True) + 找到明确事件时发
    mail_result = None
    if send_mail and related:
        mail_result = mailer.send(report)
        if verbose:
            print(f"  邮件: {mail_result['mode']} - {mail_result.get('reason') or mail_result.get('sent_at', '')}")
    elif verbose:
        reason = "手动巡检不发邮件" if not send_mail else "无明确事件不发邮件"
        print(f"  邮件: 跳过（{reason}）")

    # 7. 写日志
    entry = {
        "time": result["checked_at"], "trigger": trigger,
        "anomalies": len(anomalies), "us_anomalies": len(us_anomalies),
        "event_driven": True, "event_count": len(related),
        "signal": judgement["signal"],
        "score": judgement["score"], "report": report, "mail": mail_result,
    }
    save_log_entry(entry)

    return {"anomalies": len(anomalies), "us_anomalies": len(us_anomalies),
            "event_driven": True, "event_count": len(related),
            "signal": judgement["signal"], "score": judgement["score"],
            "mail": mail_result, "report": report}


# ---------- 定时调度 ----------

def generate_technical_view(verbose=True):
    """
    轻量生成 ICT+PA 技术研判并落盘（不写日志、不发邮件）。
    用于服务启动时预生成，让前端一打开就有研判可看。
    """
    try:
        result = technical.analyze()
    except Exception as e:
        if verbose:
            print(f"  [研判预生成] 行情拉取失败: {type(e).__name__} {e}")
        return {"ok": False, "reason": str(e)}
    views = result.get("views", {})
    if views:
        tv_payload = {"updated_at": result["checked_at"], "views": views}
        tmp = TECH_VIEW_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tv_payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TECH_VIEW_PATH)
    if verbose:
        print(f"  [研判预生成] {len(views)} 个标的 ICT/PA 研判已落盘")
    return {"ok": True, "count": len(views)}


def next_checkpoint(now=None):
    """计算下一个巡检时点（A股+美股），返回 (datetime, label)"""
    now = now or datetime.now()
    points = list(RULES["checkpoints"]) + list(RULES.get("us_checkpoints", []))
    candidates = []
    for c in points:
        # A股时点只在交易日候选；美股时点每天候选（美股盘=北京时间夜间跨日）
        mkt = c.get("market", "A股")
        if mkt == "A股":
            ok, _ = technical.is_trading_day()
            if not ok:
                continue
        t = datetime.strptime(c["time"], "%H:%M").time()
        # 美股凌晨时点（00:00~05:00）属于"次日"，需要+1天判断
        base = now if t.hour < 12 else now
        cand = base.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        mkt = c.get("market", "A股")
        candidates.append((cand, f"{mkt}·{c['label']}"))
    candidates.sort(key=lambda x: x[0])
    return candidates[0] if candidates else (now + timedelta(hours=1), "巡检")


def scheduler_loop():
    """后台线程：按固定时点巡检 + 事件触发"""
    print("[盯盘] 调度线程启动")
    while True:
        target, label = next_checkpoint()
        wait = (target - datetime.now()).total_seconds()
        print(f"[盯盘] 下次巡检: {target.strftime('%H:%M')} {label}（{int(wait)}秒后）")
        if wait > 0:
            time.sleep(min(wait, 300))  # 分段睡，便于响应
            continue
        # 到达时点
        try:
            inspect(trigger=f"定时·{label}")
        except Exception as e:
            print(f"[盯盘] 巡检失败: {type(e).__name__} {e}")
        time.sleep(60)  # 防止同一时点重复触发


def start_scheduler():
    t = threading.Thread(target=scheduler_loop, daemon=True)
    t.start()
    return t


# ---------- CLI ----------

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="盘中盯盘助手")
    ap.add_argument("--once", action="store_true", help="立即巡检一次")
    ap.add_argument("--no-mail", action="store_true", help="本次不发邮件")
    ap.add_argument("--loop", action="store_true", help="启动定时调度")
    ap.add_argument("--test-mail", action="store_true", help="发测试邮件")
    args = ap.parse_args()

    if args.test_mail:
        r = mailer.send_test()
        print(f"测试邮件: mode={r['mode']} ok={r['ok']}")
        if r["mode"] == "preview":
            print(r["text"])
    elif args.loop:
        start_scheduler()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("已停止")
    else:
        r = inspect(trigger="手动巡检", send_mail=not args.no_mail)
        print("\n结果:", json.dumps({k: v for k, v in r.items() if k != "report"},
                                   ensure_ascii=False, default=str))
