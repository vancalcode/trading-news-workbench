#!/usr/bin/env python3
"""
板块资金流看板数据模块（申万行业分类 + 成分股加总口径）

数据源：
  - 成分股名单：本地申万行业分类 sw_industry.sqlite3（quantdata 维护，一级/二级/三级）
    板块在 monitor_rules.json 的 sectors[].sw 里按申万条件定义（l1/l2/l3 + exclude_l2）
  - 板块涨跌幅：本地 a_share_history.sqlite3 的 stock_daily，按成分股 qfq_close
    日收益等权平均（含分红，除息按前复权口径，与行情软件板块显示一致）
  - 资金流：新浪资金流接口
      全市场当日快照 ssl_bkzj_ssggzj：一次拉全部个股当日 r0_net/netamount
      个股历史 ssl_qsfx_zjlrqs：首次 backfill 成分股历史（只保留最近 N 天）
  - 成分股行情：新浪全市场行情 getHQNodeData node=hs_a 分页（含流通市值 nmc / 换手率）

口径（重要）：
  板块净流入 = 板块全部成分股 r0_net（超大单/主力净额）加总
  板块涨跌幅 = 成分股等权（qfq 含分红），不用流通市值加权，避免茅台类权重股绑架板块
  历史趋势基于落库的成分股历史加总，每日增量追加，稳态极轻

本地库：{data_dir}/fund_flow.sqlite3（独立于其他库）
  industry_flow(date, symbol, name, net, main, amount)
  meta(key, value)  记录 backfill 状态与最后交易日

输出 fund_flow.json：
  - 每板块当日净流入、主力净额、涨跌幅、数据日期、是否定稿
  - 近3日/近5日累计对比前3日/前5日，带量级门槛与不重叠窗口
  - 成分股相对资金流 Top10（资金强度 = 主力净额/流通市值×1000‰）
  - 盘前简报（可配置）：关注板块、异动个股、风险提示
  - 板块位置研判（position.py）：60 分钟 K 线判断能不能追/要不要减仓，
    缺失自动降级日 K；收盘确认、次日执行，不依赖盘中时点优势
"""
import os
import json
import time
import threading
import sqlite3
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import runlog
import trading_session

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

QUOTE_CACHE = {"data": None, "ts": 0}
FLOW_CACHE = {"data": None, "ts": 0}
FETCH_STATUS = {"flow": {"status": "unknown"}, "quotes": {"status": "unknown"}}
SW_CACHE = {"mtime": 0, "rows": {}}
DB_PATH = None
DATA_DIR = None


# ---------- 本地库 ----------

def _resolve_data_dir():
    """data-infra 数据目录（与 data-infra 的 QUANTDATA_DATA_DIR / config 一致）。"""
    global DATA_DIR
    if DATA_DIR:
        return DATA_DIR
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
    DATA_DIR = data_dir
    return DATA_DIR


def _resolve_db_path():
    global DB_PATH
    if DB_PATH:
        return DB_PATH
    DB_PATH = str(_resolve_data_dir() / "fund_flow.sqlite3")
    return DB_PATH


def _init_db():
    conn = sqlite3.connect(_resolve_db_path(), timeout=15)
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
    """全市场当日快照：{symbol: raw}。缓存1小时，force 穿透。
    新浪单页上限 6000（含 ETF/基金），全市场约 6500 只，需翻页合并（page=2 补余量）。"""
    now = time.time()
    if FLOW_CACHE["data"] and not force and now - FLOW_CACHE["ts"] < 3600:
        FETCH_STATUS["flow"] = {"status": "fresh", "cached": True,
                                 "age_seconds": int(now - FLOW_CACHE["ts"])}
        return FLOW_CACHE["data"]
    url_tpl = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "MoneyFlow.ssl_bkzj_ssggzj?page={}&num=6000&sort=r0_net&asc=0&bankuai=&shichang=")
    try:
        data = {}
        for page in (1, 2, 3):
            raw = json.loads(_fetch(url_tpl.format(page)))
            if not raw:
                break
            for d in raw:
                sym = d.get("symbol")
                if sym:
                    data[sym] = d
            if len(raw) < 6000:
                break
        if len(data) < 5000:
            raise RuntimeError(f"only {len(data)} rows")
        FLOW_CACHE.update(data=data, ts=now)
        FETCH_STATUS["flow"] = {"status": "fresh", "cached": False, "age_seconds": 0}
        print(f"  [个股资金流] 拉取 {len(data)} 只")
        return data
    except Exception as e:
        print(f"  [个股资金流] 拉取失败: {type(e).__name__} {str(e)[:60]}")
        FETCH_STATUS["flow"] = {"status": "stale" if FLOW_CACHE["data"] else "missing",
                                 "cached": True, "age_seconds": int(now - FLOW_CACHE["ts"]) if FLOW_CACHE["ts"] else None,
                                 "error": f"{type(e).__name__}: {str(e)[:80]}"}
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


def fetch_all_quotes(force=False, ttl=3600):
    """新浪全市场行情快照 {symbol: raw}（含 nmc 流通市值万元 / changepercent / turnoverratio）。
    分页 node=hs_a（约 56 页 × 100 只，26 秒左右），缓存 1 小时。"""
    now = time.time()
    if QUOTE_CACHE["data"] and not force and now - QUOTE_CACHE["ts"] < ttl:
        FETCH_STATUS["quotes"] = {"status": "fresh", "cached": True,
                                   "age_seconds": int(now - QUOTE_CACHE["ts"])}
        return QUOTE_CACHE["data"]
    data = {}
    url_tpl = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "Market_Center.getHQNodeData?page={}&num=100&sort=symbol&asc=1"
               "&node=hs_a&symbol=&_s_r_a=page")
    for page in range(1, 80):
        try:
            arr = json.loads(_fetch(url_tpl.format(page), retries=2))
        except Exception as e:
            print(f"  [行情] 第{page}页拉取失败: {type(e).__name__} {str(e)[:50]}")
            break
        if not arr:
            break
        for d in arr:
            sym = d.get("symbol")
            if sym:
                data[sym] = d
        if len(arr) < 100:
            break
    if len(data) >= 3000:
        QUOTE_CACHE.update(data=data, ts=now)
        FETCH_STATUS["quotes"] = {"status": "fresh", "cached": False, "age_seconds": 0}
        print(f"  [行情] 拉取 {len(data)} 只（含流通市值 nmc）")
        return data
    stale = QUOTE_CACHE["data"] or {}
    FETCH_STATUS["quotes"] = {"status": "stale" if stale else "missing", "cached": True,
                               "age_seconds": int(now - QUOTE_CACHE["ts"]) if QUOTE_CACHE["ts"] else None,
                               "error": f"仅拉到 {len(data)} 行"}
    print(f"  [行情] 拉取不足（{len(data)} 只），使用缓存 {len(stale)} 只")
    return stale


def _to_symbol(code):
    """6位代码 -> 新浪带前缀 symbol。92xxxx 为北交所，其余 9 开头按沪市 B 股处理。"""
    c = str(code).strip()
    if c.startswith("92") or c.startswith(("4", "8")):
        return "bj" + c
    if c.startswith("6") or c.startswith("9"):
        return "sh" + c
    if c.startswith(("0", "2", "3")):
        return "sz" + c
    return None


def load_sw_map(force=False):
    """读本地申万行业映射 sw_industry.sqlite3 -> {symbol: {code,name,sw_l1,sw_l2,sw_l3}}。
    按文件 mtime 缓存。无该库时返回 {}。"""
    global SW_CACHE
    p = _resolve_data_dir() / "sw_industry.sqlite3"
    if not p.exists():
        print(f"  [成分股] 申万映射库不存在: {p}")
        return {}
    mtime = p.stat().st_mtime
    if not force and SW_CACHE["rows"] and SW_CACHE["mtime"] == mtime:
        return SW_CACHE["rows"]
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    out = {}
    try:
        for code, name, l1, l2, l3 in conn.execute(
                "SELECT code, name, sw_l1, sw_l2, sw_l3 FROM sw_industry_map"):
            sym = _to_symbol(code)
            if sym:
                out[sym] = {"code": code, "name": name or "",
                            "sw_l1": l1 or "", "sw_l2": l2 or "", "sw_l3": l3 or ""}
    finally:
        conn.close()
    SW_CACHE = {"mtime": mtime, "rows": out}
    print(f"  [成分股] 载入申万映射 {len(out)} 只（as_of={_sw_as_of()}）")
    return out


def _sw_as_of():
    p = _resolve_data_dir() / "sw_industry.sqlite3"
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        v = conn.execute("SELECT MAX(as_of) FROM sw_industry_map").fetchone()[0]
        conn.close()
        return v or "-"
    except Exception:
        return "-"


def get_sector_members(sector):
    """按板块的申万规则（sectors[].sw: l1/l2/l3 + exclude_l2）返回成分股映射
    {symbol: {code, name, sw_l1, sw_l2, sw_l3}}。"""
    rule = sector.get("sw") or {}
    if not rule:
        return {}
    smap = load_sw_map()
    out = {}
    for sym, r in smap.items():
        ok = True
        for key in ("l1", "l2", "l3"):
            want = rule.get(key)
            if want and r["sw_" + key] not in want:
                ok = False
                break
        if not ok:
            continue
        for key in ("l1", "l2", "l3"):
            ex = rule.get("exclude_" + key)
            if ex and r["sw_" + key] in ex:
                ok = False
                break
        if ok:
            out[sym] = r
    return out


# ---------- 历史落库 ----------

# 历史行 upsert：以历史接口为权威覆盖 net/main；已有 amount 保留（历史接口无成交额字段），
# 接口行 name 为空时不覆盖已有名称。
_UPSERT_SQL = (
    "INSERT INTO industry_flow(date,symbol,name,net,main,amount) VALUES(?,?,?,?,?,0) "
    "ON CONFLICT(date,symbol) DO UPDATE SET "
    "net=excluded.net, main=excluded.main, "
    "name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE industry_flow.name END"
)


def _resolve_trade_date(now=None):
    """当日快照对应的交易日：交易日 09:30 之后取当日，其余（盘前/周末/节假日）取上一交易日。
    统一走 trading_session 交易日历；不能系统日期直接用，也不能拿库内 MAX(date) 当今天
    （库内最新日期滞后时会把今日快照反复写进旧日期，污染历史）。"""
    now = now or datetime.now()
    ok, _ = trading_session.is_trading_day(now)
    if ok and (now.hour * 60 + now.minute) >= 9 * 60 + 30:
        return now.strftime("%Y-%m-%d")
    return trading_session.prev_trading_day(now)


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
            conn.executemany(_UPSERT_SQL, [(d["date"], sym, "", d["net"], d["main"]) for d in hist])
            conn.commit()
            ok += 1
            if i % 100 == 0:
                print(f"    进度 {i}/{len(todo)}")
    covered = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM industry_flow")}
    _meta_set(conn, "backfilled_symbols", ",".join(sorted(covered)))
    print(f"  [历史] backfill 完成，成功 {ok} 只，库内覆盖 {len(covered)} 只")


def _append_daily(conn, flow_map, sector_members, trade_date=None):
    """用全市场快照更新当日数据。写入日由 _resolve_trade_date 决定（交易日历口径），
    不用库内 MAX(date)、也不用裸系统日期。"""
    all_symbols = {sym for m in sector_members.values() for sym in m}
    today = trade_date or _resolve_trade_date()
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


# ---------- 盘后定稿与历史回填 ----------

def _recent_trading_days(end_date, n):
    """end_date（含）往前数 n 个交易日（YYYY-MM-DD 列表，降序）。"""
    d = datetime.strptime(end_date, "%Y-%m-%d").date()
    out = []
    guard = 0
    while len(out) < n and guard < 400:
        if trading_session.is_trading_day(datetime.combine(d, datetime.min.time()))[0]:
            out.append(d.strftime("%Y-%m-%d"))
        d -= timedelta(days=1)
        guard += 1
    return out


def _coverage_report(conn, sector_members, end_date, days=None):
    """最近 days 个交易日的成分股覆盖检查。返回 (明细列表, 缺口日期列表)。
    缺整日或覆盖率低于 gap_ratio 都算缺口。"""
    days = days or max(HISTORY_DAYS, 20)
    all_symbols = {sym for m in sector_members.values() for sym in m}
    total = max(1, len(all_symbols))
    th = float((FF_CFG.get("postclose") or {}).get("gap_ratio", 0.9))
    span = _recent_trading_days(end_date, days)
    counts = dict(conn.execute(
        "SELECT date, COUNT(DISTINCT symbol) FROM industry_flow "
        "WHERE date>=? AND date<=? GROUP BY date",
        (span[-1] if span else end_date, end_date)).fetchall())
    detail, missing = [], []
    for d in span:
        cnt = counts.get(d, 0)
        ratio = round(cnt / total, 3)
        detail.append({"date": d, "covered": cnt, "ratio": ratio})
        if ratio < th:
            missing.append(d)
    return detail, missing


def refresh_history(conn, sector_members, keep_days=None, workers=None, target_date=None, progress_every=500):
    """用历史接口全量回填/修复成分股资金流（多线程，约 15-20 分钟）。
    权威覆盖 net/main（保留已有 amount），补齐缺失日期行；返回统计。"""
    import concurrent.futures
    keep_days = max(1, int(keep_days or KEEP_DAYS))
    name_map = {}
    for m in (sector_members.values() if isinstance(sector_members, dict) else sector_members):
        for sym, info in m.items():
            if sym not in name_map:
                name_map[sym] = info.get("name", "")
    all_symbols = sorted(name_map)
    workers = max(2, min(24, int(workers or FF_CFG.get("backfill_workers", 8))))
    t0 = time.time()
    stats = {"symbols": len(all_symbols), "ok": 0, "failed": 0, "rows": 0,
             "target_date": target_date or "", "target_covered": 0,
             "workers": workers, "keep_days": keep_days}
    failed = []
    print(f"  [历史回填] {len(all_symbols)} 只 × 最近 {keep_days} 个交易日（{workers} 并发）…")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fetch_stock_history, sym, keep_days): sym for sym in all_symbols}
        for i, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            sym = futures[fut]
            try:
                hist = fut.result()
            except Exception:
                hist = []
            if hist:
                conn.executemany(_UPSERT_SQL, [
                    (d["date"], sym, name_map.get(sym, ""), d["net"], d["main"]) for d in hist
                ])
                conn.commit()
                stats["ok"] += 1
                stats["rows"] += len(hist)
                if target_date:
                    for d in hist:
                        if d["date"] == target_date:
                            stats["target_covered"] += 1
                            break
            else:
                stats["failed"] += 1
                failed.append(sym)
            if i % progress_every == 0:
                print(f"    [历史回填] {i}/{len(all_symbols)} 成功 {stats['ok']} 失败 {stats['failed']} "
                      f"用时 {time.time() - t0:.0f}s")
    stats["elapsed_s"] = round(time.time() - t0, 1)
    stats["failed_sample"] = failed[:10]
    row = conn.execute("SELECT MAX(date) FROM industry_flow").fetchone()
    if row and row[0]:
        stats["last_date"] = row[0]
        _meta_set(conn, "last_date", row[0])
    _meta_set(conn, "last_history_refresh", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print(f"  [历史回填] 完成：成功 {stats['ok']} / 失败 {stats['failed']}，"
          f"目标日覆盖 {stats['target_covered']} 只，用时 {stats['elapsed_s']}s")
    return stats


def _acquire_refresh_lock():
    """历史回填单实例文件锁（进程级，避免定时/手动并发重复跑）。"""
    import fcntl
    os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
    fp = open(os.path.join(BASE, "logs", "fund_flow_refresh.lock"), "w", encoding="utf-8")
    try:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fp.close()
        return None
    fp.write(str(os.getpid()))
    fp.flush()
    return fp


def _spawn_refresh(target_date=""):
    """后台子进程执行历史回填（约 15-20 分钟），不阻塞调用方。日志 logs/fund_flow_refresh.log。"""
    import subprocess
    import sys
    log_dir = os.path.join(BASE, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "fund_flow_refresh.log")
    cmd = [sys.executable, os.path.join(BASE, "fund_flow.py"), "--refresh-history"]
    if target_date:
        cmd += ["--date", target_date]
    with open(log_path, "a", encoding="utf-8") as lf:
        lf.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] spawn 历史回填 target={target_date}\n")
        lf.flush()
        proc = subprocess.Popen(cmd, stdout=lf, stderr=lf, start_new_session=True, cwd=BASE)
    return {"pid": proc.pid, "log": log_path}


def run_history_refresh(target_date=None, workers=None, trigger="manual"):
    """历史回填入口（CLI / 后台子进程）：拉历史 → 落库 → 用新数据重建 fund_flow.json。"""
    lock = _acquire_refresh_lock()
    if lock is None:
        print("  [历史回填] 已有回填进程在跑，跳过")
        return {"skipped": True, "reason": "已有回填进程在跑"}
    with runlog.trace("fund_flow", "refresh_history", trigger=trigger,
                      input={"target_date": target_date or "", "workers": workers}) as t:
        conn = _init_db()
        try:
            sector_members = {s["key"]: get_sector_members(s) for s in SECTORS}
            stats = refresh_history(conn, sector_members, keep_days=KEEP_DAYS,
                                    workers=workers, target_date=target_date)
        finally:
            conn.close()
            try:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            except Exception:
                pass
        r = build(trigger=trigger)
        stats["rebuilt_data_date"] = r.get("data_date")
        stats["rebuilt_is_final"] = r.get("is_final")
        t.set_output(stats)
        if stats.get("failed", 0) and stats["failed"] > stats.get("symbols", 0) * 0.05:
            t.set_status("degraded")
        return stats


POSTCLOSE_STATE = os.path.join(BASE, "postclose_state.json")


def _load_postclose_state():
    try:
        with open(POSTCLOSE_STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_postclose_state(state):
    tmp = POSTCLOSE_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, POSTCLOSE_STATE)


def postclose(trigger="postclose", spawn_refresh=True):
    """盘后定稿：收盘后重拉最终快照写到正确交易日（含成交额），再查最近交易日覆盖缺口，
    有缺口（缺整日/覆盖率不足）则拉起后台历史回填。供 15:10 后台线程与 17:00 盘后 SOP 共用。"""
    with runlog.trace("fund_flow", "postclose", trigger=trigger, input={"spawn_refresh": spawn_refresh}) as t:
        r = build(force_cache=True, trigger=trigger)
        date = r.get("data_date") or _resolve_trade_date()
        conn = _init_db()
        try:
            sector_members = {s["key"]: get_sector_members(s) for s in SECTORS}
            coverage, missing = _coverage_report(conn, sector_members, date, days=max(HISTORY_DAYS, 20))
        finally:
            conn.close()
        out = {
            "data_date": date, "is_final": r.get("is_final"),
            "stale": r.get("stale"),
            "coverage": coverage, "missing_dates": missing,
            "refresh_spawned": None,
        }
        if missing and spawn_refresh:
            out["refresh_spawned"] = _spawn_refresh(date)
            print(f"  [历史回填] 覆盖缺口 {missing}，已拉起后台回填 pid={out['refresh_spawned']['pid']}")
        elif missing:
            print(f"  [历史回填] 覆盖缺口 {missing}（未拉起后台回填，请手动 --refresh-history）")
        t.set_output({"data_date": date, "is_final": r.get("is_final"), "stale": r.get("stale"),
                      "missing_dates": missing, "coverage_min": min([c["ratio"] for c in coverage] or [0]),
                      "refresh_spawned": bool(out["refresh_spawned"])})
        if not r.get("is_final"):
            t.set_status("degraded")
        return out


def postclose_if_due(trigger="scheduler", now=None):
    """后台线程每轮调用：交易日到点（fund_flow.postclose.time，默认 15:10）且当日未定稿则执行一次。"""
    cfg = FF_CFG.get("postclose") or {}
    if not cfg.get("enabled", True):
        return {"skipped": True, "reason": "postclose disabled"}
    now = now or datetime.now()
    ok_day, _ = trading_session.is_trading_day(now)
    if not ok_day:
        return {"skipped": True, "reason": "非交易日"}
    try:
        hh, mm = [int(x) for x in str(cfg.get("time", "15:10")).split(":")]
    except (TypeError, ValueError):
        hh, mm = 15, 10
    if now.hour * 60 + now.minute < hh * 60 + mm:
        return {"skipped": True, "reason": "未到定稿时间"}
    trade_date = _resolve_trade_date(now)
    state = _load_postclose_state()
    if state.get("last_date") == trade_date:
        return {"skipped": True, "reason": "当日已定稿", "data_date": trade_date}
    r = postclose(trigger=trigger)
    if r.get("data_date") == trade_date and r.get("is_final"):
        _save_postclose_state({"last_date": trade_date,
                               "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                               "missing_dates": r.get("missing_dates") or []})
    return r


def _sector_daily_series(conn, sector, latest_date, days):
    """按板块成分股加总，返回最近 days 个交易日序列（降序）。
    用临时表 JOIN 避免成分股数超过 SQLite 变量上限（大板块 500 只）。"""
    syms = list(sector.get("_members", {}).keys())
    if not syms:
        return []
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _sector_syms(symbol TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _sector_syms")
    conn.executemany("INSERT OR IGNORE INTO _sector_syms(symbol) VALUES(?)", [(s,) for s in syms])
    rows = conn.execute(
        "SELECT f.date, SUM(f.net), SUM(f.main), SUM(f.amount) FROM industry_flow f "
        "JOIN _sector_syms t ON t.symbol=f.symbol "
        "WHERE f.date<=? GROUP BY f.date ORDER BY f.date DESC LIMIT ?",
        (latest_date, days)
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


def _rank_0_100(rows, key):
    ordered = sorted(range(len(rows)), key=lambda i: float(rows[i].get(key) or 0))
    out = [50.0] * len(rows)
    if len(rows) <= 1:
        return out
    for rank, index in enumerate(ordered):
        out[index] = rank / (len(rows) - 1) * 100
    return out


def _apply_opportunity_scores(sectors, stale=False):
    """板块观察优先级：资金持续性为主，叠加价格确认与位置，避免只按净流入追高。"""
    if not sectors:
        return
    flow_ranks = _rank_0_100(sectors, "today_main")
    for i, item in enumerate(sectors):
        d3, d5 = item.get("d3") or {}, item.get("d5") or {}
        trend = item.get("trend") or "震荡"
        if trend == "持续增强":
            persistence = 100
        elif trend in ("转为增强", "增强"):
            persistence = 82
        elif trend == "震荡":
            persistence = 52
        elif trend in ("转为减弱", "减弱"):
            persistence = 28
        elif trend == "持续减弱":
            persistence = 8
        else:
            persistence = 45
        recent_flow = float(d3.get("recent") or 0) + float(d5.get("recent") or 0)
        if recent_flow > 0:
            persistence = min(100, persistence + 8)
        elif recent_flow < 0:
            persistence = max(0, persistence - 12)

        change = float(item.get("change") or 0)
        # 板块微涨且资金正流入是较好的观察形态；大幅急涨会因追高风险扣分。
        price_confirm = max(0, min(100, 58 + change * 7))
        if change > 4:
            price_confirm -= min(35, (change - 4) * 7)
        if change < -3:
            price_confirm -= min(30, (-change - 3) * 6)
        pos = item.get("position") or {}
        pos_pct = pos.get("pos_pct")
        if pos_pct is None:
            location = 50
        else:
            pos_pct = float(pos_pct)
            location = max(0, 100 - max(0, pos_pct - 65) * 2.2 - max(0, 18 - pos_pct) * 1.2)
        score = round(0.38 * flow_ranks[i] + 0.27 * persistence + 0.18 * price_confirm + 0.17 * location)

        action = pos.get("action") or "观望"
        reasons = [f"主力净流入 {float(item.get('today_main') or 0):+.2f} 亿",
                   f"资金趋势 {trend}", f"板块涨跌 {change:+.2f}%"]
        if pos_pct is not None:
            reasons.append(f"行业位置 {float(pos_pct):.0f}/100")
        if action in ("规避", "减仓警惕") or (trend == "持续减弱" and float(item.get("today_main") or 0) < 0):
            label = "风险规避"
        elif stale:
            label = "数据延迟"
        elif score >= 70 and change <= 4 and (pos_pct is None or float(pos_pct) < 82):
            label = "重点观察"
        elif score >= 55:
            label = "等待确认"
        else:
            label = "暂不关注"
        risk = ""
        if change > 4 or (pos_pct is not None and float(pos_pct) >= 75):
            risk = "短线涨幅或位置偏高，等回踩确认"
        elif trend in ("减弱", "转为减弱", "持续减弱"):
            risk = "资金趋势走弱，等待重新转强"
        elif stale:
            risk = "数据源未齐，当前只看历史快照"
        item["opportunity_score"] = score
        item["opportunity"] = {"status": label, "reasons": reasons[:4], "risk": risk,
                               "position_action": action, "position_pct": pos_pct}


# ---------- 成分股排名 ----------

def build_stock_rank(sector, flow_map, quotes, force=False):
    """成分股相对资金流 TopN。核心=资金强度(主力净额/流通市值×1000‰)。
    flow_map=新浪资金流快照（r0_net/netamount），quotes=新浪行情快照（nmc/trade/changepercent/turnoverratio）。"""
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
        q = quotes.get(sym) or {}
        try:
            r0_net = float(f.get("r0_net", 0))
            net = float(f.get("netamount", 0))
            amount = float(f.get("amount", 0))
            nmc = float(q.get("nmc", 0) or 0) * 1e4  # 万元 -> 元
            if nmc <= 0:
                # 行情缺 nmc 时用成交额/换手率回退估算（误差约 1%）
                tr = float(q.get("turnoverratio", 0) or 0)
                nmc = amount / (tr / 100.0) if tr > 0 and amount > 0 else 0
        except (ValueError, TypeError):
            continue
        if nmc <= 0 or amount < min_amount:
            continue
        rows.append({
            "code": sym,
            "name": q.get("name") or m.get("name", ""),
            "price": round(float(q.get("trade", 0) or 0), 2),
            "change": round(float(q.get("changepercent", 0) or 0), 2),
            "main_net": round(r0_net / 1e8, 3),
            "net": round(net / 1e8, 3),
            "amount": round(amount / 1e8, 3),
            "float_cap": round(nmc / 1e8, 1),
            "intensity": round(r0_net / nmc * scale, 3),
            "main_ratio": round(r0_net / amount * 100, 2),
            "turnover": round(float(q.get("turnoverratio", 0) or 0), 2),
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


def fetch_sector_changes(members_by_sector, trade_date=None, prev_date=None):
    """用本地 a_share_history 的 stock_daily 算板块等权涨跌幅（切换前复权口径）。
    返回 ({sector_key: change_pct}, trade_date, prev_date)。
    qfq_close 相邻日比值含分红（除息调整）；成分股无当日行情（停牌/新股）时跳过。"""
    p = _resolve_data_dir() / "a_share_history.sqlite3"
    if not p.exists():
        print(f"  [涨跌幅] 本地行情库不存在: {p}")
        return {}, None, None
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    try:
        if trade_date is None:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM stock_daily ORDER BY trade_date DESC LIMIT 2"
            ).fetchall()
            if len(rows) < 2:
                return {}, None, None
            trade_date, prev_date = rows[0][0], rows[1][0]
        elif prev_date is None:
            r = conn.execute(
                "SELECT trade_date FROM stock_daily WHERE trade_date<? ORDER BY trade_date DESC LIMIT 1",
                (trade_date,)).fetchone()
            if not r:
                return {}, trade_date, None
            prev_date = r[0]
        quotes = {}
        for code, d, qc in conn.execute(
                "SELECT code, trade_date, qfq_close FROM stock_daily WHERE trade_date IN (?,?)",
                (trade_date, prev_date)):
            quotes.setdefault(code, {})[d] = qc
    finally:
        conn.close()
    out = {}
    for key, members in members_by_sector.items():
        rets = []
        for sym in members:
            code = str(sym)[2:] if str(sym)[:2] in ("sh", "sz", "bj") else str(sym)
            v = quotes.get(code)
            if not v:
                continue
            c1, c0 = v.get(trade_date), v.get(prev_date)
            if c1 and c0 and c0 > 0:
                rets.append(c1 / c0 - 1.0)
        out[key] = round(sum(rets) / len(rets) * 100.0, 2) if rets else 0.0
    return out, trade_date, prev_date


def sector_changes_from_quotes(members_by_sector, quotes):
    """用行情快照（新浪 changepercent）算板块等权涨跌幅兜底。
    本地 stock_daily 还没回填当日时（盘中 / 盘后自动化跑之前），避免整板被判「数据延迟」。
    返回 {sector_key: change_pct}；全部板块都没数据时返回 {}。"""
    out = {}
    for key, members in (members_by_sector or {}).items():
        rets = []
        for sym in (members or {}):
            q = quotes.get(sym) or {}
            cp = q.get("changepercent")
            if cp is None or cp == "":
                continue
            try:
                rets.append(float(cp))
            except (TypeError, ValueError):
                continue
        if rets:
            out[key] = round(sum(rets) / len(rets), 2)
    return out


CLOSE_FINAL_MIN = 15 * 60 + 5  # 15:05 之后当日数据视为收盘定稿


def _is_final_day(date_str, now=None):
    """数据日期是否为收盘定稿：早于今天，或就是今天且已过收盘（15:05）。
    盘后 15:10 定稿时当日即置 True，次日 08:30 盘前简报读到的仍是 True，不会被误判成盘中快照。"""
    if not date_str:
        return False
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    if date_str < today:
        return True
    if date_str == today:
        return (now.hour * 60 + now.minute) >= CLOSE_FINAL_MIN
    return False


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

_build_lock = threading.Lock()


def build(force=False, force_cache=False, trigger="auto"):
    """构建板块资金流快照（单飞锁：定时/手动/评分并发时串行执行，避免覆盖与库锁冲突）。"""
    with _build_lock:
        with runlog.trace("fund_flow", "build", trigger=trigger,
                          input={"force": force, "force_cache": force_cache,
                                 "cache_ttl_seconds": CACHE_TTL}) as t:
            r = _build_inner(force=force, force_cache=force_cache)
            sectors = r.get("sectors") or []
            t.set_output({
                "updated_at": r.get("updated_at"), "data_date": r.get("data_date"),
                "is_final": r.get("is_final"), "stale": r.get("stale"),
                "sectors": len(sectors),
                "top_focus": [s.get("name") for s in sectors[:5]],
                "total_today_main_yi": round(sum(float(s.get("today_main") or 0) for s in sectors), 2),
                "data_quality": {k: (v or {}).get("status")
                                 for k, v in (r.get("data_quality") or {}).items()},
                "premarket": bool(r.get("premarket")),
            })
            if r.get("stale"):
                t.set_status("degraded")
            return r


def _build_inner(force=False, force_cache=False):
    """构建板块资金流快照。

    force=True：穿透全部缓存并全量 backfill（手动重建历史时用，较慢）。
    force_cache=True：只穿透「当日资金流/行情」缓存，不触发全量 backfill——
      盘中 15 分钟采集专用，既有历史覆盖逻辑不变，不会污染历史表。
    """
    result = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "新浪资金流（成分股加总）+ 申万行业分类（本地）+ stock_daily 等权涨跌",
        "method": "板块成分=本地申万分类(sw_industry_map)；净流入=成分股主力净额(r0_net)加总；涨跌幅=成分股等权（前复权含分红）",
        "sectors": [],
    }
    conn = _init_db()
    try:
        flow_map = fetch_all_stock_flow(force=force or force_cache)
        quotes = fetch_all_quotes(force=force or force_cache)
        result["data_quality"] = {"flow": dict(FETCH_STATUS.get("flow") or {}),
                                  "quotes": dict(FETCH_STATUS.get("quotes") or {})}

        sector_members = {}
        for s in SECTORS:
            sector_members[s["key"]] = get_sector_members(s)
            print(f"  [成分股] {s['name']}: {len(sector_members[s['key']])} 只")

        _backfill(conn, sector_members, force=force)  # force_cache 不触发全量 backfill

        flow_status = (result["data_quality"].get("flow") or {}).get("status")
        if flow_status == "fresh":
            latest_date = _append_daily(conn, flow_map, sector_members)
        else:
            # 快照拉取失败时返回的是旧缓存/空表，写入会把旧数据盖到今天：直接跳过写库
            row = conn.execute("SELECT MAX(date) FROM industry_flow").fetchone()
            latest_date = row[0] if row and row[0] else _resolve_trade_date()
            print(f"  [历史] 快照源不可用（{flow_status}），跳过写库，沿用库内日期 {latest_date}")
        result["data_date"] = latest_date
        result["is_final"] = _is_final_day(latest_date)
        result["data_quality"]["industry_map"] = {
            "status": "fresh" if any(sector_members.values()) else "missing",
            "asof": _sw_as_of(),
        }
        result["stale"] = any((result["data_quality"].get(k) or {}).get("status") != "fresh"
                              for k in ("flow", "quotes", "industry_map"))

        changes, chg_date, chg_prev = fetch_sector_changes(sector_members)
        price_src = "stock_daily"
        if not (chg_date == latest_date and changes):
            # 本地日线未到最新资金流日期（盘中 / 盘后回填前）：用实时行情快照兜底，避免全部板块误判「数据延迟」
            live_changes = sector_changes_from_quotes(sector_members, quotes) if flow_status == "fresh" else {}
            if live_changes:
                changes, price_src = live_changes, "live_quotes"
                chg_date = latest_date
                print("  [涨跌幅] 本地日线未到当日，改用实时行情快照计算板块等权涨跌")
        price_status = "fresh" if (chg_date == latest_date and changes) else ("stale" if chg_date else "missing")
        result["data_quality"]["local_price"] = {
            "status": price_status,
            "asof": chg_date,
            "source": price_src,
        }
        if chg_date:
            result["change_date"] = chg_date
            if chg_date != latest_date:
                print(f"  [涨跌幅] 行情日期 {chg_date} 与资金流日期 {latest_date} 不一致")
                result["stale"] = True
        if price_status != "fresh":
            result["stale"] = True

        need = max(HISTORY_DAYS, 20)  # 近20日趋势图（3/5日窗口仍取前段，不受影响）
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
                "_members": s["_members"],  # 供位置研判合成行业日K，落盘前端忽略
                "date": today["date"],
                "change": changes.get(s["key"], 0.0),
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
                "trend_20d": [
                    {"date": h["date"], "net": round(h["net"] / 1e8, 3),
                     "main": round(h["main"] / 1e8, 3), "amount": round(h["amount"] / 1e8, 3)}
                    for h in series[:20]
                ],
            }
            item["stocks"] = build_stock_rank(s, flow_map, quotes, force=force)
            result["sectors"].append(item)
            print(f"  {s['name']:<8} 涨跌{item['change']:+.2f}% 主力{item['today_main']:+.3f}亿 "
                  f"净{item['today_net']:+.3f}亿 3日{item['d3']['trend'] if d3 else '-'} "
                  f"5日{item['d5']['trend'] if d5 else '-'}")

        result["sectors"].sort(key=lambda x: x["today_main"], reverse=True)

        # 行业位置研判：成分股等权合成行业日 K，判断能不能追/要不要减仓
        try:
            import position
            position.build_positions(result["sectors"])
        except Exception as e:
            print(f"  [位置] 研判模块失败（不影响资金流主数据）: {type(e).__name__} {e}")
        finally:
            # _members 仅供研判合成 K 线，不落盘（避免 JSON 膨胀数倍）
            for s in result["sectors"]:
                s.pop("_members", None)

        _apply_opportunity_scores(result["sectors"], stale=result.get("stale", False))
        result["sectors"].sort(key=lambda x: x.get("opportunity_score", 0), reverse=True)
        result["opportunity_summary"] = {
            "focus": [s["name"] for s in result["sectors"][:5]],
            "method": "资金强度与持续性 65% · 价格确认 18% · 板块位置 17%",
            "notice": "观察优先级不等同于买入信号；请结合盘中承接、指数环境与个人风控确认",
        }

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
    import argparse
    ap = argparse.ArgumentParser(description="板块资金流构建 / 盘后定稿 / 历史回填")
    ap.add_argument("--postclose", action="store_true",
                    help="盘后定稿：重拉最终快照写到正确交易日，检查覆盖缺口并自动拉起后台回填")
    ap.add_argument("--no-spawn", action="store_true", help="配合 --postclose：发现缺口只报告，不拉起后台回填")
    ap.add_argument("--refresh-history", action="store_true",
                    help="用历史接口全量回填成分股资金流（约 15-20 分钟）并重建 fund_flow.json")
    ap.add_argument("--date", default="", help="配合 --refresh-history：目标校验日期 YYYY-MM-DD")
    ap.add_argument("--workers", type=int, default=0, help="回填并发线程数（默认读 monitor_rules.json）")
    args = ap.parse_args()
    if args.refresh_history:
        run_history_refresh(args.date or None, workers=args.workers or None, trigger="cli")
    elif args.postclose:
        postclose(trigger="cli", spawn_refresh=not args.no_spawn)
    else:
        build()
