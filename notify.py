#!/usr/bin/env python3
"""
统一通知出口：企业微信为主，邮件按配置保留备份。

告警的两条链路（个股预警 alerts.py、盯盘中心巡检 monitor.py）都走这里，
避免以后改渠道要改两处。任一渠道失败不影响另一个。
"""
import mailer
import notify_config
import wecom
import runlog


def _brief(result):
    return {k: {"ok": (v or {}).get("ok"), "mode": (v or {}).get("mode"),
                "reason": str((v or {}).get("reason") or "")[:120]}
            for k, v in (result or {}).items()}


def send(report):
    """发送一份 report，返回 {'wecom': {...}, 'mail': {...}}。"""
    with runlog.trace("notify", "send", trigger="event",
                      input={"title": report.get("title"), "mode": report.get("mode"),
                             "blocks": len(report.get("blocks") or [])}) as t:
        result = {}
        try:
            result["wecom"] = wecom.send(report) if notify_config.enabled("wecom") else {
                "ok": False, "mode": "disabled", "reason": "已关闭"}
        except Exception as e:
            result["wecom"] = {"ok": False, "mode": "error", "reason": f"{type(e).__name__}: {e}"}

        try:
            if notify_config.enabled("mail"):
                result["mail"] = mailer.send(report)
            else:
                result["mail"] = {"ok": False, "mode": "skipped", "reason": "已关闭邮件"}
        except Exception as e:
            result["mail"] = {"ok": False, "mode": "error", "reason": f"{type(e).__name__}: {e}"}
        t.set_output(_brief(result))
        if result and not any((v or {}).get("ok") for v in result.values()):
            t.set_status("error")
            t.set_detail("所有通知渠道均未成功")
        return result


def send_test():
    """只测试当前开启的渠道。"""
    with runlog.trace("notify", "send_test", trigger="api") as t:
        out = {}
        if notify_config.enabled("wecom"):
            out["wecom"] = wecom.send_test()
        else:
            out["wecom"] = {"ok": False, "mode": "disabled", "reason": "已关闭"}
        if notify_config.enabled("mail"):
            out["mail"] = mailer.send_test()
        else:
            out["mail"] = {"ok": False, "mode": "disabled", "reason": "已关闭"}
        t.set_output(_brief(out))
        return out


if __name__ == "__main__":
    import json
    print(json.dumps(send_test(), ensure_ascii=False, indent=2))
