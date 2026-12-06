#!/usr/bin/env python3
"""
预警邮件订阅开关

每个标的都可以单独开关「是否接收预警邮件」：
  · monitor    盯盘中心固定标的（monitor.py 巡检异动邮件）
  · watchlist  个股盯盘自选股（alerts.py 规则预警邮件）

状态落 alert_subscriptions.json；**未记录过的标的默认开启**，保持既有行为不变。
页面卡片右上角的「预警 开/关」小按钮直接改这里。
"""
import os
import json
import threading
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
SUB_PATH = os.path.join(BASE, "alert_subscriptions.json")
SCOPES = ("monitor", "watchlist")
_lock = threading.Lock()


def load():
    """读取订阅状态；文件缺失/损坏时返回空结构（等价于全部开启）。"""
    try:
        with open(SUB_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    for s in SCOPES:
        if not isinstance(d.get(s), dict):
            d[s] = {}
    d.setdefault("updated_at", "")
    return d


def _save(data):
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tmp = SUB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SUB_PATH)


def is_on(scope, key, data=None):
    """该标的是否接收预警邮件。data 可传入已 load() 的快照避免重复读盘。"""
    if not key:
        return False
    d = data if data is not None else load()
    return bool((d.get(scope) or {}).get(key, True))


def set_on(scope, key, on):
    """设置订阅开关。返回 (ok, message)。"""
    if scope not in SCOPES or not key:
        return False, "参数不合法"
    with _lock:
        d = load()
        d.setdefault(scope, {})[key] = bool(on)
        _save(d)
    return True, f"{key} 邮件预警已{'开启' if on else '关闭'}"


def counts(scope, keys, data=None):
    """返回 (已开启数, 总数)，给页面展示用。"""
    d = data if data is not None else load()
    keys = list(keys or [])
    return sum(1 for k in keys if is_on(scope, k, d)), len(keys)


if __name__ == "__main__":
    print(json.dumps(load(), ensure_ascii=False, indent=2))
