#!/usr/bin/env python3
"""
AI 操作建议（DeepSeek）

按用户要求：每 5 分钟刷新一次，且**只调用开启了预警邮件/通知的标的**。
综合：持仓成本与方向 + 个股技术面 + 所属板块资金/技术面 + 大盘技术面 + 市场情绪。

配置：ai_config.local.json（0600、已 gitignore）
缓存：ai_advice_cache.json（已 gitignore），只存生成的文字，不存 Key。
"""
import os
import re
import json
import time
import threading
import urllib.request

import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "ai_config.local.json")
CACHE_PATH = os.path.join(BASE, "ai_advice_cache.json")
_lock = threading.Lock()
_refreshing = threading.Lock()   # 同一轮只允许一个刷新任务，避免重复调用模型
_pending = {"asof": None}        # 生成期间又来了新快照：等本轮结束后补跑一次


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("items"), dict):
            return d
    except Exception:
        pass
    return {"items": {}, "updated_at": ""}


def _save_cache(d):
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CACHE_PATH)


def get(key):
    """读取建议：与当前研判快照不同步 / 已关闭 / 过期的建议一律不返回。"""
    item = (load_cache().get("items") or {}).get(key)
    if not item or not item.get("text"):
        return None
    if not load_config().get("enabled", True):
        return None
    view_asof = (_read("watchlist_view.json", {}).get("updated_at") or "")
    if not view_asof or item.get("asof") != view_asof:
        return None
    return item


def _read(name, default=None):
    try:
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def _sector_for(key):
    for s in (_read("fund_flow.json", {}).get("sectors") or []):
        top = ((s.get("stocks") or {}).get("top") or [])
        if any((x.get("code") == key or x.get("name") == (key or "")) for x in top):
            return {"name": s.get("name"), "change": s.get("change"),
                    "today_net": s.get("today_net"), "trend": s.get("trend"),
                    "d3": (s.get("d3") or {}).get("trend"),
                    "d5": (s.get("d5") or {}).get("trend")}
    return None


def _market_context():
    tv = _read("technical_view.json", {})
    pulse = _read("market_pulse.json", {})
    out = []
    for k in ("sh000001", "sz399006", "sh000688"):
        v = (tv.get("views") or {}).get(k)
        if not v:
            continue
        vw = v.get("view") or {}
        out.append({"name": v.get("name") or k, "pct": v.get("pct"),
                    "stance": vw.get("stance"), "trend": (v.get("structure") or {}).get("trend")})
    signal = pulse.get("signal") or {}
    pulse_fresh = False
    try:
        pulse_age = time.time() - time.mktime(time.strptime(pulse.get("updated_at", ""), "%Y-%m-%d %H:%M:%S"))
        pulse_fresh = pulse_age <= 390
    except (ValueError, TypeError):
        pass
    pulse_ctx = {"signal": signal.get("signal"), "actionable": bool(signal.get("actionable")) and not pulse.get("stale") and pulse_fresh,
                 "reasons": signal.get("reasons") or [], "asof": pulse.get("flow_time") or pulse.get("updated_at")}
    return {"indexes": out, "anomalies": len(tv.get("anomalies") or []), "market_pulse": pulse_ctx}


def _sentiment():
    news = _read("news.json", {})
    lines = (news.get("liquidity") or {}).get("lines") or {}
    msgs = news.get("messages") or []
    return {"liquidity": {k: v.get("score") for k, v in lines.items() if isinstance(v, dict)},
            "s_count": sum(1 for m in msgs if m.get("level") == "S"),
            "a_count": sum(1 for m in msgs if m.get("level") == "A")}


def collect_context(key):
    v = ((_read("watchlist_view.json", {}).get("views") or {}).get(key)) or {}
    vw = v.get("view") or {}
    gate = v.get("decision_gate") or {}
    ma = v.get("ma") or {}
    lv = v.get("levels") or {}
    rec = cost_store_load().get(key) or {}
    cost = float(rec.get("cost") or 0)
    direction = -1 if rec.get("side") == "short" else 1
    pnl = rr = None
    price = float(v.get("price") or 0)
    if cost > 0 and price > 0:
        pnl = round((price - cost) / cost * 100 * direction, 2)
        tgt, inv = (lv.get("targets") or [None])[0], lv.get("invalidation")
        if tgt and inv:
            reward, risk = direction * (float(tgt) - cost), direction * (cost - float(inv))
            rr = round(reward / risk, 2) if risk > 0 and reward > 0 else None
    return {
        "数据时间": _read("watchlist_view.json", {}).get("updated_at", ""),
        "行情时间": v.get("asof"), "行情来源": v.get("quote_source"),
        "行情年龄秒": v.get("quote_age_seconds"),
        "标的": v.get("name") or key,
        "代码": key,
        "现价": v.get("price"), "涨跌%": v.get("pct"),
        "研判": vw.get("stance"), "研判依据": vw.get("reasoning"),
        "数据门槛": {"可操作": bool(gate.get("actionable")), "状态": gate.get("status"),
                     "质量": gate.get("quality"), "原因": gate.get("reasons") or []},
        "结构": (v.get("structure") or {}).get("trend"),
        "均线": {k: (ma.get(k) or {}).get("align") for k in ("daily", "m60", "m15")},
        "支撑": lv.get("support"), "压力": lv.get("resistance"),
        "触发": lv.get("trigger"), "目标": (lv.get("targets") or [None])[0], "失效": lv.get("invalidation"),
        "区间位置": (v.get("range_pos") or {}).get("zone"),
        "量比": v.get("vol_ratio_15m"), "ATR%": v.get("atr_pct"),
        "成本": rec.get("cost") or None, "持仓方向": rec.get("side", "long"),
        "浮动盈亏%": pnl, "盈亏比": rr,
        "板块": _sector_for(key),
        "大盘": _market_context(),
        "情绪": _sentiment(),
    }


def cost_store_load():
    import cost_store
    return cost_store.load()


def build_prompt(ctx):
    system = ("你是交易辅助分析师。只输出一句不超过60个汉字的中文操作建议，"
              "必须包含动作（持有/加仓/减仓/观望/止损/规避之一）和最主要理由，"
              "用分号分隔动作与理由。不要markdown、不要免责声明、不要数字列表。")
    return system, json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))


def call_deepseek(system, user):
    cfg = load_config()
    key = str(cfg.get("api_key") or "").strip()
    if not key:
        return None, "未配置 DeepSeek API Key"
    url = str(cfg.get("base_url") or "https://api.deepseek.com").rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": str(cfg.get("model") or "deepseek-chat"),
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0.3,
        "max_tokens": int(cfg.get("max_tokens") or 180),
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="ignore"))
        text = (d.get("choices") or [{}])[0].get("message", {}).get("content", "")
        text = re.sub(r"^[\s`*_#>]+|[\s`*_#>]+$", "", str(text or ""))
        text = re.sub(r"\s+", " ", text).strip()[:120]
        return (text or None), ""
    except Exception as e:
        # 不打印响应体，避免泄漏凭据或敏感内容
        return None, f"{type(e).__name__}: {str(e)[:80]}"


def refresh(force=False, asof=None, trigger="event"):
    """刷新 AI 建议（外层记录运行日志，逻辑在 _refresh）。"""
    with runlog.trace("ai_advice", "refresh", trigger=trigger,
                      input={"force": force, "asof": asof}) as t:
        r = _refresh(force=force, asof=asof)
        t.set_output({k: r.get(k) for k in ("ok", "updated", "skipped", "failed", "targets",
                                            "reason", "interval_seconds", "asof") if k in r})
        if not r.get("ok") or r.get("reason") == "上一轮还在生成":
            t.set_status("skipped")
        elif r.get("failed"):
            t.set_status("degraded")
        return r


def _refresh(force=False, asof=None):
    """只刷新已开启预警通知的标的；每只按 interval_seconds 节流。
    asof: 本轮数据快照时间（来自 watchlist_view），用于保证 AI 与行情同一时点。"""
    cfg = load_config()
    if not cfg.get("enabled", True):
        return {"ok": False, "reason": "AI 建议已关闭", "updated": 0}
    if not _refreshing.acquire(blocking=False):
        _pending["asof"] = asof
        return {"ok": True, "updated": 0, "skipped": 0, "failed": 0,
                "targets": 0, "reason": "上一轮还在生成"}
    try:
        import watchlist
        import subs

        interval = int(cfg.get("interval_seconds") or 300)
        only_sub = bool(cfg.get("only_subscribed", True))
        cache = load_cache()
        items = cache.setdefault("items", {})
        now = time.time()
        updated, skipped, failed = 0, 0, 0
        keys = [s.get("key") for s in watchlist.cn_stocks() if s.get("key")]
        targets = [k for k in keys if not only_sub or subs.is_on("watchlist", k)]

        for key in targets:
            item = items.get(key) or {}
            # 同一份数据快照只调用一次；换了新快照（下一轮/手动刷新）就重新生成
            if not force and asof and item.get("asof") == asof and item.get("text"):
                skipped += 1
                continue
            if not force and not asof and now - float(item.get("ts") or 0) < interval:
                skipped += 1
                continue
            t_key = time.time()
            ctx = collect_context(key)
            if not (ctx.get("数据门槛") or {}).get("可操作"):
                skipped += 1
                runlog.log_event("ai_advice", "key", event="skip", status="skipped",
                                 trigger="event", input={"key": key, "asof": asof},
                                 output={"reason": "数据门槛不可操作"},
                                 duration_ms=int((time.time() - t_key) * 1000))
                continue
            s, u = build_prompt(ctx)
            text, err = call_deepseek(s, u)
            runlog.log_event("ai_advice", "llm_call", event="run",
                             status="ok" if text else "error", trigger="event",
                             input={"key": key, "asof": asof, "prompt_chars": len(u or "")},
                             output={"ok": bool(text), "text_chars": len(text or ""),
                                     "error": str(err or "")[:160], "model": cfg.get("model")},
                             duration_ms=int((time.time() - t_key) * 1000))
            if text:
                items[key] = {"text": text, "ts": now, "model": cfg.get("model"),
                              "asof": asof or ctx.get("数据时间")}
                updated += 1
            else:
                failed += 1
                if item.get("text"):
                    item["error"] = err
                else:
                    items[key] = {"text": "", "ts": 0, "error": err}
        cache["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        cache["asof"] = asof or ""
        with _lock:
            _save_cache(cache)
        return {"ok": True, "updated": updated, "skipped": skipped, "failed": failed,
                "targets": len(targets), "interval_seconds": interval, "asof": asof}
    finally:
        _refreshing.release()
        # 生成期间若又落下新快照，补跑一轮，避免该时点的 AI 建议被跳过
        pending = _pending.get("asof")
        _pending["asof"] = None
        if pending and pending != asof:
            threading.Thread(target=refresh, kwargs={"asof": pending},
                             daemon=True, name="ai-advice-pending").start()


def set_enabled(on):
    """开关 AI 建议；关闭后卡片回退到本地规则文案，也不再调用模型。"""
    with _lock:
        cfg = load_config()
        cfg["enabled"] = bool(on)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_PATH)
        os.chmod(CONFIG_PATH, 0o600)
    return {"ok": True, "enabled": bool(on),
            "message": f"操作建议已切换为{'DeepSeek' if on else '本地规则'}"}


def status():
    cfg = load_config()
    cache = load_cache()
    return {"ok": True, "enabled": bool(cfg.get("enabled", True)),
            "configured": bool(str(cfg.get("api_key") or "").strip()),
            "model": cfg.get("model"), "interval_seconds": cfg.get("interval_seconds"),
            "only_subscribed": bool(cfg.get("only_subscribed", True)),
            "items": len(cache.get("items") or {}),
            "updated_at": cache.get("updated_at")}


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "refresh":
        print(json.dumps(refresh(force="--force" in sys.argv), ensure_ascii=False))
    else:
        print(json.dumps(status(), ensure_ascii=False))
