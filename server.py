#!/usr/bin/env python3
"""
交易消息工作台 - 本地 Web 服务

启动：python3 server.py
访问：http://localhost:8899

功能：
  - 消息线程：每 5 分钟抓取一次消息（公共函数 fetch_news.get_news，单飞+TTL）
  - 报价线程：交易时段每 60 秒拉一次行情落盘 quotes.json，并同步触发研判
  - 研判：报价落盘后刷新异动 + PA 研判落盘 technical_view.json
  - 后台盯盘线程：按 checkpoint 定时巡检，异动时追查消息+打分+发邮件
  - /api/refresh       手动刷新：重新抓取+算分，记录 mode=手动
  - /api/data          返回最新数据（含刷新提示）
  - /api/quotes        返回 30 秒级报价（前端局部更新价格用）
  - 个股盯盘线程：A股自选股每 5 分钟同步刷新报价与技术面研判（PA + 均线/量价/相对强弱）
  - 个股预警：每轮研判后评估失效/关键位/触发/目标/异动/量价/均线/相对强弱，触发发邮件
  - 板块排序采集线程：交易日固定时点（sector_schedule.json，默认 11:00/14:30）只采集统一快照；排序与催化研判由 WorkBuddy 自动化完成
  - 盘前简报线程：交易日 08:30 推送（校验简报数据日为上一交易日）
  - /api/sector/schedule  板块排序调度配置读写
  - /api/sector/snapshot/collect  手动采集一轮统一快照
  - /api/watchlist     自选股清单 + 研判 + 报价
  - /api/watchlist/add /api/watchlist/remove  增删自选股
  - /api/monitor/inspect  手动触发一次巡检
  - /api/monitor/log   返回盯盘日志（审计用）
  - /api/monitor/mail/config  返回邮件配置状态 + 发测试邮件
  - /                  工作台页面

消息抓取仍可每次刷新时执行；评分每12小时记一个历史点。
"""
import os
import sys
import json
import time
import atexit
import threading
from datetime import datetime, timedelta

from flask import Flask, jsonify, send_from_directory, request, g

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import runtime
import runlog

app = Flask(__name__, static_folder=None)

# 可选鉴权：仅当设置 WBN_TOKEN 环境变量时对 /api/* 生效；本地默认不设，行为不变。
# 公网部署务必设置，否则任何人都可触发刷新、巡检、发测试邮件。
WBN_TOKEN = os.environ.get("WBN_TOKEN", "").strip()
RUNLOG_API_ALL = os.environ.get("RUNLOG_API_ALL", "").strip() == "1"


def _is_local_host():
    """本机直连（Host 为 localhost/127.0.0.1）放行；隧道转发带的是公网域名，仍需令牌。"""
    host = (request.host or "").split(":")[0].strip().lower()
    return host in ("127.0.0.1", "localhost", "::1", "[::1]")


@app.before_request
def _auth_guard():
    if not WBN_TOKEN or not request.path.startswith("/api/"):
        return None
    if _is_local_host():
        return None
    # 支持 Header: X-WBN-Token / Authorization: Bearer xxx / query ?token=xxx
    supplied = (request.headers.get("X-WBN-Token")
                or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
                or request.args.get("token", ""))
    if supplied != WBN_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized", "need_token": True}), 401
    return None


@app.before_request
def _runlog_before():
    if request.path.startswith("/api/"):
        g._rl_t0 = time.time()
    return None


@app.after_request
def _runlog_after(response):
    """接口运行日志：所有非 GET（手动触发/配置变更）必记；GET 仅在失败或慢请求时记录。

    正常的高频轮询 GET（quotes/watchlist/pulse 等）不落运行日志，避免淹没复盘时间线。
    """
    if not request.path.startswith("/api/"):
        return response
    t0 = g.get("_rl_t0")
    dur = int((time.time() - t0) * 1000) if t0 else None
    status = response.status_code
    method = request.method
    if method == "GET" and status < 400 and (dur or 0) < 800 and not RUNLOG_API_ALL:
        return response
    try:
        inp = {}
        q = {k: v for k, v in request.args.items() if k not in ("token", "t", "sharecode")}
        if q:
            inp["query"] = q
        body = request.get_json(silent=True)
        if isinstance(body, dict) and body:
            inp["body"] = body
        out = {}
        try:
            if response.is_json and (response.content_length or 0) < 65536:
                data = response.get_json(silent=True)
                if isinstance(data, dict):
                    for k in ("ok", "error", "message", "skipped", "busy", "reason",
                              "updated_at", "count", "snapshot_id", "aligned"):
                        if k in data:
                            out[k] = data.get(k)
                    if isinstance(data.get("alerts"), list):
                        out["alerts"] = len(data["alerts"])
        except Exception:
            pass
        runlog.log_event(
            "api", f"{method} {request.path}", event="api",
            status="ok" if status < 400 else "error", trigger="api",
            input=inp or None, output=out or None, duration_ms=dur,
            error=(str(out.get("error") or "")[:200] if status >= 400 else ""),
            http_status=status,
        )
    except Exception:
        pass
    return response

# ---------- 配置 ----------
CONFIG = {
    "host": "0.0.0.0",
    "port": int(os.environ.get("PORT", 8899)),  # 支持云平台注入的 PORT（默认8899）
    "news_interval_seconds": int(os.environ.get("NEWS_INTERVAL", 300)),  # 消息抓取间隔（5 分钟）
    "monitor_enabled": True,      # 盘中盯盘助手开关
}
_manual_refresh_lock = threading.Lock()


# ---------- 核心操作 ----------

def do_fetch_and_score(mode="自动"):
    """手动刷新：抓消息 + 算评分 + 重建资金流。返回 news 数据。"""
    with _manual_refresh_lock:
        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 开始刷新（{mode}）")
        with runlog.trace("news", "refresh_and_score", trigger="manual",
                          input={"mode": mode}) as t:
            # 1. 抓消息并在同一把锁内算评分（公共入口，避免与 5 分钟消息线程互相覆盖）
            import fetch_news
            fetch_news.get_news(force=True, verbose=True, do_score=True,
                                refresh_mode=mode, trigger="manual")
            # 2. 更新板块资金流看板（31 个申万一级行业 + 位置/趋势）
            ff_err = ""
            try:
                import fund_flow
                fund_flow.build(trigger="manual")
            except Exception as e:
                ff_err = f"{type(e).__name__}: {e}"
                print(f"  [资金流] 更新失败: {type(e).__name__} {e}")
                runlog.log_exception("fund_flow", "build", e, trigger="manual")
            with open(os.path.join(BASE, "news.json"), "r", encoding="utf-8") as f:
                data = json.load(f)
            lines = (data.get("liquidity") or {}).get("lines") or {}
            t.set_output({
                "updated_at": data.get("updated_at"), "scanned": data.get("scanned"),
                "kept": data.get("kept"), "refresh_mode": mode,
                "liquidity_scores": {k: (lines.get(k) or {}).get("score")
                                     for k in ("GA", "A股", "SOX", "BTC")},
                "fund_flow_error": ff_err,
            })
            return data


def background_news_scheduler():
    """后台线程：每 5 分钟调用公共消息入口抓一次消息并落盘。

    评分不再自动重算（仅手动刷新 /api/refresh 触发）；其他模块需要消息直接调
    fetch_news.get_news()，复用同一份快照，不再各自打上游。"""
    interval = max(60, CONFIG["news_interval_seconds"])
    runlog.log_event("news", "scheduler", event="startup", trigger="startup",
                     input={"interval_seconds": interval, "entry": "fetch_news.get_news"})
    while True:
        started = time.time()
        try:
            import fetch_news
            fetch_news.get_news(force=True, verbose=False, write=True, trigger="scheduler")
        except Exception as e:
            print(f"[消息定时] 抓取失败: {type(e).__name__} {e}")
            runlog.log_exception("news", "scheduler_round", e, trigger="scheduler")
        time.sleep(max(1, interval - (time.time() - started)))


def background_sector_scheduler():
    """后台线程：交易日固定时点只采集统一输入快照，不调用 DeepSeek。

    - 时点从 sector_schedule.json 热读取（默认 11:00 / 14:30，仅连续竞价时段）
    - 排序与催化研判交由 WorkBuddy 自动化，读对齐快照+board_metrics 后落 sector_llm.json
    - 容差/补跑：到点后 catch_up_min 分钟内仍可补跑；只补最近一个到期时点
    - 去重持久化到 sector_schedule_state.json，进程重启不会重复采集
    """
    try:
        import sector_schedule
        _scfg = sector_schedule.load()
        runlog.log_event("sector", "scheduler", event="startup", trigger="startup",
                         input={"enabled": bool(_scfg.get("enabled")), "times": _scfg.get("times"),
                                "catch_up_min": _scfg.get("catch_up_min"),
                                "check_interval_seconds": 5})
    except Exception:
        pass
    while True:
        try:
            import sector_schedule
            cfg = sector_schedule.load()
            now = datetime.now()
            if not cfg.get("enabled") or not sector_schedule.is_trading_day(now):
                time.sleep(5)
                continue
            today = now.strftime("%Y-%m-%d")
            state = sector_schedule.load_state(today)
            slot, skipped = sector_schedule.due_slot(cfg, state, now)
            for old in skipped:
                detail = f"超过补跑窗口{cfg['catch_up_min']}分钟"
                sector_schedule.mark_fired(today, old, status="missed", detail=detail)
                runlog.log_event("sector", "scheduler", event="missed", status="missed",
                                 trigger="scheduler", scheduled_for=f"{today} {old}",
                                 input={"slot": old}, detail=detail)
            if slot:
                print(f"[板块采集] 到点 {slot}（容差内），开始采集统一输入快照")
                runlog.log_event("sector", "scheduler", event="fire", trigger="scheduler",
                                 scheduled_for=f"{today} {slot}", input={"slot": slot},
                                 detail="到点触发统一快照采集（排序交 WorkBuddy）")
                try:
                    import sector_snapshot
                    col = sector_snapshot.collect(cfg=cfg, verbose=False, trigger="scheduler")
                    if col.get("busy"):
                        print(f"[板块采集] {slot} 上一轮仍在执行，稍后重试")
                        runlog.log_event("sector", "slot_result", event="skip", status="busy",
                                         trigger="scheduler", scheduled_for=f"{today} {slot}",
                                         input={"slot": slot}, detail="上一轮仍在执行，稍后重试")
                    else:
                        status = "完成" if col.get("aligned") else "降级"
                        detail = str(col.get("error") or col.get("snapshot_id") or "")[:160]
                        sector_schedule.mark_fired(today, slot, status=status, detail=detail)
                        print(f"[板块采集] {slot} {status}: {detail[:120]}")
                        runlog.log_event("sector", "slot_result", event="run",
                                         status="ok" if col.get("aligned") else "degraded",
                                         trigger="scheduler", scheduled_for=f"{today} {slot}",
                                         input={"slot": slot},
                                         output={"ok": bool(col.get("ok")),
                                                 "aligned": bool(col.get("aligned")),
                                                 "snapshot_id": col.get("snapshot_id"),
                                                 "degraded": col.get("degraded"),
                                                 "error": col.get("error")},
                                         detail=detail)
                except Exception as e:
                    sector_schedule.mark_fired(today, slot, status="error",
                                               detail=f"{type(e).__name__}: {e}"[:160])
                    print(f"[板块采集] 采集失败: {type(e).__name__} {e}")
                    runlog.log_exception("sector", "slot_run", e, trigger="scheduler",
                                         input={"slot": slot, "scheduled_for": f"{today} {slot}"})
        except Exception as e:
            print(f"[板块排序] 调度检查失败: {type(e).__name__} {e}")
            runlog.log_exception("sector", "scheduler", e, trigger="scheduler")
        time.sleep(5)


# ---------- 路由 ----------

def background_postclose_scheduler():
    """后台线程：交易日收盘后定稿资金流（15:10，配置 fund_flow.postclose）。
    用最终快照写正确交易日并检查历史覆盖缺口（缺口自动拉起后台回填），
    为次日 08:30 盘前简报的 data_date/is_final 校验兜底；17:00 盘后 SOP 走同一入口。"""
    while True:
        try:
            import fund_flow
            r = fund_flow.postclose_if_due(trigger="scheduler")
            if not (r or {}).get("skipped"):
                print(f"[资金流] 盘后定稿完成 data_date={r.get('data_date')} "
                      f"is_final={r.get('is_final')} 缺口={r.get('missing_dates')}")
        except Exception as e:
            print(f"[资金流] 盘后定稿失败: {type(e).__name__} {e}")
            runlog.log_exception("fund_flow", "postclose_scheduler", e, trigger="scheduler")
        time.sleep(60)


@app.route("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.route("/vendor/<path:name>")
def vendor(name):
    """本地化的前端库（lightweight-charts），不依赖外网 CDN。"""
    return send_from_directory(os.path.join(BASE, "vendor"), name)


@app.route("/api/kline")
def api_kline():
    """K 线（卡片点击弹窗用）。?key=sh688018&period=15m&limit=180"""
    key = (request.args.get("key") or "").strip()
    if not key:
        return jsonify({"ok": False, "error": "缺少 key"}), 400
    try:
        import kline
        r = kline.bars(key, request.args.get("period", "15m"), request.args.get("limit", 180))
        return jsonify(r) if r.get("ok") else (jsonify(r), 400)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/data")
def api_data():
    try:
        with open(os.path.join(BASE, "news.json"), "r", encoding="utf-8") as f:
            return jsonify(json.load(f))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    try:
        data = do_fetch_and_score(mode="手动")
        return jsonify({"ok": True, "refresh_info": data.get("refresh_info"),
                        "updated_at": data.get("updated_at"),
                        "scanned": data.get("scanned"), "kept": data.get("kept")})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


# ---------- 盘中盯盘 API ----------

@app.route("/api/market/pulse")
def api_market_pulse():
    """盘面脉搏：全市场资金/量能/宽度准实时快照（前端 60 秒轮询）"""
    try:
        with open(os.path.join(BASE, "market_pulse.json"), "r", encoding="utf-8") as f:
            return jsonify(json.load(f))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 503


@app.route("/api/market/pulse/refresh", methods=["POST"])
def api_market_pulse_refresh():
    """手动刷新盘面脉搏"""
    try:
        import market_pulse
        d = market_pulse.build(verbose=True, trigger="api")
        return jsonify({"ok": True, "updated_at": d.get("updated_at"),
                        "signal": d.get("signal", {}).get("signal")})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/market/pulse/history")
def api_market_pulse_history():
    """盘面脉搏日频回看（读 data-infra 的 sqlite，不重复拉网络）"""
    try:
        import pulse_history
        d = pulse_history.load_or_build()
        return jsonify({"ok": True, **d})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/fundflow")
def api_fundflow():
    try:
        with open(os.path.join(BASE, "fund_flow.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        # 附带最近一次 AI 排序研判（必须与 fund_flow 同数据日才生效，避免昨日排序贴到今日资金流）
        try:
            with open(os.path.join(BASE, "sector_llm.json"), "r", encoding="utf-8") as f:
                llm = json.load(f)
            if llm.get("rankings") and str(llm.get("data_date") or "") == str(data.get("data_date") or ""):
                data["llm"] = llm
        except Exception:
            pass
        # 附带板块/个股评分增强（图1 板块评分 + 图2 板内龙头），仅同数据日生效
        try:
            import board_metrics
            board = board_metrics.build_all()
            if str(board.get("data_date") or "") == str(data.get("data_date") or ""):
                data["board"] = {
                    "sectors": board.get("sectors") or {},
                    "leaders": board.get("leaders") or {},
                    "updated_at": board.get("updated_at"),
                }
        except Exception:
            pass
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/sector/llm/refresh", methods=["POST"])
def api_sector_llm_refresh():
    """手动触发：只采一轮对齐快照；排序与催化研判由 WorkBuddy 自动化 11:02/14:32 完成。"""
    try:
        import sector_snapshot
        col = sector_snapshot.collect(trigger="api")
        return jsonify({"ok": bool(col.get("ok")), "aligned": bool(col.get("aligned")),
                        "snapshot_id": col.get("snapshot_id"),
                        "note": "排序与催化研判由 WorkBuddy 自动化产出（11:02/14:32），本次仅采集快照"})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/sector/snapshot/collect", methods=["POST"])
def api_sector_snapshot_collect():
    """手动采集一轮统一输入快照（不触发 AI 研判），供审计/调试。"""
    try:
        import sector_snapshot
        return jsonify(sector_snapshot.collect(trigger="api"))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/sector/schedule", methods=["GET", "POST"])
def api_sector_schedule():
    """读取/更新板块排序调度配置（固定时点、对齐阈值、降级策略等）。"""
    try:
        import sector_schedule
        if request.method == "POST":
            d = request.get_json(silent=True) or {}
            cfg = sector_schedule.save(d)
            runlog.log_event("sector", "schedule_update", event="event", trigger="api",
                             input=d, output={"config": cfg})
        else:
            cfg = sector_schedule.load()
        return jsonify({"ok": True, "config": cfg,
                        "is_trading_day": sector_schedule.is_trading_day(),
                        "next_slots": sector_schedule.next_slots()})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/sector/track")
def api_sector_track():
    """AI 排序快照的 T+N 回填命中率统计（读 data-infra）。slot: am（默认）/pm/all。"""
    try:
        import llm_sector
        days = int(request.args.get("days") or 60)
        slot = (request.args.get("slot") or "am").lower()
        res = llm_sector.track_summary(days=days, slot=slot)
        for key, fn in (("noon_news", "sector_noon_news.json"),
                        ("close_check", "sector_close_check.json")):
            try:
                with open(os.path.join(BASE, fn), "r", encoding="utf-8") as f:
                    res[key] = json.load(f)
            except Exception:
                res[key] = None
        return jsonify(res)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/short-term")
def api_short_term():
    """短线情绪候选（只读 data-infra 快照与板块观察结果；生成时自动落库候选快照）。"""
    try:
        import short_term
        return jsonify(short_term.build(force=request.args.get("refresh") == "1"))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/short-term/track")
def api_short_term_track():
    """短线候选历史快照的 T+N 回填与命中率统计（读 data-infra 情绪库）。"""
    try:
        import short_term
        days = int(request.args.get("days") or 60)
        return jsonify(short_term.track_summary(days=days))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/stock-screen")
def api_stock_screen():
    """个股筛选：情绪 gate → 主线题材/行业 → 板内载体（3~5 只 + 关键位）。mode=concept(默认)/industry。"""
    try:
        import stock_screen
        return jsonify(stock_screen.build(
            force=request.args.get("refresh") == "1",
            mode=request.args.get("mode") or "concept",
            day=request.args.get("day") or None,
        ))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/quotes")
def api_quotes():
    """高频报价（交易时段 60 秒一刷）。前端用它做局部价格更新，不重建卡片。"""
    try:
        import quotes
        p = quotes.load()
        if not p:
            return jsonify({"ok": False, "error": "暂无报价"}), 503
        p["age_seconds"] = quotes.age_seconds(p)
        return jsonify(p)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/fundflow/refresh", methods=["POST"])
def api_fundflow_refresh():
    try:
        import fund_flow
        data = fund_flow.build(force=True, trigger="api")  # 手动刷新穿透缓存，真正重拉
        return jsonify({"ok": True, "updated_at": data["updated_at"],
                        "count": len(data["sectors"])})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/fundflow/premarket/push", methods=["POST"])
def api_premarket_push():
    """手动推送盘前简报。body: {force: bool, channel: wecom|mail|both}"""
    try:
        import premarket_push
        d = request.get_json(silent=True) or {}
        r = premarket_push.push(force=bool(d.get("force", True)),
                                channel=d.get("channel") or None,
                                allow_stale=bool(d.get("allow_stale", False)),
                                trigger="api")
        code = 200 if r.get("ok") else (409 if r.get("skipped") else 500)
        return jsonify(r), code
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/fundflow/premarket/config")
def api_premarket_config():
    """盘前简报配置（公开部分，不含凭据）"""
    try:
        import premarket_push
        cfg = premarket_push.FF_CFG.get("premarket", {})
        state = premarket_push._load_state()
        return jsonify({"ok": True, "config": cfg,
                        "last_push_date": state.get("last_push_date"),
                        "last_push_at": state.get("last_push_at")})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/monitor/tech")
def api_monitor_tech():
    """ICT+PA 技术研判（带观点的盯盘分析）+ 邮件订阅状态"""
    try:
        import subs, quotes
        with open(os.path.join(BASE, "technical_view.json"), "r", encoding="utf-8") as f:
            d = json.load(f)
        d["subs"] = subs.load()
        q = quotes.load() or {}
        counts = q.get("quote_quality") or {"total": len(q.get("a") or {}), "fresh": 0,
                                              "delayed": 0, "missing": 0}
        d["quote_quality"] = {"stale": bool(q.get("stale", not bool(q.get("a")))),
                               "updated_at": q.get("data_time") or q.get("updated_at", ""),
                               "age_seconds": quotes.age_seconds(q),
                               **counts,
                               "reason": q.get("a_reason", "") if q.get("a_stale") else ""}
        d["quote_states"] = {key: {field: item.get(field) for field in
                                   ("quote_stale", "quote_status", "asof", "age_seconds", "stale_reason")}
                              for key, item in (q.get("a") or {}).items()}
        return jsonify(d)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/monitor/log")
def api_monitor_log():
    try:
        import monitor
        return jsonify({"ok": True, "log": monitor.load_log()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/monitor/inspect", methods=["POST"])
def api_monitor_inspect():
    """手动触发一次巡检（发邮件按配置决定）"""
    try:
        import monitor
        # 手动巡检只看不发邮件（避免调试/手动触发时打扰用户）；仅自动巡检发邮件
        r = monitor.inspect(trigger="手动巡检", send_mail=False, verbose=True)
        return jsonify({"ok": True, **{k: v for k, v in r.items() if k != "report"}})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


# ---------- 个股盯盘 API ----------

@app.route("/api/watchlist")
def api_watchlist_get():
    """自选股清单 + 技术面研判 + 报价（一次返回，前端单请求）+ 邮件订阅状态"""
    try:
        import watchlist, watchlist_view, subs, cost_store, ai_advice, position_advice
        wl = watchlist.load()
        cn_stocks = watchlist.cn_stocks()
        view = watchlist_view.load_view()
        quotes = watchlist.load_quotes() or {}
        views = {k: v for k, v in (view.get("views", {}) or {}).items()
                 if watchlist.is_cn_key(k)}
        live_quotes = quotes.get("quotes", {}) or {}
        try:
            analysis_age = max(0, int((datetime.now() - datetime.strptime(
                view.get("updated_at", ""), "%Y-%m-%d %H:%M:%S")).total_seconds()))
        except (TypeError, ValueError):
            analysis_age = None
        analysis_stale = analysis_age is None or analysis_age > 600
        for key, item in views.items():
            live = live_quotes.get(key) or {}
            quote_stale = not live or bool(live.get("quote_stale"))
            stale = quote_stale or analysis_stale
            item["quote_stale"] = quote_stale
            item["analysis_stale"] = analysis_stale
            item["analysis_age_seconds"] = analysis_age
            item["quote_status"] = live.get("quote_status") or ("行情缺失" if not live else "延迟")
            item["quote_age_seconds"] = live.get("age_seconds")
            item["quote_source"] = live.get("quote_source", item.get("quote_source", ""))
            item["asof"] = live.get("asof", item.get("asof", ""))
            if stale:
                gate = dict(item.get("decision_gate") or {})
                gate["actionable"] = False
                gate["status"] = "数据延迟"
                gate["quality"] = "低"
                reason = item["quote_status"] if quote_stale else "研判结果超过10分钟"
                gate["reasons"] = list(dict.fromkeys((gate.get("reasons") or []) + [reason]))
                item["decision_gate"] = gate
                advice = dict(item.get("advice") or {})
                advice.update({"action": "observe", "label": position_advice.ACTION_LABEL["observe"],
                               "headline": "行情已延迟或缺失，暂缓动作判断；等待新报价后再评估",
                               "risk": "此状态不代表继续持有或立即卖出，请先核对最新行情与持仓风险",
                               "decision_gate": gate})
                item["advice"] = advice
            # 统一数据契约：asof / quality / source 三字段
            item["data_contract"] = {
                "asof": item.get("asof", ""),
                "quality": (item.get("decision_gate") or {}).get("quality", "未知"),
                "source": item.get("quote_source", ""),
            }
        return jsonify({
            "ok": True,
            "stocks": cn_stocks,
            "views": views,
            "updated_at": view.get("updated_at", ""),
            "analysis_stale": analysis_stale,
            "analysis_age_seconds": analysis_age,
            "market_pct": view.get("market_pct", 0),
            "quote_time": quotes.get("updated_at", ""),
            "quote_stale": quotes.get("stale", False),
            "quote_quality": quotes.get("quote_quality", {}),
            "subs": subs.load(),
            "costs": cost_store.load(),
            "capital": cost_store.load_capital(),
            "ai_enabled": bool(ai_advice.load_config().get("enabled", True)),
            "ai": {k: v for k, v in ((ai_advice.load_cache().get("items") or {}).items())
                   if ai_advice.get(k)},
        })
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/cost", methods=["POST"])
def api_watchlist_cost():
    """设置/清除持仓记录。body: {key, cost, shares?, side?}（cost 为空则清除）"""
    try:
        import cost_store
        d = request.get_json(silent=True) or {}
        ok, msg = cost_store.set_cost(d.get("key"), d.get("cost"), d.get("side"), d.get("shares"))
        return jsonify({"ok": ok, "message": msg, "key": d.get("key"),
                        "cost": cost_store.load().get(str(d.get("key") or ""))})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/portfolio/capital", methods=["POST"])
def api_portfolio_capital():
    """设置总资金。body: {total_capital}（<=0 清除）"""
    try:
        import cost_store
        d = request.get_json(silent=True) or {}
        ok, msg = cost_store.set_capital(d.get("total_capital"))
        return jsonify({"ok": ok, "message": msg, "total_capital": cost_store.load_capital()})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/llm/deep-analysis")
def api_llm_deep_analysis():
    """大模型盯盘：读取独立深度研判信号快照（只读）。"""
    try:
        from llm_monitor import store
        return jsonify(store.load_all())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/llm/external-context")
def api_llm_external_context():
    """外部信息缓存（连接器取数）：盯盘与板块观察复用，只读。?key=&sector= 可选过滤。"""
    try:
        from llm_monitor import external_context as ec
        return jsonify(ec.get_external_context(key=request.args.get("key", ""),
                                               sector=request.args.get("sector", "")))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/llm/context-status")
def api_llm_context_status():
    """外部信息缓存清单与过期状态（只读）。"""
    try:
        from llm_monitor import external_context as ec
        return jsonify(ec.context_status())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/ai/status")
def api_ai_status():
    try:
        import ai_advice
        return jsonify(ai_advice.status())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/ai/config", methods=["POST"])
def api_ai_config():
    """开关 AI 操作建议。body: {enabled: bool}"""
    try:
        import ai_advice
        d = request.get_json(silent=True) or {}
        return jsonify(ai_advice.set_enabled(bool(d.get("enabled"))))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/ai/refresh", methods=["POST"])
def api_ai_refresh():
    try:
        import ai_advice
        return jsonify(ai_advice.refresh(force=True, trigger="api"))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/alerts/subs")
def api_alerts_subs():
    """全部标的的邮件订阅状态（未记录过默认开启）"""
    try:
        import subs
        return jsonify({"ok": True, **subs.load()})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/alerts/sub", methods=["POST"])
def api_alerts_sub():
    """开关单个标的的预警邮件。body: {scope: monitor|watchlist, key, on: bool}"""
    try:
        import subs
        d = request.get_json(silent=True) or {}
        scope, key = d.get("scope", ""), (d.get("key") or "").strip()
        if scope not in subs.SCOPES or not key:
            return jsonify({"ok": False, "error": "参数不合法"}), 400
        on = bool(d.get("on"))
        ok, msg = subs.set_on(scope, key, on)
        return jsonify({"ok": ok, "message": msg, "scope": scope, "key": key, "on": on,
                        "subs": subs.load()})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/search")
def api_watchlist_search():
    """跨市场搜索：由 markets 注册表路由 A股/美股/加密（及未来的外汇/期货）适配器。"""
    try:
        import markets
        q = request.args.get("q", "")
        items = [it for it in markets.search(q, limit=20) if it.get("market_id") == "cn"][:10]
        return jsonify({"ok": True, "items": items,
                        "markets": [m for m in markets.list_public() if m.get("id") == "cn"]})
    except Exception as e:
        return jsonify({"ok": False, "items": [], "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/add", methods=["POST"])
def api_watchlist_add():
    try:
        import watchlist, watchlist_view
        d = request.get_json(silent=True) or {}
        ok, msg, data = watchlist.add(d.get("code", ""), d.get("name", ""))
        if ok:
            watchlist.refresh(force=True, trigger="api")      # 立刻拉新个股行情
            watchlist_view.refresh_view(trigger="api")       # 立刻生成研判
        return jsonify({"ok": ok, "message": msg, "stocks": (data or {}).get("stocks", [])})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/remove", methods=["POST"])
def api_watchlist_remove():
    try:
        import watchlist, watchlist_view
        d = request.get_json(silent=True) or {}
        ok, msg, data = watchlist.remove(d.get("key", ""))
        if ok:
            watchlist_view.refresh_view(trigger="api")
        return jsonify({"ok": ok, "message": msg, "stocks": (data or {}).get("stocks", [])})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/refresh", methods=["POST"])
def api_watchlist_refresh():
    try:
        import watchlist, watchlist_view
        q = watchlist.refresh(force=True, trigger="api")
        v = watchlist_view.refresh_view(trigger="api")
        return jsonify({"ok": True, "count": v.get("count", 0),
                        "updated_at": v.get("updated_at", "")})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/monitor/mail/config")
def api_mail_config():
    """返回通知配置状态（不泄露凭据）"""
    try:
        import mailer, wecom
        configured, why = mailer.is_configured()
        return jsonify({"ok": True, "configured": configured, "reason": why,
                        "provider": mailer.MAIL.get("provider", "smtp"),
                        "recipients": mailer.MAIL.get("recipients", []),
                        "wecom_configured": wecom.is_configured(),
                        "wecom_enabled": wecom.enabled(),
                        "keep_email": wecom.keep_email()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/monitor/mail/test", methods=["POST"])
def api_mail_test():
    """发一封测试邮件"""
    try:
        import mailer
        r = mailer.send_test()
        return jsonify(r)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/notify/test", methods=["POST"])
def api_notify_test():
    """测试当前开启的通知渠道"""
    try:
        import notify
        return jsonify(notify.send_test())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/notify/config")
def api_notify_config_get():
    """通知渠道开关状态（不返回 Webhook）"""
    try:
        import notify_config
        return jsonify(notify_config.public_state())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/notify/config", methods=["POST"])
def api_notify_config_set():
    """开关通知渠道。body: {channel: mail|wecom, enabled: bool}"""
    try:
        import notify_config
        d = request.get_json(silent=True) or {}
        channel = d.get("channel", "")
        ok, msg = notify_config.set_enabled(channel, bool(d.get("enabled")))
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400
        state = notify_config.public_state()
        return jsonify({**state, "message": msg})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


# ---------- 启动 ----------

def _install_excepthooks():
    """把主线程/子线程未捕获异常也写入运行日志，避免线程静默死亡无记录。"""
    def _hook(exc_type, exc, tb):
        try:
            runlog.log_event("server", "uncaught", event="error", status="error",
                             trigger="startup", error=f"{exc_type.__name__}: {exc}",
                             detail="主线程未捕获异常")
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc, tb)

    def _thread_hook(args):
        try:
            tname = getattr(args.thread, "name", "") if getattr(args, "thread", None) else ""
            runlog.log_event("server", "thread_uncaught", event="error", status="error",
                             trigger="startup",
                             error=f"{args.exc_type.__name__}: {args.exc_value}",
                             detail=f"线程 {tname} 未捕获异常")
        except Exception:
            pass
        try:
            threading.__excepthook__(args)
        except Exception:
            pass

    sys.excepthook = _hook
    try:
        threading.excepthook = _thread_hook
    except Exception:
        pass


def main():
    print("=" * 50)
    print("交易消息工作台 · 本地服务")
    print(f"访问: http://localhost:{CONFIG['port']}")
    print("=" * 50)
    _install_excepthooks()
    runlog.log_event("server", "startup", event="startup", trigger="startup",
                     input={"pid": os.getpid(), "port": CONFIG["port"], "host": CONFIG["host"],
                            "auth_required": bool(WBN_TOKEN),
                            "news_interval_seconds": CONFIG["news_interval_seconds"]},
                     output={"log_dir": runlog.RUN_DIR})
    atexit.register(lambda: runlog.log_event("server", "shutdown", event="shutdown",
                                             trigger="startup", input={"pid": os.getpid()},
                                             detail="进程退出"))

    # 单实例锁：必须在启动任何调度线程之前获取，避免端口冲突实例抢跑调度
    if not runtime.acquire_server_lock():
        print("[启动] 检测到已有实例在运行（.server.lock 被占用），本进程退出，不启动任何调度")
        runlog.log_event("server", "startup", event="error", status="error", trigger="startup",
                         error="已有实例在运行（.server.lock 被占用），本进程退出")
        sys.exit(1)
    try:
        with open(os.path.join(BASE, ".server.pid"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

    # 先绑定端口再启动调度线程：绑定失败直接退出，绝不出现"端口冲突实例抢跑调度"
    from werkzeug.serving import make_server
    try:
        http_server = make_server(CONFIG["host"], CONFIG["port"], app, threaded=True)
    except OSError as e:
        print(f"[启动] 端口 {CONFIG['port']} 绑定失败（{e}），退出且不启动任何调度")
        runlog.log_event("server", "startup", event="error", status="error", trigger="startup",
                         error=f"端口 {CONFIG['port']} 绑定失败: {e}")
        sys.exit(1)

    # 后台消息抓取线程（5 分钟，公共入口 fetch_news.get_news）
    n = threading.Thread(target=background_news_scheduler, daemon=True, name="news-loop")
    n.start()

    # 盘面脉搏线程（A股连续竞价时段每 3 分钟；非交易时段休眠）
    try:
        import market_pulse
        if market_pulse.CFG.get("enabled", True):
            market_pulse.start_scheduler()
            print("[盘面脉搏] 全市场资金流监测已启动（交易时段每 3 分钟）")
    except Exception as e:
        print(f"[盘面脉搏] 启动失败: {type(e).__name__} {e}")

    # 后台盘中盯盘线程（时点巡检；研判由报价线程落盘后同步触发）
    monitor_mod = None
    if CONFIG.get("monitor_enabled"):
        try:
            import monitor as monitor_mod
            monitor_mod.start_scheduler()
            print("[盯盘] 盘中盯盘助手已启动（时点巡检 + 报价后同步研判）")
        except Exception as e:
            print(f"[盯盘] 启动失败: {type(e).__name__} {e}")

    # 后台报价线程（交易时段 60 秒；落盘后同步跑研判，保证同一份报价）
    try:
        import quotes
        quotes.start_scheduler(on_refresh=(monitor_mod.refresh_view if monitor_mod else None))
        print(f"[报价] 报价线程已启动（交易时段 {quotes.INTERVAL} 秒）")
    except Exception as e:
        print(f"[报价] 启动失败: {type(e).__name__} {e}")

    # 后台个股盯盘线程（仅A股，交易时段 5 分钟；报价→研判→预警→AI 同一份快照）
    try:
        import watchlist, watchlist_view
        watchlist.start_scheduler(interval=300, on_refresh=watchlist_view.refresh_view)
        print("[个股] 个股盯盘线程已启动（A股，交易时段 5 分钟，报价/研判/预警/AI 同步）")
    except Exception as e:
        print(f"[个股] 启动失败: {type(e).__name__} {e}")

    # 盘前简报定时推送（交易日 08:30，校验数据日为上一交易日）
    try:
        import premarket_push
        p = threading.Thread(target=premarket_push.scheduler_loop, daemon=True, name="premarket-loop")
        p.start()
        print(f"[盘前] 简报推送线程已启动（交易日 {premarket_push.PUSH_CFG.get('time', '08:30')}）")
    except Exception as e:
        print(f"[盘前] 推送线程启动失败: {type(e).__name__} {e}")

    # 资金流盘后定稿线程（交易日 15:10：最终快照写正确交易日 + 覆盖缺口检查/回填）
    try:
        pc = threading.Thread(target=background_postclose_scheduler, daemon=True, name="fundflow-postclose")
        pc.start()
        print("[资金流] 盘后定稿线程已启动（交易日 15:10）")
    except Exception as e:
        print(f"[资金流] 盘后定稿线程启动失败: {type(e).__name__} {e}")

    # 板块 AI 排序定时线程（始终启动；enabled 在循环内热读取）
    try:
        import sector_schedule
        scfg = sector_schedule.load()
        s = threading.Thread(target=background_sector_scheduler, daemon=True, name="sector-loop")
        s.start()
        print(f"[板块排序] 定时采集+研判已启动（{', '.join(scfg['times'])}；当前{'启用' if scfg.get('enabled') else '关闭'}）")
    except Exception as e:
        print(f"[板块排序] 线程启动失败: {type(e).__name__} {e}")

    # 板块盘中辅助检查线程（12:55 午间新闻 / 14:50 收盘前复核）
    try:
        import sector_intraday_check
        it = threading.Thread(target=sector_intraday_check.scheduler_loop, daemon=True, name="sector-intraday")
        it.start()
        print("[板块盘中] 午间新闻检查 / 尾盘复核线程已启动（12:55 / 14:50）")
    except Exception as e:
        print(f"[板块盘中] 线程启动失败: {type(e).__name__} {e}")

    # AI 建议不单独起线程：每轮个股数据落盘后（5 分钟）由 watchlist_view 触发。

    http_server.serve_forever()


if __name__ == "__main__":
    main()
