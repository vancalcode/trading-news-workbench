#!/usr/bin/env python3
"""板块排序与催化研判：WorkBuddy 产出输入的准备与校验落盘。

分工：
- 本地 server 在 11:00 / 14:30 只采集统一输入快照（sector_snapshot.collect）
- WorkBuddy 自动化调用 `prepare` 读取快照 + 图1客观评分 + 规则观察分，
  输出 31 行业排序与每行业催化/理由/风险
- 再调用 `commit <json_file>` 校验后原子写入 sector_llm.json（source=workbuddy）

这样把模型调用与格式校验解耦：WorkBuddy 不直接改 sector_llm.json，
校验失败时保留上一份，页面自动回退规则观察分。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT_PATH = BASE / "sector_llm.json"
FF_PATH = BASE / "fund_flow.json"


def _read(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _latest_snapshot():
    """读最新对齐快照，供 WorkBuddy 判断资金/新闻/涨停时点是否一致。"""
    src = os.environ.get("QUANTDATA_SRC", "/Users/yans67/Documents/小盘量化/data-infra/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    try:
        from quantdata.sector import snapshot as sector_snapshot
        return sector_snapshot.latest(aligned_only=True)
    except Exception:
        return None


def _board_scores():
    try:
        import board_metrics
        return board_metrics.sector_scores() or {}
    except Exception:
        return {}


def prepare():
    """输出 WorkBuddy 排序所需的紧凑输入 JSON 到 stdout。"""
    ff = _read(FF_PATH, {})
    board = _board_scores()
    snap = _latest_snapshot() or {}
    payload = snap.get("payload") or {}
    news_rows = payload.get("news_rows") or []
    limit_up = payload.get("limit_up") or {}

    sectors = []
    for s in ff.get("sectors") or []:
        nm = s.get("name")
        pos = s.get("position") or {}
        b = board.get(nm) or {}
        sectors.append({
            "name": nm,
            "rule_score": s.get("opportunity_score"),
            "rule_status": (s.get("opportunity") or {}).get("status"),
            "today_main": s.get("today_main"),
            "change": s.get("change"),
            "trend": s.get("trend"),
            "d3": (s.get("d3") or {}).get("recent"),
            "d5": (s.get("d5") or {}).get("recent"),
            "pos_pct": pos.get("pos_pct"),
            "board_score": b.get("score_v2"),
            "breadth_ma20": b.get("breadth_ma20"),
            "breadth_ma60": b.get("breadth_ma60"),
            "crowding": b.get("crowding"),
            "lifecycle": b.get("lifecycle"),
            "theme_age": b.get("theme_age"),
            "five_day_flow_yi": b.get("five_day_flow_yi"),
            "five_day_main_ratio": b.get("five_day_main_ratio"),
        })

    news = []
    for r in news_rows[:60]:
        item = {"t": (r.get("time") or "")[5:16], "title": (r.get("title") or "")[:100]}
        fields = [f.get("name") for f in (r.get("fields") or []) if f.get("name")]
        if fields:
            item["fields"] = fields[:6]
        news.append(item)

    out = {
        "data_date": ff.get("data_date"),
        "is_final": ff.get("is_final"),
        "stale": ff.get("stale"),
        "snapshot_id": snap.get("snapshot_id"),
        "snap_asof": snap.get("asof"),
        "degraded": snap.get("degraded") or [],
        "sectors": sectors,
        "news": news,
        "limit_up": {
            "trade_date": limit_up.get("trade_date"),
            "hot_tags": (limit_up.get("hot_tags") or [])[:20],
            "reasons": (limit_up.get("reasons") or [])[:20],
            "stocks": (limit_up.get("stocks") or [])[:40],
        },
    }
    print(json.dumps(out, ensure_ascii=False))
    return out


def _board_fields(board, name):
    b = (board or {}).get(name) or {}
    keys = ("score_v2", "breadth_ma20", "breadth_ma60", "crowding", "overnight",
            "lifecycle", "theme_age", "lifecycle_coef", "five_day_flow_yi",
            "five_day_main_ratio", "five_day_ret", "three_day_ret", "sub")
    return {k: b.get(k) for k in keys if k in b}


def commit(payload_path):
    """校验 WorkBuddy 产出的 31 行业排序与催化研判，通过后原子写入 sector_llm.json。"""
    if not payload_path or not Path(payload_path).exists():
        return {"ok": False, "error": f"产出文件不存在: {payload_path}"}
    raw = _read(payload_path, {})
    items = raw.get("rankings") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return {"ok": False, "error": "rankings 必须为数组"}

    ff = _read(FF_PATH, {})
    sectors = ff.get("sectors") or []
    by_name = {s["name"]: s for s in sectors}
    rule_rank = {s["name"]: i + 1 for i, s in enumerate(sectors)}
    board = _board_scores()

    seen, ranks = {}, set()
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = str(it.get("name") or "").strip()
        if nm not in by_name or nm in seen:
            continue
        try:
            r = int(it.get("rank"))
        except (TypeError, ValueError):
            continue
        if r < 1 or r > len(sectors) or r in ranks:
            continue
        direction = str(it.get("direction") or "中性")
        if direction not in ("看多", "中性", "谨慎"):
            direction = "中性"
        try:
            conf = max(0.0, min(100.0, float(it.get("confidence", 50))))
        except (TypeError, ValueError):
            conf = 50.0
        ranks.add(r)
        seen[nm] = {
            "rank": r, "name": nm, "direction": direction,
            "confidence": round(conf, 1),
            "catalyst": str(it.get("catalyst") or "无公开催化")[:80],
            "reason": str(it.get("reason") or "")[:120],
            "risk": str(it.get("risk") or "")[:60],
        }

    if len(seen) != len(sectors):
        return {"ok": False, "error": f"行业覆盖不足或重复（{len(seen)}/{len(sectors)}），保留上一份排序"}

    snap = _latest_snapshot() or {}
    rankings = []
    for i, nm in enumerate(sorted(seen, key=lambda x: seen[x]["rank"]), 1):
        it = seen[nm]
        s = by_name[nm]
        pos = s.get("position") or {}
        rankings.append({
            "name": nm, "llm_rank": i, "rule_rank": rule_rank[nm],
            "adjust": i - rule_rank[nm],
            "direction": it["direction"], "confidence": it["confidence"],
            "catalyst": it["catalyst"], "reason": it["reason"], "risk": it["risk"],
            "rule_score": s.get("opportunity_score"),
            "rule_status": (s.get("opportunity") or {}).get("status"),
            "main_yi": s.get("today_main"), "change": s.get("change"),
            "trend": s.get("trend"), "pos_pct": pos.get("pos_pct"),
            "final_rank": i, "final_score": it["confidence"],
            **_board_fields(board, nm),
        })

    out = {
        "ok": True, "fallback": False, "source": "workbuddy",
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_date": ff.get("data_date"), "asof": snap.get("asof"),
        "snapshot_id": snap.get("snapshot_id"), "model": "workbuddy",
        "main_line": "", "summary": "", "avoid": [], "rankings": rankings,
        "top5_stocks": [], "degraded": [], "candidate_count": 0,
        "news_count": len((snap.get("payload") or {}).get("news_rows") or []),
    }
    _write(OUT_PATH, out)
    return {"ok": True, "path": str(OUT_PATH), "data_date": out["data_date"],
            "asof": out["asof"], "rankings": len(rankings),
            "top5": [r["name"] for r in rankings[:5]]}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "prepare":
        prepare()
    elif cmd == "commit":
        print(json.dumps(commit(sys.argv[2] if len(sys.argv) > 2 else ""),
                         ensure_ascii=False, indent=2))
    else:
        print("用法: python3 sector_order.py prepare | commit <json_file>")
