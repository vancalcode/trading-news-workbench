#!/usr/bin/env python3
"""
交易消息工作台 - 本地 Web 服务

启动：python3 server.py
访问：http://localhost:8899

功能：
  - 启动即抓取消息并算一次评分（自动）
  - 报价线程：每 30 秒拉一次行情落盘 quotes.json，并同步触发研判
  - 研判：报价落盘后每 30 秒刷新异动 + PA 研判落盘 technical_view.json
  - 后台线程每12小时重算评分（对齐 00:00 / 12:00，可在 CONFIG 改）
  - 后台盯盘线程：按 checkpoint 定时巡检，异动时追查消息+打分+发邮件
  - /api/refresh       手动刷新：重新抓取+算分，记录 mode=手动
  - /api/data          返回最新数据（含刷新提示）
  - /api/quotes        返回 30 秒级报价（前端局部更新价格用）
  - 个股盯盘线程：自选股每 30 秒同步刷新报价与技术面研判（PA + 均线/量价/相对强弱）
  - 个股预警：每轮研判后评估失效/关键位/触发/目标/异动/量价/均线/相对强弱，触发发邮件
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
import threading
from datetime import datetime, timedelta

from flask import Flask, jsonify, send_from_directory, request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

app = Flask(__name__, static_folder=None)

# 可选鉴权：仅当设置 WBN_TOKEN 环境变量时对 /api/* 生效；本地默认不设，行为不变。
# 公网部署务必设置，否则任何人都可触发刷新、巡检、发测试邮件。
WBN_TOKEN = os.environ.get("WBN_TOKEN", "").strip()


@app.before_request
def _auth_guard():
    if not WBN_TOKEN or not request.path.startswith("/api/"):
        return None
    # 支持 Header: X-WBN-Token / Authorization: Bearer xxx / query ?token=xxx
    supplied = (request.headers.get("X-WBN-Token")
                or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
                or request.args.get("token", ""))
    if supplied != WBN_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    return None

# ---------- 配置 ----------
CONFIG = {
    "host": "0.0.0.0",
    "port": int(os.environ.get("PORT", 8899)),  # 支持云平台注入的 PORT（默认8899）
    "score_interval_hours": 12,   # 评分每12小时自动刷新（对齐到 00:00 / 12:00）
    "news_interval_seconds": int(os.environ.get("NEWS_INTERVAL", 60)),  # 消息抓取间隔（准实时）
    "monitor_enabled": True,      # 盘中盯盘助手开关
}
_data_lock = threading.Lock()


# ---------- 核心操作 ----------

def do_fetch_and_score(mode="自动"):
    """抓取消息 + 算评分，带锁避免并发。返回 news 数据。"""
    with _data_lock:
        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 开始刷新（{mode}）")
        # 1. 抓取消息（拿到本次结果，直接传给评分，避免评分再读磁盘拿到旧快照）
        import fetch_news
        fresh = fetch_news.run(verbose=True)
        # 2. 算评分（按 mode 记录刷新方式）—— 强制算，忽略1小时间隔（那里是给纯脚本loop用的）
        import liquidity_score
        liquidity_score.main(refresh_mode=mode, news=fresh)
        # 3. 更新板块资金流看板（16个板块·申万行业口径 + 近3/5日趋势）
        try:
            import fund_flow
            fund_flow.build()
        except Exception as e:
            print(f"  [资金流] 更新失败: {type(e).__name__} {e}")
        with open(os.path.join(BASE, "news.json"), "r", encoding="utf-8") as f:
            return json.load(f)


def background_score_scheduler():
    """后台线程：每12小时算一次评分（对齐到 00:00 / 12:00）。"""
    interval = CONFIG["score_interval_hours"]
    while True:
        now = datetime.now()
        # 计算下一个对齐时间点：0点、12点（或按 interval 均分）
        hours = sorted([h for h in range(24) if h % interval == 0])
        target = None
        for h in hours:
            cand = now.replace(hour=h, minute=0, second=0, microsecond=0)
            if cand > now:
                target = cand
                break
        if target is None:
            target = now.replace(hour=hours[0], minute=0, second=0, microsecond=0) + timedelta(days=1)
        wait = (target - now).total_seconds()
        print(f"[定时] 下次自动评分: {target.strftime('%Y-%m-%d %H:%M')}（{int(wait)}秒后，每{interval}小时）")
        time.sleep(wait)
        try:
            do_fetch_and_score(mode="自动")
        except Exception as e:
            print(f"[定时] 评分失败: {type(e).__name__} {e}")


def background_news_scheduler():
    """后台线程：每 news_interval_seconds 抓一次消息（只抓消息+落盘，不重算评分/不碰盯盘日志）。
    评分仍由 background_score_scheduler 每12小时算一次；前端每60秒轮询 /api/data 即可看到新消息。"""
    interval = max(15, CONFIG["news_interval_seconds"])
    while True:
        time.sleep(interval)
        try:
            with _data_lock:
                import fetch_news
                # do_score=False: 评分按自己节奏算；write=True: 落盘供前端读取
                fetch_news.run(verbose=False, do_score=False, write=True)
        except Exception as e:
            print(f"[消息定时] 抓取失败: {type(e).__name__} {e}")


# ---------- 路由 ----------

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
        d = market_pulse.build(verbose=True)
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
        # 附带最近一次 AI 排序研判（与 fund_flow 同数据日才生效）
        try:
            with open(os.path.join(BASE, "sector_llm.json"), "r", encoding="utf-8") as f:
                llm = json.load(f)
            if llm.get("rankings"):
                data["llm"] = llm
        except Exception:
            pass
        return jsonify(data)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/sector/llm/refresh", methods=["POST"])
def api_sector_llm_refresh():
    """手动触发一次 AI 板块排序（调用 DeepSeek 并落库 data-infra）。"""
    try:
        import llm_sector
        out = llm_sector.refresh(force=True)
        return jsonify(out)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/sector/track")
def api_sector_track():
    """AI 排序快照的 T+N 回填命中率统计（读 data-infra）。"""
    try:
        import llm_sector
        days = int(request.args.get("days") or 60)
        return jsonify(llm_sector.track_summary(days=days))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/short-term")
def api_short_term():
    """短线情绪候选（只读 data-infra 快照与板块观察结果）。"""
    try:
        import short_term
        return jsonify(short_term.build(force=request.args.get("refresh") == "1"))
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/quotes")
def api_quotes():
    """高频报价（默认 30 秒一刷）。前端用它做局部价格更新，不重建卡片。"""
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
        data = fund_flow.build(force=True)  # 手动刷新穿透缓存，真正重拉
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
                                channel=d.get("channel") or None)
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
        view = watchlist_view.load_view()
        quotes = watchlist.load_quotes() or {}
        views = view.get("views", {})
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
        return jsonify({
            "ok": True,
            "stocks": wl.get("stocks", []),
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
            "ai": (ai_advice.load_cache().get("items") or {}),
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
        return jsonify(ai_advice.refresh(force=True))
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
        items = markets.search(q, limit=10)
        return jsonify({"ok": True, "items": items, "markets": markets.list_public()})
    except Exception as e:
        return jsonify({"ok": False, "items": [], "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/add", methods=["POST"])
def api_watchlist_add():
    try:
        import watchlist, watchlist_view
        d = request.get_json(silent=True) or {}
        ok, msg, data = watchlist.add(d.get("code", ""), d.get("name", ""))
        if ok:
            watchlist.refresh(force=True)      # 立刻拉新个股行情
            watchlist_view.refresh_view()       # 立刻生成研判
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
            watchlist_view.refresh_view()
        return jsonify({"ok": ok, "message": msg, "stocks": (data or {}).get("stocks", [])})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/watchlist/refresh", methods=["POST"])
def api_watchlist_refresh():
    try:
        import watchlist, watchlist_view
        q = watchlist.refresh(force=True)
        v = watchlist_view.refresh_view()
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

def initial_refresh_async():
    """后台执行首次数据刷新（报价 → 消息+评分+资金流 → ICT/PA 研判），不阻塞服务启动"""
    # 0. 先拉一次报价，让研判有数据可用
    try:
        import quotes
        quotes.refresh(force=True)
        print("[启动] 首次报价完成")
    except Exception as e:
        print(f"[启动] 首次报价失败: {type(e).__name__} {e}")
    try:
        do_fetch_and_score(mode="自动")
        print("[启动] 首次数据刷新完成")
    except Exception as e:
        print(f"[启动] 首次刷新失败: {type(e).__name__} {e}")
    # 预生成 ICT+PA 研判，让前端一打开就有带观点的分析
    try:
        import monitor
        monitor.generate_technical_view()
    except Exception as e:
        print(f"[启动] 研判预生成失败: {type(e).__name__} {e}")


def main():
    print("=" * 50)
    print("交易消息工作台 · 本地服务")
    print(f"访问: http://localhost:{CONFIG['port']}")
    print("=" * 50)

    # 首次刷新放到后台线程，让服务立刻就绪（云端发布探测需要快速响应）
    t0 = threading.Thread(target=initial_refresh_async, daemon=True)
    t0.start()

    # 后台每12小时定时（评分）
    t = threading.Thread(target=background_score_scheduler, daemon=True)
    t.start()

    # 后台消息抓取线程（准实时，默认每60秒）
    n = threading.Thread(target=background_news_scheduler, daemon=True)
    n.start()

    # 盘面脉搏线程（全市场资金/量能/宽度，盘中每3分钟）
    try:
        import market_pulse
        if market_pulse.CFG.get("enabled", True):
            market_pulse.start_scheduler()
            print("[盘面脉搏] 全市场资金流监测已启动")
    except Exception as e:
        print(f"[盘面脉搏] 启动失败: {type(e).__name__} {e}")

    # 后台盘中盯盘线程（时点巡检；研判由报价线程落盘后同步触发）
    monitor_mod = None
    if CONFIG.get("monitor_enabled"):
        try:
            import monitor as monitor_mod
            monitor_mod.start_scheduler(start_analysis=False)
            print("[盯盘] 盘中盯盘助手已启动（30 秒，报价后同步研判）")
        except Exception as e:
            print(f"[盯盘] 启动失败: {type(e).__name__} {e}")

    # 后台报价线程（30 秒；落盘后同步跑研判，保证同一份报价）
    try:
        import quotes
        quotes.start_scheduler(on_refresh=(monitor_mod.refresh_view if monitor_mod else None))
        print("[报价] 报价线程已启动（30 秒）")
    except Exception as e:
        print(f"[报价] 启动失败: {type(e).__name__} {e}")

    # 后台个股盯盘线程（30 秒报价 + 同步研判，时间戳一致）
    try:
        import watchlist, watchlist_view
        # 与 AI 判断同一节拍：5 分钟一轮，报价→研判→预警→AI 全用这一份快照
        watchlist.start_scheduler(interval=300, on_refresh=watchlist_view.refresh_view)
        print("[个股] 个股盯盘线程已启动（5 分钟，报价/研判/预警/AI 同步）")
    except Exception as e:
        print(f"[个股] 启动失败: {type(e).__name__} {e}")

    # 盘前简报定时推送（默认 08:30，可在 monitor_rules.json 配置）
    try:
        import premarket_push
        if premarket_push.PUSH_CFG.get("enabled", False):
            p = threading.Thread(target=premarket_push.scheduler_loop, daemon=True)
            p.start()
            print(f"[盘前] 简报推送已启动（{premarket_push.PUSH_CFG.get('time', '08:30')}）")
    except Exception as e:
        print(f"[盘前] 推送线程启动失败: {type(e).__name__} {e}")

    # AI 建议不再单独起线程：每轮个股数据落盘后（5 分钟）由 watchlist_view 触发，
    # 保证行情快照与 AI 判断是同一时点。

    app.run(host=CONFIG["host"], port=CONFIG["port"], debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
