#!/usr/bin/env python3
"""板块 AI 排序的**统一输入采集器**。

一轮采集把三类数据拉到同一时点，写进 data-infra 的 sector_input_snapshot：
  1. 资金流：穿透「当日资金流/行情」缓存重拉（不触发全量 backfill）
  2. 新闻：增量抓取同花顺 7x24 + 东财快讯，按 id 去重入库，再读回窗口内新闻
  3. 涨停：按当日交易日盘中抓取涨停池（reason 盘中可能为空/滞后，允许降级）

每一类数据各记录真实采集时刻（flow_asof/news_asof/limitup_asof），统一 asof。
任一源失败 -> 该源 asof 留空 -> aligned=0（仍留档，供审计，但不触发 AI 研判）。
涨停 reason 缺失不算失败：标记 degraded，按配置用新闻 fields 补催化。

用法
----
    python3 sector_snapshot.py collect              # 采集一轮并写快照
    python3 sector_snapshot.py collect --no-flow    # 不穿透资金流缓存（调试）
    python3 sector_snapshot.py latest               # 看最新快照
"""
from __future__ import annotations

import json
import os
import sys
import time
import threading
from datetime import datetime
from pathlib import Path

import runlog

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

_SECTOR_SRC = None
_collect_lock = threading.Lock()


def _sector_module():
    """加载 data-infra 的 quantdata.sector / sentiment。"""
    global _SECTOR_SRC
    if _SECTOR_SRC is not None:
        return _SECTOR_SRC
    src = os.environ.get("QUANTDATA_SRC", "/Users/yans67/Documents/小盘量化/data-infra/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from quantdata import config as qconfig
    from quantdata.sector import news as sector_news
    from quantdata.sector import snapshot as sector_snapshot
    from quantdata.sentiment import reasons as lu_reasons
    _SECTOR_SRC = (qconfig, sector_news, sector_snapshot, lu_reasons)
    return _SECTOR_SRC


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _collect_flow(force=True, trigger="auto"):
    """资金流：force 时只穿透当日缓存。返回 (ff, asof, error)。"""
    try:
        import fund_flow
        ff = fund_flow.build(force_cache=bool(force), trigger=trigger)
        if not ff.get("sectors"):
            return ff, "", "资金流无板块数据"
        return ff, _now(), ""
    except Exception as exc:
        return {}, "", f"{type(exc).__name__}: {str(exc)[:120]}"


def _collect_news(cfg):
    """新闻增量入库并读回窗口内新闻。返回 (rows, asof, status, error)。"""
    _, sector_news, _, _ = _sector_module()
    try:
        res = sector_news.refresh(pages_ths=cfg["pages_ths"], pages_em=cfg["pages_em"])
        status = res.get("sources") or {}
    except Exception as exc:
        status = {"error": f"{type(exc).__name__}: {str(exc)[:80]}"}
    try:
        rows = sector_news.recent(hours=cfg["news_hours"], limit=160)
        if not rows:
            return [], "", status, "新闻库无数据"
        return rows, _now(), status, ""
    except Exception as exc:
        return [], "", status, f"{type(exc).__name__}: {str(exc)[:120]}"


def _limitup_context_from_items(trade_date, items):
    """把涨停池原始条目聚合成 llm_sector 期望的 limit_up 结构。"""
    reasons = {}
    stocks = []
    for it in items or []:
        code = str(it.get("code") or "").strip()
        if not code:
            continue
        reason = str(it.get("reason_type") or "").strip()
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
        stocks.append([code, reason[:40]])
    top = sorted(reasons.items(), key=lambda x: -x[1])[:30]
    tags = {}
    for reason, _ in top:
        for token in str(reason).split("+"):
            token = token.strip()
            if token:
                tags[token] = tags.get(token, 0) + 1
    hot = sorted(tags.items(), key=lambda x: -x[1])[:25]
    return {
        "trade_date": trade_date,
        "reasons": [[r, c] for r, c in top],
        "hot_tags": [[k, v] for k, v in hot],
        "stocks": stocks,
    }


def _collect_limitup(trade_date):
    """按当日交易日盘中抓取涨停池。失败返回 error；reason 空不报错，交给降级。"""
    _, _, _, lu_reasons = _sector_module()
    try:
        items = lu_reasons.fetch_pool(trade_date)
    except Exception as exc:
        return {}, "", f"{type(exc).__name__}: {str(exc)[:120]}"
    if not items:
        return {}, "", "涨停池无当日数据"
    return _limitup_context_from_items(trade_date, items), _now(), ""


def collect(cfg=None, verbose=True, trigger="auto"):
    """采集一轮并写统一输入快照（单飞锁：并发调用返回 busy，不重复打上游/写快照）。"""
    if not _collect_lock.acquire(blocking=False):
        runlog.log_event("sector", "snapshot_collect", event="skip", status="busy",
                         trigger=trigger, detail="上一轮采集仍在进行")
        return {"ok": False, "skipped": True, "busy": True, "aligned": False,
                "error": "上一轮采集仍在进行", "snapshot_id": None}
    try:
        with runlog.trace("sector", "snapshot_collect", trigger=trigger,
                          input={"force_flow": (cfg or {}).get("force_flow"),
                                 "news_hours": (cfg or {}).get("news_hours"),
                                 "verbose": verbose}) as t:
            out = _collect(cfg=cfg, verbose=verbose, trigger=trigger)
            t.set_output({
                "ok": out.get("ok"), "snapshot_id": out.get("snapshot_id"),
                "aligned": out.get("aligned"), "asof": out.get("asof"),
                "flow_asof": out.get("flow_asof"), "news_asof": out.get("news_asof"),
                "limitup_asof": out.get("limitup_asof"),
                "counts": out.get("counts"), "errors": out.get("errors"),
                "degraded": out.get("degraded"), "news_status": out.get("news_status"),
            })
            if not out.get("aligned") or out.get("errors"):
                t.set_status("degraded")
            return out
    finally:
        _collect_lock.release()


def _collect(cfg=None, verbose=True, trigger="auto"):
    """采集一轮并写统一输入快照。返回 {ok, snapshot_id, aligned, errors, degraded}。"""
    import sector_schedule

    cfg = cfg or sector_schedule.load()
    _, _, sector_snapshot, _ = _sector_module()
    now = datetime.now()
    started_at = now.strftime("%Y-%m-%d %H:%M:%S")
    trade_date = now.strftime("%Y-%m-%d")
    degraded = []
    errors = {}

    if verbose:
        print(f"[{started_at}] 板块统一采集开始")

    ff, flow_asof, err = _collect_flow(force=cfg["force_flow"], trigger=trigger)
    if err:
        errors["flow"] = err
        if verbose:
            print(f"  [资金流] 失败: {err}")
    elif ff.get("stale"):
        degraded.append("资金流数据陈旧")
        if verbose:
            print("  [资金流] 完成（数据陈旧）")
    else:
        if verbose:
            print(f"  [资金流] 完成 {len(ff.get('sectors') or [])} 个行业")

    news_rows, news_asof, news_status, err = _collect_news(cfg)
    if err:
        errors["news"] = err
        if verbose:
            print(f"  [新闻] 失败: {err}")
    else:
        if verbose:
            print(f"  [新闻] 完成 {len(news_rows)} 条")

    limit_up, limitup_asof, err = _collect_limitup(trade_date)
    if err:
        errors["limitup"] = err
        if verbose:
            print(f"  [涨停] 失败: {err}")
    else:
        reasons_count = len(limit_up.get("reasons") or [])
        if reasons_count == 0 and (limit_up.get("stocks") or []):
            degraded.append("涨停原因盘中缺失")
            if verbose:
                print(f"  [涨停] 完成 {len(limit_up['stocks'])} 只（reason 缺失，降级）")
        else:
            if verbose:
                print(f"  [涨停] 完成 {len(limit_up.get('stocks') or [])} 只，{reasons_count} 类原因")

    # asof 取"采集完成、快照组装"的时刻：三类数据各自的真实采集时刻由 *_asof 记录。
    # 若用采集开始时刻，单轮拉取超过 60 秒时（如资金流重拉）data-infra 的对齐校验会把
    # 晚于 asof 60 秒以上的源判为未对齐，导致整轮降级。
    asof = _now()
    payload = {
        "asof": asof,
        "fund_flow": ff,
        "news_rows": news_rows,
        "news_status": news_status,
        "limit_up": limit_up,
    }
    rec = sector_snapshot.record({
        "trade_date": trade_date,
        "asof": asof,
        "data_date": ff.get("data_date") or trade_date,
        "flow_asof": flow_asof,
        "news_asof": news_asof,
        "limitup_asof": limitup_asof,
        "degraded": degraded,
        "payload": payload,
    }, tolerance_min=cfg["aligned_tol_min"])

    out = {
        "ok": bool(rec.get("ok")),
        "snapshot_id": rec.get("snapshot_id"),
        "aligned": bool(rec.get("aligned")),
        "asof": asof,
        "trade_date": trade_date,
        "flow_asof": flow_asof, "news_asof": news_asof, "limitup_asof": limitup_asof,
        "errors": errors,
        "degraded": degraded,
        "news_status": news_status,
        "counts": {
            "sectors": len(ff.get("sectors") or []),
            "news": len(news_rows),
            "limitup": len(limit_up.get("stocks") or []),
        },
    }
    if verbose:
        flag = "OK" if out["aligned"] else "未对齐"
        print(f"[{asof}] 采集结束：{flag} · {rec.get('snapshot_id')}")
    return out


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "latest":
        _, _, sector_snapshot, _ = _sector_module()
        row = sector_snapshot.latest(aligned_only="--unaligned" not in args)
        if not row:
            print("无快照")
        else:
            view = {k: v for k, v in row.items() if k != "payload"}
            print(json.dumps(view, ensure_ascii=False, indent=2))
    else:
        force = "--no-flow" not in args
        import sector_schedule
        cfg = sector_schedule.load()
        cfg["force_flow"] = force
        print(json.dumps(collect(cfg=cfg), ensure_ascii=False, indent=2))
