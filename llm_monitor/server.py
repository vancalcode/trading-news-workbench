#!/usr/bin/env python3
"""MCP server：把本地客观数据与缓存能力暴露给 WorkBuddy 会话。

启动：python3 llm_monitor/server.py
仅 stdio，不监听端口；读写独立文件，不与主服务抢锁。

工具按依赖顺序分层：
  L1 客观数据   list_watchlist / get_price_bars / get_market_prices
  L2 外部信息   save_external_context / get_external_context / context_status
                （WorkBuddy 会话用连接器取数后写入，盯盘与板块观察复用）
  复用展示      get_sector_context（板块观察盘后复盘）
  L4 输出落盘   save_deep_analysis / get_deep_analysis / get_signal_history
  评分与关键位由会话里的大模型完成，本地不提供任何规则引擎结论工具。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.mcpserver import MCPServer  # noqa: E402

import bridge  # noqa: E402
import external_context as ec  # noqa: E402
import objective_context as oc  # noqa: E402
import push as push_mod  # noqa: E402
import store  # noqa: E402

mcp = MCPServer("trading-news-workbench")


# ---------- L1 客观数据 ----------
@mcp.tool()
def list_watchlist() -> list[dict]:
    """列出本地 A 股自选股：代码、名称、现价、涨跌、报价时间（纯客观字段）。"""
    return bridge.list_watchlist()


@mcp.tool()
def get_price_bars(key: str, periods: str = "1D,60m,15m,5m", limit: int = 60) -> dict:
    """一只自选股的客观行情：现价 + 持仓事实 + 各周期 K 线 OHLCV。

    不含支撑/压力/失效/均线/结构/研判等规则引擎结论——请自行计算关键位。
    key 形如 sh688018；periods 逗号分隔（1D/60m/15m/5m）；limit 默认每周期 60 根。
    """
    return oc.get_price_bars(key, periods=periods, limit=limit)


@mcp.tool()
def get_market_prices() -> dict:
    """大盘客观价格：三大指数现价涨跌 + 板块资金原始数值（不下结论）。"""
    return oc.get_market_prices()


# ---------- L2 外部信息缓存 ----------
@mcp.tool()
def save_external_context(payload: dict) -> dict:
    """把连接器取到的外部信息写入本地缓存，供盯盘与板块观察复用。

    payload 必填：scope(stock|sector)、key、asof、source。
    scope=stock 另填 name/sector，可选 fundamentals(基本面)/news(新闻研报)/profile；
    scope=sector 的 key 即行业名，可选 info(行业信息)/sentiment(行业情绪)/catalyst/risk。
    """
    return ec.save_external_context(payload)


@mcp.tool()
def get_external_context(key: str = "", sector: str = "") -> dict:
    """读取外部信息缓存。key=个股代码，sector=行业名；都为空返回全部。

    每条记录带 freshness.age_minutes / stale，判断是否要用连接器重取。
    """
    return ec.get_external_context(key=key, sector=sector)


@mcp.tool()
def context_status() -> dict:
    """列出外部信息缓存清单与过期状态，决定本轮要补哪些连接器数据。"""
    return ec.context_status()


# ---------- 复用展示 ----------
@mcp.tool()
def get_sector_context(sector: str) -> dict:
    """板块观察复用：某行业的缓存信息 + 板块资金原始数据，供盘后复盘展示。"""
    return bridge.get_sector_context(sector)


@mcp.tool()
def get_stock_context(key: str, periods: str = "1D,60m,15m,5m", limit: int = 60) -> dict:
    """个股盯盘上下文：客观数据(get_price_bars) + 外部信息缓存 + 相关消息。

    兼容旧调用的聚合入口；不含任何规则引擎结论，评分与关键位请自行计算。
    """
    return bridge.get_stock_context(key, periods=periods, limit=limit)


@mcp.tool()
def get_market_context() -> dict:
    """大盘上下文：客观价格 + 资金原始数据 + 外部信息缓存（兼容旧调用）。"""
    return bridge.get_market_context()


# ---------- L4 输出落盘 ----------
@mcp.tool()
def save_deep_analysis(signal: dict) -> dict:
    """保存大模型深度研判结果到本地 deep_analysis.json（独立文件，不影响现有模块）。

    signal 必填：key、trend、action、confidence。建议另含：
    - scoring: {technical:0-100, fundamental:0-100, weights, rationale}
    - key_levels: {support:[], resistance:[], invalidation: 数值}
      这些关键位必须由大模型基于客观数据自行计算，不要照抄本地规则引擎。
    - evidence / risk_flags / reasoning / sources / asof
    同名 key 覆盖当前信号并追加历史。
    """
    return store.save_signal(signal)


@mcp.tool()
def get_deep_analysis(key: str = "") -> dict:
    """读取已保存的深度研判信号。key 为空时返回全部。"""
    return store.get_signal(key)


@mcp.tool()
def get_signal_history(key: str = "", limit: int = 10) -> list[dict]:
    """读取研判历史，用于复盘命中率。key 为空时返回全部标的最近记录。"""
    return store.signal_history(key, limit)


@mcp.tool()
def push_wecom(signals: list[dict], title: str = "大模型盯盘",
               min_confidence: float = 0.7, actions: list[str] | None = None) -> dict:
    """把研判结果下发到企业微信（替代邮件）。

    只下发动作属于 加仓/减仓/止损/规避/止盈 且 confidence>=min_confidence 的信号，
    其余静默。signals 是 save_deep_analysis 用的信号对象数组（含 key/name/action/
    confidence/trend/key_levels/evidence/risk_flags/reasoning）。走项目统一企微通道，
    不发邮件。返回 {'ok','sent','total','reason'}。
    """
    return push_mod.push(signals, title=title, min_confidence=min_confidence, actions=actions)


if __name__ == "__main__":
    mcp.run(transport="stdio")
