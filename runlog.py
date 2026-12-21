#!/usr/bin/env python3
"""统一运行日志：结构化 JSONL + 可读控制台镜像 + 收盘复盘摘要。

为什么需要它
------------
项目里多个调度线程各自 print，格式不一、没有耗时/输入输出/触发方式，收盘后无法
按"哪个功能、几点跑的、输入是什么、输出是什么、花了多久、有没有失败"来复盘。

用法（业务代码）
----------------
    import runlog

    # 1) 追踪一次执行：自动记录 started_at / duration_ms / 异常
    with runlog.trace("quotes", "refresh", trigger="scheduler",
                      input={"force": False}) as t:
        payload = do_work()
        t.set_output({"count": payload["count"]})

    # 2) 只记一个事件（跳过、调度触发、启动、推送等）
    runlog.log_event("sector", "scheduler", event="fire", trigger="scheduler",
                     scheduled_for="2026-12-21 09:45", input={"slot": "09:45"})

字段约定
--------
    ts            结束/记录时间（毫秒精度）
    epoch         秒级时间戳
    module        模块 id：server/news/quotes/pulse/monitor/watchlist/watchlist_view/
                  alerts/ai_advice/premarket/sector/fund_flow/short_term/notify/kline/
                  liquidity/api ...
    action        功能点，如 refresh / build / inspect / evaluate / push / get_news
    event         run（一次执行）/ skip / error / fire（调度到点）/ startup / api / push ...
    status        ok / error / skipped / busy / degraded / missed / dry-run
    trigger       scheduler / manual / api / event / startup / cli / auto
    started_at    开始时间（run 事件）
    duration_ms   耗时（毫秒）
    scheduled_for 计划时点（时点类任务）；delay_seconds = 实际开始 - 计划时点
    input         输入摘要（脱敏、截断）
    output        输出摘要（脱敏、截断）
    error         错误信息（异常类型 + 消息）
    detail        补充说明

落盘
----
    logs/run/YYYY-MM-DD.jsonl   每行一个 JSON 事件（UTF-8，线程安全，立即 flush）
    stdout                      同步打印一行可读文本（launchd 收集到 logs/server.log）

复盘 CLI
--------
    python3 runlog.py summary                 # 今天：按功能点汇总 + 错误 + 调度时间线
    python3 runlog.py summary 2026-12-21 --timeline
    python3 runlog.py summary --module sector --errors
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
RUN_DIR = os.path.join(BASE, "logs", "run")
KEEP_DAYS = 30
MAX_STR = 300
MAX_KEYS = 30
MAX_LIST = 12

_SECRET_HINTS = ("token", "password", "passwd", "secret", "api_key", "apikey",
                 "webhook", "authorization", "cookie", "credential")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MODULE_LABELS = {
    "server": "服务/调度", "api": "接口", "news": "消息流", "liquidity": "流动性评分",
    "quotes": "报价", "pulse": "盘面脉搏", "monitor": "盯盘巡检",
    "watchlist": "自选股行情", "watchlist_view": "自选股研判", "alerts": "个股预警",
    "ai_advice": "AI建议", "premarket": "盘前简报", "sector": "板块排序",
    "fund_flow": "板块资金流", "short_term": "短线情绪", "notify": "通知发送",
    "kline": "K线", "history": "历史K线库",
}

_lock = threading.Lock()
_pruned = False


# ---------------- 序列化/脱敏 ----------------

def _sanitize(obj, depth=0):
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, float):
        return round(obj, 4) if obj != int(obj) else int(obj)
    if isinstance(obj, str):
        s = obj.replace("\r", " ").replace("\n", " ⏎ ")
        return s if len(s) <= MAX_STR else s[:MAX_STR] + f"…(+{len(s) - MAX_STR})"
    if depth >= 4:
        return str(obj)[:MAX_STR]
    if isinstance(obj, dict):
        out = {}
        for i, (k, v) in enumerate(obj.items()):
            if i >= MAX_KEYS:
                out["_more_keys"] = len(obj) - MAX_KEYS
                break
            ks = str(k)
            kl = ks.lower()
            # 凭据类字段打码；但 prompt_tokens/completion_tokens 等用量计数不是凭据，保留
            if any(h in kl for h in _SECRET_HINTS) and "tokens" not in kl:
                out[ks] = "***"
            else:
                out[ks] = _sanitize(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple, set)):
        items = list(obj)
        if len(items) > MAX_LIST:
            return {"count": len(items),
                    "items": [_sanitize(x, depth + 1) for x in items[:8]]}
        return [_sanitize(x, depth + 1) for x in items]
    return str(obj)[:MAX_STR]


def _json(obj):
    try:
        return json.dumps(_sanitize(obj), ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return json.dumps(str(obj)[:MAX_STR], ensure_ascii=False)


def _day_path(day=None):
    day = day or datetime.now().strftime("%Y-%m-%d")
    return os.path.join(RUN_DIR, f"{day}.jsonl")


def _prune_old():
    """删除超过 KEEP_DAYS 的历史 JSONL（仅限 logs/run 下符合日期命名的文件）。"""
    global _pruned
    if _pruned:
        return
    _pruned = True
    try:
        cutoff = time.time() - KEEP_DAYS * 86400
        for name in os.listdir(RUN_DIR):
            if not name.endswith(".jsonl") or not _DATE_RE.match(name[:10]):
                continue
            p = os.path.join(RUN_DIR, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass
    except Exception:
        pass


def _parse_scheduled_for(scheduled_for):
    """把计划时点解析成 datetime；支持 'YYYY-MM-DD HH:MM[:SS]'、'YYYY-MM-DD'、'HH:MM'。"""
    if not scheduled_for:
        return None
    s = str(scheduled_for).strip()
    now = datetime.now()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if m:
        return now.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                           second=int(m.group(3) or 0), microsecond=0)
    return None


def _write_record(rec):
    """追加写 JSONL + 控制台镜像。任何异常都不能影响业务。"""
    try:
        _prune_old()
        os.makedirs(RUN_DIR, exist_ok=True)
        day = rec["ts"][:10]
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"), default=str)
        with _lock:
            with open(os.path.join(RUN_DIR, f"{day}.jsonl"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
        _mirror(rec)
    except Exception:
        pass


def _mirror(rec):
    """控制台可读镜像：一行一条，方便 tail logs/server.log。"""
    try:
        parts = [f"[{rec['ts'][11:]}] [{rec['module']}.{rec['action']}]"]
        if rec.get("event") and rec["event"] not in ("run",):
            parts.append(rec["event"])
        parts.append(rec.get("status", "ok"))
        if rec.get("duration_ms") is not None:
            parts.append(f"{rec['duration_ms']}ms")
        if rec.get("trigger"):
            parts.append(f"trigger={rec['trigger']}")
        if rec.get("scheduled_for"):
            d = rec.get("delay_seconds")
            parts.append(f"for={rec['scheduled_for']}" + (f"(+{d}s)" if d is not None else ""))
        for key in ("input", "output"):
            if rec.get(key):
                s = _json(rec[key])
                if len(s) > 220:
                    s = s[:220] + "…"
                parts.append(f"{key}={s}")
        if rec.get("detail"):
            parts.append(f"detail={rec['detail']}")
        if rec.get("error"):
            parts.append(f"error={rec['error']}")
        print(" ".join(parts), flush=True)
    except Exception:
        pass


# ---------------- 对外 API ----------------

def log_event(module, action, *, event="event", status="ok", trigger="",
              input=None, output=None, duration_ms=None, error="", detail="",
              started_at=None, scheduled_for=None, **extra):
    """记录一条结构化事件。"""
    now = datetime.now()
    rec = {
        "ts": now.strftime("%Y-%m-%d %H:%M:%S.") + f"{now.microsecond // 1000:03d}",
        "epoch": round(time.time(), 3),
        "module": str(module),
        "action": str(action),
        "event": event,
        "status": status,
    }
    if trigger:
        rec["trigger"] = trigger
    if started_at:
        rec["started_at"] = started_at
    if duration_ms is not None:
        rec["duration_ms"] = int(duration_ms)
    if scheduled_for:
        rec["scheduled_for"] = str(scheduled_for)
        target = _parse_scheduled_for(scheduled_for)
        if target is not None:
            base_dt = None
            if started_at:
                try:
                    base_dt = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    base_dt = None
            rec["delay_seconds"] = round(((base_dt or now) - target).total_seconds(), 1)
    if input is not None:
        rec["input"] = _sanitize(input)
    if output is not None:
        rec["output"] = _sanitize(output)
    if error:
        rec["error"] = str(error)[:600]
    if detail:
        rec["detail"] = str(detail)[:300]
    for k, v in extra.items():
        if v is not None and v != "":
            rec[k] = _sanitize(v)
    _write_record(rec)
    return rec


class Trace:
    """一次执行的上下文：自动记录开始/结束、耗时、异常，业务代码只需填输入输出。"""

    def __init__(self, module, action, *, trigger="", input=None, event="run",
                 scheduled_for=None, console=True):
        self.module = module
        self.action = action
        self.trigger = trigger
        self.event = event
        self.console = console
        self.scheduled_for = scheduled_for
        self._input = input
        self._output = None
        self._status = "ok"
        self._detail = ""
        self._error = ""
        self._extra = {}
        self._t0 = None
        self._started_at = None
        self._depth = 0

    def __enter__(self):
        self._t0 = time.time()
        self._started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return self

    # -- 业务侧可随时补充 --
    def set_input(self, data):
        self._input = data
        return self

    def update_input(self, **kw):
        if not isinstance(self._input, dict):
            self._input = {}
        self._input.update(kw)
        return self

    def set_output(self, data):
        self._output = data
        return self

    def set_status(self, status):
        self._status = status
        return self

    def set_detail(self, detail):
        self._detail = detail
        return self

    def set_error(self, error):
        self._error = str(error)
        if self._status == "ok":
            self._status = "error"
        return self

    def add(self, **kw):
        self._extra.update(kw)
        return self

    def __exit__(self, exc_type, exc, tb):
        duration_ms = int((time.time() - self._t0) * 1000) if self._t0 else None
        status, error = self._status, self._error
        if exc is not None:
            status = "error"
            error = f"{exc_type.__name__}: {exc}"
            try:
                frames = traceback.extract_tb(tb)
                if frames:
                    last = frames[-1]
                    self._extra.setdefault("where", f"{os.path.basename(last.filename)}:{last.lineno}")
            except Exception:
                pass
        rec = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S.") + f"{datetime.now().microsecond // 1000:03d}",
            "epoch": round(time.time(), 3),
            "module": self.module, "action": self.action,
            "event": self.event, "status": status,
        }
        if self.trigger:
            rec["trigger"] = self.trigger
        if self._started_at:
            rec["started_at"] = self._started_at
        if duration_ms is not None:
            rec["duration_ms"] = duration_ms
        if self.scheduled_for:
            rec["scheduled_for"] = str(self.scheduled_for)
            target = _parse_scheduled_for(self.scheduled_for)
            if target is not None and self._started_at:
                try:
                    rec["delay_seconds"] = round(
                        (datetime.strptime(self._started_at, "%Y-%m-%d %H:%M:%S") - target).total_seconds(), 1)
                except ValueError:
                    pass
        if self._input is not None:
            rec["input"] = _sanitize(self._input)
        if self._output is not None:
            rec["output"] = _sanitize(self._output)
        if error:
            rec["error"] = error[:600]
        if self._detail:
            rec["detail"] = str(self._detail)[:300]
        for k, v in self._extra.items():
            if v is not None and v != "":
                rec[k] = _sanitize(v)
        _write_record(rec)
        return False  # 不吞异常


def trace(module, action, *, trigger="", input=None, event="run", scheduled_for=None):
    return Trace(module, action, trigger=trigger, input=input, event=event,
                 scheduled_for=scheduled_for)


def log_exception(module, action, exc, *, trigger="", input=None, detail=""):
    """只记录一个异常（不改变控制流），供 except 分支使用。"""
    try:
        tb = exc.__traceback__
        where = ""
        if tb is not None:
            frames = traceback.extract_tb(tb)
            if frames:
                where = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
        return log_event(module, action, event="error", status="error", trigger=trigger,
                         input=input, error=f"{type(exc).__name__}: {exc}",
                         detail=detail, where=where)
    except Exception:
        return None


# ---------------- 复盘摘要 CLI ----------------

def load_day(day=None):
    path = _day_path(day)
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return path, rows


def _short(v, n=90):
    s = _json(v) if not isinstance(v, str) else v
    return s if len(s) <= n else s[:n] + "…"


def print_summary(day=None, module=None, errors_only=False, timeline=False, as_json=False):
    path, rows = load_day(day)
    if module:
        rows = [r for r in rows if r.get("module") == module]
    if errors_only:
        rows = [r for r in rows if r.get("status") == "error" or r.get("event") == "error"]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return rows

    print(f"== 运行日志 {day or datetime.now().strftime('%Y-%m-%d')} · {path}")
    if not rows:
        print("  （无记录）")
        return rows
    print(f"   事件数 {len(rows)} · 时间范围 {rows[0].get('ts', '')[11:19]} ~ {rows[-1].get('ts', '')[11:19]}")

    # 按 功能点 汇总
    agg = {}
    for r in rows:
        key = (r.get("module", ""), r.get("action", ""), r.get("event", "run"))
        a = agg.setdefault(key, {"n": 0, "ok": 0, "err": 0, "skip": 0, "busy": 0,
                                 "dur": [], "first": r.get("ts", ""), "last": r.get("ts", ""),
                                 "triggers": set()})
        a["n"] += 1
        st = r.get("status", "ok")
        if st == "error":
            a["err"] += 1
        elif st in ("skipped", "missed"):
            a["skip"] += 1
        elif st == "busy":
            a["busy"] += 1
        else:
            a["ok"] += 1
        if r.get("duration_ms") is not None:
            a["dur"].append(r["duration_ms"])
        a["last"] = r.get("ts", "")
        if r.get("trigger"):
            a["triggers"].add(r["trigger"])

    print("\n-- 功能点汇总 --")
    print(f"{'模块':<16}{'功能点':<28}{'次数':>4} {'成功':>4} {'跳过':>4} {'失败':>4}  {'平均耗时':>8} {'最大耗时':>8}  {'首次':>8} {'末次':>8}  触发")
    for (mod, act, ev), a in sorted(agg.items(), key=lambda x: (x[0][0], x[0][1], x[0][2])):
        avg = int(sum(a["dur"]) / len(a["dur"])) if a["dur"] else None
        mx = max(a["dur"]) if a["dur"] else None
        label = f"{act}" + (f"[{ev}]" if ev not in ("run", "api") else "")
        print(f"{mod:<16}{label:<28}{a['n']:>4} {a['ok']:>4} {a['skip']:>4} {a['err']:>4}  "
              f"{(str(avg) + 'ms') if avg is not None else '-':>8} {(str(mx) + 'ms') if mx is not None else '-':>8}  "
              f"{a['first'][11:19]:>8} {a['last'][11:19]:>8}  {','.join(sorted(a['triggers']))}")

    errs = [r for r in rows if r.get("status") == "error" or r.get("event") == "error"]
    if errs:
        print(f"\n-- 错误/异常（{len(errs)}）--")
        for r in errs:
            print(f"  {r.get('ts', '')[11:19]} [{r.get('module')}.{r.get('action')}] {r.get('error', '')[:160]}"
                  + (f" @ {r['where']}" if r.get("where") else ""))

    # 调度时间线：run / skip / fire / startup / push / api / error 事件
    sched = [r for r in rows if r.get("event") in ("run", "skip", "fire", "startup", "push", "api", "error")]
    print(f"\n-- 时间线（{len(sched)} 条；加 --timeline 查看全部记录）--")
    show = rows if timeline else sched
    for r in show:
        t = r.get("ts", "")[11:23]
        dur = f"{r['duration_ms']}ms" if r.get("duration_ms") is not None else "-"
        sched_txt = ""
        if r.get("scheduled_for"):
            d = r.get("delay_seconds")
            sched_txt = f" for={r['scheduled_for']}" + (f"(+{d}s)" if d is not None else "")
        brief = ""
        if r.get("event") == "api":
            brief = f" http={r.get('http_status', '')}"
        if r.get("output"):
            brief += f" out={_short(r['output'], 100)}"
        elif r.get("input"):
            brief += f" in={_short(r['input'], 100)}"
        if r.get("detail"):
            brief += f" {r['detail']}"
        if r.get("error"):
            brief += f" ERROR={r['error'][:100]}"
        print(f"  {t} {r.get('module')}.{r.get('action')}[{r.get('event')}] {r.get('status')} {dur}"
              f" {r.get('trigger', '')}{sched_txt}{brief}")
    return rows


def _main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="运行日志复盘")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("summary", help="按功能点汇总 + 错误 + 调度时间线")
    s.add_argument("day", nargs="?", help="日期 YYYY-MM-DD，默认今天")
    s.add_argument("--module", help="只看某个模块")
    s.add_argument("--errors", action="store_true", help="只看错误")
    s.add_argument("--timeline", action="store_true", help="打印全部记录时间线")
    s.add_argument("--json", action="store_true", help="输出原始 JSON")
    args = ap.parse_args(argv)
    if args.cmd == "summary":
        print_summary(args.day, module=args.module, errors_only=args.errors,
                      timeline=args.timeline, as_json=args.json)
    else:
        ap.print_help()


if __name__ == "__main__":
    _main(sys.argv[1:])
