#!/usr/bin/env python3
"""
盯盘调度主模块 - 盘中交易辅助助手的大脑

链路：定时巡检 → 技术面异常检测 → 追查触发消息 → 影响面判断 → 买卖参考 → 邮件推送 → 写日志

调度：
  - 固定时点（monitor_rules.json checkpoints）：09:25/09:35/09:40/10:00 + 每半小时，共 11 个时点
  - 技术研判（refresh_view）由报价线程落盘后同步触发（60 秒），不再单独起研判线程
"""
import os
import json
import time
import threading
from datetime import datetime, timedelta

import technical
import trading_session
import mailer
import fetch_news
import subs
import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

LOG_PATH = os.path.join(BASE, "monitor_log.json")
SNAPSHOT_PATH = os.path.join(BASE, ".monitor_snapshot.json")
TECH_VIEW_PATH = os.path.join(BASE, "technical_view.json")   # ICT+PA 技术研判落盘

# 消息检索关键词：按异常类型补充通用词
EXTRA_KEYWORDS = ["突发", "紧急", "大涨", "大跌", "拉升", "跳水", "政策", "监管"]
_view_lock = threading.Lock()
ED_CFG = RULES.get("event_driven", {})
EVENT_PATTERNS = [p.lower() for p in ED_CFG.get("event_patterns", [])]

# 刷新节奏（monitor_rules.json 的 refresh 段可调）
REFRESH_CFG = RULES.get("refresh", {})
QUOTES_TTL = int(REFRESH_CFG.get("quotes_ttl_seconds", 90))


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
    """读取最新消息：统一调用公共入口（5 分钟 TTL + 单飞锁），不再自行抓取上游。"""
    try:
        return fetch_news.get_news(verbose=False)
    except Exception as e:
        print(f"  [消息追查] 获取失败: {e}")
        return {"messages": []}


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

def load_pulse():
    """读盘面脉搏信号；stale（收盘定格）或缺失时返回 None，不参与盘中打分。"""
    try:
        with open(os.path.join(BASE, "market_pulse.json"), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("stale"):
            return None
        # 数据超过 15 分钟视为过期，不参与判断
        ts = d.get("updated_at")
        if ts:
            age = (datetime.now() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds()
            if age > 900:
                return None
        return d
    except Exception:
        return None


def judge_impact(anomalies, related_news, liquidity):
    """四维影响面判断 + 买卖参考（A股）"""
    # 按标的去重后统计方向，同一标的的多条异常只算一次
    def tally(items, types):
        d = {}
        for a in items:
            if a["type"] in types and a.get("value") is not None:
                sym = a.get("symbol")
                if sym not in d or abs(a["value"]) > abs(d[sym]):
                    d[sym] = a["value"]
        return sum(1 for v in d.values() if v > 0), sum(1 for v in d.values() if v < 0), d

    cn_up, cn_down, cn_dir = tally(anomalies, ("日内异动", "急涨急跌"))
    ups, downs = cn_up, cn_down

    # 消息面方向
    news_bull = sum(1 for r in related_news if any(d.get("d") == "up" for d in r["msg"].get("dirs", [])))
    news_bear = sum(1 for r in related_news if any(d.get("d") == "down" for d in r["msg"].get("dirs", [])))
    s_news = [r["msg"] for r in related_news if r["msg"].get("level") == "S"]

    # 流动性背景（A股）
    liq_a = 50
    if liquidity and "lines" in liquidity:
        liq_a = liquidity["lines"].get("A股", {}).get("score", 50)

    # 打分：技术 / 消息 / 流动性（权重可在 monitor_rules.json 的 judgement.weights 调）
    tech_score = 50 + (ups - downs) * 12
    news_score = 50 + (news_bull - news_bear) * 12
    liq_score = liq_a

    # 盘面脉搏（全市场资金/量能/宽度）作为第四维度；stale 不参与盘中判断
    pulse = load_pulse()
    pulse_score, pulse_signal = None, ""
    if pulse:
        ps = float((pulse.get("signal") or {}).get("score") or 0)
        pulse_score = max(0, min(100, 50 + ps * 16))  # 信号分 -3~+3 → 0~100
        pulse_signal = (pulse.get("signal") or {}).get("signal", "")

    w = RULES.get("judgement", {}).get("weights", {}) or {}
    w_tech = float(w.get("tech", 0.55))
    w_news = float(w.get("news", 0.35))
    w_liq = float(w.get("liq", 0.10))
    base_sum = (w_tech + w_news + w_liq) or 1.0
    # 脉搏权重从配置读；其余三维按 (1 - 脉搏权重) 缩放，保证总和为 1
    w_pulse = float(RULES.get("market_pulse", {}).get("weight_in_judgement", 0.15)) if pulse else 0.0
    scale = (1.0 - w_pulse) / base_sum
    w_tech, w_news, w_liq = w_tech * scale, w_news * scale, w_liq * scale

    total = tech_score * w_tech + news_score * w_news + liq_score * w_liq
    if pulse_score is not None:
        total += pulse_score * w_pulse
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

    # 范围：A股标的
    symbols = [a.get("symbol_name") for a in anomalies if a.get("symbol_name")]
    symbols = list(dict.fromkeys(symbols))  # 去重保序
    scope = f"涉及 {len(symbols)} 个标的：{'、'.join(symbols[:4])}" if symbols else "全局市场"

    # 时效：S级消息偏持续，纯技术偏脉冲
    timing = "持续性（有政策/重大消息催化）" if s_news else "脉冲式（技术面/资金行为为主）"

    return {
        "signal": signal, "tone": tone, "action": action,
        "score": round(total), "scope": scope, "timing": timing,
        "tech_score": round(tech_score), "news_score": round(news_score), "liq_score": round(liq_score),
        "pulse_score": round(pulse_score) if pulse_score is not None else None,
        "pulse_signal": pulse_signal,
        "liq_a": liq_a,
        "weights": {"tech": round(w_tech, 2), "news": round(w_news, 2), "liq": round(w_liq, 2),
                    "pulse": round(w_pulse, 2)},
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
        "limited": v.get("data_level") != "daily",
        "stance": stance, "stance_cls": stance_cls,
        "confidence": vw.get("confidence", ""),
        "tf_label": vw.get("tf", v.get("tf_label", "")),
        "headline": vw.get("headline", ""),
        "reasoning": vw.get("reasoning", ""),
        "structure": st.get("trend", ""),
        "trigger": vw.get("trigger", ""),
        "target": vw.get("target", ""),
        "invalidation": vw.get("invalidation", ""),
    }


# 研判卡片展示分组：A股大盘 → 半导体 → 消费 → 银行 → 其他
_VIEW_GROUP = {
    "sh000001": 0, "sh000688": 0, "sz399006": 0,
    "sh512480": 1,
    "sz159928": 2,
    "sh512800": 3,
}


def _view_sort_key(item):
    key = (item.get("key") or "") if isinstance(item, dict) else ""
    name = (item.get("name") or "") if isinstance(item, dict) else ""
    group = _VIEW_GROUP.get(key, 4)
    pct = abs(float((item.get("pct") or 0) if isinstance(item, dict) else 0))
    return (group, -pct, name)


def build_report(result, anomalies, related, judgement, trigger, sub_keys=None):
    """生成巡检报告（同时用于邮件和日志）

    sub_keys: 已开启预警的标的 key 集合；传入时研判块只保留这些标的。
    """
    now = datetime.now()
    ts = now.strftime("%Y-%m-%d %H:%M")
    allowed = set(sub_keys) if sub_keys is not None else None
    level_order = {"high": 3, "mid": 2, "low": 1, "micro": 0}
    top = max(anomalies, key=lambda a: level_order.get(a.get("level"), 0)) if anomalies else None
    if top:
        title = f"A股异动提醒 · {top['symbol_name']} {top['type']}"
    else:
        title = "盘中巡检 · 无异常"

    blocks = []

    # 技术面：列出全部异常，同一标的的多条异常合并展示
    def _group_anoms(items):
        grouped = {}
        for a in items:
            key = a.get("symbol_name") or a.get("symbol") or "?"
            grouped.setdefault(key, []).append(a)
        lines = []
        for sym, arr in grouped.items():
            arr.sort(key=lambda a: {"high": 3, "mid": 2, "low": 1, "micro": 0}.get(a.get("level"), 0), reverse=True)
            details = "；".join(a["desc"] for a in arr)
            lines.append(f"• {sym}（{len(arr)}项）：{details}")
        return lines

    tech_lines = _group_anoms(anomalies)
    blocks.append({"name": "技术面", "text": "<br>".join(tech_lines) if tech_lines else "各标的运行平稳，未触发异常阈值。",
                   "tone": "red" if any(a["level"] == "high" for a in anomalies) else "gray"})

    # ICT+PA 技术研判
    views = (result.get("views") or {})
    if views:
        focus_keys = list(dict.fromkeys([a.get("symbol") for a in anomalies if a.get("symbol")]))
        if allowed is not None:
            focus_keys = [k for k in focus_keys if k in allowed]
        focus_keys.sort(key=lambda k: _view_sort_key({"key": k, "name": (views.get(k) or {}).get("name", ""),
                                                      "pct": (views.get(k) or {}).get("pct", 0)}))
        view_lines, view_items = [], []
        for key in focus_keys:
            v = views.get(key)
            brief = _view_brief(v)
            if brief:
                view_lines.append("• " + brief)
            if v:
                view_items.append(_view_item(v))
        if view_lines:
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
        blocks.append({"name": "催化事件", "text": "本轮未追查到明确催化事件，按技术面信号判断（事件仅作加分项）。", "tone": "gray"})

    # 影响面
    blocks.append({"name": "影响面", "text": f"方向信号：{judgement['signal']}<br>范围：{judgement['scope']}<br>时效：{judgement['timing']}",
                   "tone": judgement["tone"]})

    # 大盘环境（含盘面脉搏）
    wj = judgement.get("weights", {})
    pulse = load_pulse()
    env = f"流动性评分 A股 {judgement['liq_a']}（12 小时背景分，盘中权重 {int(wj.get('liq',0.1)*100)}%）"
    if pulse:
        sg = pulse.get("signal") or {}
        env += (f"<br>盘面脉搏：<b>{sg.get('signal','')}</b> · 量能{pulse.get('volume_temp')}× · "
                f"增量{pulse.get('main_delta_yi')}亿 · 涨跌 {pulse.get('up')}/{pulse.get('down')}"
                f"（{' · '.join(sg.get('reasons',[])[:3])}）")
    blocks.append({"name": "大盘环境", "text": env, "tone": "blue"})

    # 买卖参考
    score_parts = [f"技术面{judgement['tech_score']}", f"消息面{judgement['news_score']}",
                   f"流动性{judgement['liq_score']}"]
    weight_parts = [int(wj.get('tech',0.55)*100), int(wj.get('news',0.35)*100), int(wj.get('liq',0.1)*100)]
    if judgement.get("pulse_score") is not None:
        score_parts.append(f"盘面脉搏{judgement['pulse_score']}")
        weight_parts.append(int(wj.get('pulse',0.15)*100))
    basis = " + ".join(score_parts) + f"（{'/'.join(str(x) for x in weight_parts)}%）"
    blocks.append({"name": "买卖参考", "text": f"<b>{judgement['signal']}</b> — {judgement['action']}<br><span style='color:#94a3b8'>依据：{basis}</span>",
                   "tone": judgement["tone"]})

    return {
        "title": title, "time": ts, "mode": trigger,
        "blocks": blocks,
        "summary": {"signal": judgement["signal"], "score": judgement["score"],
                    "anomaly_count": len(anomalies), "news_count": len(related)},
    }


# ---------- 统一刷新链路 ----------

def _load_fresh_quotes():
    """复用报价线程结果（默认 30 秒一刷）；过期或不可用返回 None。"""
    try:
        import quotes as quotes_mod
        p = quotes_mod.load()
        if not p:
            return None
        age = quotes_mod.age_seconds(p)
        if age is None or age > QUOTES_TTL:
            return None
        return p.get("a")
    except Exception:
        return None


def refresh_view(verbose=False, trigger="event"):
    """刷新技术面视图并落盘；加锁避免报价线程与手动巡检/接口并发交错写。"""
    with _view_lock:
        return _refresh_view(verbose=verbose, trigger=trigger)


def _refresh_view(verbose=False, trigger="event"):
    """
    刷新技术面视图（异动 + ICT/PA 研判）并落盘 technical_view.json。
    不写日志、不发邮件 —— 供报价线程高频调用，也供 inspect() 复用，
    保证"页面上看到的"和"巡检判断的"是同一份数据。
    """
    with runlog.trace("monitor", "refresh_view", trigger=trigger,
                      input={"verbose": verbose}) as t:
        a_q = _load_fresh_quotes()
        prev = load_snapshot()
        try:
            result = technical.analyze(prev_state=prev, quotes=a_q)
        except Exception as e:
            if verbose:
                print(f"  行情拉取失败: {type(e).__name__} {e}")
            t.set_status("skipped")
            t.set_output({"reason": f"行情拉取失败: {type(e).__name__}: {e}"})
            return {"skipped": True, "reason": f"行情拉取失败: {type(e).__name__}: {e}"}

        save_snapshot(result.get("snapshot", {}))

        views = result.get("views", {})
        payload = {
            "updated_at": result["checked_at"],
            "views": views,
            "quotes": result.get("quotes", {}),
            "anomalies": result.get("anomalies", []),
            "trading_day": result.get("trading_day"),
        }
        tmp = TECH_VIEW_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TECH_VIEW_PATH)

        if verbose and views:
            print(f"  技术研判：{len(views)} 个标的已刷新")
        t.set_output({"checked_at": result.get("checked_at"),
                      "trading_day": result.get("trading_day"),
                      "quotes": len(result.get("quotes") or {}),
                      "views": len(views),
                      "anomalies": len(result.get("anomalies") or []),
                      "anomaly_types": [a.get("type") for a in (result.get("anomalies") or [])[:8]],
                      "keys": list(views.keys())})
        return result


# ---------- 主巡检流程 ----------

def _cn_reportable(now=None):
    """A 股是否处于可推送『日内异动』的连续竞价时段。

    非交易日 / 收盘后的报价是当日 15:00 定格数据，不进入巡检报告与通知。
    """
    return trading_session.is_continuous(now or datetime.now())


def inspect(trigger="自动巡检", send_mail=True, verbose=True, result=None):
    """
    执行一次完整巡检：刷新视图 → 追查催化事件 → 影响面打分 → 报告 → 邮件 → 写日志。
    result: 可传入已刷新好的结果（避免重复拉K线）；None 则自行刷新。
    """
    if verbose:
        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 开始巡检（{trigger}）")

    log_trig = "manual" if "手动" in str(trigger) else ("api" if "接口" in str(trigger) else "scheduler")
    with runlog.trace("monitor", "inspect", trigger=log_trig,
                      input={"label": trigger, "send_mail": send_mail,
                             "reuse_result": result is not None}) as t:
        if result is None:
            result = refresh_view(verbose=verbose, trigger=log_trig)
        if result.get("skipped"):
            t.set_status("skipped")
            t.set_output({"reason": result.get("reason")})
            return result

        anomalies = result.get("anomalies", [])

        sub_data = subs.load()
        raw_count = len(anomalies)

        # 非交易时段（收盘后/午休/节假日）的异动是当日定格数据，不推送
        cn_stale = 0
        if not _cn_reportable():
            cn_stale = len(anomalies)
            anomalies = []

        anomalies = [a for a in anomalies if subs.is_on("monitor", a.get("symbol"), sub_data)]
        muted = raw_count - cn_stale - len(anomalies)
        sub_keys = [k for k in (result.get("views") or {}) if subs.is_on("monitor", k, sub_data)]

        if verbose:
            print(f"  技术面：A股{len(result.get('quotes', {}))}标的/{len(anomalies)}异常"
                  + (f"（{cn_stale} 条收盘定格数据已跳过）" if cn_stale else "")
                  + (f"（另有 {muted} 条异动属未订阅标的，已跳过）" if muted else ""))

        # 2. 无异常：只记一条精简日志，不发邮件
        if not anomalies:
            if cn_stale:
                note = f"A股非交易时段，{cn_stale} 条收盘定格数据未推送"
            elif not muted:
                note = "各标的运行平稳，未触发阈值"
            else:
                note = f"{muted} 条异动属于未订阅邮件的标的，已跳过（未发邮件）"
            save_log_entry({"time": result["checked_at"], "trigger": trigger, "anomalies": 0,
                            "signal": "中性震荡", "report": None, "mail": None,
                            "muted": muted, "cn_stale": cn_stale, "note": note})
            t.set_output({"checked_at": result.get("checked_at"), "anomalies": 0,
                          "quotes": len(result.get("quotes") or {}), "muted": muted,
                          "cn_stale": cn_stale, "notified": False, "note": note})
            return {"anomalies": 0, "signal": "中性震荡",
                    "mail": None, "muted": muted, "cn_stale": cn_stale}

        # 3. 事件驱动只作为加分项，不作记录/发送门槛；技术异动必记
        ref_time = parse_msg_time(result.get("checked_at"))
        try:
            related = find_related_news(anomalies, ref_time=ref_time, event_driven=True)
        except Exception as e:
            related = []
            runlog.log_exception("monitor", "find_related_news", e, trigger=log_trig)
            if verbose:
                print(f"  消息追查失败（降级为空）: {type(e).__name__} {e}")
        if verbose:
            print(f"  事件追查：命中 {len(related)} 条催化事件（加分项，不作门槛）")

        # 4. 影响面 + 买卖参考
        news_data = get_news() or {}
        liquidity = news_data.get("liquidity")
        judgement = judge_impact(anomalies, related, liquidity)

        # 5. 生成报告
        report = build_report(result, anomalies, related, judgement, trigger, sub_keys=sub_keys)
        report["event_driven"] = bool(related)
        report["events"] = [{
            "title": r["msg"].get("title", ""),
            "time": r["msg"].get("time", ""),
            "reason": r.get("reason", ""),
            "level": r["msg"].get("level", "B"),
            "url": r["msg"].get("url", ""),
        } for r in related[:5]]

        # 6. 邮件：有高级别异动 或 有 S 级事件时发；手动巡检默认不发
        has_high = any(a.get("level") == "high" for a in anomalies)
        has_s = any(r["msg"].get("level") == "S" for r in related)
        mail_cfg = RULES.get("mail", {})
        should_mail = bool(send_mail) and (
            (has_high and mail_cfg.get("send_on_anomaly", True))
            or (has_s and mail_cfg.get("send_on_s_news", True))
            or (not has_high and not has_s and mail_cfg.get("send_on_normal", False))
        )
        notify_result = None
        if should_mail:
            import notify
            notify_result = notify.send(report)
            if verbose:
                wx = (notify_result.get("wecom") or {}).get("mode")
                ml = (notify_result.get("mail") or {}).get("mode")
                print(f"  通知: 企业微信 {wx} / 邮件 {ml}")
        elif verbose:
            why = "手动巡检不通知" if not send_mail else "无高级别异动且无S级事件"
            print(f"  通知: 跳过（{why}）")

        save_log_entry({
            "time": result["checked_at"], "trigger": trigger,
            "anomalies": len(anomalies),
            "muted": muted, "cn_stale": cn_stale,
            "event_driven": bool(related), "event_count": len(related),
            "signal": judgement["signal"],
            "score": judgement["score"], "report": report, "mail": notify_result,
        })

        t.set_output({
            "checked_at": result.get("checked_at"),
            "quotes": len(result.get("quotes") or {}),
            "anomalies": [{"symbol": a.get("symbol"), "name": a.get("symbol_name"),
                           "type": a.get("type"), "level": a.get("level"),
                           "value": a.get("value")} for a in anomalies[:10]],
            "anomaly_count": len(anomalies), "muted": muted, "cn_stale": cn_stale,
            "event_count": len(related), "signal": judgement["signal"],
            "score": judgement["score"], "notified": bool(notify_result),
            "notify": {k: {"ok": (v or {}).get("ok"), "mode": (v or {}).get("mode")}
                       for k, v in (notify_result or {}).items()} if notify_result else None,
        })
        return {"anomalies": len(anomalies),
                "muted": muted,
                "event_driven": bool(related), "event_count": len(related),
                "signal": judgement["signal"], "score": judgement["score"],
                "mail": notify_result, "report": report}


# ---------- 定时调度 ----------

GRACE = timedelta(seconds=90)     # 时点容差：90 秒内仍算"刚到点"，避免睡过头就丢点
_fired = set()
_fired_order = []


def next_checkpoint(now=None):
    """计算下一个 A股巡检时点，返回 (datetime, label)。"""
    now = now or datetime.now()
    a_ok, _ = technical.is_trading_day()
    candidates = []

    for c in RULES["checkpoints"]:
        if not a_ok:
            continue
        t = datetime.strptime(c["time"], "%H:%M").time()
        cand = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if cand <= now - GRACE:
            cand += timedelta(days=1)
        candidates.append((cand, f"A股·{c['label']}"))

    candidates.sort(key=lambda x: x[0])
    return candidates[0] if candidates else (now + timedelta(hours=1), "巡检")


def _mark_fired(key):
    _fired.add(key)
    _fired_order.append(key)
    while len(_fired_order) > 200:
        _fired.discard(_fired_order.pop(0))


def scheduler_loop():
    """后台线程：按固定时点巡检。20 秒粒度唤醒 + 90 秒容差 + 已触发去重。"""
    print("[盯盘] 调度线程启动")
    runlog.log_event("monitor", "scheduler", event="startup", trigger="startup",
                     input={"checkpoints": [f"{c.get('time')}·{c.get('label')}" for c in RULES.get("checkpoints", [])],
                            "grace_seconds": int(GRACE.total_seconds())})
    while True:
        try:
            now = datetime.now()
            target, label = next_checkpoint(now)
            key = target.strftime("%Y-%m-%d %H:%M") + "|" + label
            wait = (target - now).total_seconds()
            if wait > 0:
                time.sleep(min(wait, 20))
                continue
            if key in _fired:
                time.sleep(20)
                continue
            _mark_fired(key)
            runlog.log_event("monitor", "scheduler", event="fire", trigger="scheduler",
                             scheduled_for=target.strftime("%Y-%m-%d %H:%M"),
                             input={"slot": label, "key": key})
            inspect(trigger=f"定时·{label}")
        except Exception as e:
            print(f"[盯盘] 巡检失败: {type(e).__name__} {e}")
            runlog.log_exception("monitor", "scheduler", e, trigger="scheduler")
            time.sleep(30)
        time.sleep(5)


def start_scheduler():
    """启动后台线程：固定时点巡检（研判由报价线程落盘后同步触发，不再单独起研判线程）。"""
    t1 = threading.Thread(target=scheduler_loop, daemon=True, name="checkpoint-loop")
    t1.start()
    return t1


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
        import runtime
        if runtime.server_running():
            print("检测到 server.py 正在运行，已禁用独立循环（盯盘调度由服务端统一执行）")
            raise SystemExit(1)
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
