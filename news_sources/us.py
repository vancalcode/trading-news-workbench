#!/usr/bin/env python3
"""美股新闻源（占位）。

当前美股相关快讯仍由 A股源中的「科技」市场标签覆盖（英伟达/苹果/特斯拉等），
尚无独立的美股专用源。接入方式：

  1. 在本文件实现 fetch_xxx()，输出统一字段（id/title/desc/source/time/url/tickers/market_hint）；
     market_hint 建议写 ["美股"]，并在 filter_rules.json 的 markets 中增加同名分组；
  2. 在 registry.py 中登记 NewsSource(..., enabled=True)。

占位实现返回空列表，不参与抓取，也不改变现有消息流行为。
"""


def fetch_us():
    return []
