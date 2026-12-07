#!/usr/bin/env python3
"""
企业微信群机器人（「消息推送」Webhook）通知

配置：wecom_config.local.json（0600，已 gitignore）
  {"enabled": true, "webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...",
   "keep_email": true}

把工作台的 report 压成适合手机看的 markdown：标题 + 每个块的名称 + 关键行。
限制：Webhook markdown 上限 4096 字节，按 UTF-8 字节截断；频率 20 条/分钟（本应用按轮汇总）。
"""
import os
import re
import html
import json
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "wecom_config.local.json")
MAX_BYTES = 3800


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def is_configured():
    cfg = load_config()
    url = str(cfg.get("webhook") or "").strip()
    return bool(cfg.get("enabled", True) and url.startswith("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"))


def enabled():
    return bool(load_config().get("enabled", True))


def keep_email():
    """是否同时保留邮件备份。默认保留。"""
    return bool(load_config().get("keep_email", True))


def _plain(text):
    """把 report 里的 HTML 片段转成纯文本行。"""
    s = re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=re.I)
    s = re.sub(r"</?[^>]+>", "", s)
    return html.unescape(s).strip()


def build_markdown(report):
    """把邮件版 report 转成简洁的微信 markdown。"""
    title = str(report.get("title") or "盯盘预警")
    lines = [f"## {title}"]
    meta = " · ".join(x for x in (report.get("time"), report.get("mode")) if x)
    if meta:
        lines.append(meta)
    lines.append("")

    for blk in report.get("blocks") or []:
        name = _plain(blk.get("name"))
        text_lines = [x.strip() for x in _plain(blk.get("text")).splitlines() if x.strip()]
        if not name and not text_lines:
            continue
        if name:
            lines.append(f"**{name}**")
        for ln in text_lines:
            lines.append(f"> {ln[:160]}")
        lines.append("")

    # 按 UTF-8 字节截断，避免超过 Webhook 4096 字节上限；保证不在中文字符中间断开
    out = []
    size = 0
    for line in lines:
        b = len((line + "\n").encode("utf-8"))
        if size + b > MAX_BYTES:
            out.append("> …（内容过长已截断）")
            break
        out.append(line)
        size += b
    return "\n".join(out).strip()


def send_markdown(content):
    """直接推 markdown 文本。返回 dict（含 ok / errcode / errmsg）。"""
    cfg = load_config()
    url = str(cfg.get("webhook") or "").strip()
    if not url:
        return {"ok": False, "mode": "unconfigured", "reason": "未配置企业微信 Webhook"}
    if not cfg.get("enabled", True):
        return {"ok": False, "mode": "disabled", "reason": "企业微信推送已关闭"}
    payload = json.dumps({"msgtype": "markdown", "markdown": {"content": content}},
                         ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="ignore"))
        ok = int(d.get("errcode", -1)) == 0
        return {"ok": ok, "mode": "wecom", "errcode": d.get("errcode"),
                "reason": d.get("errmsg", "")}
    except Exception as e:
        return {"ok": False, "mode": "wecom", "reason": f"{type(e).__name__}: {e}"}


def send(report):
    """推送一份 report；未配置时静默跳过。"""
    if not is_configured():
        return {"ok": False, "mode": "skipped", "reason": "企业微信未配置"}
    return send_markdown(build_markdown(report))


def send_test():
    return send_markdown("## 企业微信推送测试\n> 盯盘工作台已连通，预警会发到这里。\n> 每条按标的合并，开关沿用卡片上的「预警 开/关」。")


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
