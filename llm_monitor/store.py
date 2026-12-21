#!/usr/bin/env python3
"""深度研判信号落盘：独立文件，不碰项目任何现有快照。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEEP_FILE = PROJECT_ROOT / "deep_analysis.json"
HISTORY_FILE = Path(__file__).resolve().parent / "deep_analysis_history.jsonl"


def _atomic_write(path: Path, text: str) -> None:
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def load_all() -> dict:
    try:
        d = json.loads(DEEP_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("signals"), dict):
            return d
    except Exception:
        pass
    return {"updated_at": "", "signals": {}}


def get_signal(key: str = "") -> dict:
    d = load_all()
    if not key:
        return d
    return {"updated_at": d.get("updated_at", ""), "signals": {key: d["signals"][key]}} if key in d["signals"] else {"updated_at": d.get("updated_at", ""), "signals": {}}


def save_signal(signal: dict) -> dict:
    """保存一条深度研判信号；同名 key 覆盖当前值，同时追加历史。"""
    if not isinstance(signal, dict):
        return {"ok": False, "error": "signal 必须是对象"}
    key = str(signal.get("key") or "").strip()
    if not key:
        return {"ok": False, "error": "缺少 key"}
    missing = [k for k in ("trend", "action", "confidence") if signal.get(k) in (None, "")]
    if missing:
        return {"ok": False, "error": f"缺少必填字段: {', '.join(missing)}"}

    rec = dict(signal)
    rec["key"] = key
    rec["saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        rec["confidence"] = max(0.0, min(1.0, float(rec["confidence"])))
    except (TypeError, ValueError):
        rec["confidence"] = 0.0

    # 大模型自主评分：技术面/基本面分归一到 0-100，缺字段不强行造数。
    scoring = rec.get("scoring")
    if isinstance(scoring, dict):
        norm = {}
        for f in ("technical", "fundamental"):
            if scoring.get(f) is not None:
                try:
                    norm[f] = round(max(0.0, min(100.0, float(scoring[f]))), 1)
                except (TypeError, ValueError):
                    pass
        if norm:
            rec["scoring"] = {**scoring, **norm}

    d = load_all()
    d["signals"][key] = rec
    d["updated_at"] = rec["saved_at"]
    _atomic_write(DEEP_FILE, json.dumps(d, ensure_ascii=False, indent=2))

    try:
        with open(HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass

    return {"ok": True, "key": key, "saved_at": rec["saved_at"]}


def signal_history(key: str, limit: int = 10) -> list[dict]:
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    out = []
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not key or rec.get("key") == key:
            out.append(rec)
            if len(out) >= limit:
                break
    return out
