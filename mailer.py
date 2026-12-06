#!/usr/bin/env python3
"""
邮件推送模块 - 盯盘助手的嘴巴

支持两种方式（在 monitor_rules.json 的 mail 里配置）：
  1. smtp    : QQ/163/Gmail 等，填 smtp_host/port/sender/password
  2. agentmail: 填 agentmail_api_key + agentmail_inbox

未配置（enabled=false 或 sender 为空）时不发送，只返回邮件内容预览。
"""
import os
import json
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)
MAIL = RULES.get("mail", {})

# 本机凭据文件（已 gitignore）：优先于仓库里的空配置，避免把授权码写进版本库
_local_mail = os.path.join(BASE, "mail_config.local.json")
if os.path.exists(_local_mail):
    try:
        with open(_local_mail, encoding="utf-8") as f:
            _local_cfg = json.load(f)
        if isinstance(_local_cfg, dict):
            MAIL.update({k: v for k, v in _local_cfg.items() if v not in (None, "", [])})
    except Exception as e:
        print(f"[邮件] 本地配置读取失败: {type(e).__name__} {e}")

# 环境变量优先级最高（便于临时覆盖/云端注入）
_env_user = os.environ.get("WB_MAIL_USER")
_env_pass = os.environ.get("WB_MAIL_PASS")
_env_to = os.environ.get("WB_MAIL_TO")
if _env_user:
    MAIL["sender"] = _env_user
if _env_pass:
    MAIL["password"] = _env_pass
if _env_to:
    MAIL["recipients"] = [x.strip() for x in _env_to.split(",") if x.strip()]


def build_email(report):
    """把盯盘报告渲染成邮件（HTML + 纯文本）。"""
    title = report.get("title", "盘中异动提醒")
    ts = report.get("time", datetime.now().strftime("%Y-%m-%d %H:%M"))
    mode = report.get("mode", "自动巡检")

    # 纯文本
    lines = [f"【{title}】", f"{ts} · {mode}", "=" * 40, ""]
    for blk in report.get("blocks", []):
        lines.append(f"● {blk['name']}")
        lines.append(f"  {blk['text']}")
        lines.append("")
    lines.append("-" * 40)
    lines.append("本邮件由盘中交易辅助助手自动生成，所有判断为辅助参考，不构成投资建议。")
    text = "\n".join(lines)

    # HTML（红涨绿跌，A股习惯）
    tone_colors = {"red": "#e0342b", "green": "#1f9d63", "orange": "#e07b13", "blue": "#2b7fc4", "gray": "#64748b"}
    from html import escape
    html_blocks = ""
    for blk in report.get("blocks", []):
        color = tone_colors.get(blk.get("tone", "gray"), "#64748b")
        name = escape(str(blk.get("name", "")))
        body = escape(str(blk.get("text", ""))).replace("\n", "<br>")
        html_blocks += f"""
        <tr><td style="padding:8px 12px;vertical-align:top;color:{color};font-weight:600;width:130px;word-break:break-all">{name}</td>
            <td style="padding:8px 12px;line-height:1.7;color:#16202c">{body}</td></tr>"""
    html = f"""
    <div style="font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;max-width:640px;margin:0 auto;color:#16202c">
      <div style="background:#16324f;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
        <div style="font-size:17px;font-weight:700">⚠️ {title}</div>
        <div style="font-size:12px;color:#cbd8e6;margin-top:5px">{ts} · {mode}</div>
      </div>
      <table style="width:100%;border:1px solid #e2e8f0;border-top:0;border-radius:0 0 10px 10px;font-size:13px;background:#fff">
        {html_blocks}
      </table>
      <div style="margin-top:12px;padding:12px 16px;background:#f7f9fc;border-radius:8px;font-size:11px;color:#94a3b8;line-height:1.7">
        本邮件由盘中交易辅助助手自动生成，所有判断为辅助参考，不构成投资建议。最终决策权在您手中。<br>
        配色说明：<span style="color:#e0342b;font-weight:700">红=利好/上涨</span>，<span style="color:#1f9d63;font-weight:700">绿=利空/下跌</span>。
      </div>
    </div>"""
    return title, text, html


def is_configured():
    """邮件是否已配置好可以发送"""
    if not MAIL.get("enabled"):
        return False, "mail.enabled = false"
    provider = MAIL.get("provider", "smtp")
    if provider == "smtp":
        if not MAIL.get("sender") or not MAIL.get("password"):
            return False, "SMTP 的 sender / password 未填"
        if not MAIL.get("recipients"):
            return False, "recipients 收件人未填"
    elif provider == "agentmail":
        if not MAIL.get("agentmail_api_key") or not MAIL.get("agentmail_inbox"):
            return False, "AgentMail 的 api_key / inbox 未填"
        if not MAIL.get("recipients"):
            return False, "recipients 收件人未填"
    return True, ""


def send(report):
    """
    发送邮件。返回 {"ok": bool, "mode": "sent"/"preview", "detail": ...}
    未配置时不报错，返回预览，方便先看内容。
    """
    title, text, html = build_email(report)
    configured, why = is_configured()
    if not configured:
        return {"ok": False, "mode": "preview", "reason": why,
                "subject": title, "text": text, "html": html}

    provider = MAIL.get("provider", "smtp")
    recipients = MAIL.get("recipients", [])
    try:
        if provider == "smtp":
            msg = MIMEMultipart("alternative")
            msg["Subject"] = Header(title, "utf-8")
            msg["From"] = MAIL["sender"]
            msg["To"] = ", ".join(recipients)
            msg.attach(MIMEText(text, "plain", "utf-8"))
            msg.attach(MIMEText(html, "html", "utf-8"))

            host = MAIL.get("smtp_host", "smtp.qq.com")
            port = int(MAIL.get("smtp_port", 465))
            if MAIL.get("smtp_ssl", True):
                server = smtplib.SMTP_SSL(host, port, timeout=20)
            else:
                server = smtplib.SMTP(host, port, timeout=20)
                server.starttls()
            server.login(MAIL["sender"], MAIL["password"])
            server.sendmail(MAIL["sender"], recipients, msg.as_string())
            server.quit()
        elif provider == "agentmail":
            from agentmail import AgentMail
            client = AgentMail(api_key=MAIL["agentmail_api_key"])
            for to in recipients:
                client.inboxes.messages.send(
                    inbox_id=MAIL["agentmail_inbox"],
                    to=to, subject=title, text=text, html=html,
                )
        return {"ok": True, "mode": "sent", "subject": title,
                "recipients": recipients, "sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    except Exception as e:
        return {"ok": False, "mode": "error", "subject": title,
                "reason": f"{type(e).__name__}: {e}"}


def send_test():
    """发一封测试邮件，验证配置"""
    report = {
        "title": "✅ 盯盘助手邮件配置测试",
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "mode": "测试",
        "blocks": [
            {"name": "测试内容", "text": "如果你收到这封邮件，说明邮件配置成功。盯盘助手将在发现异常时主动发邮件给你。"},
            {"name": "监控标的", "text": "上证指数、科创50、创业板指、银行ETF、消费ETF、半导体ETF"},
        ],
    }
    return send(report)


if __name__ == "__main__":
    configured, why = is_configured()
    print(f"邮件配置状态: {'已配置' if configured else '未配置（' + why + '）'}")
    r = send_test()
    print(f"结果: mode={r['mode']} ok={r['ok']}")
    if r["mode"] == "preview":
        print("\n--- 邮件标题 ---\n" + r["subject"])
        print("\n--- 邮件正文预览 ---\n" + r["text"])
    else:
        print("详情:", r.get("reason") or r.get("sent_at"))
