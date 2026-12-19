#!/usr/bin/env python3
"""
个股盯盘本地 K 线库 —— 落在 data-infra 的统一数据目录下

为什么需要它
------------
原先研判按独立周期重新拉一次全量 K 线，与报价刷新不同步，
用户看到的是「最新价格 + 上一轮的技术面」。改为：
  · 历史 K 线持久化到 SQLite（data-infra 数据目录），添加标的时一次性 backfill；
  · 每轮报价到达后，只做增量同步（拉最近几根）+ 用最新报价合成 live bar；
  · 研判读本地库，即时计算，与报价同一时间戳。

库文件：{data_dir}/watchlist_bars.sqlite3（独立于 ict_history 等现有库，不改动它们）
数据目录解析顺序与 data-infra 一致：
  1. 环境变量 QUANTDATA_DATA_DIR
  2. data-infra 的 config.resolve_data_dir()（若可导入）
  3. /Users/yans67/Documents/小盘量化/data
"""
import os
import sys
import sqlite3
import threading
from pathlib import Path
from datetime import datetime, timedelta

DATA_DIR = None
DB_PATH = None
_lock = threading.RLock()

PERIODS = ("1D", "60m", "15m", "5m")

# 首次 backfill 拉多少根：15m 480 根≈30 个交易日（近 1.5 个月），5m 900 根≈19 个交易日，
# 60m 240 根≈60 个交易日，1D 120 根≈半年。研判窗口按「至少近一个月」取数。
BACKFILL_DATALEN = {"1D": 120, "60m": 240, "15m": 480, "5m": 900}


def resolve_data_dir():
    global DATA_DIR, DB_PATH
    if DATA_DIR:
        return DATA_DIR
    override = os.environ.get("QUANTDATA_DATA_DIR", "").strip()
    if override:
        DATA_DIR = Path(override).expanduser().resolve()
    else:
        DATA_DIR = None
        infra_src = "/Users/yans67/Documents/小盘量化/data-infra/src"
        if os.path.isdir(infra_src) and infra_src not in sys.path:
            sys.path.insert(0, infra_src)
        try:
            from quantdata import config as _cfg
            DATA_DIR = _cfg.resolve_data_dir()
        except Exception:
            DATA_DIR = Path("/Users/yans67/Documents/小盘量化/data")
        if not DATA_DIR.exists():
            DATA_DIR = Path("/Users/yans67/Documents/小盘量化/data")
    DB_PATH = DATA_DIR / "watchlist_bars.sqlite3"
    return DATA_DIR


def db_path():
    resolve_data_dir()
    return DB_PATH


def _connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def init_db():
    with _lock:
        with _connect() as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS bars (
                    symbol TEXT NOT NULL,
                    period TEXT NOT NULL,
                    bar_time TEXT NOT NULL,
                    open REAL, high REAL, low REAL, close REAL, volume REAL,
                    source TEXT DEFAULT '',
                    updated_at TEXT DEFAULT '',
                    PRIMARY KEY (symbol, period, bar_time)
                )
            """)
            con.execute("""
                CREATE INDEX IF NOT EXISTS idx_bars_symbol_period_time
                ON bars (symbol, period, bar_time)
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS symbols (
                    symbol TEXT PRIMARY KEY,
                    market TEXT, name TEXT, periods TEXT,
                    last_sync TEXT, note TEXT
                )
            """)


def upsert_bars(symbol, period, bars, source=""):
    """写入/更新 K 线。bars: [{day, open, high, low, close, volume}]"""
    if not bars:
        return 0
    init_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [(symbol, period, b["day"], b.get("open"), b.get("high"),
             b.get("low"), b.get("close"), b.get("volume", 0), source, now)
            for b in bars if b.get("day")]
    with _lock:
        with _connect() as con:
            con.executemany("""
                INSERT INTO bars (symbol, period, bar_time, open, high, low, close, volume, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, period, bar_time) DO UPDATE SET
                    open=excluded.open, high=excluded.high, low=excluded.low,
                    close=excluded.close, volume=excluded.volume,
                    source=excluded.source, updated_at=excluded.updated_at
            """, rows)
            con.execute("""
                INSERT INTO symbols (symbol, market, periods, last_sync)
                VALUES (?, '', ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET periods=excluded.periods, last_sync=excluded.last_sync
            """, (symbol, ",".join(PERIODS), now))
    return len(rows)


def read_bars(symbol, period, limit=120):
    """读取最近 limit 根（时间正序）。"""
    init_db()
    with _lock:
        with _connect() as con:
            rows = con.execute("""
                SELECT bar_time, open, high, low, close, volume
                FROM bars WHERE symbol=? AND period=?
                ORDER BY bar_time DESC LIMIT ?
            """, (symbol, period, limit)).fetchall()
    return [{"day": r[0], "open": r[1], "high": r[2], "low": r[3],
             "close": r[4], "volume": r[5] or 0} for r in reversed(rows)]


def status(symbol):
    init_db()
    with _lock:
        with _connect() as con:
            rows = con.execute("""
                SELECT period, count(*), max(bar_time) FROM bars
                WHERE symbol=? GROUP BY period ORDER BY period
            """, (symbol,)).fetchall()
    return [{"period": r[0], "count": r[1], "latest": r[2]} for r in rows]


def has_data(symbol, min_count=20):
    st = status(symbol)
    return any(r["count"] >= min_count for r in st)


def backfill(symbol, quote_key=None, force=False):
    """
    为标的补齐四个周期历史；已有足够数据则只做增量。
    quote_key: watchlist 的 key；OKX 标的形如 okx_BTC-USDT。
    返回 {period: count}。
    """
    import technical
    import okx
    key = quote_key or symbol
    is_okx = key.startswith("okx_")
    inst = key[4:] if is_okx else key
    out = {}
    for period in PERIODS:
        # 按当前周期判断数据是否足够：不能因为日线有数据就跳过缺失的 5m/15m
        if not force and len(read_bars(symbol, period, 120)) >= 20 and not _stale(symbol, period):
            out[period] = len(read_bars(symbol, period, 120))
            continue
        try:
            if is_okx:
                # OKX 的 60 分钟周期名是 1H，不是 60m
                okx_bar = "1H" if period == "60m" else period
                bars = okx.fetch_kline(inst, bar=okx_bar, limit=120)
                src = "okx"
            else:
                if period == "1D":
                    bars = technical.fetch_kline(key, datalen=BACKFILL_DATALEN["1D"])
                else:
                    bars = technical.fetch_intraday_kline(
                        key, scale={"60m": 60, "15m": 15, "5m": 5}[period],
                        datalen=BACKFILL_DATALEN[period])
                src = "sina"
            out[period] = upsert_bars(symbol, period, bars, src)
        except Exception as e:
            print(f"[历史库] backfill 失败 {symbol} {period}: {type(e).__name__} {str(e)[:60]}")
            out[period] = 0
    return out


def sync_incremental(symbol, quote_key=None, force=False):
    """
    增量同步：只拉最近几根 K 线更新本地库。
    按周期 TTL 节流（1D 30分 / 60m 5分 / 15m 45秒 / 5m 20秒），
    避免每轮报价都打 4 个周期接口。
    """
    import time
    import technical
    import okx
    key = quote_key or symbol
    is_okx = key.startswith("okx_")
    inst = key[4:] if is_okx else key
    ttl = {"1D": 1800, "60m": 300, "15m": 45, "5m": 20}
    st = {r["period"]: r for r in status(symbol)}
    result = {}
    for period in PERIODS:
        row = st.get(period)
        if not force and row and row["latest"]:
            try:
                dt = datetime.strptime(row["latest"], "%Y-%m-%d %H:%M:%S")
                age = (datetime.now() - dt).total_seconds()
                # 已完成 K 线的时间戳可能落后一个周期，留一个周期余量
                if age < ttl[period] + {"1D": 86400, "60m": 3600, "15m": 900, "5m": 300}[period]:
                    result[period] = row["count"]
                    continue
            except Exception:
                pass
        try:
            if is_okx:
                okx_bar = "1H" if period == "60m" else period
                bars = okx.fetch_kline_cached(inst, bar=okx_bar, limit=5)
            else:
                if period == "1D":
                    bars = technical.fetch_kline_cached(key, datalen=5)
                else:
                    bars = technical.fetch_intraday_cached(
                        key, scale={"60m": 60, "15m": 15, "5m": 5}[period], datalen=5)
            result[period] = upsert_bars(symbol, period, bars, "incremental")
        except Exception as e:
            print(f"[历史库] 增量失败 {symbol} {period}: {type(e).__name__} {str(e)[:50]}")
    return result


def _stale(symbol, period, max_age_minutes=20):
    st = {r["period"]: r for r in status(symbol)}
    r = st.get(period)
    if not r or not r["latest"]:
        return True
    try:
        dt = datetime.strptime(r["latest"], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - dt).total_seconds() > max_age_minutes * 60
    except Exception:
        return True


def _cn_session(now):
    """A股连续竞价时段（含 11:30 / 15:00 收尾），集合竞价与午休不算。"""
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)


def _cn_bar_end(now, period):
    """A股分钟 K 的标签是"周期结束时刻"（5m 的 15:00、60m 的 10:30/11:30/14:00/15:00）。

    新浪/腾讯返回的分钟 K 用结束时刻标记，live bar 必须跟着用结束时刻，
    否则会把已经走完的上一根 K 当成当前 K 覆盖掉，或者凭空造出 10:00 这种不存在的 60m 标签。
    """
    hm = now.hour * 60 + now.minute
    if period == "60m":
        if hm < 10 * 60 + 30:
            return now.replace(hour=10, minute=30, second=0, microsecond=0)
        if hm < 11 * 60 + 30:
            return now.replace(hour=11, minute=30, second=0, microsecond=0)
        if hm == 11 * 60 + 30:
            return now.replace(hour=11, minute=30, second=0, microsecond=0)
        if hm < 14 * 60:
            return now.replace(hour=14, minute=0, second=0, microsecond=0)
        return now.replace(hour=15, minute=0, second=0, microsecond=0)

    step = 15 if period == "15m" else 5
    if hm >= 15 * 60:
        return now.replace(hour=15, minute=0, second=0, microsecond=0)
    if 11 * 60 + 30 <= hm < 13 * 60:
        return now.replace(hour=11, minute=30, second=0, microsecond=0)
    base = now.replace(second=0, microsecond=0)
    slot = base + timedelta(minutes=step - (base.minute % step))
    slot_hm = slot.hour * 60 + slot.minute
    if slot_hm > 11 * 60 + 30 and slot.hour < 13:
        return slot.replace(hour=11, minute=30)
    if slot_hm > 15 * 60:
        return slot.replace(hour=15, minute=0)
    return slot


def live_bar(quote, period, bars=None, symbol=""):
    """用最新报价合成当前周期的实时 bar，使研判与报价同一时刻。

    关键约束：只允许改 close（以及用最新价扩展 high/low），不能拿"当日最高/最低"
    去填充 5/15/60 分钟 bar——那会让最后一根分钟 K 出现整日振幅，制造假摆动点。
    A股收盘后/午休/集合竞价不合成分钟 bar，直接用最后一根已完成 K 线。
    """
    try:
        price = float(quote.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    # 用报价自身的时间定位 bar，而不是服务器当前时间：
    # 收盘后 A 股报价仍停留在上一交易日 15:00，若用 now 会凭空生成一根当天的幽灵 K 线。
    now = None
    qdate = str(quote.get("quote_date") or "").strip()
    qtime = str(quote.get("quote_time") or "").strip()
    if qdate:
        try:
            now = datetime.strptime(qdate + " " + (qtime or "00:00:00")[:8], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            now = None
    if now is None:
        now = datetime.now()

    is_okx = str(symbol).startswith("okx_")
    if period != "1D" and not is_okx and not _cn_session(now):
        return None

    if period == "1D":
        # 日线源数据有"2026-12-04"和"2026-12-04 00:00:00"两种格式，
        # live bar 必须跟随已有格式，否则同一天会被追加成两根日 K。
        day = now.strftime("%Y-%m-%d")
        if bars and len(str(bars[-1].get("day") or "")) > 10:
            day = now.strftime("%Y-%m-%d 00:00:00")
    elif period == "60m":
        slot = (now.replace(minute=0, second=0, microsecond=0) if is_okx
                else _cn_bar_end(now, "60m"))
        day = slot.strftime("%Y-%m-%d %H:%M:%S")
    elif period == "15m":
        slot = (now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0) if is_okx
                else _cn_bar_end(now, "15m"))
        day = slot.strftime("%Y-%m-%d %H:%M:%S")
    else:
        slot = (now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0) if is_okx
                else _cn_bar_end(now, "5m"))
        day = slot.strftime("%Y-%m-%d %H:%M:%S")

    base = None
    if bars and str(bars[-1].get("day") or "") == day:
        base = bars[-1]

    if base:
        # 已完成/正在生长的同一根 K：保留 open，close 用最新价，high/low 只向外扩展
        o = float(base.get("open") or price)
        h = max(float(base.get("high") or price), price)
        l = min(float(base.get("low") or price), price)
        v = base.get("volume") or 0
    else:
        # 当前周期还没有 K：开一根平价 bar，绝不借用当日振幅
        o = h = l = price
        v = 0
        if period == "1D":
            o = float(quote.get("open") or price)
            h = max(price, float(quote.get("high") or price))
            l = min(price, float(quote.get("low") or price))
            v = float(quote.get("volume") or 0)
        elif not is_okx and day.endswith("09:30:00"):
            # 当天第一根 5/15 分钟 K，用当日开盘价作为 open
            o = float(quote.get("open") or price)
            h = max(o, price)
            l = min(o, price)

    return {"day": day, "open": o, "high": h, "low": l, "close": price, "volume": v}


def series(symbol, period, limit=120, quote=None, live=True):
    """读本地历史；若有实时报价，把最后一根替换为 live bar（或追加）。"""
    bars = read_bars(symbol, period, limit)
    if not live or quote is None:
        return bars
    lb = live_bar(quote, period, bars=bars, symbol=symbol)
    if not lb:
        return bars
    # 报价比本地最后一根还旧（例如非交易时段复用了过期快照），不要倒序追加
    if bars and lb["day"] < bars[-1]["day"]:
        return bars
    if bars and bars[-1]["day"] == lb["day"]:
        bars[-1] = lb
    else:
        bars.append(lb)
        bars = bars[-limit:]
    return bars


if __name__ == "__main__":
    init_db()
    print("data dir:", resolve_data_dir())
    print("db:", db_path())
    for s in ["sh688018", "okx_BTC-USDT", "okx_NVDA-USDT-SWAP"]:
        print(s, status(s))
