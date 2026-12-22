# 盘后全天研判 SOP（单一事实源）

> 定时任务（工作日 17:00）和人工触发（对话里说"跑盘后研判"）都执行这一份。
> 盘中盯盘抓异动时点；盘后研判用收盘定格的完整日线做全天研判，不做盘中信号回顾，不引用本地规则引擎的结论。

## 触发判断（第 0 步）

- 定时任务：先判断当日是否为 A 股交易日。非交易日直接结束，不取数、不下发。
- 人工触发：跳过时段限制（随时可跑），但按收盘定格数据处理——报价 `stale=true` 是正常的，不是异常。

## 执行流程

### 1. 资金流盘后定稿（先跑，约 1 分钟）
在 trading-news-workbench 目录执行：

```bash
python3 fund_flow.py --postclose
```

做两件事：用收盘后最终快照把**当日**板块资金流写到正确的交易日（含成交额），并检查最近 20 个交易日的成分股覆盖缺口。
- 输出 `data_date=<当日> is_final=True`：定稿完成，继续下一步。
- 输出 `missing_dates` 非空（并带 `refresh_spawned`）：缺口回填已在后台子进程跑（约 15-20 分钟，日志 `logs/fund_flow_refresh.log`），**不阻塞研判**——直接继续第 2 步，下发内容里大盘与板块资金摘要注明数据以 `get_market_prices()` 实际返回的日期为准。
- 命令失败（非零退出/超时）：跳过本步继续研判，不因资金流失败中断 SOP。

> 服务在跑时 15:10 的后台线程已经做同一件事（`postclose_state.json` 去重），本步是 17:00 盘后流程的幂等等价入口，重复执行安全。

### 2. 取自选股
调 `list_watchlist`，拿到 key / name / 现价 / 涨跌 / 报价时间。逐只处理；清单为空直接结束。

### 3. 取客观 K 线（唯一技术面数据源）
对每只调 `get_price_bars(key, periods="1D,60m,15m,5m", limit=60)`。
拿现价、持仓成本、四周期 OHLCV 原始 K 线。返回里**不含**支撑/压力/失效/均线/结构结论——这些全部由你自己算，不许照抄或引用 `technical.py` / `ictpa.py` / `ai_advice.py` 等本地规则引擎的关键位。

### 4. 外部信息补数
调 `context_status()` 看哪些缓存缺失或过期。对缺失/过期的，用广发证券 / Wind 连接器按标的补查：个股基本面、所属行业、行业信息、行业情绪、相关新闻研报。
取到后调 `save_external_context` 写入缓存：
- `scope=stock`：填 key / name / sector / fundamentals / news
- `scope=sector`：填行业名 / info / sentiment / catalyst / risk
- **务必带 source 和 asof**
已新鲜未过期的直接复用，不重复取数。广发/Wind 不可用时降级：用现有缓存 + 注明来源缺失，研判照常产出，不因取数失败中断。

### 5. 读回外部信息 + 大盘
调 `get_external_context(key)` 读回该标的外部信息；调 `get_market_prices()` 拿大盘指数与板块资金原始数据。

### 6. 自己做研判
- 技术面：基于第 3 步客观 K 线自行计算支撑位、压力位、失效位，给技术分。
- 基本面：基于第 4/5 步外部信息给基本面分。
- 评分、关键位、动作全部自己拍板，不说"据本地规则""据某某模块"。

### 7. 落盘
对每只标的产出下面的对象，调 `save_deep_analysis(signal)` 写入（同名 key 覆盖当前信号并追加历史）：

```json
{
  "key": "", "name": "", "pct": 0,
  "trend": "", "action": "", "confidence": 0,
  "scoring": {"technical": 0, "fundamental": 0, "rationale": ""},
  "key_levels": {"support": [], "resistance": [], "invalidation": 0},
  "evidence": [], "risk_flags": [], "reasoning": "", "sources": [], "asof": ""
}
```

- `action` 只能取：持有 / 加仓 / 减仓 / 观望 / 止损 / 规避
- `confidence` 为 0 到 1
- `evidence` 与 `risk_flags` 各不超过 4 条、必须具体（带数字/价位/事件，不写空话）
- `asof` 用收盘数据日期

### 8. 下发完整复盘到企业微信（每天必发，不发邮件）
全部标的研判落盘后，调用 MCP 工具 `push_wecom(signals=[本轮全部 signal], title="盘后研判 YYYY-MM-DD", min_confidence=0, actions=["持有","加仓","减仓","观望","止损","规避","止盈"])` 下发到企业微信。
- 盘后研判是**每天全量复盘**，所以要把 `min_confidence` 设为 0、`actions` 传全部动作，让所有标的都下发（不要套用盘中"仅强信号才发"的默认过滤）。
- 禁止再用 agent-mail 或任何方式发邮件。
- 消息里每只标的包含：名称代码、收盘涨跌、动作、置信度、自算关键位（支撑/压力/失效）、核心依据（≤3 条）、风险提示（这些都在 signal 对象里，push_wecom 会自动渲染）。
- 大盘与板块资金的客观摘要已由 `get_market_prices()` 获取，如需一并下发可写进某条 signal 的 `reasoning` 或单独追加一条 `name="大盘摘要"` 的 signal。

**注意**：盘后研判每天发完整复盘，与盘中盯盘"仅强信号才发"不同——靠上面显式传 `min_confidence=0` + 全部 `actions` 来区分。

## 人工触发

对话里说"跑盘后研判"时，直接执行本 SOP 全流程并正常下发企业微信，不额外询问。执行完回一句简明摘要（标的数、动作分布、企微已推送）。

## 约束

- 技术面唯一数据源是 `get_price_bars`，外部信息唯一来源是连接器 + `get_external_context`，不得混用本地规则引擎结论。
- 涨红跌绿（A 股习惯）。
- 研判是概率语言，不是投资建议——这句只写进 SOP，不放进任何页面 UI。
