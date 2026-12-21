#!/usr/bin/env python3
"""
盘面脉搏 —— 全市场资金与量能的准实时感知层

回答盯盘中心看不到的问题：钱是不是在进场？今天是放量还是缩量？
普涨还是指数虚涨？资金往哪个板块流？由此给出加减仓参考信号。

数据源（全部公开、免认证、盘中可用）：
  - 东方财富 ulist         两市涨跌家数 + 当日累计成交额
  - 东方财富 fflow kline   两市分钟级主力净流入（累计值，做差分得增量）
  - 东方财富 clist         行业板块主力净额排名
  - 新浪日K(technical)     近5日成交量基准，用于放量/缩量对比

四个核心指标 + 一个综合信号：
  量能温度  volume_temp   当日估算全天成交额 / 近5日均值
  增量资金  money_delta   近N分钟主力净流入差分（正=进场）
  市场宽度  breadth       上涨/(上涨+下跌) + 涨跌家数比
  资金流向  sector_flow   行业板块主力净额 Top / Bottom
  综合信号  signal        加仓 / 小幅加仓 / 观望 / 减仓 / 大幅减仓

口径局限（务必知悉）：
  主力净流入是东财按成交单大小划分的代理指标，非真实增量资金；
  机构拆单、对倒会失真。仅作方向感知与异动提示，不作精确资金流使用。
"""
import os
import json
import time
import threading
import urllib.request
from datetime import datetime

import trading_session
import technical
import runlog

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

CFG = RULES.get("market_pulse", {})
OUT_PATH = os.path.join(BASE, "market_pulse.json")
SNAPSHOT_PATH = os.path.join(BASE, ".market_pulse_snapshot.json")

INTERVAL = max(30, int(CFG.get("interval_seconds", 180)))
_build_lock = threading.Lock()
DELTA_WINDOW = int(CFG.get("delta_window_minutes", 5))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "https://quote.eastmoney.com/"}

# 东财 secid：沪市 1.000001，深市 0.399001
INDEX_SECODES = "1.000001,0.399001"


def _http_json(url, retries=3, timeout=12):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            last = e
            time.sleep(0.5 * (i + 1))
    raise last


def _num(v, default=0.0):
    try:
        if v in (None, "", "-"):
            return default
        return float(v)
    except (ValueError, TypeError):
        return default


# ---------- 数据获取 ----------

def fetch_breadth_amount():
    """两市涨跌家数 + 当日累计成交额。返回 dict。"""
    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=" + INDEX_SECODES +
           "&fields=f2,f3,f6,f12,f14,f104,f105,f106")
    d = _http_json(url)
    rows = (d.get("data") or {}).get("diff") or []
    up = down = flat = 0
    amount = 0.0
    idx = {}
    for r in rows:
        up += int(_num(r.get("f104")))
        down += int(_num(r.get("f105")))
        flat += int(_num(r.get("f106")))
        amount += _num(r.get("f6"))
        idx[r.get("f12", "")] = {"name": r.get("f14", ""), "price": _num(r.get("f2")),
                                  "pct": _num(r.get("f3")),
                                  "up": int(_num(r.get("f104"))),
                                  "down": int(_num(r.get("f105")))}
    return {"up": up, "down": down, "flat": flat, "amount": amount, "indices": idx}


def fetch_money_flow():
    """两市分钟级主力净流入（累计值序列）。返回 [(时间, 主力净额元), ...]。"""
    url = ("https://push2.eastmoney.com/api/qt/stock/fflow/kline/get?lmt=0&klt=1"
           "&secid=1.000001&secid2=0.399001&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56")
    d = _http_json(url)
    klines = (d.get("data") or {}).get("klines") or []
    out = []
    for k in klines:
        p = k.split(",")
        if len(p) >= 6:
            out.append({"time": p[0], "main": _num(p[1]), "small": _num(p[2]),
                        "mid": _num(p[3]), "big": _num(p[4]), "huge": _num(p[5])})
    return out


def fetch_sector_flow(top_n=5):
    """行业板块主力净额排名。返回 (top, bottom)。"""
    url = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=100&po=1&np=1"
           "&fltt=2&invt=2&fid=f62&fs=m:90+t:2&fields=f12,f14,f3,f62,f184")
    d = _http_json(url)
    rows = (d.get("data") or {}).get("diff") or []
    items = []
    for r in rows:
        items.append({"code": r.get("f12", ""), "name": r.get("f14", ""),
                      "pct": _num(r.get("f3")), "main": _num(r.get("f62")),
                      "main_ratio": _num(r.get("f184"))})
    items.sort(key=lambda x: x["main"], reverse=True)
    return items[:top_n], list(reversed(items[-top_n:]))


def fetch_volume_baseline():
    """量能基准：新浪日K成交量，当日累计 vs 近5日全天均值（同口径，单位：股）。"""
    try:
        import technical
        sh = technical.fetch_kline("sh000001")
        sz = technical.fetch_kline("sz399001")
        if not sh or not sz:
            return None, "日K为空"
        sh5 = [k["volume"] for k in sh[-6:-1]]
        sz5 = [k["volume"] for k in sz[-6:-1]]
        if len(sh5) < 3 or len(sz5) < 3:
            return None, "历史样本不足"
        avg5 = (sum(sh5) / len(sh5)) + (sum(sz5) / len(sz5))
        today_vol = sh[-1]["volume"] + sz[-1]["volume"]
        return {"avg5_volume": avg5, "today_volume": today_vol,
                "today_date": sh[-1]["day"], "source": "新浪日K成交量（两市合计）"}, None
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:40]}"


# ---------- 信号计算 ----------

def _load_snapshot():
    try:
        with open(SNAPSHOT_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_snapshot(snap):
    with open(SNAPSHOT_PATH, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)


def calc_signal(volume_temp, delta_yi, breadth_ratio, idx_pct, cfg):
    """把四个指标合成为加减仓信号。返回 dict。"""
    score = 0.0
    reasons = []

    # 量能：>1.15 放量加分，<0.85 缩量减分
    if volume_temp is not None:
        if volume_temp >= 1.15:
            score += 1; reasons.append(f"放量{volume_temp:.2f}倍")
        elif volume_temp <= 0.85:
            score -= 1; reasons.append(f"缩量{volume_temp:.2f}倍")
        else:
            reasons.append(f"量能持平{volume_temp:.2f}倍")

    # 增量资金：近N分钟主力净流入差分
    delta_th = cfg.get("delta_yi_threshold", 3.0)
    if delta_yi >= delta_th:
        score += 1; reasons.append(f"增量资金+{delta_yi:.1f}亿")
    elif delta_yi <= -delta_th:
        score -= 1; reasons.append(f"资金流出{delta_yi:.1f}亿")
    else:
        reasons.append(f"资金平稳{delta_yi:+.1f}亿")

    # 宽度：涨跌家数比
    breadth_ok = cfg.get("breadth_ratio_ok", 1.0)
    breadth_bad = cfg.get("breadth_ratio_bad", 0.6)
    if breadth_ratio >= breadth_ok:
        score += 1; reasons.append(f"普涨(涨跌比{breadth_ratio:.2f})")
    elif breadth_ratio <= breadth_bad:
        score -= 1; reasons.append(f"普跌(涨跌比{breadth_ratio:.2f})")
    else:
        reasons.append(f"分化(涨跌比{breadth_ratio:.2f})")

    # 指数与宽度背离：指数涨但跌多涨少 = 虚涨，扣分
    if idx_pct > 0.3 and breadth_ratio < 0.7:
        score -= 1; reasons.append("指数虚涨(赚指数不赚钱)")

    # 分档
    if score >= 2.5:
        signal, tone, action = "加仓", "red", "量价资金共振向上，可考虑加仓，注意分批与止损"
    elif score >= 1.5:
        signal, tone, action = "小幅加仓", "red", "增量资金与量能偏正面，可小幅加仓，等确认"
    elif score <= -2.5:
        signal, tone, action = "大幅减仓", "green", "缩量资金出逃且普跌，建议大幅减仓规避"
    elif score <= -1.5:
        score, signal, tone, action = score, "减仓", "green", "资金流出/缩量，注意减仓控制仓位"
    else:
        signal, tone, action = "观望", "blue", "信号混杂或平稳，维持现有仓位，不急于动手"

    return {"signal": signal, "tone": tone, "action": action,
            "score": round(score, 1), "reasons": reasons}


def build(verbose=False, trigger="auto"):
    """主入口：拉数据 → 算指标 → 合成信号 → 落盘。单飞锁避免定时/手动并发写。"""
    with _build_lock:
        with runlog.trace("pulse", "build", trigger=trigger,
                          input={"interval_seconds": INTERVAL, "delta_window_min": DELTA_WINDOW}) as t:
            r = _build(verbose=verbose)
            sig = r.get("signal") or {}
            t.set_output({
                "updated_at": r.get("updated_at"),
                "signal": sig.get("signal"), "score": sig.get("score"),
                "actionable": sig.get("actionable"), "reasons": sig.get("reasons"),
                "stale": r.get("stale"), "stale_reason": r.get("stale_reason", ""),
                "volume_temp": r.get("volume_temp"), "main_delta_yi": r.get("main_delta_yi"),
                "main_cum_yi": r.get("main_cum_yi"), "breadth_ratio": r.get("breadth_ratio"),
                "up": r.get("up"), "down": r.get("down"), "amount_yi": r.get("est_full_amount_yi"),
                "components": {k: (v or {}).get("status") for k, v in (r.get("components") or {}).items()},
                "component_errors": {k: (v or {}).get("error") for k, v in (r.get("components") or {}).items()
                                     if (v or {}).get("error")},
                "top_sectors": [x.get("name") for x in (r.get("sector_top") or [])[:3]],
            })
            if r.get("stale"):
                t.set_status("degraded")
            return r


def _build(verbose=False):
    now = datetime.now()
    now_text = now.strftime("%Y-%m-%d %H:%M:%S")
    trading_day, day_reason = trading_session.is_trading_day(now)
    in_session = trading_session.is_continuous(now)
    try:
        with open(OUT_PATH, encoding="utf-8") as f:
            previous = json.load(f)
    except Exception:
        previous = {}
    result = {
        "updated_at": now_text,
        "source": "东方财富公开接口 + 新浪日K（量能基准）",
        "stale": False,
        "components": {},
    }

    def mark(name, status, error="", asof=""):
        result["components"][name] = {"status": status, "updated_at": now_text,
                                      "asof": asof, "error": error}

    # 1. 宽度 + 成交额。接口失败时保留上一份可见快照，但明确标为延迟。
    try:
        breadth = fetch_breadth_amount()
        if not breadth.get("indices"):
            raise RuntimeError("接口未返回指数数据")
        mark("breadth", "fresh", asof=now_text)
    except Exception as e:
        old_indices = previous.get("indices") or {}
        breadth = {"up": previous.get("up"), "down": previous.get("down"),
                   "flat": previous.get("flat"), "amount": previous.get("amount"),
                   "indices": old_indices}
        mark("breadth", "stale" if old_indices else "missing", str(e)[:100],
             previous.get("updated_at", ""))
        if verbose:
            print(f"  [盘面脉搏] 宽度/成交额失败: {type(e).__name__} {e}")
    result.update({"up": breadth.get("up"), "down": breadth.get("down"),
                   "flat": breadth.get("flat"), "amount": breadth.get("amount"),
                   "indices": breadth.get("indices") or {}})

    # 2. 主力净流入：当前累计 + 近N分钟差分
    try:
        flow = fetch_money_flow()
        if not flow:
            raise RuntimeError("接口未返回资金流序列")
        latest = flow[-1]
        result["main_cum_yi"] = round(latest["main"] / 1e8, 2)
        result["main_big_yi"] = round(latest["big"] / 1e8, 2)
        result["main_huge_yi"] = round(latest["huge"] / 1e8, 2)
        idx = max(0, len(flow) - 1 - DELTA_WINDOW)
        prev = flow[idx]
        enough_window = len(flow) > DELTA_WINDOW
        result["main_delta_yi"] = (round((latest["main"] - prev["main"]) / 1e8, 2)
                                   if enough_window else None)
        result["flow_time"] = latest["time"]
        result["flow_points"] = len(flow)
        flow_is_today = str(latest.get("time") or "")[:10] == now.strftime("%Y-%m-%d")
        try:
            flow_dt = datetime.strptime(str(latest.get("time") or "")[:16], "%Y-%m-%d %H:%M")
            flow_age = max(0, int((now - flow_dt).total_seconds()))
        except ValueError:
            flow_age = None
        flow_recent = flow_age is not None and flow_age <= max(DELTA_WINDOW * 60 + INTERVAL * 2, 600)
        result["flow_age_seconds"] = flow_age
        flow_status = "fresh" if enough_window and flow_is_today and flow_recent else (
            "stale" if not flow_is_today or not flow_recent else "partial")
        flow_error = "" if flow_status == "fresh" else (
            "资金流序列日期不是今天" if not flow_is_today else (
                "资金流更新时间落后" if not flow_recent else "分钟序列不足以计算完整差分窗口"))
        mark("money_flow", flow_status, flow_error, latest["time"])
    except Exception as e:
        for field in ("main_cum_yi", "main_big_yi", "main_huge_yi", "main_delta_yi",
                      "flow_time", "flow_points"):
            result[field] = previous.get(field)
        mark("money_flow", "stale" if previous.get("flow_time") else "missing",
             str(e)[:100], previous.get("flow_time", ""))
        if verbose:
            print(f"  [盘面脉搏] 主力资金失败: {type(e).__name__} {e}")

    # 3. 板块资金流向
    try:
        top, bottom = fetch_sector_flow(int(CFG.get("sector_top_n", 5)))
        result["sector_top"] = top
        result["sector_bottom"] = bottom
        mark("sector_flow", "fresh", asof=now_text)
    except Exception as e:
        result["sector_top"] = previous.get("sector_top") or []
        result["sector_bottom"] = previous.get("sector_bottom") or []
        mark("sector_flow", "stale" if result["sector_top"] or result["sector_bottom"] else "missing",
             str(e)[:100], previous.get("updated_at", ""))
        if verbose:
            print(f"  [盘面脉搏] 板块资金流失败: {type(e).__name__} {e}")

    # 4. 量能温度：当日成交量 vs 近5日全天均值（新浪日K，同口径）
    #    盘中当日K线只是"截至当前"的量，需按交易时段进度折算全天再比，避免早盘天然偏小。
    try:
        baseline, err = fetch_volume_baseline()
    except Exception as e:
        baseline, err = None, f"{type(e).__name__}: {str(e)[:60]}"
    elapsed = technical._session_elapsed_minutes(now)
    baseline_is_today = bool(baseline and baseline.get("today_date") == now.strftime("%Y-%m-%d"))
    if baseline and baseline.get("avg5_volume") and baseline_is_today:
        today_vol = baseline["today_volume"]
        if elapsed >= 15 and elapsed < 240:
            today_vol = today_vol * 240.0 / elapsed  # 盘中折算全天
        result["volume_temp"] = round(today_vol / baseline["avg5_volume"], 2) if baseline["avg5_volume"] else None
        result["volume_basis"] = f"当日{('折算' if 15 <= elapsed < 240 else '')}成交量 / 近5日均值"
        mark("volume", "fresh", asof=baseline.get("today_date", ""))
    else:
        result["volume_temp"] = previous.get("volume_temp")
        result["volume_basis"] = previous.get("volume_basis", "")
        old_status = "stale" if previous.get("volume_temp") is not None else "missing"
        volume_error = err or ("量能日K日期不是今天" if baseline else "量能基准不可用")
        mark("volume", old_status, volume_error, previous.get("updated_at", ""))
        if verbose:
            print(f"  [盘面脉搏] 量能基准失败: {err}")
    result["est_full_amount_yi"] = (round(result["amount"] / 1e8, 0)
                                    if result.get("amount") is not None else None)

    # 5. 宽度比
    up, down = result.get("up"), result.get("down")
    result["breadth_ratio"] = round(up / max(down, 1), 2) if up is not None and down is not None else None
    sh_pct = (result["indices"].get("000001") or {}).get("pct")
    result["sh_pct"] = sh_pct

    # 6. 只有三个核心指标均来自本轮有效数据，且处于连续竞价时段才给盘中信号。
    critical = ("breadth", "money_flow", "volume")
    ready = all(result["components"].get(k, {}).get("status") == "fresh" for k in critical)
    if in_session and ready and result.get("volume_temp") is not None \
            and result.get("main_delta_yi") is not None and result.get("breadth_ratio") is not None \
            and sh_pct is not None:
        result["signal"] = calc_signal(result["volume_temp"], result["main_delta_yi"],
                                       result["breadth_ratio"], sh_pct, CFG)
        result["signal"]["actionable"] = True
    else:
        reasons = [f"{k}数据{result['components'].get(k, {}).get('status', 'missing')}"
                   for k in critical if result["components"].get(k, {}).get("status") != "fresh"]
        if not in_session:
            label = "收盘快照"
            action = "仅展示最近交易时段数据，非盘中加减仓信号"
            reasons.insert(0, day_reason or "当前不在A股连续竞价时段")
        else:
            label = "数据不完整"
            action = "关键数据未齐，暂停仓位方向判断"
        result["signal"] = {"signal": label, "tone": "blue", "action": action,
                            "score": None, "reasons": reasons, "actionable": False}
    result["stale"] = not in_session or not ready
    if result["stale"]:
        result["stale_reason"] = day_reason or ("关键数据源延迟或缺失" if not ready else "非连续竞价时段")

    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_PATH)

    # 存档当日信号，供日频回看（pulse_history.load_or_build() 合并展示）
    try:
        import pulse_history
        pulse_history.record_signal(result)
    except Exception:
        pass

    if verbose:
        s = result["signal"]
        print(f"  [盘面脉搏] {s['signal']}({s.get('score')}) 量能{result.get('volume_temp')} "
              f"增量{result.get('main_delta_yi')}亿 涨跌比{result.get('breadth_ratio')} "
              f"上涨{result.get('up')}/下跌{result.get('down')}")
    return result


def start_scheduler():
    """后台线程：仅在A股连续竞价时段每 INTERVAL 秒刷新；非交易时段休眠到下一时段。

    15:00 收盘分钟仍属连续竞价窗口，会再跑一次拿到收盘快照，之后进入休眠。
    """
    def loop():
        print(f"[盘面脉搏] 线程启动，交易时段每 {INTERVAL} 秒刷新")
        runlog.log_event("pulse", "scheduler", event="startup", trigger="startup",
                         input={"interval_seconds": INTERVAL, "window": "连续竞价"})
        sleeping = False
        while True:
            try:
                now = datetime.now()
                if trading_session.is_continuous(now):
                    if sleeping:
                        sleeping = False
                        runlog.log_event("pulse", "scheduler", event="wake", trigger="scheduler",
                                         detail="进入连续竞价时段")
                    started = time.time()
                    try:
                        build(verbose=True, trigger="scheduler")
                    except Exception as e:
                        print(f"[盘面脉搏] 刷新失败: {type(e).__name__} {e}")
                        runlog.log_exception("pulse", "scheduler_round", e, trigger="scheduler")
                    time.sleep(max(1, INTERVAL - (time.time() - started)))
                else:
                    target = trading_session.next_session_open(now)
                    if not sleeping:
                        sleeping = True
                        runlog.log_event("pulse", "scheduler", event="sleep", status="skipped",
                                         trigger="scheduler", detail=f"非连续竞价时段，休眠至 {target:%Y-%m-%d %H:%M}")
                    wait = max(1.0, (target - datetime.now()).total_seconds())
                    time.sleep(min(wait, 30))
            except Exception as e:
                print(f"[盘面脉搏] 调度异常: {type(e).__name__} {e}")
                runlog.log_exception("pulse", "scheduler", e, trigger="scheduler")
                time.sleep(30)
    t = threading.Thread(target=loop, daemon=True, name="pulse-loop")
    t.start()
    return t


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="盘面脉搏")
    ap.add_argument("--loop", action="store_true", help="独立启动定时刷新")
    args = ap.parse_args()
    if args.loop:
        import runtime
        if runtime.server_running():
            print("检测到 server.py 正在运行，已禁用独立循环（盘面脉搏由服务端调度统一执行）")
            raise SystemExit(1)
        start_scheduler()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("已停止")
    else:
        r = build(verbose=True)
        print(json.dumps({k: v for k, v in r.items() if k not in ("sector_top", "sector_bottom", "indices")},
                         ensure_ascii=False, indent=2))
