#!/usr/bin/env python3
"""A股交易日历与交易时段统一口径。

所有调度器/模块共用这一份判断，避免各自写一套时段逻辑导致口径漂移：
  - 交易日：跳过周末 + monitor_rules.json 的 trade_calendar.holidays
  - 连续竞价：09:30-11:30、13:00-15:00（含收尾分钟）
  - 活跃窗口：09:15-15:05（覆盖集合竞价到收盘后落盘，供报价/自选股调度使用）
"""
from __future__ import annotations

import json
import os
from datetime import datetime, time, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
RULES_PATH = os.path.join(BASE, "monitor_rules.json")


def _calendar():
    try:
        with open(RULES_PATH, encoding="utf-8") as f:
            return (json.load(f).get("trade_calendar") or {})
    except Exception:
        return {}


def is_trading_day(now=None):
    """是否交易日。返回 (bool, reason)，reason 为空表示正常交易日。"""
    now = now or datetime.now()
    d = now.date() if isinstance(now, datetime) else now
    cfg = _calendar()
    if cfg.get("skip_weekend", True) and d.weekday() >= 5:
        return False, "周末"
    if d.strftime("%Y-%m-%d") in set(cfg.get("holidays") or []):
        return False, "节假日"
    return True, ""


def _minutes(hh, mm):
    return hh * 60 + mm


AM_OPEN = _minutes(9, 30)
AM_CLOSE = _minutes(11, 30)
PM_OPEN = _minutes(13, 0)
PM_CLOSE = _minutes(15, 0)
ACTIVE_START = _minutes(9, 15)
ACTIVE_END = _minutes(15, 5)


def is_continuous(now=None):
    """是否处于A股连续竞价时段（09:30-11:30 / 13:00-15:00，且为交易日）。"""
    now = now or datetime.now()
    ok, _ = is_trading_day(now)
    if not ok:
        return False
    hm = now.hour * 60 + now.minute
    return (AM_OPEN <= hm <= AM_CLOSE) or (PM_OPEN <= hm <= PM_CLOSE)


def is_active_window(now=None, start=ACTIVE_START, end=ACTIVE_END):
    """是否处于A股活跃窗口（默认 09:15-15:05，且为交易日）。"""
    now = now or datetime.now()
    ok, _ = is_trading_day(now)
    if not ok:
        return False
    hm = now.hour * 60 + now.minute
    return start <= hm <= end


def is_session_hhmm(hhmm):
    """'HH:MM' 是否落在连续竞价时段内（用于板块采集时点校验）。"""
    try:
        hh, mm = [int(x) for x in str(hhmm).split(":")]
    except (TypeError, ValueError):
        return False
    hm = hh * 60 + mm
    return (AM_OPEN <= hm <= AM_CLOSE) or (PM_OPEN <= hm <= PM_CLOSE)


def session_reason(now=None):
    """非交易/非连续竞价原因，交易中返回空串。"""
    now = now or datetime.now()
    ok, reason = is_trading_day(now)
    if not ok:
        return reason
    if not is_continuous(now):
        return "非连续竞价时段"
    return ""


def _day_ok(day):
    return is_trading_day(datetime.combine(day, time(0, 0)))[0]


def next_session_open(now=None):
    """下一个连续竞价开始时刻（今天 09:30 / 13:00 或后续交易日 09:30）。"""
    now = now or datetime.now()
    for offset in range(0, 370):
        day = now.date() + timedelta(days=offset)
        if not _day_ok(day):
            continue
        for hh, mm in ((9, 30), (13, 0)):
            cand = datetime.combine(day, time(hh, mm))
            if cand >= now:
                return cand
    return now + timedelta(hours=1)


def next_window_start(now=None, start=ACTIVE_START, end=ACTIVE_END):
    """下一个活跃窗口开始时刻；若当前已在窗口内返回 now。"""
    now = now or datetime.now()
    start_t = time(start // 60, start % 60)
    end_t = time(end // 60, end % 60)
    for offset in range(0, 370):
        day = now.date() + timedelta(days=offset)
        if not _day_ok(day):
            continue
        s = datetime.combine(day, start_t)
        e = datetime.combine(day, end_t)
        if now < s:
            return s
        if s <= now <= e:
            return now
    return now + timedelta(hours=1)


def prev_trading_day(now=None):
    """上一个交易日（YYYY-MM-DD），用于盘前简报校验数据日期。"""
    now = now or datetime.now()
    d = now.date() - timedelta(days=1)
    for _ in range(40):
        if _day_ok(d):
            return d.strftime("%Y-%m-%d")
        d -= timedelta(days=1)
    return ""
