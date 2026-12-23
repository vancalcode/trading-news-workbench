#!/usr/bin/env python3
"""板块 AI 排序的调度配置（可配置，不写死在代码里）。

配置落在 sector_schedule.json，字段：
  enabled         总开关（线程始终存在，循环内热读取）
  times           盘中固定采集时点（HH:MM，24小时制，仅连续竞价时段；排序由 WorkBuddy 自动化完成）
  catch_up_min    时点到期后的补跑窗口（分钟）；窗口内仍可补跑最近一个到期时点
  aligned_tol_min 三方采集时刻对齐阈值（分钟）
  max_snap_age_min 排序允许的最大快照年龄（分钟），超时跳过
  limitup_fallback 涨停 reason 盘中缺失时的降级：news_fields（用新闻标签补催化）| skip（本轮不出个股）
  news_hours      排序读取的新闻窗口（小时）
  pages_ths/em    新闻抓取页数
  force_flow      采集时是否穿透资金流缓存

调度去重状态落在 sector_schedule_state.json（按交易日持久化）：
  进程重启后同一时点不会重复采集统一输入快照；跨天自动重置。

时区与交易日：本机北京时间；交易日与时段统一走 trading_session（周末 + 节假日）。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

import trading_session

BASE = Path(__file__).resolve().parent
CFG_PATH = BASE / "sector_schedule.json"
STATE_PATH = BASE / "sector_schedule_state.json"

DEFAULT = {
    "enabled": True,
    # 仅连续竞价时段内的固定采集时点（与 sector_schedule.json、WorkBuddy 排序自动化一致）
    "times": ["11:00", "14:30"],
    "catch_up_min": 15,
    "aligned_tol_min": 3,
    "max_snap_age_min": 20,
    "limitup_fallback": "news_fields",
    "news_hours": 48,
    "pages_ths": 3,
    "pages_em": 2,
    "force_flow": True,
}

_state_lock = threading.Lock()


def _read(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _atomic_write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _valid_time(s):
    return isinstance(s, str) and bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s))


def load() -> dict:
    """读配置并与默认值合并；对非法/非交易时段的 times 做清洗，保证调度安全。"""
    raw = _read(CFG_PATH, {})
    cfg = {**DEFAULT, **{k: v for k, v in (raw or {}).items() if k in DEFAULT}}
    times = raw.get("times") if isinstance(raw, dict) else None
    if isinstance(times, list):
        cleaned = sorted({t for t in times if _valid_time(t) and trading_session.is_session_hhmm(t)})
        cfg["times"] = cleaned
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["force_flow"] = bool(cfg["force_flow"])
    cfg["limitup_fallback"] = cfg["limitup_fallback"] if cfg["limitup_fallback"] in ("news_fields", "skip") else "news_fields"
    for k in ("aligned_tol_min", "max_snap_age_min", "news_hours", "pages_ths", "pages_em"):
        try:
            cfg[k] = max(1, int(cfg[k]))
        except (TypeError, ValueError):
            cfg[k] = DEFAULT[k]
    try:
        cfg["catch_up_min"] = min(120, max(1, int(cfg["catch_up_min"])))
    except (TypeError, ValueError):
        cfg["catch_up_min"] = DEFAULT["catch_up_min"]
    return cfg


def save(patch: dict) -> dict:
    """局部更新配置并落盘（只接受白名单键）。返回合并后的配置。"""
    cfg = load()
    for k in DEFAULT:
        if k in (patch or {}):
            cfg[k] = patch[k]
    if "times" in (patch or {}):
        t = patch["times"]
        if not isinstance(t, list):
            raise ValueError("times 必须为数组")
        bad = [x for x in t if not _valid_time(x)]
        if bad:
            raise ValueError(f"非法时间点: {bad}")
        off = [x for x in t if not trading_session.is_session_hhmm(x)]
        if off:
            raise ValueError(f"非连续竞价时段（09:30-11:30 / 13:00-15:00）不可配置: {off}")
        cfg["times"] = sorted(set(t))
    try:
        cfg["catch_up_min"] = min(120, max(1, int(cfg.get("catch_up_min", DEFAULT["catch_up_min"]))))
    except (TypeError, ValueError):
        raise ValueError("catch_up_min 必须为 1-120 的整数")
    _atomic_write(CFG_PATH, cfg)
    return cfg


def is_trading_day(now: datetime | None = None) -> bool:
    """交易日判断：跳过周末与节假日（统一走 trading_session）。"""
    return trading_session.is_trading_day(now or datetime.now())[0]


def next_slots(now: datetime | None = None, cfg: dict | None = None) -> list[str]:
    """返回今天尚未到达的时点（用于调度日志/调试）。"""
    now = now or datetime.now()
    cfg = cfg or load()
    cur = now.strftime("%H:%M")
    return [t for t in cfg["times"] if t > cur]


# ---------- 持久化触发状态 ----------

def load_state(today: str | None = None) -> dict:
    today = today or datetime.now().strftime("%Y-%m-%d")
    raw = _read(STATE_PATH, {})
    if not isinstance(raw, dict) or raw.get("date") != today:
        return {"date": today, "fired": {}}
    if not isinstance(raw.get("fired"), dict):
        return {"date": today, "fired": {}}
    return raw


def mark_fired(today: str, slot: str, status: str = "ok", detail: str = "") -> dict:
    """标记某交易日某时点已处理（ok / 跳过 / 降级 / missed / error）。"""
    with _state_lock:
        state = load_state(today)
        state.setdefault("fired", {})[slot] = {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "status": status,
            "detail": str(detail or "")[:200],
        }
        _atomic_write(STATE_PATH, state)
        return state


def due_slot(cfg: dict, state: dict, now: datetime):
    """调度判定：返回 (slot_to_fire, missed_slots)。

    规则：
      - 已触发时点跳过
      - 到期且在 catch_up_min 窗口内 → 候选；只取最近一个补跑
      - 到期但超出补跑窗口 → 归入 missed（由调用方持久化标记，避免重复判断）
    """
    today = now.strftime("%Y-%m-%d")
    fired = (state or {}).get("fired") or {}
    catch = max(1, int(cfg.get("catch_up_min", DEFAULT["catch_up_min"]))) * 60
    due, missed = [], []
    for t in cfg.get("times") or []:
        if t in fired:
            continue
        try:
            slot_dt = datetime.strptime(today + " " + t, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if slot_dt > now:
            continue
        age = (now - slot_dt).total_seconds()
        if age <= catch:
            due.append((slot_dt, t))
        else:
            missed.append(t)
    if not due:
        return None, missed
    due.sort()
    slot = due[-1][1]
    for _, old_t in due[:-1]:
        missed.append(old_t)
    return slot, missed


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "save":
        patch = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
        print(json.dumps(save(patch), ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"config": load(), "path": str(CFG_PATH),
                          "is_trading_day": is_trading_day(),
                          "next_slots": next_slots()}, ensure_ascii=False, indent=2))
