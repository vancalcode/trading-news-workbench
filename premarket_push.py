#!/usr/bin/env python3
"""
盘前简报推送

从 fund_flow.json 读取 premarket 简报，渲染成企微 markdown / 邮件正文，
按配置时间（默认 08:30）每天定点推送一次，同日去重。

配置在 monitor_rules.json 的 fund_flow.premarket.push：
  enabled: 是否开启自动推送
  channel: wecom / mail / both
  time: "HH:MM"（北京时间）

设计约束（修复旧版可推送昨日/非交易日旧数据的 bug）：
  - 只在交易日推送；启动时若处于目标时间后 30 分钟补跑窗口内且当日未推送，会补推一次
  - 简报 data_date 必须等于上一交易日且 is_final=True，否则跳过并说明原因
  - 手动推送（force=True）可显式 allow_stale=True 跳过校验（用于人工补发/测试）
手动推送：POST /api/fundflow/premarket/push
"""
import os
import json
import time
from datetime import datetime, timedelta

import trading_session
import runlog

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


def push(force=False, channel=None, allow_stale=False, trigger="manual"):
    """对外入口。force=True 忽略同日去重；allow_stale=True 跳过交易日/数据日校验。"""
    with runlog.trace("premarket", "push", trigger=trigger,
                      input={"force": force, "channel": channel or PUSH_CFG.get("channel", "wecom"),
                             "allow_stale": allow_stale}) as t:
        brief = load_brief()
        if not brief:
            t.set_status("skipped"); t.set_output({"ok": False, "reason": "简报未生成或已关闭"})
            return {"ok": False, "reason": "简报未生成或已关闭"}
        today = datetime.now().strftime("%Y-%m-%d")
        if not allow_stale:
            ok_day, why = trading_session.is_trading_day()
            if not ok_day:
                t.set_status("skipped")
                t.set_output({"ok": False, "reason": f"非交易日（{why}）不推送"})
                return {"ok": False, "reason": f"非交易日（{why}）不推送", "skipped": True}
            prev = trading_session.prev_trading_day()
            data_date = str(brief.get("data_date") or "")
            if not prev or data_date != prev:
                reason = f"简报数据日 {data_date or '缺失'} 不是上一交易日 {prev or '未知'}，拒绝推送旧数据"
                t.set_status("skipped")
                t.set_output({"ok": False, "reason": reason,
                              "brief_data_date": data_date, "prev_trading_day": prev})
                return {"ok": False, "skipped": True, "reason": reason}
            if not brief.get("is_final"):
                t.set_status("skipped")
                t.set_output({"ok": False, "reason": "简报数据尚未收盘定稿（is_final=false），拒绝推送",
                              "brief_data_date": data_date})
                return {"ok": False, "skipped": True,
                        "reason": "简报数据尚未收盘定稿（is_final=false），拒绝推送"}
        state = _load_state()
        if not force and state.get("last_push_date") == today:
            t.set_status("skipped")
            t.set_output({"ok": False, "reason": "今日已推送", "last_push_at": state.get("last_push_at")})
            return {"ok": False, "reason": "今日已推送", "skipped": True}
        results = _push_once(brief, channel)
        ok = any(r.get("ok") for r in results.values()) if results else False
        if ok:
            state["last_push_date"] = today
            state["last_push_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _save_state(state)
        t.set_output({
            "ok": ok,
            "results": {k: {"ok": (v or {}).get("ok"), "mode": (v or {}).get("mode"),
                            "reason": str((v or {}).get("reason") or "")[:120]}
                        for k, v in results.items()},
            "brief": {"data_date": brief.get("data_date"), "is_final": brief.get("is_final"),
                      "generated_at": brief.get("generated_at")},
            "last_push_at": state.get("last_push_at"),
        })
        if not ok:
            t.set_status("error")
        return {"ok": ok, "results": results, "brief": brief}


def _next_run(target_hhmm, now=None):
    """计算下一次目标时刻（北京时间）：跳过非交易日，已过则顺延。"""
    now = now or datetime.now()
    hh, mm = [int(x) for x in target_hhmm.split(":")]
    for offset in range(0, 370):
        day = (now + timedelta(days=offset)).date()
        cand = datetime.combine(day, datetime.min.time()).replace(hour=hh, minute=mm)
        if cand <= now:
            continue
        if trading_session.is_trading_day(cand)[0]:
            return cand
    return now + timedelta(hours=1)


def scheduler_loop():
    """后台线程：交易日定点推送一次；启动/唤醒时处于 30 分钟补跑窗口内则立即补推。"""
    scheduler_loop._last_target = None
    target_hhmm = PUSH_CFG.get("time", "08:30")
    hh, mm = [int(x) for x in target_hhmm.split(":")]
    runlog.log_event("premarket", "scheduler", event="startup", trigger="startup",
                     input={"enabled": bool(PUSH_CFG.get("enabled", False)),
                            "time": target_hhmm, "channel": PUSH_CFG.get("channel", "wecom"),
                            "catch_up_min": 30})
    while True:
        try:
            if not PUSH_CFG.get("enabled", False):
                time.sleep(60)
                continue
            now = datetime.now()
            today_target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            state = _load_state()
            # 补跑窗口：交易日目标时间后 30 分钟内且今日未推送
            if (trading_session.is_trading_day(now)[0]
                    and today_target <= now <= today_target + timedelta(minutes=30)
                    and state.get("last_push_date") != now.strftime("%Y-%m-%d")):
                print(f"[盘前] 进入补跑窗口 {now.strftime('%H:%M')}，尝试推送")
                try:
                    r = push(force=False, trigger="scheduler_catchup")
                    print(f"[盘前] 补跑推送结果: {r.get('ok')} {r.get('reason', '')}")
                except Exception as e:
                    print(f"[盘前] 补跑推送失败: {type(e).__name__} {e}")
                    runlog.log_exception("premarket", "catchup_push", e, trigger="scheduler")
                time.sleep(60)
                continue
            target = _next_run(target_hhmm, now)
            wait = (target - now).total_seconds()
            if target != scheduler_loop._last_target:
                scheduler_loop._last_target = target
                print(f"[盘前] 下次推送 {target.strftime('%Y-%m-%d %H:%M')}（{int(wait)}秒后）")
                runlog.log_event("premarket", "scheduler", event="sleep", status="skipped",
                                 trigger="scheduler", detail=f"下次推送 {target:%Y-%m-%d %H:%M}")
            time.sleep(max(1, min(wait, 60)))
            if datetime.now() >= target:
                runlog.log_event("premarket", "scheduler", event="fire", trigger="scheduler",
                                 scheduled_for=target.strftime("%Y-%m-%d %H:%M"),
                                 input={"slot": target_hhmm})
                try:
                    r = push(force=False, trigger="scheduler")
                    print(f"[盘前] 推送结果: {r.get('ok')} {r.get('reason', '')}")
                except Exception as e:
                    print(f"[盘前] 推送失败: {type(e).__name__} {e}")
                    runlog.log_exception("premarket", "push", e, trigger="scheduler")
                time.sleep(60)  # 避免同一次唤醒重复推
        except Exception as e:
            print(f"[盘前] 调度异常: {type(e).__name__} {e}")
            runlog.log_exception("premarket", "scheduler", e, trigger="scheduler")
            time.sleep(30)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        b = load_brief()
        print(render_markdown(b))
        print(json.dumps(_push_once(b, "wecom"), ensure_ascii=False))
    else:
        print(json.dumps(push(force=True), ensure_ascii=False, indent=2))
