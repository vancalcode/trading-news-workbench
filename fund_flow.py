#!/usr/bin/env python3
"""
板块资金流看板数据模块（成分股加总口径）

数据源：新浪资金流接口
  - 全市场当日快照 ssl_bkzj_ssggzj：一次拉全部个股当日 r0_net/netamount
  - 个股历史 ssl_qsfx_zjlrqs：首次 backfill 成分股历史（只保留最近 N 天）
  - 板块成分股 getHQNodeData：按节点拉成分股，带流通市值 nmc

口径（重要）：
  板块净流入 = 板块全部成分股 r0_net（超大单/主力净额）加总
  与展开的成分股 Top10 同源，不再用 ETF 资金流代替板块
  历史趋势基于落库的成分股历史加总，每日增量追加，稳态极轻

本地库：{data_dir}/fund_flow.sqlite3（独立于 watchlist_bars 等现有库）
  industry_flow(date, symbol, name, net, main, amount)
  meta(key, value)  记录 backfill 状态与最后交易日

输出 fund_flow.json：
  - 每板块当日净流入、主力净额、数据日期、是否定稿
  - 近3日/近5日累计对比前3日/前5日，带量级门槛与不重叠窗口
  - 成分股相对资金流 Top10（资金强度 = 主力净额/流通市值×1000‰）
  - 盘前简报（可配置）：关注板块、异动个股、风险提示
"""
import os
import json
import time
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "monitor_rules.json"), encoding="utf-8") as f:
    RULES = json.load(f)

SECTORS = [s for s in RULES.get("sectors", []) if s.get("fund_flow")]
FF_CFG = RULES.get("fund_flow", {})
SR_CFG = RULES.get("stock_rank", {})
OUT_PATH = os.path.join(BASE, "fund_flow.json")
CACHE_TTL = FF_CFG.get("cache_ttl_seconds", 900)
HISTORY_DAYS = FF_CFG.get("history_days", 10)
KEEP_DAYS = FF_CFG.get("keep_days", 60)
MIN_TREND_AMOUNT = FF_CFG.get("min_trend_amount", 1e7)  # 趋势分母下限：1000万

MEMBER_CACHE = {}
FLOW_CACHE = {"data": None, "ts": 0}
DB_PATH = None


# ---------- 本地库 ----------

def _resolve_db_path():
    global DB_PATH
    if DB_PATH:
        return DB_PATH
    override = os.environ.get("QUANTDATA_DATA_DIR", "").strip()
    if override:
        data_dir = Path(override).expanduser().resolve()
    else:
        data_dir = None
        infra_src = "/Users/yans67/Documents/小盘量化/data-infra/src"
        if os.path.isdir(infra_src):
            import sys
            sys.path.insert(0, infra_src)
            try:
                from config import resolve_data_dir
                data_dir = resolve_data_dir()
            except Exception:
                pass
        if data_dir is None:
            data_dir = Path("/Users/yans67/Documents/小盘量化/data")
        else:
            data_dir = Path(data_dir)
        if not data_dir.exists():
            data_dir = Path("/Users/yans67/Documents/小盘量化/data")
    data_dir.mkdir(parents=True, exist_ok=True)
    DB_PATH = str(data_dir / "fund_flow.sqlite3")
    return DB_PATH


def _init_db():
    conn = sqlite3.connect(_resolve_db_path())
    conn.execute("""
        CREATE TABLE IF NOT EXISTS industry_flow (
            date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT,
            net REAL NOT NULL,
            main REAL NOT NULL,
            amount REAL NOT NULL,
            PRIMARY KEY (date, symbol)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_flow_date ON industry_flow(date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_flow_symbol ON industry_flow(symbol)")
    conn.commit()
    return conn


def _meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(value)))
    conn.commit()


# ---------- HTTP ----------

def _fetch(url, retries=3):
    import time as _t
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://finance.sina.com.cn/",
            })
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", errors="ignore")
        except Exception as e:
            last = e
            _t.sleep(0.6 * (i + 1))
    raise last


def fetch_all_stock_flow(force=False):
    """全市场当日快照：{symbol: raw}。缓存1小时，force 穿透。"""
    now = time.time()
    if FLOW_CACHE["data"] and not force and now - FLOW_CACHE["ts"] < 3600:
        return FLOW_CACHE["data"]
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "MoneyFlow.ssl_bkzj_ssggzj?page=1&num=6000&sort=r0_net&asc=0&bankuai=&shichang=")
    try:
        raw = json.loads(_fetch(url))
        data = {d["symbol"]: d for d in raw if d.get("symbol")}
        FLOW_CACHE.update(data=data, ts=now)
        print(f"  [个股资金流] 拉取 {len(data)} 只")
        return data
    except Exception as e:
        print(f"  [个股资金流] 拉取失败: {type(e).__name__} {str(e)[:60]}")
        return FLOW_CACHE["data"] or {}


def fetch_stock_history(symbol, keep_days=KEEP_DAYS):
    """拉单只个股历史资金流（接口返回全部历史，本地截断）。按日期降序。"""
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"MoneyFlow.ssl_qsfx_zjlrqs?daima={symbol}")
    try:
        data = json.loads(_fetch(url, retries=2))
        out = []
        for d in data[:keep_days]:
            try:
                out.append({
                    "date": d["opendate"],
                    "net": float(d.get("netamount", 0)),
                    "main": float(d.get("r0_net", 0)),
                })
            except (ValueError, TypeError, KeyError):
                continue
        return out
    except Exception as e:
        print(f"    [历史] {symbol} 拉取失败: {type(e).__name__} {str(e)[:40]}")
        return []


def fetch_members(nodes, name_filter=None, force=False):
    """按新浪板块节点拉成分股（含流通市值 nmc，单位万元），可按名称关键词过滤。"""
    members = {}
    for node in nodes:
        if not node:
            continue
        cache_key = f"{node}|{name_filter or ''}"
        cached = MEMBER_CACHE.get(cache_key)
        if cached and not force and time.time() - cached["ts"] < CACHE_TTL:
            members.update(cached["data"])
            continue
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               f"Market_Center.getHQNodeData?page=1&num=500&sort=symbol&asc=1&node={node}&symbol=&_s_r_a=page")
        try:
            arr = json.loads(_fetch(url))
            m = {}
            for d in arr:
                sym = d.get("symbol")
                if not sym:
                    continue
                if name_filter and name_filter not in d.get("name", ""):
                    continue
                m[sym] = d
            MEMBER_CACHE[cache_key] = {"ts": time.time(), "data": m}
            members.update(m)
        except Exception as e:
            stale = (MEMBER_CACHE.get(cache_key) or {}).get("data")
            if stale:
                members.update(stale)
            print(f"    [成分股] {node} 拉取失败: {type(e).__name__} {str(e)[:50]}")
    return members


def get_sector_members(sector):
    """返回某板块的成分股映射 {symbol: raw}。用 nodes + name_filter。"""
    cfg = SR_CFG.get("nodes", {}).get(sector["key"], [])
    if not cfg:
        return {}
    if isinstance(cfg, dict):
        nodes = cfg.get("nodes", [])
        name_filter = cfg.get("name_filter")
    else:
        nodes, name_filter = cfg, None
    return fetch_members(nodes, name_filter=name_filter)


# ---------- 历史落库 ----------

def _backfill(conn, sector_members, force=False):
    """首次为所有成分股 backfill 历史。已覆盖的标的跳过（除非 force）。
    并发拉取（默认 8 线程）加速，SQLite 写入在主线程串行，避免锁竞争。"""
    import concurrent.futures
    all_symbols = sorted({sym for m in sector_members.values() for sym in m})
    covered = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM industry_flow")}
    todo = all_symbols if force else [s for s in all_symbols if s not in covered]
    if not todo:
        print(f"  [历史] 已覆盖 {len(covered)} 只，无需 backfill")
        return
    workers = max(2, min(12, FF_CFG.get("backfill_workers", 8)))
    print(f"  [历史] backfill {len(todo)} 只成分股（{workers} 并发，之后每日增量）…")
    ok = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fetch_stock_history, sym): sym for sym in todo}
        for i, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            sym = futures[fut]
            try:
                hist = fut.result()
            except Exception:
                hist = []
            if not hist:
                continue
            conn.execute("BEGIN")
            for d in hist:
                conn.execute(
                    "INSERT OR REPLACE INTO industry_flow(date,symbol,name,net,main,amount) "
                    "VALUES(?,?,?,?,?,?)",
                    (d["date"], sym, "", d["net"], d["main"], 0)
                )
            conn.commit()
            ok += 1
            if i % 100 == 0:
                print(f"    进度 {i}/{len(todo)}")
    covered = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM industry_flow")}
    _meta_set(conn, "backfilled_symbols", ",".join(sorted(covered)))
    print(f"  [历史] backfill 完成，成功 {ok} 只，库内覆盖 {len(covered)} 只")


def _append_daily(conn, flow_map, sector_members):
    """用全市场快照更新最新交易日数据。日期取库内历史最新交易日（权威来源），
    不用系统日期——否则周末/节假日会把上一交易日数据写成今天，造成假日期。"""
    all_symbols = {sym for m in sector_members.values() for sym in m}
    row = conn.execute("SELECT MAX(date) FROM industry_flow").fetchone()
    today = row[0] if row and row[0] else datetime.now().strftime("%Y-%m-%d")
    rows = 0
    conn.execute("BEGIN")
    for sym in all_symbols:
        f = flow_map.get(sym)
        if not f:
            continue
        try:
            net = float(f.get("netamount", 0))
            main = float(f.get("r0_net", 0))
            amount = float(f.get("amount", 0))
        except (ValueError, TypeError):
            continue
        conn.execute(
            "INSERT OR REPLACE INTO industry_flow(date,symbol,name,net,main,amount) "
            "VALUES(?,?,?,?,?,?)",
            (today, sym, f.get("name", ""), net, main, amount)
        )
        rows += 1
    conn.commit()
    _meta_set(conn, "last_date", today)
    print(f"  [历史] 快照写入 {rows} 只（交易日 {today}）")
    return today


def _sector_daily_series(conn, sector, latest_date, days):
    """按板块成分股加总，返回最近 days 个交易日序列（降序）。"""
    syms = list(sector.get("_members", {}).keys())
    if not syms:
        return []
    placeholders = ",".join("?" for _ in syms)
    rows = conn.execute(
        f"SELECT date, SUM(net), SUM(main), SUM(amount) FROM industry_flow "
        f"WHERE symbol IN ({placeholders}) AND date<=? GROUP BY date ORDER BY date DESC LIMIT ?",
        syms + [latest_date, days]
    ).fetchall()
    return [{"date": r[0], "net": r[1] or 0, "main": r[2] or 0, "amount": r[3] or 0} for r in rows]


# ---------- 趋势 ----------

def calc_trend(series, window, field="main"):
    """
    近window日累计 vs 前window日累计。窗口不重叠。
    分母取 max(|previous|, min_trend_amount)，避免小基数放大。
    """
    if len(series) < window * 2:
        return None
    recent = sum(d[field] for d in series[:window]) / 1e8
    previous = sum(d[field] for d in series[window:window * 2]) / 1e8
    base = max(abs(previous), MIN_TREND_AMOUNT / 1e8)
    delta_pct = (recent - previous) / base * 100
    up_th = FF_CFG.get("trend_up_pct", 10)
    down_th = FF_CFG.get("trend_down_pct", -10)
    if delta_pct >= up_th and abs(recent - previous) * 1e8 >= MIN_TREND_AMOUNT:
        trend = "增强"
    elif delta_pct <= down_th and abs(recent - previous) * 1e8 >= MIN_TREND_AMOUNT:
        trend = "减弱"
    else:
        trend = "持平"
    return {"recent": round(recent, 3), "previous": round(previous, 3),
            "trend": trend, "delta_pct": round(delta_pct, 1)}


def _combined_trend(d3, d5):
    t3 = d3["trend"] if d3 else "持平"
    t5 = d5["trend"] if d5 else "持平"
    if t3 == "增强" and t5 == "增强":
        return "持续增强"
    if t3 == "减弱" and t5 == "减弱":
        return "持续减弱"
    if t5 == "增强":
        return "转为增强"
    if t5 == "减弱":
        return "转为减弱"
    return "震荡"


# ---------- 成分股排名 ----------

def build_stock_rank(sector, flow_map, force=False):
    """成分股相对资金流 TopN。核心=资金强度(主力净额/流通市值×1000‰)。"""
    members = sector.get("_members", {})
    if not members:
        return None
    scale = SR_CFG.get("intensity_scale", 1000)
    min_amount = SR_CFG.get("min_amount", 0)
    rows = []
    for sym, m in members.items():
        f = flow_map.get(sym)
        if not f:
            continue
        try:
            r0_net = float(f.get("r0_net", 0))
            net = float(f.get("netamount", 0))
            amount = float(f.get("amount", 0))
            nmc = float(m.get("nmc", 0)) * 1e4
        except (ValueError, TypeError):
            continue
        if nmc <= 0 or amount < min_amount:
            continue
        rows.append({
            "code": sym,
            "name": m.get("name", ""),
            "price": round(float(m.get("trade", 0) or 0), 2),
            "change": round(float(m.get("changepercent", 0) or 0), 2),
            "main_net": round(r0_net / 1e8, 3),
            "net": round(net / 1e8, 3),
            "amount": round(amount / 1e8, 3),
            "float_cap": round(nmc / 1e8, 1),
            "intensity": round(r0_net / nmc * scale, 3),
            "main_ratio": round(r0_net / amount * 100, 2),
            "turnover": round(float(m.get("turnoverratio", 0) or 0), 2),
        })
    if not rows:
        return None
    rows.sort(key=lambda x: (x["intensity"], x["main_ratio"]), reverse=True)
    return {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "method": "资金强度=主力净额/流通市值×1000‰（已剔除市值大小影响）",
        "top": rows[:SR_CFG.get("top_n", 10)],
    }


def _is_final_day(date_str):
    """数据日期是否为已收盘交易日：早于今天即为定稿。"""
    return bool(date_str) and date_str < datetime.now().strftime("%Y-%m-%d")


# ---------- 盘前简报 ----------

def build_premarket_brief(sectors):
    """生成盘前简报：关注板块 / 异动个股 / 风险提示。可配置开关。"""
    cfg = FF_CFG.get("premarket", {})
    if not cfg.get("enabled", True):
        return None
    focus_n = cfg.get("focus_sectors", 3)
    stock_n = cfg.get("focus_stocks", 5)
    min_main = cfg.get("min_main_yi", 0.3)

    candidates = [s for s in sectors
                  if s["today_main"] >= min_main
                  and s["trend"] in ("增强", "持续增强", "转为增强")]
    candidates.sort(key=lambda x: x["today_main"], reverse=True)
    focus = [{"name": s["name"], "main": s["today_main"], "trend": s["trend"],
              "change": s["change"]} for s in candidates[:focus_n]]

    stocks = []
    for s in sectors:
        st = s.get("stocks") or {}
        for r in st.get("top", [])[:3]:
            if r["intensity"] >= cfg.get("min_stock_intensity", 3):
                stocks.append({
                    "code": r["code"], "name": r["name"], "sector": s["name"],
                    "intensity": r["intensity"], "main_net": r["main_net"],
                    "change": r["change"],
                })
    stocks.sort(key=lambda x: x["intensity"], reverse=True)
    stocks = stocks[:stock_n]

    risks = []
    for s in sectors:
        if s["today_main"] <= -cfg.get("min_risk_main_yi", 1.0):
            risks.append({"name": s["name"], "type": "主力流出",
                          "main": s["today_main"], "change": s["change"]})
        elif s["today_main"] < 0 and s["change"] > 0.5:
            risks.append({"name": s["name"], "type": "价涨钱走",
                          "main": s["today_main"], "change": s["change"]})
    risks.sort(key=lambda x: x["main"])

    return {
        "enabled": True,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_date": sectors[0]["date"] if sectors else "",
        "focus_sectors": focus,
        "focus_stocks": stocks,
        "risks": risks,
        "summary": _brief_summary(focus, stocks, risks),
    }


def _brief_summary(focus, stocks, risks):
    parts = []
    if focus:
        parts.append("关注 " + "、".join(s["name"] for s in focus))
    if stocks:
        parts.append("个股 " + "、".join(s["name"] for s in stocks[:3]))
    if risks:
        parts.append("规避 " + "、".join(r["name"] for r in risks[:2]))
    return "；".join(parts) if parts else "无明显信号，维持观望"


# ---------- 主构建 ----------

def build(force=False):
    result = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "新浪资金流（成分股加总口径）",
        "method": "板块净流入=板块成分股主力净额(r0_net)加总，与成分股Top10同源",
        "sectors": [],
    }
    conn = _init_db()
    try:
        flow_map = fetch_all_stock_flow(force=force)

        sector_members = {}
        for s in SECTORS:
            sector_members[s["key"]] = get_sector_members(s)
            print(f"  [成分股] {s['name']}: {len(sector_members[s['key']])} 只")

        _backfill(conn, sector_members, force=force)

        latest_date = _append_daily(conn, flow_map, sector_members)
        result["data_date"] = latest_date
        result["is_final"] = _is_final_day(latest_date)
        result["stale"] = False

        need = max(HISTORY_DAYS, 10)
        for s in SECTORS:
            s["_members"] = sector_members[s["key"]]
            series = _sector_daily_series(conn, s, latest_date, need)
            if not series:
                continue
            today = series[0]
            d3 = calc_trend(series, 3)
            d5 = calc_trend(series, 5)
            item = {
                "key": s["key"],
                "name": s["name"],
                "date": today["date"],
                "change": 0,
                "today_net": round(today["net"] / 1e8, 3),
                "today_main": round(today["main"] / 1e8, 3),
                "d3": d3,
                "d5": d5,
                "trend": _combined_trend(d3, d5),
                "history_5d": [
                    {"date": h["date"], "net": round(h["net"] / 1e8, 3),
                     "main": round(h["main"] / 1e8, 3)}
                    for h in series[:5]
                ],
            }
            changes, weights = [], []
            for sym in s["_members"]:
                m = s["_members"][sym]
                try:
                    changes.append(float(m.get("changepercent", 0) or 0))
                    weights.append(float(m.get("nmc", 0) or 0))
                except (ValueError, TypeError):
                    pass
            if changes:
                if sum(weights) > 0:
                    item["change"] = round(sum(c * w for c, w in zip(changes, weights)) / sum(weights), 2)
                else:
                    item["change"] = round(sum(changes) / len(changes), 2)
            item["stocks"] = build_stock_rank(s, flow_map, force=force)
            result["sectors"].append(item)
            print(f"  {s['name']:<8} 主力{item['today_main']:+.3f}亿 净{item['today_net']:+.3f}亿 "
                  f"3日{item['d3']['trend'] if d3 else '-'} 5日{item['d5']['trend'] if d5 else '-'}")

        result["sectors"].sort(key=lambda x: x["today_main"], reverse=True)
        result["premarket"] = build_premarket_brief(result["sectors"])

    finally:
        conn.close()

    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_PATH)
    print(f"[资金流] 完成，{len(result['sectors'])} 个板块已写入 fund_flow.json")
    return result


if __name__ == "__main__":
    build()
