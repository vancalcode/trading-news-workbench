#!/usr/bin/env python3
"""
盘前简报推送

从 fund_flow.json 读取 premarket 简报，渲染成企微 markdown / 邮件正文，
按配置时间（默认 08:30）每天定点推送一次，同日去重。

配置在 monitor_rules.json 的 fund_flow.premarket.push：
  enabled: 是否开启自动推送
  channel: wecom / mail / both
  time: "HH:MM"（北京时间）
手动推送：POST /api/fundflow/premarket/push
"""
import os
import json
import time
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)
FF_CFG = RULES.get("fund_flow", {})
PUSH_CFG = FF_CFG.get("premarket", {}).get("push", {})
DATA_PATH = os.path.join(BASE, "fund_flow.json")
STATE_PATH = os.path.join(BASE, "premarket_push_state.json")


def load_brief():
    try:
        with open(DATA_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    brief = d.get("premarket")
    if not brief or not brief.get("enabled"):
        return None
    return {
        **brief,
        "data_date": d.get("data_date", brief.get("data_date", "")),
        "is_final": d.get("is_final", False),
        "sector_count": len(d.get("sectors", [])),
    }


def _fmt_yi(v):
    try:
        return f"{float(v):+.2f}亿"
    except (TypeError, ValueError):
        return "—"


def render_markdown(brief):
    """企微 markdown。A股习惯：净流入红(warning)、流出绿(info)。"""
    if not brief:
        return "## 盘前简报\n\n暂无数据"
    lines = ["## 盘前简报"]
    meta = [f"数据 {brief.get('data_date', '—')}"]
    meta.append("收盘定稿" if brief.get("is_final") else "盘中快照")
    lines.append(" · ".join(meta))
    if brief.get("summary"):
        lines.append(f"**{brief['summary']}**")
    lines.append("")

    focus = brief.get("focus_sectors") or []
    if focus:
        lines.append("### 关注板块")
        for s in focus:
            lines.append(f"> {s['name']} 主力 {_fmt_yi(s['main'])} · {s['trend']} · 涨跌 {s['change']:+.2f}%")
        lines.append("")

    stocks = brief.get("focus_stocks") or []
    if stocks:
        lines.append("### 异动个股")
        for s in stocks:
            lines.append(f"> {s['name']}（{s['sector']}）强度 {s['intensity']:.1f}‰ · 主力 {_fmt_yi(s['main_net'])}")
        lines.append("")

    risks = brief.get("risks") or []
    if risks:
        lines.append("### 风险提示")
        for r in risks:
            lines.append(f"> {r['name']} · {r['type']} {_fmt_yi(r['main'])} · 涨跌 {r['change']:+.2f}%")
        lines.append("")

    if not focus and not stocks and not risks:
        lines.append("无明显信号，维持观望。")
    lines.append("")
    lines.append("> 程序化推断，非投资建议")
    return "\n".join(lines)


def render_mail(brief):
    """邮件正文（纯文本，复用同一份内容）。"""
    return render_markdown(brief).replace("## ", "").replace("### ", "【").replace("**", "")


def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def _push_once(brief, channel=None):
    """推送一次。channel: wecom/mail/both，默认读配置。"""
    channel = channel or PUSH_CFG.get("channel", "wecom")
    results = {}
    if channel in ("wecom", "both"):
        try:
            import wecom
            results["wecom"] = wecom.send_markdown(render_markdown(brief))
        except Exception as e:
            results["wecom"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
    if channel in ("mail", "both"):
        try:
            import mailer
            report = {
                "title": f"盘前简报 · {brief.get('data_date', '')}",
                "time": brief.get("generated_at", ""),
                "mode": "盘前简报",
                "blocks": [{"name": "资金流盘前简报", "text": render_mail(brief)}],
            }
            results["mail"] = mailer.send(report)
        except Exception as e:
            results["mail"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
    return results


def push(force=False, channel=None):
    """对外入口。force=True 忽略同日去重。"""
    brief = load_brief()
    if not brief:
        return {"ok": False, "reason": "简报未生成或已关闭"}
    today = datetime.now().strftime("%Y-%m-%d")
    state = _load_state()
    if not force and state.get("last_push_date") == today:
        return {"ok": False, "reason": "今日已推送", "skipped": True}
    results = _push_once(brief, channel)
    ok = any(r.get("ok") for r in results.values()) if results else False
    if ok:
        state["last_push_date"] = today
        state["last_push_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save_state(state)
    return {"ok": ok, "results": results, "brief": brief}


def _next_run(target_hhmm):
    """计算下一次目标时刻（北京时间），已过则顺延到明天。"""
    now = datetime.now()
    hh, mm = [int(x) for x in target_hhmm.split(":")]
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def scheduler_loop():
    """后台线程：每天定点推送一次。"""
    if not PUSH_CFG.get("enabled", False):
        print("[盘前] 自动推送未开启")
        return
    target_hhmm = PUSH_CFG.get("time", "08:30")
    while True:
        target = _next_run(target_hhmm)
        wait = (target - datetime.now()).total_seconds()
        print(f"[盘前] 下次推送 {target.strftime('%Y-%m-%d %H:%M')}（{int(wait)}秒后）")
        time.sleep(max(1, wait))
        try:
            r = push(force=False)
            print(f"[盘前] 推送结果: {r.get('ok')} {r.get('reason', '')}")
        except Exception as e:
            print(f"[盘前] 推送失败: {type(e).__name__} {e}")
        time.sleep(60)  # 避免同一次唤醒重复推


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        b = load_brief()
        print(render_markdown(b))
        print(json.dumps(_push_once(b, "wecom"), ensure_ascii=False))
    else:
        print(json.dumps(push(force=True), ensure_ascii=False, indent=2))
