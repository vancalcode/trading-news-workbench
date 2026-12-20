#!/usr/bin/env python3
"""新闻源公共工具：各市场源模块共用，避免 A股/加密源各自复制一份。"""
import re
import json
import urllib.request
from datetime import datetime

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}


def fmt_time(raw):
    """把各源的时间统一成 'YYYY-MM-DD HH:MM:SS'；无法解析时原样返回。"""
    if not raw:
        return ""
    s = str(raw).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?", s)
    if m:
        return f"{m.group(1)} {m.group(2)}:{m.group(3) or '00'}"
    m = re.match(r"^(\d{1,2}:\d{2})(?::(\d{2}))?$", s)
    if m:
        return f"{datetime.now().strftime('%Y-%m-%d')} {m.group(1).zfill(5)}:{m.group(2) or '00'}"
    return s


def get_json(url, timeout=12):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def rss_time(s):
    """RFC2822 -> 北京时间 'YYYY-MM-DD HH:MM:SS'（与其它源的本地时间口径一致）。"""
    if not s:
        return ""
    try:
        from email.utils import parsedate_to_datetime
        from zoneinfo import ZoneInfo
        dt = parsedate_to_datetime(s)
        if dt:
            if dt.tzinfo is not None:
                dt = dt.astimezone(ZoneInfo("Asia/Shanghai"))
            return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    return fmt_time(s)


def dedup_key(msg):
    """去重键：标题去掉【】包裹与标点后取前18字归一。"""
    t = msg.get("title", "")
    t = re.sub(r"^【(.+?)】", r"\1", t)
    t = re.sub(r"[\s，。！？、：""''（）()【】·—-]", "", t)
    return t[:18]
