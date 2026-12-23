"""把同花顺 iFinD 导出的概念选股 CSV 合并进 concept_members_cache.json。

用法：
  python3 concept_ifind_sync.py                 # 读取 concept_ifind_raw/*.csv 全部合并
  python3 concept_ifind_sync.py a.csv b.csv     # 指定文件
  python3 concept_ifind_sync.py --list          # 只看各概念成分数量，不写缓存

CSV 来源：iFinD 连接器 search_securities，问法示例
  “所属同花顺概念板块包含数据安全的全部概念股，返回股票代码、简称、所属概念”
结果 >100 行时会附 24 小时有效的 CSV 下载链接，curl 存到 concept_ifind_raw/ 即可。
注意单次结果 >1000 行会被截断（仅前 1000），所以一批不要塞太多概念。
"""
from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
RAW_DIR = BASE / "concept_ifind_raw"
CACHE = BASE / "concept_members_cache.json"
SENTIMENT_DB = Path("/Users/yans67/Documents/小盘量化/data/sentiment_history.sqlite3")


def _concept_codes() -> dict[str, str]:
    """概念名 -> 同花顺板块代码（取 sentiment_history 里出现过的概念）。"""
    if not SENTIMENT_DB.exists():
        return {}
    conn = sqlite3.connect(f"file:{SENTIMENT_DB}?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute("SELECT DISTINCT board_name, board_code FROM concept_board_daily").fetchall()
        day = conn.execute("SELECT MAX(trade_date) FROM concept_board_daily").fetchone()[0]
    finally:
        conn.close()
    out = {str(n): str(c) for n, c in rows}
    out["_day"] = str(day or "")
    return out


def _read_rows(paths: list[Path]) -> list[tuple[str, str, list[str]]]:
    stocks: dict[str, tuple[str, list[str]]] = {}
    for p in paths:
        text = p.read_bytes().decode("utf-8-sig", errors="ignore")
        if "股票代码" not in text:
            text = p.read_bytes().decode("gbk", errors="ignore")
        for row in csv.DictReader(io.StringIO(text)):
            code = re.sub(r"\D", "", str(row.get("股票代码") or ""))[:6]
            if len(code) != 6:
                continue
            name = str(row.get("股票简称") or "").strip()
            concepts = [x.strip() for x in str(row.get("所属概念") or "").split(";") if x.strip()]
            stocks[code] = (name, concepts)
    return [(c, n, cs) for c, (n, cs) in stocks.items()]


def main(argv: list[str]) -> int:
    list_only = "--list" in argv
    allow: set[str] = set()
    args: list[str] = []
    it = iter(argv)
    for a in it:
        if a == "--only":
            allow = {x.strip() for x in next(it, "").split(",") if x.strip()}
        elif a.startswith("--"):
            continue
        else:
            args.append(a)
    paths = [Path(a) for a in args] if args else sorted(RAW_DIR.glob("*.csv"))
    if not paths:
        print(f"没有 CSV：放到 {RAW_DIR}/ 下，或作为参数传入")
        return 1
    rows = _read_rows(paths)
    by_concept: dict[str, set[str]] = defaultdict(set)
    for code, _name, concepts in rows:
        for c in concepts:
            by_concept[c].add(code)

    mapping = _concept_codes()
    day = mapping.pop("_day", "")
    names = list(mapping)
    print(f"CSV {len(paths)} 个，股票 {len(rows)} 只，概念 {len(by_concept)} 个")
    print("当日概念榜覆盖（* = 本次导出请求的概念，只有它们成分是完整的）：")
    for n in names:
        cs = by_concept.get(n)
        mark = "*" if (not allow or n in allow) else " "
        print(f" {mark}{n:10s} {mapping[n]:>8s}  {'—' if not cs else len(cs)}")
    if list_only:
        return 0
    if not allow:
        print("写入前必须用 --only 指定本次选股查询实际包含的概念（CSV 里其它概念只是被动出现，成员不完整）")
        return 2

    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    written = 0
    for n, bc in mapping.items():
        if n not in allow:
            continue
        cs = sorted(by_concept.get(n) or [])
        if len(cs) < 10:
            continue
        old = cache.get(bc) or {}
        # 只在全量更大时覆盖，避免把之前补全的成分又降回小样本
        if len(old.get("codes") or []) > len(cs) and old.get("source") == "ifind":
            continue
        cache[bc] = {"name": n, "codes": cs, "fetched_at": now, "source": "ifind", "trade_date": day}
        written += 1
    CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写入 {written} 个概念 -> {CACHE.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
