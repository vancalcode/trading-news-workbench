#!/usr/bin/env python3
"""
统一通知出口：企业微信为主，邮件按配置保留备份。

告警的两条链路（个股预警 alerts.py、盯盘中心巡检 monitor.py）都走这里，
避免以后改渠道要改两处。任一渠道失败不影响另一个。
"""
import mailer
import wecom


def send(report):
    """发送一份 report，返回 {'wecom': {...}, 'mail': {...}}。"""
    result = {}
    try:
        result["wecom"] = wecom.send(report) if wecom.enabled() else {
            "ok": False, "mode": "disabled", "reason": "已关闭"}
    except Exception as e:
        result["wecom"] = {"ok": False, "mode": "error", "reason": f"{type(e).__name__}: {e}"}

    try:
        if wecom.keep_email():
            result["mail"] = mailer.send(report)
        else:
            result["mail"] = {"ok": False, "mode": "skipped", "reason": "已关闭邮件备份"}
    except Exception as e:
        result["mail"] = {"ok": False, "mode": "error", "reason": f"{type(e).__name__}: {e}"}
    return result


def send_test():
    return {"wecom": wecom.send_test(), "mail": mailer.send_test()}


if __name__ == "__main__":
    import json
    print(json.dumps(send_test(), ensure_ascii=False, indent=2))
