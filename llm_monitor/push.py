#!/usr/bin/env python3
"""大模型研判结果的企业微信下发：渲染 + 过滤 + 发送。

设计约束（用户明确要求）：
  · 研判结果不再发邮件，改走企业微信 webhook（项目统一通道 wecom.py）。
  · 只下发「加仓/减仓/止损/规避」且置信度达标的信号，其余静默（和原邮件口径一致）。
  · 渲染纯 markdown，复用 wecom.send_markdown，不另起 HTTP 通道。

依赖：wecom.send_markdown / notify_config（均为项目本地模块）。
"""
from __future__ import annotations

import os
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import wecom  # noqa: E402

# 只有这些动作才下发；持有/观望/做T 等静默
PUSH_ACTIONS = {"加仓", "减仓", "止损", "规避", "止盈"}
DEFAULT_MIN_CONF = 0.7
MAX_BYTES = 3800  # 企微 webhook 单条 4096 字节上限，留余量


def _fnum(v):
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return "—"


def _clip(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def render(signals: list[dict], title: str = "大模型盯盘", asof: str = "") -> str:
    """把研判信号渲染成企业微信 markdown。"""
    lines = [f"## {title}"]
    meta = " · ".join(x for x in (asof or time.strftime("%Y-%m-%d %H:%M"),) if x)
    if meta:
        lines.append(meta)
    lines.append("")

    for s in signals:
        name = s.get("name") or s.get("key") or "—"
        key = s.get("key") or ""
        pct = _fnum(s.get("pct"))
        pct_s = f"{pct}%" if s.get("pct") not in (None, "") else ""
        head = f"**{name}**"
        if key:
            head += f" <font color=\"comment\">{key}</font>"
        if pct_s:
            head += f"  {pct_s}"
        lines.append(head)

        action = s.get("action") or "—"
        conf = s.get("confidence")
        conf_s = f"{round(float(conf) * 100)}%" if conf not in (None, "") else "—"
        trend = _clip(s.get("trend") or "", 40)
        lines.append(f"> 动作 <font color=\"warning\">{action}</font> · 置信 {conf_s}")
        if trend:
            lines.append(f"> 趋势 {trend}")

        lv = s.get("key_levels") or {}
        sup = lv.get("support") or []
        res = lv.get("resistance") or []
        inv = lv.get("invalidation")
        parts = []
        if sup:
            parts.append("支撑 " + " / ".join(_fnum(x) for x in sup[:3]))
        if res:
            parts.append("压力 " + " / ".join(_fnum(x) for x in res[:3]))
        if inv not in (None, ""):
            parts.append("失效 " + _fnum(inv))
        if parts:
            lines.append(" · ".join(parts))

        ev = s.get("evidence") or []
        if ev:
            lines.append("依据：" + "；".join(_clip(x, 34) for x in ev[:2]))
        risk = s.get("risk_flags") or []
        if risk:
            lines.append("风险：" + "；".join(_clip(x, 34) for x in risk[:2]))

        reason = _clip(s.get("reasoning") or "", 90)
        if reason:
            lines.append(_clip(reason, 90))
        lines.append("")

    # 按 UTF-8 字节截断，避免超 webhook 上限
    out, size = [], 0
    for line in lines:
        b = len((line + "\n").encode("utf-8"))
        if size + b > MAX_BYTES:
            out.append("> …内容超出单条上限，详见工作台")
            break
        out.append(line)
        size += b
    return "\n".join(out).strip()


def push(signals: list[dict], title: str = "大模型盯盘",
         min_confidence: float = DEFAULT_MIN_CONF,
         actions: list[str] | None = None, asof: str = "") -> dict:
    """过滤并下发研判信号。返回 {'ok','sent','total','reason'}。"""
    if not isinstance(signals, list):
        return {"ok": False, "sent": 0, "error": "signals 必须是数组"}
    allow = set(actions) if actions else PUSH_ACTIONS
    picked = []
    for s in signals:
        if not isinstance(s, dict):
            continue
        if str(s.get("action") or "") not in allow:
            continue
        try:
            conf = float(s.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        if conf < float(min_confidence):
            continue
        picked.append(s)

    if not picked:
        return {"ok": True, "sent": 0, "total": len(signals),
                "reason": "无达标信号（动作或置信度不满足），静默"}

    content = render(picked, title=title, asof=asof)
    result = wecom.send_markdown(content)
    return {"ok": bool(result.get("ok")), "sent": len(picked) if result.get("ok") else 0,
            "total": len(signals), "channel": result.get("mode"),
            "reason": result.get("reason", "")}


if __name__ == "__main__":
    demo = [{"key": "sh603719", "name": "良品铺子", "pct": 9.99, "action": "减仓",
             "confidence": 0.72, "trend": "首板涨停封板中", "evidence": ["封单 0.76 亿"],
             "risk_flags": ["弱市题材脉冲"], "key_levels": {"support": [10.13]}}]
    print(render(demo))
