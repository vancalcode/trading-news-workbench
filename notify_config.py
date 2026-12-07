#!/usr/bin/env python3
"""
通知渠道配置（邮件 / 企业微信）

落 notify_config.local.json，权限 0600、已 gitignore，不进仓库。
首次运行会从旧的 wecom_config.local.json 迁移 Webhook 与开关。
接口只暴露开关状态，不回传 Webhook。
"""
import os
import json
import threading

BASE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(BASE, "notify_config.local.json")
OLD_PATH = os.path.join(BASE, "wecom_config.local.json")
CHANNELS = ("mail", "wecom")
_lock = threading.Lock()
DEFAULT = {"mail": {"enabled": False}, "wecom": {"enabled": True}, "webhook": "", "updated_at": ""}


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load():
    d = _read(PATH)
    if not d:
        old = _read(OLD_PATH)
        if old:
            d = {
                "mail": {"enabled": bool(old.get("keep_email", True))},
                "wecom": {"enabled": bool(old.get("enabled", True))},
                "webhook": str(old.get("webhook") or ""),
            }
            _save(d)   # 一次性迁移，之后只认新文件
        else:
            d = dict(DEFAULT)
    for ch in CHANNELS:
        if not isinstance(d.get(ch), dict):
            d[ch] = {"enabled": bool(DEFAULT[ch]["enabled"])}
    d.setdefault("webhook", "")
    d.setdefault("updated_at", "")
    return d


def _save(data):
    from datetime import datetime
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PATH)
    os.chmod(PATH, 0o600)


def enabled(channel):
    if channel not in CHANNELS:
        return False
    return bool(load().get(channel, {}).get("enabled", False))


def set_enabled(channel, on):
    if channel not in CHANNELS:
        return False, "未知渠道"
    with _lock:
        d = load()
        d.setdefault(channel, {})["enabled"] = bool(on)
        _save(d)
    return True, f"{channel} 通知已{'开启' if on else '关闭'}"


def webhook():
    return str(load().get("webhook") or "").strip()


def public_state():
    """给前端的设置面板用：不含 Webhook。"""
    d = load()
    from wecom import is_configured
    return {"ok": True,
            "mail": {"enabled": bool(d.get("mail", {}).get("enabled", False))},
            "wecom": {"enabled": bool(d.get("wecom", {}).get("enabled", False)),
                      "configured": is_configured()}}
