#!/usr/bin/env python3
"""
个股技术面研判 —— 复用 PA + 多周期均线引擎 + 个股特有指标

周期分工：日线/60分 MA 定趋势，15分 EMA 定方向，5分 EMA 只定触发点位。
个股与指数/ETF 的研判差异：
  1. 均线系统 MA5/10/20/60 与多空排列（指数研判没有）
  2. 量价配合（放量上涨/缩量回调/量价背离）
  3. 相对大盘强弱（个股 pct - 上证 pct，判断抗跌/领涨）
  4. 换手率、量比、市盈率（腾讯补充）

输出落到 watchlist_view.json，供前端个股盯盘 tab 读取。
"""
import os
import json
import time
import threading
from datetime import datetime

import technical
import ictpa
import watchlist
import history_store
import markets
import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
VIEW_PATH = os.path.join(BASE, "watchlist_view.json")

_RULES = technical.RULES
_lock = threading.Lock()


def _ma(bars, n):
    closes = [b["close"] for b in bars[-n:]]
    return sum(closes) / len(closes) if len(closes) == n else None


def _atr(bars, n=14):
    """ATR(n)，给预警按波动率定阈值。"""
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        h = float(bars[i].get("high") or 0)
        l = float(bars[i].get("low") or 0)
        pc = float(bars[i - 1].get("close") or 0)
        if h <= 0 or l <= 0:
            continue
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / n if len(trs) >= n else None


def _vol_ratio(bars, n=20):
    """上一根已完成 15 分钟 K 的量 / 前 n 根均量。live bar 的 volume 不可靠，跳过。"""
    if len(bars) < n + 2:
        return None
    last = float(bars[-2].get("volume") or 0)
    base = [float(b.get("volume") or 0) for b in bars[-n - 2:-2]]
    base = [v for v in base if v > 0]
    if last <= 0 or not base:
        return None
    avg = sum(base) / len(base)
    return last / avg if avg else None


def stock_metrics(key, quote, daily_bars, market_pct, rel_name="大盘"):
    """个股特有指标：均线系统、量价配合、相对强弱、换手率。"""
    out = {"ma": {}, "ma_align": "数据不足", "vol_price": "—", "relative": "—",
           "turnover": quote.get("turnover"), "vol_ratio": quote.get("vol_ratio"),
           "pe": quote.get("pe")}

    price = quote.get("price", 0)
    pct = quote.get("pct", 0)
    ma5, ma10, ma20, ma60 = (_ma(daily_bars, n) for n in (5, 10, 20, 60))
    out["ma"] = {f"ma{n}": round(v, 3) if v else None for n, v in
                 [(5, ma5), (10, ma10), (20, ma20), (60, ma60)]}

    # 均线多空排列
    mas = [x for x in (ma5, ma10, ma20, ma60) if x]
    if len(mas) == 4:
        if ma5 > ma10 > ma20 > ma60 and price > ma5:
            out["ma_align"] = "多头排列"
        elif ma5 < ma10 < ma20 < ma60 and price < ma5:
            out["ma_align"] = "空头排列"
        elif ma5 > ma10 and ma10 < ma20:
            out["ma_align"] = "均线纠缠(转折待确认)"
        else:
            out["ma_align"] = "均线交织"
    elif len(mas) >= 2:
        out["ma_align"] = "短均线多头" if ma5 > ma10 else "短均线空头"

    # 均线偏离（最近的一根）
    if ma5:
        out["ma5_dev"] = round((price - ma5) / ma5 * 100, 2)
    if ma20:
        out["ma20_dev"] = round((price - ma20) / ma20 * 100, 2)

    # 量价配合：量比 + 当日涨跌
    vr = quote.get("vol_ratio") or 0
    if vr >= 1.5 and pct >= 1:
        out["vol_price"] = f"放量上涨(量比{vr:.1f})，多头动能确认"
    elif vr >= 1.5 and pct <= -1:
        out["vol_price"] = f"放量下跌(量比{vr:.1f})，抛压较重"
    elif vr < 0.8 and pct >= 0:
        out["vol_price"] = f"缩量上涨(量比{vr:.1f})，动能不足需确认"
    elif vr < 0.8 and pct < 0:
        out["vol_price"] = f"缩量回调(量比{vr:.1f})，属正常整理"
    elif vr:
        out["vol_price"] = f"量能平稳(量比{vr:.1f})"

    # 相对强弱：A股相对上证，加密相对 BTC；股票永续无合适基准则不适用
    if rel_name is None:
        out["relative"] = "—"
        out["rel_pct"] = None
        return out
    rel = pct - market_pct
    if rel >= 1.5:
        out["relative"] = f"领涨{rel_name} {rel:+.2f}%"
    elif rel <= -1.5:
        out["relative"] = f"弱于{rel_name} {rel:+.2f}%"
    else:
        out["relative"] = f"与{rel_name}同步({rel:+.2f}%)"
    out["rel_pct"] = round(rel, 2)
    return out


def _decision_gate(quote, daily, m60, intra, m5, view):
    """把行情新鲜度与多周期样本覆盖度变成显式的可研判门槛。"""
    samples = {"daily": len(daily), "60m": len(m60), "15m": len(intra), "5m": len(m5)}
    reasons = []
    if quote.get("quote_stale") is not False:
        status = quote.get("quote_status") or "行情新鲜度未知"
        reasons.append(status if status != "延迟" else "行情报价已延迟")
    for period, minimum, label in (("daily", 60, "日线样本不足60根"),
                                   ("60m", 20, "60分钟样本不足20根"),
                                   ("15m", 40, "15分钟样本不足40根"),
                                   ("5m", 20, "5分钟样本不足20根")):
        if samples[period] < minimum:
            reasons.append(label)
    if not view:
        reasons.append("缺少盘中结构研判")
    conf = ((view or {}).get("view") or {}).get("confidence", "低")
    if conf == "低":
        reasons.append("策略置信度低")
    actionable = not reasons
    quality = "高" if actionable and conf == "中高" else ("中" if actionable else "低")
    return {"actionable": actionable, "status": "数据完整" if actionable else "观察中",
            "quality": quality, "reasons": reasons, "samples": samples,
            "quote_asof": quote.get("asof", ""),
            "quote_age_seconds": quote.get("age_seconds")}


def analyze_one(stock, quote, market_pct, btc_pct=0):
    """分析单只自选股：PA + 多周期均线研判 + 个股指标。A股与 OKX 标的分流取 K 线。"""
    key = stock["key"]
    q = dict(quote)   # 拷贝，避免污染
    sym = {"key": key, "name": q.get("name") or stock.get("name") or key}
    base_sym = sym
    adapter = markets.for_key(key)
    if adapter is None:
        raise ValueError(f"无法识别的市场标的：{key}")

    # 四周期：从本地 K 线库读历史 + 最新报价合成 live bar，
    # 研判与报价同一时刻，不再各自拉取导致时间错位。
    # 窗口按「至少近一个月」：15m 480 根≈30 交易日、5m 480 根≈15 交易日、
    # 60m 240 根≈60 交易日、日线 120 根≈半年（本地库不足时自动用现有全部）。
    daily = history_store.series(key, "1D", 120, quote=q)
    m60 = history_store.series(key, "60m", 240, quote=q)
    intra = history_store.series(key, "15m", 480, quote=q)
    m5 = history_store.series(key, "5m", 480, quote=q)

    # 相对强弱基准由市场适配器决定：A股对大盘、加密货币对 BTC、美股暂不比较
    rel_name, rel_base = adapter.relative_basis(key, market_pct=market_pct, btc_pct=btc_pct)

    atr15 = _atr(intra)
    vr15 = _vol_ratio(intra)
    multi = {
        "ma": ictpa.build_ma_states(daily, m60, intra),
        "entry": ictpa.entry_points(m5),
        "daily_bars": daily,
    }

    # PA + 多周期均线研判
    view = None
    if len(intra) >= 20:
        view = ictpa.analyze_symbol(base_sym, q, intra, tf=15, multi=multi)
    elif len(daily) >= 12:
        view = ictpa.analyze_symbol(base_sym, q, daily, tf=240, multi=multi)

    metrics = stock_metrics(key, q, daily, rel_base, rel_name)

    result = {
        "key": key,
        "market": adapter.label,
        "market_id": adapter.id,
        "name": sym["name"],
        "price": q.get("price"), "pct": round(q.get("pct", 0), 2),
        "amplitude": q.get("amplitude"), "open": q.get("open"), "prev_close": q.get("prev_close"),
        "asof": q.get("asof") or ((q.get("quote_date", "") + " " if q.get("quote_date") else "") + q.get("quote_time", "")),
        "quote_time": q.get("quote_time", ""),
        "quote_source": q.get("quote_source", ""),
        "quote_status": q.get("quote_status", "行情新鲜度未知"),
        "quote_stale": q.get("quote_stale") is not False,
        "quote_age_seconds": q.get("age_seconds"),
        "metrics": metrics,
        "atr15": round(atr15, 4) if atr15 else None,
        "atr_pct": round(atr15 / q["price"] * 100, 2) if atr15 and q.get("price") else None,
        "vol_ratio_15m": round(vr15, 2) if vr15 else None,
        "data_level": (view or {}).get("data_level", "limited"),
    }
    if view:
        result.update({
            "view": view.get("view", {}),
            "zones": view.get("zones", {}),
            "structure": view.get("structure", {}),
            "ma": view.get("ma", {}),
            "entry": view.get("entry"),
            "range_pos": view.get("range_pos"),
            "levels": view.get("levels") or {},
            "reaction": view.get("reaction"),
            "tf_label": view.get("tf_label", ""),
            "day_high": view.get("day_high"), "day_low": view.get("day_low"),
        })
    else:
        result["view"] = {"stance": "样本不足", "confidence": "低",
                          "headline": f"{sym['name']} K线数据不足，暂不研判",
                          "reasoning": "行情接口未返回足够K线", "trigger": "—",
                          "target": "—", "invalidation": "—"}
    result["decision_gate"] = _decision_gate(q, daily, m60, intra, m5, view)
    if not result["decision_gate"]["actionable"] and result.get("view"):
        result["view"]["confidence"] = "低"
    return result


def refresh_view(verbose=False, trigger="event"):
    """刷新全部自选股研判并落盘（报价与研判同一时间戳）。"""
    with _lock:
        with runlog.trace("watchlist_view", "refresh_view", trigger=trigger,
                          input={"verbose": verbose}) as t:
            errors, hist_err = [], ""
            # 仅处理 A 股自选股（OKX/美股已抽离到 watchlist_other.py）
            stocks = watchlist.cn_stocks()
            t.update_input(stocks=len(stocks))
            # 增量同步本地 K 线库：只拉最近几根，历史已持久化无需全量重拉
            try:
                for _s in stocks:
                    history_store.sync_incremental(_s["key"], _s["key"])
            except Exception as e:
                hist_err = f"{type(e).__name__}: {e}"
                print(f"[个股研判] 历史增量同步失败: {type(e).__name__} {e}")
                runlog.log_exception("watchlist_view", "history_sync", e, trigger=trigger)
            if not stocks:
                payload = {"updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           "views": {}, "count": 0}
                _write(payload)
                t.set_status("skipped")
                t.set_output({"reason": "自选股为空", "count": 0})
                return payload

            # 大盘基准：上证涨跌幅。优先复用盯盘中心报价线程，避免重复打接口。
            market_pct = 0
            try:
                import quotes as quotes_mod
                p = quotes_mod.load() or {}
                market_pct = (p.get("a", {}).get("sh000001") or {}).get("pct", 0)
            except Exception:
                pass

            ql = watchlist.load_quotes()
            quotes = (ql or {}).get("quotes", {})
            if not quotes:
                quotes = watchlist.fetch_all([s["key"] for s in stocks])

            views = {}
            for s in stocks:
                key = s["key"]
                q = quotes.get(key)
                if not q:
                    continue
                try:
                    views[key] = analyze_one(s, q, market_pct)
                except Exception as e:
                    errors.append(f"{key}: {type(e).__name__}: {str(e)[:80]}")
                    print(f"[个股研判] {s.get('name') or key} 失败: {type(e).__name__} {e}")

            # 补上名称（若行情未返回名称用配置里的）
            for s in stocks:
                if s["key"] in views and not views[s["key"]]["name"]:
                    views[s["key"]]["name"] = s.get("name") or s["key"]

            by_market = {}
            for _v in views.values():
                _mid = _v.get("market_id") or markets.market_id_of(_v.get("key"))
                _stat = by_market.setdefault(_mid, {"label": _v.get("market") or _mid,
                                                    "total": 0, "count": 0})
                _stat["total"] += 1
                if _v.get("view"):
                    _stat["count"] += 1

            # 持仓动作建议（大白话）：给页面卡片和推送共用同一份结论
            try:
                import cost_store
                import position_advice
                _holdings = cost_store.load()
                _capital = cost_store.load_capital()
                for _k, _v in views.items():
                    try:
                        _v["advice"] = position_advice.advise(_v, _holdings.get(_k), _capital)
                    except Exception as _e:
                        print(f"[持仓建议] {_k} 失败: {type(_e).__name__} {_e}")
                        runlog.log_exception("watchlist_view", "position_advice", _e,
                                             trigger=trigger, input={"key": _k})
            except Exception as _e:
                print(f"[持仓建议] 生成失败: {type(_e).__name__} {_e}")
                runlog.log_exception("watchlist_view", "position_advice", _e, trigger=trigger)

            # 时间戳取报价快照的时间——研判正是基于这份报价算的，保证语义一致
            ql_quotes = watchlist.load_quotes() or {}
            quote_asof = ql_quotes.get("updated_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            payload = {"updated_at": quote_asof,
                       "quote_time": quote_asof,
                       "views": views, "count": len(views),
                       "by_market": by_market,
                       "market_pct": round(market_pct, 2)}
            _write(payload)
            triggered = []
            try:
                import alerts
                triggered = alerts.evaluate(payload) or []
            except Exception as e:
                print(f"[个股预警] 评估失败: {type(e).__name__} {e}")
                runlog.log_exception("alerts", "evaluate", e, trigger=trigger)

            # 数据落盘后，若开启 AI 建议，立刻用这份快照生成建议（同一 5 分钟时点）
            ai_triggered = False
            try:
                import ai_advice
                if ai_advice.load_config().get("enabled", True):
                    threading.Thread(target=ai_advice.refresh,
                                     kwargs={"asof": payload.get("updated_at")},
                                     daemon=True, name="ai-advice-round").start()
                    ai_triggered = True
            except Exception as e:
                print(f"[AI建议] 触发失败: {type(e).__name__} {e}")
                runlog.log_exception("ai_advice", "trigger", e, trigger=trigger)
            if verbose:
                print(f"[个股研判] {len(views)} 只自选股已刷新")
            advice_counts = {}
            for _v in views.values():
                _a = str((_v.get("advice") or {}).get("action") or "-")
                advice_counts[_a] = advice_counts.get(_a, 0) + 1
            t.set_output({
                "updated_at": quote_asof, "count": len(views), "market_pct": round(market_pct, 2),
                "stocks": [{"key": k, "name": v.get("name"), "price": v.get("price"), "pct": v.get("pct"),
                            "stance": (v.get("view") or {}).get("stance"),
                            "advice": (v.get("advice") or {}).get("action"),
                            "actionable": (v.get("decision_gate") or {}).get("actionable")}
                           for k, v in views.items()],
                "advice_counts": advice_counts,
                "alerts": [{"key": a.get("key"), "rule": a.get("rule"), "level": a.get("level"),
                            "label": a.get("label")} for a in triggered],
                "ai_triggered": ai_triggered,
                "errors": errors, "history_sync_error": hist_err,
            })
            if errors:
                t.set_status("degraded")
            return payload


def _write(payload):
    tmp = VIEW_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, VIEW_PATH)


def load_view():
    try:
        with open(VIEW_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"views": {}, "updated_at": "", "count": 0}


if __name__ == "__main__":
    import sys, time as _t
    watchlist.add("600519", "贵州茅台")
    watchlist.add("300750", "宁德时代")
    watchlist.refresh(force=True)
    r = refresh_view(verbose=True)
    for k, v in r["views"].items():
        m = v["metrics"]
        print(f"{v['name']:<8} {v['price']:>8.2f} {v['pct']:+6.2f}% | {v['view']['stance']:<8} | {m['ma_align']} | {m['vol_price']} | {m['relative']}")
