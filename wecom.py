#!/usr/bin/env python3
"""
企业微信群机器人（「消息推送」Webhook）通知

配置：notify_config.local.json（0600，已 gitignore），由 notify_config.py 统一读写。
  {"wecom": {"enabled": true}, "mail": {"enabled": false}, "webhook": "..."}

把工作台的 report 压成适合手机看的 markdown：标题 + 每个块的名称 + 关键行。
限制：Webhook markdown 上限 4096 字节，按 UTF-8 字节截断；频率 20 条/分钟（本应用按轮汇总）。
"""
import os
import re
import html
import json
import urllib.request
import base64
import hashlib
import subprocess
import tempfile

import notify_config

BASE = os.path.dirname(os.path.abspath(__file__))
MAX_BYTES = 3800
CARD_URL = "https://wbapp-uktuecukmjpfpdlhkbzokc.apps.workbuddy.host/?sharecode=G3AD6LQS45#stock"


def load_config():
    """兼容旧调用：返回统一配置里的 wecom 段 + webhook。"""
    d = notify_config.load()
    return {**d.get("wecom", {}), "webhook": d.get("webhook", ""),
            "keep_email": notify_config.enabled("mail")}


def is_configured():
    url = notify_config.webhook()
    return bool(url.startswith("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"))


def enabled():
    return notify_config.enabled("wecom")


def keep_email():
    """兼容旧调用：邮件是否开启。"""
    return notify_config.enabled("mail")


def _plain(text):
    """把 report 里的 HTML 片段转成纯文本行。"""
    s = re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=re.I)
    s = re.sub(r"</?[^>]+>", "", s)
    return html.unescape(s).strip()


def _fmt_num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    a = abs(f)
    if a >= 1000:
        return f"{f:.1f}"
    if a >= 10:
        return f"{f:.2f}"
    if a >= 1:
        return f"{f:.3f}"
    return f"{f:.4f}"


def _code_label(code):
    """标的代码：A股去掉 sh/sz 前缀，OKX 去掉 okx_ 与币种后缀。"""
    s = str(code or "")
    if s.startswith("okx_"):
        return s[4:].replace("-USDT-SWAP", " 永续").replace("-USDT", "")
    return re.sub(r"^(sh|sz|bj)", "", s)


def _event_line(ev, price):
    """事件压成一行：级别-规则 + 动作，不堆说明文字。"""
    label = f"{ev.get('level')}-{ev.get('label')}"
    text = str(ev.get("text") or "")
    ref = _fmt_num(ev.get("ref"))
    price = _fmt_num(price)
    if "立场由" in text:
        m = re.search(r"立场由\s*(.+?)\s*→\s*(.+?)（", text)
        brief = f"研判 {m.group(1)} → {m.group(2)}" if m else text.split("，")[0]
    elif ref and any(k in text for k in ("跌破", "站上", "突破", "到达")):
        verb = next(k for k in ("跌破", "站上", "突破", "到达") if k in text)
        brief = f"现价 {price} {verb} {ref}" if price else f"{verb} {ref}"
    else:
        brief = text.split("；")[0].replace("5 分钟", "5分").replace("15 分钟", "15分")
        brief = re.sub(r"（[^）]*）", "", brief)[:42]
    return f"[{label}] {brief}"


def _font(text, tone):
    """企微 markdown 仅支持 info(绿) / warning(橙红) / comment(灰) 三种字色。"""
    return f'<font color="{tone}">{text}</font>'


def _tone_bull(bullish):
    return "warning" if bullish else "info"     # A股习惯：涨/多=红，跌/空=绿


def _row(label, value, tone=None):
    """卡片式字段行：左侧字段名，右侧内容；用引用块做出卡片内缩进效果。"""
    if not value:
        return
    return f"> **{label}** {_font(value, tone) if tone else value}"


def _alert_block(blk, lines):
    """个股预警：按卡片的行结构渲染（字段名 + 内容 + 方向配色）。"""
    name = blk.get("stock_name") or _plain(blk.get("name")).split(" · ")[0]
    code = _code_label(blk.get("code"))
    if code and code.split()[0].upper() in name.upper():
        code = ""
    stance = blk.get("stance_tag") or ""
    bullish = "看多" in stance
    tone = _tone_bull(bullish) if stance else "comment"

    lines.append(f"### {name}{(' ' + code) if code else ''}")
    tag = stance
    if tag:
        score = blk.get("score")
        try:
            tag += f" {float(score):g}" if score not in (None, "") else ""
        except (TypeError, ValueError):
            pass
    rows = []
    rows.append(_row("立场", _font(tag, tone) if tag else "—"))

    price = _fmt_num(blk.get("price"))
    px = price or "—"
    pct = blk.get("pct")
    try:
        px += f"（{float(pct):+.2f}%）" if pct not in (None, "") else ""
    except (TypeError, ValueError):
        pass
    cost = blk.get("cost")
    if cost:
        px += f" · 成本 {_fmt_num(cost)}"
        pnl = blk.get("pnl")
        if pnl is not None:
            px += " " + _font(f"{float(pnl):+.2f}%", _tone_bull(float(pnl) >= 0))
        label = blk.get("rr_label")
        if not label and blk.get("rr") is not None:
            label = f"{float(blk['rr']):.2f}"
        px += f" · 盈亏比 {label or '—'}"
    rows.append(_row("现价", px))

    if blk.get("headline"):
        rows.append(_row("研判", str(blk["headline"])[:60]))
    if blk.get("bg"):
        rows.append(_row("大背景", blk["bg"]))
    if blk.get("trend"):
        rows.append(_row("小趋势", blk["trend"]))
    if blk.get("reasoning"):
        rows.append(_row("依据", str(blk["reasoning"])[:80]))
    if blk.get("chips"):
        rows.append(_row("点位", str(blk["chips"])[:90]))
    if blk.get("trigger"):
        rows.append(_row("机会" if bullish else "风险提示", str(blk["trigger"])[:70]))

    tgt, inv = _fmt_num(blk.get("lv_target")), _fmt_num(blk.get("lv_inv"))
    levels = " ｜ ".join(x for x in (f"目标 {tgt}" if tgt else "", f"失效 {inv}" if inv else "") if x)
    if levels:
        rows.append(_row("目标/失效", levels))
    if blk.get("trade"):
        rows.append(_row("操作提示", str(blk["trade"])[:70]))
    for ev in (blk.get("events") or [])[:3]:
        rows.append(_row("预警", _event_line(ev, blk.get("price"))))

    lines.extend(r for r in rows if r)
    lines.append("")


def _generic_block(blk, lines, max_lines=12):
    """盯盘中心巡检报告：尽量完整展示；只有真超长才给明确条数提示。

    旧版固定每块只留 2 行，消息明明远低于 4096 字节上限也被截成一片"…"，
    既看不全也不知道丢了多少。现在按内容全量铺开，字节预算由 build_markdown
    统一把关；单行超长才加省略号，块级省略则写明剩余条数。
    """
    name = _plain(blk.get("name"))
    text_lines = [x.strip() for x in _plain(blk.get("text")).splitlines() if x.strip()]
    if not name and not text_lines:
        return
    if name:
        lines.append(f"**{name}**")
    for ln in text_lines[:max_lines]:
        lines.append(f"> {_clip(ln, 120)}")
    if len(text_lines) > max_lines:
        lines.append(f"> …另有 {len(text_lines) - max_lines} 条，详见工作台")
    lines.append("")


def build_markdown(report):
    """把 report 转成简洁的微信 markdown。"""
    blocks = report.get("blocks") or []
    is_alert = str(report.get("mode") or "").endswith("预警") and any(b.get("events") for b in blocks)

    if is_alert:
        # 消息标题就是标的名；多标的时逐个列出，不再用「个股预警 · N只」这种空标题
        names = []
        for blk in blocks:
            nm = blk.get("stock_name") or _plain(blk.get("name")).split(" · ")[0]
            code = _code_label(blk.get("code"))
            if code and code.split()[0].upper() not in nm.upper():
                nm = f"{nm} {code}"
            names.append(nm)
        title = "、".join(names[:3]) + (f" 等{len(names)}只" if len(names) > 3 else "")
    else:
        title = str(report.get("title") or "盯盘预警")

    lines = [f"## {title}"]
    meta = " · ".join(x for x in (report.get("time"), report.get("mode")) if x)
    if meta:
        lines.append(meta)
    lines.append("")

    for blk in blocks:
        if is_alert:
            _alert_block(blk, lines)
        else:
            _generic_block(blk, lines)

    # 按 UTF-8 字节截断，避免超过 Webhook 4096 字节上限；保证不在中文字符中间断开
    out = []
    size = 0
    dropped = 0
    for i, line in enumerate(lines):
        b = len((line + "\n").encode("utf-8"))
        if size + b > MAX_BYTES:
            dropped = len(lines) - i
            break
        out.append(line)
        size += b
    if dropped:
        out.append(f"> …后续 {dropped} 行超出单条消息上限，详见工作台")
    return "\n".join(out).strip()


def _post(payload):
    url = notify_config.webhook()
    if not url:
        return {"ok": False, "mode": "unconfigured", "reason": "未配置企业微信 Webhook"}
    if not enabled():
        return {"ok": False, "mode": "disabled", "reason": "企业微信推送已关闭"}
    req = urllib.request.Request(url,
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="ignore"))
        ok = int(d.get("errcode", -1)) == 0
        return {"ok": ok, "mode": "wecom", "errcode": d.get("errcode"),
                "reason": d.get("errmsg", "")}
    except Exception as e:
        return {"ok": False, "mode": "wecom", "reason": f"{type(e).__name__}: {e}"}


def send_markdown(content):
    """markdown 文本（盯盘中心巡检用）。"""
    return _post({"msgtype": "markdown", "markdown": {"content": content}})


def _cut(s, n):
    return str(s or "")[:n]


def _clip(s, n):
    """单行截断并留标记，避免看的人误以为原文就是省略号结尾。"""
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


def build_card(blk):
    """原生模板卡片：去掉大号价格/引用块，全部用统一的「字段名 + 值」行。"""
    name = blk.get("stock_name") or _plain(blk.get("name")).split(" · ")[0]
    code = _code_label(blk.get("code"))
    if code and code.split()[0].upper() not in name.upper():
        name = f"{name} {code}"
    stance = blk.get("stance_tag") or ""
    bullish = "看多" in stance
    bearish = "看空" in stance
    score = blk.get("score")
    try:
        stance_label = f"{stance} {float(score):g}" if stance and score not in (None, "") else stance
    except (TypeError, ValueError):
        stance_label = stance
    events = blk.get("events") or []
    rule = f"{events[0].get('level')}-{events[0].get('label')}" if events else "预警"

    # 关键方向上色：企微来源栏支持 2=红 / 3=绿 / 0=灰
    desc_color = 2 if bullish else (3 if bearish else 0)

    # 统一字段行：企微限制 keyname≤5字、value≤26字、最多6行
    z = {}
    for part in str(blk.get("chips") or "").split(" ｜ "):
        if " " in part:
            k, v = part.split(" ", 1)
            z[k] = _cut(v, 26)

    pct = blk.get("pct")
    try:
        pct_txt = f"{float(pct):+.2f}%" if pct not in (None, "") else ""
    except (TypeError, ValueError):
        pct_txt = ""
    px = f"{_fmt_num(blk.get('price')) or '—'} {pct_txt}".strip()

    # 成本/盈亏与 AI 建议放一条短文本，避免挤掉 6 行字段
    extras = []
    if blk.get("cost"):
        cost_txt = f"成本 {_fmt_num(blk['cost'])}"
        pnl = blk.get("pnl")
        if pnl is not None:
            cost_txt += f" {float(pnl):+.2f}%"
        extras.append(cost_txt)
    advice = str(blk.get("ai_advice") or "").strip()
    if advice:
        extras.append(f"AI 建议：{advice}")

    rows = [{"keyname": "现价", "value": _cut(px, 26)}]
    if blk.get("bg"):
        rows.append({"keyname": "大背景", "value": _cut(blk["bg"], 26)})
    if blk.get("trend"):
        rows.append({"keyname": "小趋势", "value": _cut(blk["trend"], 26)})
    for key in ("支撑", "压力"):
        if z.get(key) and len(rows) < 6:
            rows.append({"keyname": key, "value": z[key]})

    tgt = _fmt_num(blk.get("lv_target"))
    inv = _fmt_num(blk.get("lv_inv"))
    side = "涨" if bullish else ("跌" if bearish else "")
    if tgt and inv:
        rows.append({"keyname": "目标/失效", "value": _cut(f"{side} {tgt} / 失效{inv}", 26)})
    elif tgt or inv:
        rows.append({"keyname": "目标/失效", "value": _cut(f"{tgt or '—'} / {inv or '—'}", 26)})

    # 依据放标题副信息，不再占一个灰色引用大块
    desc = _cut(f"{stance_label} · {rule} · {blk.get('reasoning') or ''}", 30)

    card = {
        "card_type": "text_notice",
        "source": {"desc": f"盯盘 · {stance_label}", "desc_color": desc_color},
        "main_title": {"title": _cut(name, 26), "desc": desc},
        "horizontal_content_list": rows[:6],
        "card_action": {"type": 1, "url": CARD_URL},
    }
    # 企微 horizontal_content_list 最多 6 行，成本与 AI 建议走一条短文本，不挤掉原有字段
    if extras:
        card["sub_title_text"] = _cut(" ｜ ".join(extras), 112)
    return {"msgtype": "template_card", "template_card": card}


def send_card(blk):
    return _post(build_card(blk))


def send_card_image(blk):
    """把网页里的卡片原样截图，发企微 image 消息。失败返回 None 走模板卡片兜底。"""
    key = blk.get("code") or blk.get("key")
    if not key:
        return None
    try:
        with tempfile.TemporaryDirectory() as d:
            png = os.path.join(d, "card.png")
            r = subprocess.run(
                ["node", os.path.join(BASE, "card_shot.js"), str(key), png],
                capture_output=True, text=True, timeout=45)
            if r.returncode != 0:
                print(f"[企微] 卡片截图失败: {(r.stdout or r.stderr or '')[:120]}")
                return None
            with open(png, "rb") as f:
                raw = f.read()
        if not raw or len(raw) > 2 * 1024 * 1024:
            return None        # 企微图片上限 2MB
        return _post({"msgtype": "image", "image": {
            "base64": base64.b64encode(raw).decode("ascii"),
            "md5": hashlib.md5(raw).hexdigest()}})
    except Exception as e:
        print(f"[企微] 卡片截图异常: {type(e).__name__} {e}")
        return None


def _pnum(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return "—"
    s = f"{f:.3f}" if abs(f) < 10 else f"{f:.2f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def build_position_markdown(report):
    """持仓盯盘：把「动作建议」渲染成大白话 markdown（一条一个标的）。"""
    lines = []
    blocks = report.get("blocks") or []
    for blk in blocks:
        pos = blk.get("position") or {}
        tone = pos.get("tone") or "comment"
        name = pos.get("name") or _plain(blk.get("name"))
        code = _code_label(pos.get("key") or "")
        lines.append(f"### {name}{(' ' + code) if code else ''} · "
                     f"{_font(pos.get('label', ''), tone)}")
        lines.append(f"> **一句话** {pos.get('headline', '')}")

        # 持仓行：现价 / 成本 / 浮盈亏 / 今日 / 仓位
        bits = []
        if pos.get("price"):
            px = f"现价 {_pnum(pos['price'])}"
            if pos.get("today_pct") is not None:
                px += f"（{pos['today_pct']:+.2f}%）"
            bits.append(px)
        if pos.get("cost"):
            bits.append(f"成本 {_pnum(pos['cost'])}")
        if pos.get("pnl_pct") is not None:
            s = f"{pos['pnl_pct']:+.2f}%"
            if pos.get("pnl_amt") is not None:
                s += f"（{pos['pnl_amt']:+,.0f} 元）"
            bits.append(("浮盈 " if pos["pnl_pct"] >= 0 else "浮亏 ") + s)
        if pos.get("shares"):
            bits.append(f"{_pnum(pos['shares'])} 股")
        if pos.get("today_pct") is not None:
            t = f"今日 {pos['today_pct']:+.2f}%"
            if pos.get("today_amt") is not None:
                t += f"（{pos['today_amt']:+,.0f} 元）"
            bits.append(t)
        if pos.get("position_pct") is not None:
            bits.append(f"仓位 {pos['position_pct']:.1f}%")
        if not bits:
            bits.append(f"现价 {_pnum(pos.get('price'))}（{pos.get('today_pct', 0):+.2f}%）")
        lines.append(f"> **持仓** {' ｜ '.join(bits)}")

        # 关键价
        lv = pos.get("levels") or {}
        ks = []
        if lv.get("stop"):
            ks.append(f"止损 {_pnum(lv['stop'])}")
        if lv.get("add"):
            ks.append(f"加仓 {_pnum(lv['add'])}")
        if lv.get("target"):
            ks.append(f"目标 {_pnum(lv['target'])}")
        if pos.get("action") == "t":
            if lv.get("t_high"):
                ks.append(f"高抛 {_pnum(lv['t_high'])}")
            if lv.get("t_low"):
                ks.append(f"低吸 {_pnum(lv['t_low'])}")
        if ks:
            lines.append(f"> **关键价** {' ｜ '.join(ks)}")

        why = pos.get("why") or []
        if why:
            lines.append(f"> **为什么** {' · '.join(str(x) for x in why)}")
        if pos.get("risk"):
            lines.append(f"> **提醒** {pos['risk']}")
        lines.append("")
    return "\n".join(lines).strip()


def send_position(report):
    """持仓动作推送（markdown，一条消息一个标的）。"""
    blocks = report.get("blocks") or []
    results = []
    for blk in blocks:
        sub = {**report, "blocks": [blk]}
        results.append(send_markdown(build_position_markdown(sub)))
    return {"ok": bool(results) and all(r.get("ok") for r in results),
            "mode": "markdown", "count": len(results),
            "reason": "; ".join(str(r.get("reason") or "") for r in results)}


def send(report):
    """持仓盯盘走大白话 markdown；旧版个股预警走原生模板卡片；巡检报告走 markdown。"""
    if not is_configured():
        return {"ok": False, "mode": "skipped", "reason": "企业微信未配置"}
    if str(report.get("mode") or "") == "持仓盯盘":
        return send_position(report)
    blocks = report.get("blocks") or []
    is_alert = str(report.get("mode") or "").endswith("预警") and any(b.get("events") for b in blocks)
    if is_alert:
        use_image = bool(notify_config.load().get("image_cards", True))
        results = []
        modes = []
        for blk in blocks:
            if not blk.get("events"):
                continue
            r = send_card_image(blk) if use_image else None
            if r and r.get("ok"):
                modes.append("image")
            else:
                r = send_card(blk)
                modes.append("template_card")
            results.append(r)
        return {"ok": bool(results) and all(r.get("ok") for r in results),
                "mode": "/".join(sorted(set(modes))) or "none", "count": len(results),
                "reason": "; ".join(str(r.get("reason") or "") for r in results)}
    return send_markdown(build_markdown(report))


def send_test():
    return send_card({
        "stock_name": "推送测试", "code": "test", "stance_tag": "中性", "score": 0,
        "price": "—", "pct": 0, "headline": "企业微信模板卡片已连通",
        "reasoning": "之后每只标的的预警会单独发一张这样的原生卡片，点击卡片可跳转个股盯盘。",
        "bg": "—", "trend": "—", "chips": "", "trigger": "",
        "lv_target": None, "lv_inv": None, "events": [{"level": "P1", "label": "测试"}],
    })


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        print(json.dumps(send_test(), ensure_ascii=False))
    else:
        sample = {"title": "P0 个股预警 · 1 只 / 1 条", "time": "2026-12-07 14:50",
                  "mode": "个股盯盘 · 预警",
                  "blocks": [{"name": "乐鑫科技 · P0-失效",
                              "text": "[P0-失效] 现价 152.01 跌破失效位 152.08\n研判 偏空（净分 -7） · 现价 152.01\n依据：15分钟跌破前低\n目标：下看 141.015 ｜ 失效：站上 158.34"}]}
        print(build_markdown(sample))
        print(json.dumps(send(sample), ensure_ascii=False))
