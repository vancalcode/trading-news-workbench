# 交易消息工作台（Trading News Workbench）

面向 **A股 / 费城半导体(SOX) / BTC** 三线交易的消息聚合与资金流动性监控工作台。

核心思路：**不是做全量新闻流，而是把海量快讯压缩成能指导决策的信号。**
拉快讯 → 关键词闸门过滤 → S/A/B 分级 → 按市场分栏展示；同时用硬数据 + 消息推断算出四个市场的资金流动性评分（1-100分）。

额外提供**盘中准实时盯盘助手**：交易时段盯盘中心报价每 60 秒刷新，A股自选股客观数据每 5 分钟同步，研判由大模型按收盘时点产出，消息流每 5 分钟统一抓取。定位是**辅助决策，不自动下单**。

---

## 研判架构（重要 · 给后续 Agent 的约定）

**规则引擎只出客观数据，研判与操作建议全部由大模型（WorkBuddy）给出。** `ictpa.py` 已从主链路移除（文件保留但不再被调用）。

链路分两层：

```
链路 A · 本地常驻服务（只采客观数据，全 HTTP）
  quotes.py / technical.py / fund_flow → 快照文件（watchlist_quotes.json、K线库、fund_flow.json）
  watchlist_view.py  → 只产客观量价 + 数据门槛，无 stance/关键位/建议
  llm_alert_view.py  → 融合层：客观量价(实时) + 研判结论(大模型落盘) → 告警

链路 B · WorkBuddy 项目级自动化（定时 + MCP + 模型推理，共 7 条，全部绑定本项目）
  个股：10:30 / 11:30 / 14:00 / 15:15(收盘定稿，晚于 15:10 资金流定稿) / 17:00(盘后复盘，按 盘后研判_SOP.md)
        MCP 取数(get_price_bars 等) → 模型推理 → save_deep_analysis 落盘 deep_analysis.json
        → push_wecom 下发企业微信（不再发邮件）
  板块：11:00 / 14:30 本地采对齐快照 → 11:02 / 14:32 WorkBuddy 排序 → sector_order.py prepare/commit 校验落盘 sector_llm.json
```

关键文件：

| 文件 | 职责 |
|---|---|
| `llm_monitor/objective_context.py` | L1 客观数据层：现价/持仓/各周期 OHLCV，无研判结论 |
| `llm_monitor/server.py` | 本地 MCP server，暴露 `list_watchlist`/`get_price_bars`/`save_deep_analysis`/`push_wecom` 等工具 |
| `llm_monitor/push.py` | 研判结果下发企业微信：过滤（只推 加仓/减仓/止损/规避/止盈 且置信≥0.7）+ markdown 渲染 |
| `deep_analysis.json` | 大模型研判信号落盘（唯一研判来源），前端卡片与告警都读它 |
| `llm_alert_view.py` | 告警融合层：客观量价取实时报价，立场/关键位/目标/失效位取大模型研判 |
| `alerts.py` | 告警规则（失效位/关键位突破/目标/快速波动/量价/振幅/均线）——结论来自 LLM；持仓动作推送已停用（交 LLM） |

**约束**：
- 不要再在主链路调用 `ictpa.py` 或让规则引擎产出买卖/加减仓/做T建议。
- 大模型研判**不发邮件**，一律走 `push_wecom`（企业微信 webhook，配置在 `notify_config.local.json`）。
- 网页"持仓盯盘"是唯一研判展示 tab（卡片内嵌大模型研判），原"大模型盯盘"独立 tab 已合并移除。
- 告警规则保留，但研判字段必须来自 `deep_analysis.json`，客观量价才用实时报价。

---

## 功能

- **消息聚合**：三个公开源实时抓取，自动去重、过滤噪音、打重要性等级（S/A/B）和影响方向（利好/利空/中性）
- **市场分栏**：A股 / 半导体 / BTC / 全球宏观，跨市场消息在多栏重复显示
- **流动性评分**：全球美元(GA) / A股 / SOX / BTC 四条线，1-100分，100=极其宽松
- **历史走势**：点击评分卡展开历史折线图 + 维度拆解
- **手动刷新**：点击刷新按钮触发抓消息+重算评分+重建资金流（自动评分调度已移除，消息流每 5 分钟自动抓取）
- **手动刷新**：一键重抓消息+重算评分，带中文时间戳提示（如"26年12月1号晚上6点5分 手动刷新"）
- **盘中盯盘（准实时）**：6个A股标的，**交易时段报价、异动与研判每 60 秒刷新**（非交易时段休眠），关键点位仍会定时巡检；敏感阈值检测异常，追查消息并给出买卖参考，可主动发邮件
- **盘面脉搏（全市场资金/量能/宽度）**：盯盘中心顶部独立卡片，回答"钱是不是在进场、今天是放量还是缩量、是普涨还是指数虚涨"。数据源为**东方财富公开接口**（免认证、盘中分钟级）+ 新浪日K量能基准，盘中每 3 分钟刷新、前端 60 秒轮询。各指标独立标注新鲜/延迟/缺失；只有宽度、资金差分、量能三项都有效且处于连续竞价时段，才生成盘中仓位信号。缺数显示“数据不完整”，收盘只显示快照，不再把缺失资金流当成零流入。四个指标：
  - **量能温度**：当日成交量（盘中按交易时段折算全天）÷ 近5日均值，>1.15 放量、<0.85 缩量
  - **增量资金**：两市主力净流入**近5分钟差分**（正=进场），累计值做差而非直接用累计
  - **市场宽度**：涨跌家数比 + 涨跌家数，指数涨但普跌会标注"指数虚涨"
  - **资金流向**：行业板块主力净额 Top/Bottom（复用现有板块映射）
  - 四指标合成**加减仓信号**（加仓/小幅加仓/观望/减仓/大幅减仓），并以 15% 权重并入 `judge_impact` 买卖参考打分；**收盘定格数据（stale）不参与盘中判断**。主力净额为代理指标，仅作方向感知
  - 配置在 `monitor_rules.json` 的 `market_pulse` 段（刷新节奏、差分窗口、阈值、打分权重）；独立运行 `python3 market_pulse.py` 或 `--loop`
- **个股盯盘（自选股）**：页面输入代码或名称即可添加/删除（最多 30 只），存 `watchlist.json`。**当前仅支持 A 股**，交易时段每 5 分钟同步刷新报价与技术研判（同一时间戳）。
  - **A股**：6 位代码（`600519`、`sz000001`），新浪行情 + 腾讯换手率/量比/PE，相对上证强弱；
  - **OKX/美股**：请求实现已抽离到 `watchlist_other.py`，不参与自选股定时调度/研判/预警/AI 建议，后续由独立板块接入。
  - 研判统一复用 PA + 多周期均线引擎；**输入时自动搜索建议**，A 股中文名（贵州茅台）、拼音（gzmt）、部分关键词（茅台/贵州）和代码都能命中；直接输入名称/拼音回车也可添加（多条匹配时提示从下拉建议中选择）。
  - **历史数据落库**：四周期 K 线存在 data-infra 的 `watchlist_bars.sqlite3`（独立于 ict_history 等现有库）。添加标的时自动 backfill；每轮报价只做增量同步，并用最新报价合成 live bar 参与计算——研判与报价共用同一时间戳，不再出现价格与技术面时间错位。稳态研判约 0.04 秒。
  - **删除与恢复**：删除会弹二次确认，只从 `watchlist.json` 移出、页面不再展示，**本地 K 线保留**；以后重新添加时自动识别为“重新添加”，强制刷新并补齐四周期（不会从零开始，也不会留下删除期间的空档）。
  - **操作提示**：与盯盘中心同结构——偏多提示回踩支撑企稳做多；A 股偏空只提示“减仓/规避”（不能做空），OKX 偏空才提示“做空/减仓”；中性提示区间高抛低吸、等结构突破。
  - **数据质量闸门**：每只标的保留最后有效报价并标出来源、行情时间和延迟状态；行情接口局部失败不会清空旧报价，也不会伪装成新数据。只有报价新鲜且日线/60分/15分/5分样本覆盖达标时，才允许生成动作建议、AI建议和预警；其余只展示参考并说明缺失原因。
  - **持仓风险预算与大盘过滤**：填写股数和账户总资金后，按当前价到策略失效位估算触及失效时的金额与账户占比；超过默认 1% 参考线会提示风险集中。有效的全市场信号进入减仓档时，个股即使满足技术加仓条件，也会提示暂缓扩大A股仓位。收盘/缺数的大盘信号不参与过滤。该估算不代替止损执行，也不自动调整仓位。
- **多周期研判**：**日线 MA5/20 + 60分 MA5/20 定趋势，15分 EMA5/10 定方向，5分 EMA5/10 仅定触发/失效点位（不参与方向打分）**。支撑压力、结构突破、价格行为均在 15 分钟周期计算
- **异动条**：盯盘中心顶部实时列出当前触发阈值的异动（标的 · 类型 · 幅度）
- **局部刷新**：交易时段每 60 秒只更新卡片上的价格与涨跌幅节点（带涨跌闪烁），不重建卡片，滚动与交互状态不丢
- **PA + 多周期均线技术研判**：盯盘中心展示带观点的技术研判——支撑/压力**区间**、市场结构（高点/低点抬高、突破前高/跌破前低）、**四周期 MA/EMA 状态**、区间位置，以及**价格到位后的反应研判**（影线拒绝、吞没、收盘位置）；不是客观复述，而是给出方向/触发/失效/目标
- **盯盘审计日志**：每次巡检（自动/手动）写一条 `monitor_log.json`，含异动、催化事件、影响面与买卖参考，供回溯与邮件核对；**前端不再展示**，避免与研判卡片重复
- **卡片排序**：预警开在前、关在后（关掉的沉到底部并单独分组）；个股同档内**新增的在前**（`watchlist.json` 为追加顺序）
- **点击卡片看 K 线**（`kline.py` + `vendor/lightweight-charts`）：弹窗内可切 日线/60分/15分/5分，蜡烛图（涨红跌绿）+ EMA5/20/60 + 关键位价格线（支撑/压力/触发/失效/目标，取自卡片研判的 `levels`，与页面文字同源）。数据走本地 K 线库 `history_store`（与研判同一份），最后一根用最新报价合成 live bar；本地库不足时只补当前周期
- **持仓成本与盈亏比**：个股卡片可直接填成本价（`POST /api/watchlist/cost`，留空清除），卡片即时显示按当前立场方向计算的浮动盈亏和「盈亏比 = 到目标空间 ÷ 到失效空间」；已到目标/已破失效会直接标注。成本不参与研判与预警
- **AI 操作建议（DeepSeek）**：卡片「操作提示」改由 DeepSeek 生成，输入包含持仓成本与方向、个股多周期技术面、所属板块资金趋势、大盘指数研判、流动性评分与消息分级；**每 5 分钟刷新，且只调用开启了预警的标的**，结果缓存避免重复计费。未生成时回退到原规则文案。**右上角「设置 → 操作建议 → 使用 DeepSeek」可随时切回本地规则判断**（关闭后不再调用模型）
- **个股卡片行业信息（弹窗）**：A 股卡片右上角「行业信息」按钮，点击以**弹窗**展示该股所属行业及细分行业的缓存摘要（概况/情绪、催化、风险、来源与时点），不把内容塞进卡片。内容来自 `external_context.json` 的 L2 外部缓存（盘后研判/会话补数），不参与评分与 AI 排序；**板块观察不展示外部行业信息**。缓存内容有变化时按钮显示「新」，打开弹窗后消除，过期显示「待更新」。首次打开页面会把当时内容标记为已读，之后才提示更新
- **板块观察**：31 个申万一级行业按规则观察分与 **WorkBuddy 排序（工作日 11:02 / 14:32，读 11:00 / 14:30 快照）** 展示，提供「重点观察 / 资金转强 / 风险/优先」筛选；表格列含 WorkBuddy 序（相对规则分变化）与催化/研判摘要，**点观察状态**看行业均线与支撑压力，**点资金趋势**看近 20 日资金柱状 + 累计折线弹窗。点行业展开后：WorkBuddy 研判（催化/理由/风险）→ 图1 客观强度条 → **板内个股评分 Top10（唯一榜，图2 权重模型）**：5/3 日涨幅板内分位、5 日净流入排名、净流入占成交、成交额/换手分位、连续流入、跑赢板块、启动早晚、持续领涨、下跌修复 + 当日涨跌/主力净额/换手，按硬门槛筛出龙头/中军/弹性，只输出客观排名不生成买卖建议。不再展示跨行业关联个股 Top5 与顶部 AI 横幅。
- **短线机会**：独立展示市场情绪阶段、涨停赚钱效应、当日热点概念和后排个股候选。候选要求个股资金净流入、题材不弱且没有显著资金流出、所属行业有观察价值、成交额达标且涨幅不过热；剔除 ST、一字板、二板以上、次新与日期不一致的数据。显示评分依据和风险项，不自动下单。**跟踪复盘**：每次生成候选自动把快照（市场阶段、排名、观察分、理由）只追加写入 data-infra，后续交易日收盘自动回填 T+1/T+3/T+5 收益与相对全 A 等权超额，页面展示胜率、平均超额与历史候选表现。
- **行业位置研判**：每行业用**成分股等权合成的行业日 K**（与涨跌幅同口径、本地计算）看位置分位/EMA20·50·60/RSI，结合资金给"能不能追/要不要减仓"，**点研判标签弹窗看左 K 线 + 右大白话建议**，收盘确认、次日执行

---

## 快速开始（给不熟悉命令行的使用者）

### 这套东西是怎么跑起来的

```
你的 Mac
 ├── 网页服务（Python + Flask）        监听 30111 端口
 │     └── 后台线程：抓消息 / 拉报价 / 研判 / 巡检 / AI 建议
 │
 └── 内网穿透（Cloudflare Quick Tunnel，统一入口 tunnel.py）
       └── 把 30111 暴露成公网网址，地址变化自动落盘 + 发邮件
       └── 手机浏览器通过这个网址访问
```

只要 Mac 开着、服务在跑，手机在任何网络下都能打开。

---

### 一、第一次启动

**前提**：Mac 上已装 Python 3.8+ 和 Flask。检查一下：

```bash
python3 -c "import flask; print('flask ok')"
```

看到 `flask ok` 就没问题。若报 `ModuleNotFoundError`，先装：

```bash
python3 -m pip install flask
```

**启动服务**（在「终端」里粘贴执行）：

```bash
cd "/Users/yans67/WorkBuddy AI/2026-12-06-00-44-25/trading-news-workbench"
PORT=30111 WBN_TOKEN="$(cat .wbn_token.tmp)" python3 server.py
```

启动成功会打印一段初始化日志，最后出现类似：

```
交易消息工作台 · 本地服务
访问: http://localhost:30111
[盘面脉搏] 全市场资金流监测已启动（交易时段每 3 分钟）
[盯盘] 盘中盯盘助手已启动（时点巡检 + 报价后同步研判）
[报价] 报价线程已启动（交易时段 60 秒）
[个股] 个股盯盘线程已启动（A股，交易时段 5 分钟，报价/研判/预警/AI 同步）
[盘前] 简报推送线程已启动（交易日 08:30）
[板块采集] 定时统一快照采集已启动（11:00, 14:30；排序由 WorkBuddy 自动化完成）
```

看到以上线程启动日志即说明调度已全部加载（启动后消息流会立即抓第一轮，不再有“首次报价完成”的预热步骤）。

**电脑上打开**：浏览器访问 <http://localhost:30111>

> 注意：这个窗口不能关。关掉终端 = 服务停止。想让它长期后台运行，看下面「三、开机自启」。

---

### 二、让手机也能打开（内网穿透）

隧道用 **Cloudflare Quick Tunnel**，统一由 `tunnel.py` 管理。免费、不需要账号和域名、
没有流量上限（ngrok 免费版会因 `ERR_NGROK_725` 流量超限而拦截），也没有 ngrok 的拦截提示页。
`cloudflared` 固定用 `--protocol http2`（TCP）：本机代理 TUN 模式下 QUIC/UDP 常拨号超时，
HTTP2 更稳定；地址解析会排除 `api.trycloudflare.com`（申请接口地址，不是隧道地址）。

> **给后续 Agent / 维护者的约定**：隧道只有**一个入口** `tunnel.py`。
> `start.command`、`install-autostart.command` 和 LaunchAgent 都调它，
> **不要再直接写 `ngrok http ...` 或 `cloudflared ...` 命令**。要改隧道行为，只改 `tunnel.py`。

#### 1. 启动隧道

隧道随 `start.command` 或 `install-autostart.command` 一起起来，不用单独启动。
手动单独拉起（前台）：

```bash
cd "/Users/yans67/WorkBuddy AI/2026-12-06-00-44-25/trading-news-workbench"
python3 tunnel.py serve
```

其它命令：

```bash
python3 tunnel.py status   # 看当前地址、进程状态（JSON）
python3 tunnel.py stop     # 停掉隧道
```

#### 2. 拿到公网地址

Quick Tunnel 的地址是随机分配的、**每次重启都会变**，形如：

```
https://xxxx-yyyy-zzzz.trycloudflare.com
```

当前地址有三个地方能看，实时同步：

- `status.command` —— 双击即显示手机链接（最常用）
- `tunnel_url.json` —— 机器可读，`url` / `mobile_link` / `updated_at` 字段
- **邮箱** —— 地址一变，`tunnel.py` 自动发一封《盯盘中心 · 外网地址更新》到
  `mail_config.local.json` 里配置的收件人（当前 `privatecode2021@163.com`）。

所以手机收藏的旧链接失效时，去邮箱找最新那封，用里面的链接即可。

#### 3. 拼出手机访问链接

公网链接必须带访问令牌，否则接口返回 401、页面空白。本机 `localhost` / `127.0.0.1` 直连无需令牌。令牌在 `.wbn_token.tmp`：

```bash
cat .wbn_token.tmp
```

格式：`https://你的地址.trycloudflare.com/?token=你的令牌`

`status.command` 和邮件里都已经拼好完整链接，**直接用即可，不用手工拼**。

#### 4. 关于地址随机变化的说明

| 情况 | 怎么处理 |
|---|---|
| 电脑重启 / 隧道进程重启 | 地址会变，新地址自动落盘并发邮件 |
| 手机旧链接打不开 | 去邮箱取最新链接，或双击 `status.command` |
| 想固定域名（地址永不变） | 升级 Cloudflare **Named Tunnel**：需要 Cloudflare 账号 + 一个域名，把域名 NS 托管到 Cloudflare，创建 tunnel 后写 `~/.cloudflared/config.yml`。当前无账号/域名，未启用。 |

> Named Tunnel 启用后，`tunnel.py serve` 里把命令从 `tunnel --url` 改成 `tunnel run <name>` 即可，
> 地址落盘与邮件通知逻辑不用动。

---

### 三、开机自启（推荐，配一次就不用管了）

macOS 的正规做法是注册 LaunchAgent，登录后自动启动、进程崩了自动重启。

项目里已经准备好脚本：

| 文件 | 作用 |
|---|---|
| `start.command` | **一键启动**（临时运行，不装自启，关窗口即停） |
| `install-autostart.command` | **一键安装自启**（双击即可，推荐） |
| `status.command` | 查状态：服务在不在跑、手机链接是什么 |
| `uninstall-autostart.command` | 卸载自启（不删数据） |

#### 最省事的用法：双击 `start.command`

不用记任何命令。双击后它会自动：清掉旧进程 → 启动服务 → 启动隧道 → 打印手机链接。

**窗口不要关**，关掉服务就停了。适合临时用、或不想改系统设置的情况。

#### 想让它关窗口也不停：双击 `install-autostart.command`

#### 安装步骤

1. 打开「访达」，进入项目目录
   `WorkBuddy AI/2026-12-06-00-44-25/trading-news-workbench`
2. **双击 `install-autostart.command`**
3. 会弹出一个终端窗口自动执行，等它跑完（约 15 秒）
4. 最后会打印验证结果和外网链接

如果双击提示「无法打开，因为来自身份不明的开发者」：

- 右键点该文件 → 选「打开」→ 弹窗里再点「打开」；
- 或者直接在终端里执行：
  ```bash
  bash "/Users/yans67/WorkBuddy AI/2026-12-06-00-44-25/trading-news-workbench/install-autostart.command"
  ```

#### 装好之后

- **不用再手动开终端**，登录电脑就自动跑起来；
- 服务崩了会自动重启（15 秒后重试）；
- 想看链接：双击 `status.command`；
- 想关掉自启：双击 `uninstall-autostart.command`。

#### 两个 LaunchAgent 分别是什么

| 模板（项目内，随代码提交） | 安装位置 | 作用 |
|---|---|---|
| `launchd/com.yans67.trading-workbench.plist` | `~/Library/LaunchAgents/` | 常驻网页服务，端口 30111，自动带 `PORT` 和 `WBN_TOKEN` |
| `launchd/com.yans67.trading-workbench-tunnel.plist` | `~/Library/LaunchAgents/` | 常驻隧道：`tunnel.py serve`（Cloudflare Quick Tunnel） |

> 两个 plist 的**唯一来源**是项目的 `launchd/` 目录。每次运行 `install-autostart.command`
> 都会从模板覆盖到 `~/Library/LaunchAgents/`，保证启动方式和代码一致。
> 改端口/令牌/隧道命令，改模板后重装即可。
> plist 里刻意**没有设置** `http_proxy`——cloudflared 走 QUIC/443，带代理会被拦。

#### 如果一键安装报错

少数机器上 `launchctl bootstrap` 会返回 `Input/output error`（系统权限限制）。这时改用手动方式：

```bash
launchctl load -w ~/Library/LaunchAgents/com.yans67.trading-workbench.plist
launchctl load -w ~/Library/LaunchAgents/com.yans67.trading-workbench-tunnel.plist
```

还是不行的话，有两个兜底：

1. 用 `start.command`（双击启动，窗口别关）；
2. 或把 `start.command` 加入「系统设置 → 通用 → 登录项」，登录时自动执行。

> 已知情况：如果是在 WorkBuddy 这类宿主应用的自动化会话里执行，
> `launchctl` 和 `crontab` 可能被 TCC 直接拒绝（`operation not permitted` / `-10004 权限违例`）。
> 这种情况下**必须由你自己在「终端」里执行**，权限上下文不同。

---

### 四、日常操作速查

| 想做的事 | 怎么做 |
|---|---|
| 看服务在不在跑 | 双击 `status.command` |
| 重启服务 | 先 `launchctl bootout gui/$(id -u)/com.yans67.trading-workbench`，再 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.yans67.trading-workbench.plist` |
| 停止服务 | `launchctl bootout gui/$(id -u)/com.yans67.trading-workbench` |
| 看服务日志 | `tail -f logs/server.log` |
| 看错误日志 | `tail -f logs/server.err.log` |
| 看隧道日志 | `tail -f logs/tunnel.log`（cloudflared）、`logs/tunnel_manager.log`（管理器） |
| 看当前外网地址 | 双击 `status.command`，或 `python3 tunnel.py status` |
| 只重启隧道（手机打不开） | `python3 tunnel.py stop` 后 `launchctl kickstart -k gui/$(id -u)/com.yans67.trading-workbench-tunnel`，**不用**重启网页服务 |
| 换端口 | 改 plist 里的 `PORT`，并同步改 `install-autostart.command` 里的 `PORT` 变量 |
| 换访问令牌 | 改 plist 里的 `WBN_TOKEN`，重启服务，重新拼手机链接 |

> `$(id -u)` 会自动取当前用户 ID，直接复制粘贴即可。

---

### 五、安全说明（重要）

这个服务会在公网暴露，**里面包含你的持仓成本和自选股**。已做两层保护：

1. **访问令牌**：公网访问的 `/api/*` 接口都校验 `X-WBN-Token`；本机 `localhost`/`127.0.0.1` 直连放行（按 Host 判断，隧道转发的公网域名仍需令牌）。缺少令牌时页面顶部显示红色提示，不再静默空白。
2. **令牌存储**：存在 `.wbn_token.tmp`，前端首次带 `?token=` 访问后同时存入 sessionStorage 与 localStorage，关掉标签页再打开仍可用。

**不要做的事**：

- 不要把带 `?token=` 的链接发到公开群组或社交平台；
- 不要把 `.local.json` 文件（`ai_config` / `mail_config` / `notify_config`）提交到 git 或发给别人——里面有 DeepSeek Key、163 邮箱授权码、企微 Webhook。

这些文件已在 `.gitignore` 里，正常提交不会带上。

---

### 六、常见问题

**Q：手机打开是空白页 / 一直在转圈**
A：八成是链接没带 `?token=`。检查地址里有没有 `token=xxx`。

**Q：手机打开提示 502**
A：隧道通了但本地服务没跑。先在电脑上确认 <http://localhost:30111> 能打开。

**Q：手机提示 502 / 隧道地址返回 404**
A：隧道进程掉了（常见于电脑休眠/重启）。网页服务通常还活着：
先在电脑上确认 `curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:30111/` 是 200，
然后 `python3 tunnel.py status` 看隧道进程；没在跑就
`launchctl kickstart -k gui/$(id -u)/com.yans67.trading-workbench-tunnel`（或双击 `start.command`），**不用重启服务**。
如果重启后地址变了，去邮箱取最新链接。
如果 30111 也打不开，那才是服务挂了，双击 `start.command` 一起重启。

**Q：数据一直不更新**
A：看 `logs/server.err.log`。常见原因是行情接口被限流，通常几分钟后自动恢复。

**Q：端口 30111 被占用**
A：先查谁占了：`lsof -nP -iTCP:30111 -sTCP:LISTEN`，然后 `kill 那个PID`。

**Q：换了 WiFi / 换了网络，手机打不开了**
A：Quick Tunnel 地址不随网络变化；但如果隧道重启过（电脑重启、进程崩了），地址会变。
双击 `status.command` 拿新链接，或看邮箱里最新那封地址更新邮件。

**Q：想让地址固定不变**
A：升级 Cloudflare **Named Tunnel**（需账号 + 域名，把域名 NS 托管到 Cloudflare）。
启用后把 `tunnel.py serve` 里的命令从 `tunnel --url` 改成 `tunnel run <name>`，其余逻辑不用动。详见「二、4」。

---

> 依赖：Python 3.8+，Flask。行情与快讯源均为公开 HTTP 接口，无需 API Key（DeepSeek 建议功能除外，可选）。

---

## 文件结构

| 文件 | 作用 |
|---|---|
| `server.py` | 本地 Web 服务：调度线程（消息 5 分钟 / 报价 60 秒 / 盯盘时点 / 自选股 5 分钟 / 盘面脉搏 3 分钟 / 盘前简报 / 板块 6 时点）、单实例锁、手动刷新API、静态页面 |
| `index.html` | 前端页面：左侧可收起侧边栏导航（消息工作台 / 盯盘中心 / 个股盯盘 / 板块观察 / 短线机会 / 盘前简报），评分面板、消息流与历史折线图 |
| `fetch_news.py` | 新闻管道：调度 `news_sources/` 中已启用源 + 去重 + 规则过滤打分 + 落盘，不再内嵌单一市场抓取逻辑 |
| `news_sources/` | **按市场拆分的新闻源**：`cn.py`（华尔街见闻/新浪/同花顺）、`crypto.py`（Cointelegraph/Decrypt RSS）、`us.py`/`fx.py`/`futures.py`（扩展占位）、`registry.py`（登记表） |
| `filter_rules.json` | 消息筛选规则：关键词、来源权重、打分、方向判定 |
| `liquidity_score.py` | 流动性评分引擎 |
| `liquidity_rules.json` | 评分规则：四维权重、关键词、数据锚点、分档标准 |
| `news.json` | 当前数据（消息 + 评分 + 刷新信息），运行生成 |
| `liquidity_history.json` | 历史评分（按半天槽位 00/12 存档，随评分执行写入），运行生成 |
| `quotes.py` | **报价线程**：交易时段每 60 秒拉 A股报价并原子写 `quotes.json`，落盘后同步触发研判 |
| `quotes.json` | 60 秒级报价快照（交易时段，运行生成），前端局部更新价格用 |
| `monitor.py` | 盯盘调度：时点巡检 + 研判刷新（由报价线程触发）、异常追查消息、影响面判断、买卖参考、研判落盘 |
| `technical.py` | 技术面分析：行情拉取、6类异常检测、均线/量能/背离、日K与分钟K（带 TTL 缓存） |
| `ictpa.py` | **PA + 多周期均线研判引擎**：区间、市场结构、四周期 MA/EMA、区间位置、价格到位反应、方向研判 |
| `technical_view.json` | 研判结果 + 本轮异动 + 报价快照（运行生成，前端唯一数据源） |
| `markets/` | **市场适配层**：`base.py` 统一接口；`cn.py`（A股）、`us.py`（美股永续）、`crypto.py`（加密现货/永续）各自负责代码规范化、搜索、报价、K线、交易时段与相对强弱基准；`fx.py`/`futures.py` 为外汇/期货预留；`registry.py` 按 key 自动路由；`okx_client.py` 仅为 OKX V5 传输层 |
| `okx.py` | 旧 OKX 调用的兼容层，内部委托 `markets/`，新代码请直接用 `markets` |
| `history_store.py` | **本地 K 线库**：落在 data-infra 统一数据目录的 `watchlist_bars.sqlite3`，添加标的时 backfill 四周期历史，报价到达后增量同步 + 合成 live bar，研判读本地库即时计算 |
| `watchlist.py` | **个股盯盘行情层（仅 A 股）**：自选股增删、代码规范化与 A 股行情经 `markets.cn` 适配器获取，按 TTL/连续竞价判断新鲜度，5 分钟报价线程；OKX/美股请求已抽离到 `watchlist_other.py`（无调度，预留后续板块） |
| `watchlist_other.py` | **非 A 股自选股请求**：读取 `watchlist.json` 中非 A 股 key，按 `markets` 适配器拉报价写 `watchlist_quotes_other.json`；当前不参与任何调度/研判/预警/AI 建议 |
| `trading_session.py` | **交易日与交易时段统一口径**：交易日（周末 + 节假日）、连续竞价、活跃窗口、下一开盘、上一交易日、时点合法性校验；所有调度器共用 |
| `runtime.py` | **单实例运行锁**：`fcntl.flock(.server.lock)`；`acquire_server_lock()` 供 server 启动使用，`server_running()` 供 CLI `--loop` 判断是否已有服务在跑 |
| `项目功能点梳理.md` | 全项目模块/功能点梳理表（使用方、用途、具体逻辑、可复用性、逻辑准确性）与调度改造说明 |
| `watchlist_view.py` | **个股研判层**：复用 PA + 多周期均线 + 量价配合/相对大盘强弱/换手率，读本地 K 线库即时计算，由报价线程同步触发（5 分钟） |
| `alerts.py` | **持仓盯盘评估**：10 条技术规则作证据 → 动作档位变化才推（2 轮确认/10 分钟节流/止损恐慌立即）+ 状态落盘 |
| `backtest_alerts.py` | **预警回测**：用当前规则按 5 分钟轮询重放历史某日（本地 K 线库），输出当天会推送的清单；`--send` 发企微汇总 |
| `subs.py` | **预警邮件订阅开关**：按标的记录是否接收预警邮件（盯盘中心 + 个股盯盘），卡片右上角按钮直接改 |
| `kline.py` | **K 线数据接口**：统一读本地 K 线库（与研判同源）+ live bar；本地库不足时只补当前周期 |
| `vendor/lightweight-charts.standalone.production.js` | TradingView lightweight-charts v5.3.0（Apache-2.0）本地化产物，K 线弹窗用，不依赖 CDN |
| `watchlist.json` | 自选股清单（手动/页面增删，持久化） |
| `cost_store.py` | **持仓记录**：成本/股数/方向落 `watchlist_costs.json`，总资金落 `portfolio.json`（均已 gitignore） |
| `position_advice.py` | **持仓动作引擎**：把技术面翻译成 6 档动作（止损/恐慌/减仓/加仓/做T/持有）+ 滞回/方向修正/低成交量闸门 + 一句话 + 关键价 + 盈亏仓位 |
| `ai_advice.py` | **AI 操作建议（DeepSeek）**：综合成本/持仓方向、个股技术面、所属板块资金、大盘、市场情绪，生成一句操作建议；每 5 分钟只刷新开启了预警的标的，结果缓存 `ai_advice_cache.json` |
| `board_metrics.py` | **板块/个股评分增强（客观规则）**：图1 板块评分（资金30+广度30+动量15+变化15+质量10±新闻4−拥挤10−隔夜10，乘生命周期系数）+ 图2 板内个股评分（10 项权重分位 + 硬门槛 + 龙头/中军/弹性标签）。只读 data-infra 现有 SQLite，缓存 5 分钟，只出客观分数不生成操作建议；经 `/api/fundflow` 的 `board` 字段供前端展示，并喂给 WorkBuddy 排序作输入 |
| `sector_order.py` | **WorkBuddy 排序的输入准备与落盘校验**：`prepare` 读最新对齐快照 + 图1 客观评分 + 规则观察分，输出紧凑 JSON；`commit <file>` 校验 31 行业全覆盖、行业名一致、rank 1–31 不重复后原子写入 `sector_llm.json`（`source=workbuddy`）。校验失败保留上一份，页面自动回退规则观察分 |
| `llm_sector.py` | **旧 DeepSeek 板块排序（保留备查，不再驱动页面）**：原自动调用已停用；其历史跟踪库数据仍可由 `/api/sector/track` 查询 |
| `sector_snapshot.py` | **统一输入采集器**：一轮内穿透资金流缓存、增量抓新闻、当日盘中抓涨停，三方打同一 `asof` 写 data-infra `sector_input_snapshot`；对齐校验 + 涨停 reason 降级 |
| `sector_schedule.py` / `sector_schedule.json` | **板块快照采集调度**：固定时点（工作日 `11:00 / 14:30`，仅连续竞价时段）只采集统一快照，不再调 DeepSeek；补跑窗口、对齐阈值、快照年龄可热更新；状态写 `sector_schedule_state.json` |
| `sector_llm.json` | 最近一次 WorkBuddy 板块排序结果（运行生成，已 gitignore；`source=workbuddy`） |
| `ai_config.local.json` | DeepSeek Key 与刷新配置（0600、已 gitignore），不进仓库 |
| `watchlist_costs.json` | 用户填写的成本价（运行生成、已 gitignore） |
| `alert_subscriptions.json` | 预警邮件订阅开关（页面按钮写入；未记录的标的默认开启） |
| `watchlist_view.json` | 个股技术面研判结果（运行生成） |
| `watchlist_alert_state.json` | 预警状态（每标的价格历史、上次触发时间），运行生成、已 gitignore |
| `mailer.py` | 邮件推送：SMTP/AgentMail 双方式；优先读本机 `mail_config.local.json`，未配置时只出预览 |
| `mail_config.local.json` | 本机邮箱凭据（0600、已 gitignore），不进仓库 |
| `wecom.py` | **企业微信「消息推送」Webhook 通知**：把 report 压成手机可读的 markdown（≤3800 字节），推送到群 |
| `notify.py` | **统一通知出口**：按渠道开关分发到企业微信 / 邮件，个股预警与盯盘中心巡检共用 |
| `notify_config.py` | 通知渠道开关与 Webhook 的读写；首次运行从旧 `wecom_config.local.json` 迁移 |
| `notify_config.local.json` | 本机通知配置（0600、已 gitignore）：`mail.enabled` / `wecom.enabled` / `webhook`，不进仓库 |
| 页面右上角「设置」 | 弹出「通知」面板，两个开关分别控制**邮件**与**企业微信**，点选即写本机配置并即时生效 |
| `monitor_rules.json` | 盯盘配置：敏感阈值、盯盘时点、标的、刷新节奏、邮件、关键词 |
| `monitor_log.json` | 巡检审计日志（最近200次），运行生成；前端不再展示 |
| `fund_flow.py` | 板块观察数据：**31 个申万一级行业**的成分股主力净额、本地日线涨跌、近3/5日趋势、观察分和位置研判；本地 SQLite 落库 |
| `short_term.py` | 短线后排候选与跟踪闭环：合并 data-infra 市场情绪阶段、热点概念成分、申万行业观察分、个股主力资金和日线位置；输出解释与风险；生成时把候选快照只追加写入 data-infra（`short_term_snapshot/candidate`），并回填 T+N 收益与命中率统计（`short_term_signal_return`）；不自动交易 |
| `fund_flow.json` | 板块观察数据（含盘前简报、`data_date`/`is_final` 定稿标记），运行生成 |
| `fund_flow.sqlite3` | 成分股资金流历史库（在 data-infra 数据目录，独立于其他库），首次 backfill 后每日增量 |
| `position.py` | **行业位置研判**：成分股等权合成行业日 K（本地 stock_daily，零网络）看位置分位/EMA20·50·60/RSI/动能/量能，结合资金给"可低吸/不追高/减仓/观望"；收盘确认、次日执行 |
| `premarket_push.py` | **盘前简报推送**：按配置时间（默认 08:30）定点推送企微/邮件，同日去重；支持手动推送 API |
| `盘中盯盘助手_方案文档.html` | 盯盘助手的设计方案文档 |

### 新增市场（外汇 / 期货等）

1. 在 `markets/` 下新建模块，继承 `MarketAdapter`，实现 `matches_key` / `normalize` / `fetch_quotes` / `fetch_kline`，按需实现 `search` / `is_market_open` / `relative_basis` / `display_code`；
2. 在 `markets/registry.py` 的 `_ADAPTERS` 中登记；未接入行情前设 `available=False`，即可安全占位；
3. 若该市场需要新闻，在 `news_sources/` 下加同名模块，并到 `news_sources/registry.py` 登记 `NewsSource`；
4. 上层（自选股 / 研判 / 预警 / 持仓建议 / 通知 / 前端）只读 `market_id` 与 `supports_short`，无需再写市场判断分支。

---

## 数据源

| 源 | 覆盖 | 接口 |
|---|---|---|
| 华尔街见闻 7x24 | A股 + 全球宏观 | `api-one-wscn.awtmt.com` |
| 新浪财经 7x24 | A股快讯 | `zhibo.sina.com.cn` |
| Free Crypto News | BTC / 加密 | `cryptocurrency.cv` |
| 新浪行情 | DXY、USD/CNH、原油、黄金、股指期货、6个盯盘标的 | `hq.sinajs.cn` |
| 新浪日K + 分钟K | 盯盘标的四周期均线、A股 PA 研判（`scale=5/15/60/240`） | `quotes.sina.cn` |
| OKX V5 公开行情 | 个股盯盘的 BTC/ETH 现货与 NVDA/SOXL 等股票永续：报价 + 1D/1H/15m/5m K 线 + 标的搜索目录（免认证） | `www.okx.com/api/v5` |

> 美债实际利率、VIX、稳定币供应量等无公开免费接口，评分时用消息文本 + DXY 宏观锚推断。

---

## 定时任务与调度总览

> 更完整的模块/函数级说明见项目根目录 `项目功能点梳理.md`（含使用方、具体逻辑、可复用性与逻辑准确性核查）。

### 调度原则

1. **交易日与时段统一口径**：所有调度器/行情模块都调用 `trading_session.py`（周末 + `monitor_rules.json trade_calendar.holidays`；连续竞价 09:30–11:30 / 13:00–15:00；活跃窗口 09:15–15:05），不再各写一套时间判断。
2. **单实例运行**：`server.main()` 先用 `runtime.acquire_server_lock()` 对 `.server.lock` 加 flock，再写 `.server.pid`，然后 `make_server` 绑定端口，最后才启动调度线程；已有实例或端口冲突时直接退出，不启动任何调度。`fetch_news.py --loop`、`monitor.py --loop`、`market_pulse.py --loop` 会先检查 `runtime.server_running()`，server 在跑时拒绝启动。
3. **单飞锁**：消息抓取（`fetch_news._refresh_lock`）、报价（`quotes._lock`）、盯盘研判（`monitor._view_lock`）、自选股研判（`watchlist_view._lock`）、资金流（`fund_flow._build_lock`）、盘面脉搏（`market_pulse._build_lock`）、板块快照（`sector_snapshot._collect_lock`）、板块研判（`llm_sector._refresh_lock`）、AI 建议（`ai_advice._refreshing`）均保证同一时刻只跑一轮。
4. **持久化去重**：板块时点状态写 `sector_schedule_state.json`、盘前推送写 `premarket_push_state.json`，进程重启后同一时点/同一天不会重复触发。
5. **公共能力复用**：其他模块需要消息统一调 `fetch_news.get_news()`（TTL 300 秒 + 单飞 + 统一落盘），不再各自抓上游。

### 进程内调度（`server.py` 启动）

| 任务/线程 | 入口 | 周期/时点 | 生效时段 | 去重/单飞 | 动作与输出 |
|---|---|---|---|---|---|
| 消息流 `news-loop` | `background_news_scheduler` → `fetch_news.get_news(force=True)` | 每 300 秒（`NEWS_INTERVAL` 可覆盖，最小 60） | 始终运行 | `fetch_news._refresh_lock` | 抓取→去重→过滤打分→原子写 `news.json`；启动立即抓第一轮；不再自动重算评分 |
| 盘面脉搏 `pulse-loop` | `market_pulse.start_scheduler` | 每 180 秒（`market_pulse.interval_seconds`） | 交易日连续竞价 | `market_pulse._build_lock` | 写 `market_pulse.json`；非交易时段休眠到下一开盘 |
| 盯盘巡检 `checkpoint-loop` | `monitor.scheduler_loop` | 11 个时点：09:25 / 09:35 / 09:40 / 10:00 / 10:30 / 11:00 / 11:30 / 13:30 / 14:00 / 14:30 / 14:55 | 交易日 | 内存 `_fired` + 90 秒容差 | 巡检→追消息→影响面→报告→按订阅与通知门控推送→写 `monitor_log.json` |
| 盯盘研判（事件驱动） | `quotes.start_scheduler(on_refresh=monitor.refresh_view)` | 随报价每 60 秒 | 交易日活跃窗口 09:15–15:05 | `monitor._view_lock` | 用刚落盘的报价刷新 `technical_view.json`，不再单独起研判线程 |
| 报价 `quote-loop` | `quotes.start_scheduler` | 每 60 秒（`refresh.quote_seconds`） | 交易日活跃窗口 09:15–15:05 | `quotes._lock` | 拉 A 股盯盘标的报价→原子写 `quotes.json`→同步触发研判 |
| 自选股 `watchlist-quote-loop` | `watchlist.start_scheduler(interval=300, on_refresh=watchlist_view.refresh_view)` | 每 300 秒 | 交易日活跃窗口 09:15–15:05 | `watchlist._lock` + `watchlist_view._lock` | 仅 A 股：报价→研判→`alerts.evaluate`→（AI 开启时）触发 `ai_advice.refresh` |
| 个股预警邮件队列 | `alerts._ensure_worker` / `_mail_worker` | 事件驱动（队列） | 有动作变化时 | 单工作线程 + `queue.Queue` | 汇总报告经 `notify.send` 推企微/邮件；`WB_ALERTS_DRY_RUN=1` 只打印 |
| AI 建议 `ai-advice-round` / `pending` | `watchlist_view` 触发、`ai_advice.refresh` | 事件驱动（随自选股快照） | AI 建议开启 | `_refreshing` 非阻塞锁 + `_pending.asof` 补跑 | 仅订阅标的、数据门槛可操作时调 DeepSeek；同一快照只调一次；失败保留旧文本 |
| 盘前简报 `premarket-loop` | `premarket_push.scheduler_loop` | 交易日 08:30（`fund_flow.premarket.push.time`），30 分钟补跑窗口 | `push.enabled=true` | `premarket_push_state.json` 同日去重 | 校验交易日、`data_date == 上一交易日`、`is_final` 后推企微/邮件；不满足拒绝推送 |
| 板块快照采集 `sector-loop` | `background_sector_scheduler` → `sector_snapshot.collect` | 每 15 秒检查；时点 11:00 / 14:30 | 交易日且 `sector_schedule.enabled=true`（循环内热读） | `sector_schedule_state.json` 持久化去重 + `_collect_lock`；busy 不标记、下轮重试 | 只采集统一快照（资金流/新闻/涨停）→ 对齐校验 → 写 data-infra `sector_input_snapshot`；排序与催化研判由 WorkBuddy 自动化「板块排序 · 11:02 / 14:32」（错开 2 分钟等快照落盘）调用 `sector_order.py prepare/commit` 落 `sector_llm.json`；补跑窗口 15 分钟，超窗记 `missed` |

### 外部 LaunchAgent（macOS 开机自启）

| Label | 作用 | 说明 |
|---|---|---|
| `com.yans67.trading-workbench` | 常驻运行 `server.py`（端口 30111） | `KeepAlive` 异常退出自动拉起，日志 `logs/server.log` / `logs/server.err.log` |
| `com.yans67.trading-workbench-tunnel` | `tunnel.py serve` → Cloudflare Quick Tunnel 内网穿透 | 地址变化落盘 `tunnel_url.json` + 发邮件；日志 `logs/tunnel.log` / `logs/tunnel_manager.log` |
| data-infra 回填任务 | 每交易日 18–23 点回填涨停原因等日频数据 | 由 data-infra 侧 LaunchAgent 负责 |

### 已移除的旧调度

- 启动预热刷新 `initial_refresh_async`（启动不再全量抓取）；
- 12 小时后台评分 `background_score_scheduler`（评分只在手动刷新 `/api/refresh` 时与消息抓取同锁执行）；
- 盯盘独立研判线程 `monitor.analysis_loop`（改为报价落盘后同步触发）；
- 自选股模块的旧 `watchlist_view.start_scheduler`；
- 板块 12:30 午休时点。

### 调度相关配置与状态文件

| 配置/状态 | 位置 | 说明 |
|---|---|---|
| 消息流间隔 | `filter_rules.json thresholds.refresh_seconds`（默认 300）或环境变量 `NEWS_INTERVAL` | 同时作为 `get_news()` 的 TTL |
| 报价/研判节奏 | `monitor_rules.json refresh`（`quote_seconds` 60、`analysis_seconds` 60 兼容保留、`quotes_ttl_seconds` 180、K 线 TTL 分级） | 修改后需重启生效 |
| 盘前推送 | `monitor_rules.json fund_flow.premarket.push`（`enabled` / `channel` / `time`） | 模块加载时读取，修改后需重启 |
| 板块时点与策略 | `sector_schedule.json`（`enabled` / `times` / `catch_up_min` / `aligned_tol_min` / `max_snap_age_min` / `limitup_fallback` / `news_hours` / `pages_ths` / `pages_em` / `force_flow`） | 支持 `GET/POST /api/sector/schedule` 热更新，非法或非连续竞价时点会被拒绝 |
| 运行状态文件（均已 gitignore） | `.server.lock`、`.server.pid`、`sector_schedule_state.json`、`premarket_push_state.json`、`watchlist_quotes_other.json` | 单实例锁、进程号、板块时点去重、盘前同日去重、非 A 股报价快照 |

### 启动自检日志

正常启动后 `logs/server.log` 应出现：

```
[盘面脉搏] 全市场资金流监测已启动（交易时段每 3 分钟）
[盯盘] 盘中盯盘助手已启动（时点巡检 + 报价后同步研判）
[报价] 报价线程已启动（交易时段 60 秒）
[个股] 个股盯盘线程已启动（A股，交易时段 5 分钟，报价/研判/预警/AI 同步）
[盘前] 简报推送线程已启动（交易日 08:30）
[板块采集] 定时统一快照采集已启动（11:00, 14:30；排序由 WorkBuddy 自动化完成）
```

若重复启动，第二个进程会打印：`[启动] 检测到已有实例在运行（.server.lock 被占用），本进程退出，不启动任何调度`。

### 运行日志与收盘复盘（`runlog.py`）

所有功能入口统一经 `runlog.py` 记录结构化事件：落盘 `logs/run/YYYY-MM-DD.jsonl`（每行一个 JSON，保留 30 天，已 gitignore），并同步打印一行可读镜像到 `logs/server.log`。

- 字段：`ts`、`module`、`action`、`event`（`run`/`skip`/`fire`/`startup`/`sleep`/`wake`/`api`/`error`）、`status`（`ok`/`skipped`/`busy`/`degraded`/`missed`/`error`）、`trigger`（`scheduler`/`manual`/`api`/`event`/`startup`/`cli`）、`started_at`、`duration_ms`、`scheduled_for`、`delay_seconds`、`input`、`output`、`error`。
- 输入/输出摘要自动脱敏（`token`/`api_key`/`webhook` 等字段打码）并截断长文本与长列表；日志写入失败不影响业务。
- 已接入：消息流与逐源抓取、流动性评分、报价、盘面脉搏（含日频回看）、盯盘巡检/研判、自选股行情/研判、个股预警与推送、AI 建议（含逐只模型调用耗时与字数）、盘前简报、板块统一采集/LLM 研判/时点触发与补跑、资金流、短线情绪、K 线、通知发送、所有写接口（`POST /api/*`）以及失败或耗时 ≥800ms 的 GET 接口（`RUNLOG_API_ALL=1` 可记录全部 GET）。
- 调度时间核对：时点类任务（盯盘巡检、板块时点、盘前推送）记录 `scheduled_for` 与 `delay_seconds`；周期类任务每次执行记录 `started_at`、`duration_ms` 与 `trigger`，线程休眠/唤醒也会记 `sleep`/`wake` 事件。
- 收盘复盘命令：

```bash
python3 runlog.py summary                      # 今天：功能点汇总 + 错误/异常 + 调度时间线
python3 runlog.py summary 2026-12-21 --timeline
python3 runlog.py summary --module sector --errors
```

---

## 消息筛选规则（`filter_rules.json`）

- **强信号**：命中标题即进入候选（如"出口管制""降息""降准"）
- **弱信号**：需命中 ≥1 个关键词，且来自强来源或含动作词
- **来源权重**：官方公告/路透/央行 = 3；主流财经媒体 = 2；自媒体 = 1
- **排除词**：广告、带单、招聘等直接丢弃
- **分级**：得分 ≥7 = S，≥4 = A，其余 B；只保留 S 和 A
- **方向判定**：用正则支持中间插字（如"下调1年期LPR"判利好、"下调英伟达目标价"判利空），遵循 A股习惯 **红=利好/上涨，绿=利空/下跌**

---

## 流动性评分规则（`liquidity_rules.json`）

四条线，均映射到 1-100 分：

| 分数 | 分档 |
|---|---|
| 90-100 | 极其宽松 |
| 70-89 | 宽松 |
| 50-69 | 中性 |
| 30-49 | 偏紧 |
| 10-29 | 紧张 |
| 1-9 | 危机 |

- **GA 全球美元基准** = 美联储政策30 + 美债实际利率25 + DXY20 + 离岸美元融资15 + 风险偏好10
- **A股** = 央行政策30 + 社融/M2 20 + 成交额20 + 两融/ETF 20 + 风险偏好10
- **SOX** = GA×50% + 产业资金(资本开支20 + 板块资金流20 + HBM景气10)×50%
- **BTC** = GA×40% + 加密专属(ETF资金流25 + 稳定币20 + 链上15)×60%

每个维度：**硬数据锚定基础分 + 消息命中做修正**，避免分数长期卡在50或随消息剧烈跳动。A股语料会剔除海外央行表态，避免串味。

---

## 盘中盯盘助手（`monitor_rules.json`）

**定位**：盘中交易辅助助手，只做辅助判断 + 主动提醒，不替你下单、不自动交易。

**监控标的**：
- **A股**（6个）：上证指数、科创50、创业板指、银行ETF、消费ETF、半导体ETF
**盯盘时点**（北京时间，共11个点）：09:25 集合竞价 → 09:35 → 09:40 → 10:00 → 每半小时至 11:30 → 13:30 → 14:00 → 14:30 → 14:55 尾盘。非交易日自动跳过。

### 刷新节奏（报价与研判同频，巡检独立）

| 层 | 周期 | 做什么 | 产出 |
|---|---|---|---|
| 报价线程 `quotes.py` | **交易时段 60 秒** | 拉 A股报价（非交易时段休眠） | `quotes.json` |
| 研判（报价后触发） | **交易时段 60 秒** | 用刚落盘的报价 → 异动检测 → PA + 多周期均线研判 | `technical_view.json` |
| 时点巡检 `scheduler_loop` | 固定时点（11 个） | 研判 + 追消息 + 影响面 + 报告 + 邮件 + 日志 | `monitor_log.json` + 邮件 |

关键设计：**报价与研判同频、同一份数据**。旧版把"拉报价"绑死在"跑完整研判"里，一次要串行发 15+ 个 HTTP 请求，报价粒度被迫等于巡检粒度（最长 30 分钟）。现在报价线程在交易时段每 60 秒拉一次，落盘后立即在同一线程里跑研判——研判读到的就是刚写入的报价，不会再出现"新价格配上一轮技术面"。日K 缓存 30 分钟、分钟K 缓存 45 秒，稳态一轮研判约 2 秒。前端 `/api/quotes` 每 60 秒只更新价格节点（带涨跌闪烁），不重建卡片。

**K 线粒度（重要）**：历史 K 线是 `1D / 60m / 15m / 5m` 周期 bar，**不是秒级、也不是统一 1 分钟**；A 股分钟 K 用周期结束时刻标记（5m 的 `15:00`、60m 的 `10:30/11:30/14:00/15:00`），OKX 用周期开始时刻标记。60 秒刷新只拉**报价快照**，不会每 60 秒重拉全量 K 线；增量同步按周期 TTL 节流（5m 约 5 分钟、15m 约 15 分钟、60m 约 65 分钟、日线约 25 小时）。live bar 只把最新价写进当前周期的 `close`，保留原 `open/high/low`，并用最新价向外扩展高低点；**不会拿当日最高/最低去填分钟 bar**。A 股收盘后、午休、集合竞价不合成分钟 bar，直接用最后一根已完成 K 线，避免幽灵 K。

> 调度器修复：旧版用 `if cand <= now: cand += 1天` 判断时点，而循环必须睡到点才醒、醒来必然晚零点几秒，于是该时点被判为"已过期"推到明天 —— 当天巡检永不执行（日志里 0 条"定时·"）。现改为 **90 秒容差 + 已触发时点去重 + 20 秒粒度唤醒**，实测 11 个 A股时点全部准点触发。

**技术面异常**（当前阈值）：日内跌/涨>0.7%、相对上次巡检>0.3%为高优先级；**<0.3%的上下浮动也全部记录为"微幅波动"**（不漏任何变动，但不触发邮件）。另有振幅≥1.5%、量能放大1.6倍、均线偏离0.25%、板块背离0.6%、关键整数位。阈值都在 `monitor_rules.json` 的 `thresholds` 里，直接改数值即可。

### PA + 多周期均线技术研判（`ictpa.py`）—— 盯盘不只盯数字，还要给出观点

盯盘中心独立展示研判面板，每个标的给出**带观点**的分析（方向立场 + 理由 + 触发位 + 失效位 + 目标位），而非复述行情。分析维度：

| 维度 | 内容 |
|---|---|
| **支撑/压力区间** | 摆动高低点聚类成**区间**（不是一条线），标注测试次数。重点看价格进区后的反应 |
| **市场结构** | 高点/低点抬高或降低、向上突破前高/向下跌破前低、趋势反转确认——均为道氏/PA 定义 |
| **★多周期均线** | 趋势层：日线 MA5/20（±1）、60分 MA5/20（±2）；入场层：15分 EMA5/10（±2）、5分 EMA5/10（仅点位，0 分） |
| **区间位置** | 价格在近 20 根 K 线高低区间的位置（上沿/中轴/下沿，±1），纯 PA 概念 |
| **★价格到位反应** | 长影线拒绝、看涨/看跌吞没、收盘位置(CLV)——这是研判的核心 |

研判打分（净分 → 偏多≥3 / 偏多(弱)≥1 / 偏空≤−3 / 偏空(弱)≤−1 / 其余中性）：
结构趋势 ±1 + 60分MA ±2 + 15分EMA ±2 + 价格行为反应 ±2 + 当日报价涨跌 ±3 + 区间位置 ±1；日线 MA ±1 仅在当日波动 <3% 时计入。60分均线为**否决层**：短线看多但 60分 MA 空头排列时，文字标注"属反弹，降低预期"。

**周期分工（盘中可用的关键）**：日线/60分钟定趋势，15分钟定方向，5分钟只定触发/失效价位。5 分钟不进方向分的原因：研判每 60 秒刷新，5 分钟 EMA 金叉死叉会反复出现又消失，计入分数会导致方向来回跳。A股四周期 K 线来自新浪（`scale=5/15/60/240`），TTL 分级为 5分 20s / 15分 45s / 60分 300s / 日线 1800s；参数在 `monitor_rules.json` 的 `refresh.kline_ttl_by_scale` 与 `ictpa.ma` 可改。

> 换成分钟周期后必须同步修正四处，否则会得出"当日跌 4.5% 却判偏多"或"拿最远的压力当触发位"的错误结论：① 当日动能改用**报价里的当日涨跌幅**，不能用"最后一根 15 分钟 K"的涨跌；② 目标价按**由近及远**排列并去重；③ 5 分钟摆动点只用于触发/失效，不能混进目标位；④ **区间按绝对距离排序**——`dist_pct` 对支撑为正、对压力为负，直接排序会把压力按"最远在前"排反，导致卡片拿最远、只测过 1 次的区间当触发/失效位，而忽略最近的一档。

**支撑/压力展示规则**：卡片**只显示最近一档支撑和一档压力**，避免远端点位干扰判断；价格突破当前档位后，引擎会自动切换到下一档。`×N` 是测试次数，≥3 标「强」（实心底纹），表示反复验证过的区间。目标位仍按近端与当日高低给出，不受展示档位数量影响。

**研判文字**：卡片「依据」用大白话短句（结构、均线、动能、位置各一句），完整推理保留在 `view.reasoning_detail` 中供 API 查询。A 股以做多为主，偏多时显示「机会」，偏空时显示「风险提示」，不出现做空触发措辞。

**当日高低锚点**：研判会把报价里的当日最高/最低纳入目标位候选（以"当日 HH–LL"chip 展示）。盘中已验证的真实价位比聚类区间更近，避免"大跌后却上看 +8% 处压力"的错位。例如英伟达当日低 136.51，目标写成「下看 136.51，再到 124.5」，而非直接跳到远端 124.5。

**报价新鲜度**：顶部报价状态在交易时段显示 `报价 HH:MM（Ns前）`，非交易时段显示 `收盘数据 · 非实时`；`quotes.json` 用 `stale` 字段标记是否沿用收盘数据。非交易时段不会把周五的涨跌当成"实时异动"上报——异动条会标注「收盘」。异动条优先用 60 秒报价算出的实时异动（日内涨跌/振幅），紧随报价的研判补充量能/均线/背离类异动。

> 研判是**概率语言**，基于 PA 与多周期均线规则推断，**非投资建议**。A股用新浪分钟K+日K。研判在**非交易日也会生成**（用最新收盘数据兜底），周末打开仍能看完整的支撑压力。

**核心链路**：异动检测 + PA/多周期均线研判 → 追查催化事件（**加分项，非门槛**）→ 影响面打分 → 买卖参考 → 邮件推送 → 写日志。

**研判接口**：`/api/monitor/tech` 返回研判 + 本轮异动 + 报价快照（前端唯一数据源，60 秒轮询）；`/api/quotes` 返回 60 秒级报价（仅用于局部更新价格）。

**事件驱动策略**：催化事件**不再是"记不记、发不发"的门槛**。旧策略要求「技术异动 + 90 分钟内明确事件」同时成立才记录，导致盘中绝大多数真实异动被静默丢弃（日志里大量 `report=None` 的空壳）。现在：**技术异动必记必报，催化事件只影响邮件优先级与标题**。一条消息要算"明确催化事件"需同时满足三要素：
1. **事件动词**：命中发布/公布/不及预期/出口管制/降息/财报等（不是泛泛评论）
2. **时间戳在窗口内**：消息发布时间与异动时刻相差 ≤90分钟（时间窗口可配）
3. **主体相关**：消息标题命中标的关键词

> 例：OpenAI 发布营收不及预期 → 科技股下跌，会作为催化事件写进报告并提升邮件优先级；没有消息催化的技术性回调同样会被记录，只是标注"未追查到明确催化事件"。

**邮件策略**：仅**自动巡检**发邮件（手动巡检只更新看板不发，避免调试打扰）；触发条件为「有 high 级异动」或「有 S 级事件」，可在 `mail.send_on_anomaly` / `send_on_s_news` / `send_on_normal` 配置。报告中的催化事件都带**明确消息时间戳**。

**影响面打分权重**：技术 55% / 消息 35% / 流动性 10%（`judgement.weights` 可调）。流动性评分不再后台定时重算，只在手动刷新时更新，盘中基本不变，因此权重被主动下调，避免一个上午不动的分数持续压制实时信号。

**买卖参考四档**：偏多关注 / 偏空警惕 / 观望 / 中性震荡。不写"买/卖"指令，每条判断都带依据。

**邮件配置**（`monitor_rules.json` 的 `mail` 段）：已配置 163 邮箱；本机凭据放在 `mail_config.local.json`（权限 0600、已 gitignore），环境变量 `WB_MAIL_*` 仍可覆盖。如需换邮箱，配置结构：

```json
"mail": {
  "enabled": true,
  "provider": "smtp",
  "smtp_host": "smtp.qq.com",
  "smtp_port": 465,
  "smtp_ssl": true,
  "sender": "你的邮箱@qq.com",
  "password": "SMTP授权码",
  "recipients": ["收件邮箱@example.com"],
  "send_on_anomaly": true,
  "send_on_s_news": true
}
```

QQ/163 用**授权码**（非登录密码），Gmail 用应用专用密码。也支持 `provider: "agentmail"`（填 `agentmail_api_key` + `agentmail_inbox`）。配好后点工作台的「测试邮件」验证。

**安全提示**：`monitor_rules.json` 会同步到 Git，**不要把授权码写进去**；本机用 `mail_config.local.json`（已忽略）或环境变量：

```bash
WB_MAIL_USER=你的邮箱 WB_MAIL_PASS=授权码 WB_MAIL_TO=收件人 python3 server.py
```

---

## 持仓盯盘 · 动作建议（`position_advice.py` + `alerts.py`）

原「个股盯盘」已改为**持仓盯盘**：主要用于记录自己的持仓，推送不再是「突破压力位」这类技术播报，而是翻译成持仓者该干什么。

### 持仓记录（`cost_store.py`）

- 每只标的在卡片上填 **成本价**（必填，填了才算持仓、才会收到动作推送）、**股数**（可选，填了才能算浮亏金额、做T股数和仓位占比）。
- 面板右上角填 **总资金**（`portfolio.json`），用于算「仓位占比」；不填则不显示。
- A股只做多，不显示方向开关；OKX 合约可切多/空。
- 接口：`POST /api/watchlist/cost {"key","cost","shares"}`、`POST /api/portfolio/capital {"total_capital"}`；`/api/watchlist` 返回 `costs` 与 `capital`，每个 view 带 `advice`（动作建议）。

### 6 档动作（优先级从高到低）

| 动作 | 触发条件（由技术面组合而来） | 一句话长什么样 |
|---|---|---|
| **止损/清仓** | 偏多研判 + 价格跌破失效位（带 0.2% 穿透容差） | 跌破 83.68 失效位，持有理由不成立，建议清仓或只留观察仓 |
| **恐慌警惕** | 放量急跌：当日 ≤ -3% 且量比 ≥1.5；或 ≤ -6% 且量比 ≥1 / 5分钟急跌；或 ≤ -8% | 放量急跌（今日 -6.5%，量比 1.2），有恐慌出逃迹象：别追杀、别补仓，等反抽到 80.63 附近再处理 |
| **减仓/止盈** | 到达**盈利方向**的目标 / 跌破 15 分 EMA10（0.5% 滞回）/ 跌破 60 分 MA20 / 研判转空且价格贴近均线 | 跌破 15 分均线 83.87 转弱，先减一半，剩下的看 82.76 能不能守住 |
| **可加仓** | 偏多（净分 ≥3）+ 价格回踩最近支撑窄区间（±0.5%）+ 未破失效位 | 回踩 84.26~84.38 支撑企稳，可以小仓补一点；跌破 81.18 就停 |
| **可做T** | 震荡结构 + 当日振幅 ≥3% + 区间位置 ≥75（高抛）或 ≤25（低吸）；已在 T 档用 70/30 维持 | 冲到区间上沿 174.98，可卖一部分做T，回落到 170.87 附近再接回 |
| **继续持有** | 以上都不满足，**只更新页面状态、不推送** | 走势正常，继续持有；跌破 83.01 再处理 |

补充规则：
- **状态机 + 滞回**：更紧急的档位立即切；降级（如减仓→持有）要连续 3 轮确认且距上次推送 ≥30 分钟。失效位/支撑/均线/目标位在 0.4% 内的滚动微调沿用上一轮值，止损线不再自己往上跑。
- **风险解除**：从减仓/恐慌/止损回到正常档时，只推一条「风险解除」，不再推「继续持有」；且此前必须真的推过风险档。
- **止损当日锁定**：止损推送后当天不再推任何动作（OKX 同样按本地日切重置）。
- **方向修正**：研判转空时 `targets` 是下方支撑，不再当成多头的「止盈目标」。
- **低流动性降频**：OKX/美股 15 分钟量比 <0.5 时，暂停新增减仓/加仓/做T 判断（止损、恐慌仍保留）。
- **同文案 4 小时内不重复推**，避免价格在同一阈值附近来回导致复读。
- 底部原有的 10 条技术规则仍照常计算（作为动作判定的证据与历史记录），但**不再逐条推送给用户**。

### 推送规则（动作状态机）

- 只推**填了成本**的持仓，且该标的「预警」开关为开。
- 每 5 分钟一轮；升级（更紧急）立即推，降级连续 3 轮确认 + 至少 30 分钟驻留；止损/恐慌立即推且当日锁死。
- 断档重置 `now - last_ts > 600` 秒（轮询间隔 2 倍）；A股只在 09:30–11:30、13:00–15:00 评估，OKX 7×24。
- 推送走企业微信 markdown（一条一个标的）：标题 `名称 代码 · 动作`，正文五行：**一句话 / 持仓 / 关键价 / 为什么 / 提醒**。
- 用 `backtest_alerts.py` 重放验证：
  - 12-17/18 富瀚微+乐鑫：旧规则 18/22 条 → 现 **2/2 条**；
  - NVDA（OKX 永续）12-20 按 5 分钟节拍 208 次轮询：旧逻辑 **22 条**（含 9 条「继续持有」）→ 现 **2 条**（01:35 减仓、06:15 止损，之后当日锁定）。
  - 命令：`python3 backtest_alerts.py --date 2026-12-20 --keys okx_NVDA-USDT-SWAP --interval 5m`

### 研判窗口（至少近一个月）

| 周期 | 研判用多少根 | 覆盖时间 |
|---|---|---|
| 15 分钟（主研判） | 480 根 | ≈30 个交易日（约 1.5 个月） |
| 5 分钟（入场点） | 480 根 | ≈15 个交易日 |
| 60 分钟 | 240 根 | ≈60 个交易日 |
| 日线 | 120 根 | ≈半年 |

首次添加标的的 backfill 按上表拉取（`history_store.BACKFILL_DATALEN`）；区间位置回看 80 根 15m（≈5 个交易日）。

### 预警订阅开关（`subs.py`）

**盯盘中心和持仓盯盘的每张卡片右上角都有「预警 开/关」小按钮**，点一下即切换该标的是否接收推送；两个面板右上角显示已开/总数。

- 状态落 `alert_subscriptions.json`，按 `scope`（`monitor` 盯盘中心 / `watchlist` 持仓盯盘）+ 标的 key 记录；**未记录过的标的默认开启**。
- **持仓盯盘**：未订阅的标的仍照常推进状态（价格/时间戳/点位/量比基线），只是不评估、不推送 —— 重新打开订阅时不会因为价格过期而误报。
- **盯盘中心**：巡检时先按订阅过滤异动，未订阅标的的异动不进报告、不发通知；日志里记 `muted` 条数与「未订阅已跳过」说明。页面研判卡片与异动条仍展示全部标的，不受影响。
- 接口：`GET /api/alerts/subs`、`POST /api/alerts/sub {"scope","key","on"}`；`/api/watchlist` 与 `/api/monitor/tech` 也会带上 `subs` 字段。

A 股只在 09:30–11:30、13:00–15:00 评估；OKX 7×24 评估。参数在 `monitor_rules.json` 的 `watchlist_alerts` 段，每条规则可单独改阈值/冷却。动作建议只做提醒，不自动下单；不构成投资建议。

---

## 板块观察模块（`fund_flow.py`）

**31 个申万一级行业（全行业覆盖）**：机械设备、电子、医药生物、基础化工、电力设备、计算机、汽车、轻工制造、建筑装饰、有色金属、国防军工、公用事业、环保、传媒、交通运输、通信、食品饮料、农林牧渔、纺织服饰、家用电器、商贸零售、房地产、社会服务、非银金融、建筑材料、石油石化、钢铁、银行、煤炭、美容护理、综合。

**口径（重要）**：行业净流入 = 行业**全部成分股的主力净额（`r0_net`）加总**，与展开的成分股 Top10 完全同源。旧版用 ETF 代码拉资金流，那是 ETF 申赎规模，不代表行业，已弃用。

**成分与涨跌幅全部用本地 data-infra 数据**（不依赖外部网站的分类页）：
- **成分股**：本地 `sw_industry.sqlite3` 的 `sw_industry_map`（申万2021 三级，5574 只）。每个行业对应一个申万一级（`monitor_rules.json` 的 `sectors[].sw.l1`），31 个行业成分合计 5574 只，无重叠、全覆盖
- **涨跌幅**：本地 `a_share_history.sqlite3` 的 `stock_daily` 取最近两个交易日，用 `qfq_close` 相邻日收益 **等权平均**（前复权含分红）。**等权口径已用东财行业板块权威涨跌幅实测 12 个行业验证**：等权平均绝对误差 0.024pp，市值加权 0.436pp（银行等权 +0.18% = 东财 +0.18%，市值加权 +0.59% 反而偏离）。东财/申万行业涨跌幅本就是等权编制（一只典型成分股的表现），市值加权是指数点位概念，不能对标 —— 因此维持等权

**数据源**：
- 全市场资金流当日快照 `ssl_bkzj_ssggzj`（翻页拉 6460 只，缓存1小时）→ 覆盖全部申万成分，31 行业当日流入流出 100% 可得
- 个股历史 `ssl_qsfx_zjlrqs` → 首次**全量 backfill 5574 只**落 `fund_flow.sqlite3`（data-infra 数据目录，只留最近60天），12 线程并发约 20 分钟；之后每日只追加新交易日
- 成分股行情 `getHQNodeData?node=hs_a` 分页（约56页，26秒，缓存1小时，含流通市值 `nmc`/换手率/涨跌幅）→ 成分股 Top10 字段

**看板字段**：
- 数据日期 + `收盘定稿/盘中快照` 标记（早于当天即定稿），不再把盘中快照当昨天数据
- 今日涨跌（成分股等权，前复权含分红）、今日净流入、主力净额
- 近3日累计 vs 前3日累计、近5日累计 vs 前5日累计（**窗口不重叠**，分母有 1000 万量级门槛，避免小基数放大）
- **趋势**：综合3日/5日 → 持续增强 / 转为增强 / 震荡 / 转为减弱 / 持续减弱
- 近5日迷你柱状图（红=净流入，绿=净流出）；`trend_20d` 提供近 20 个交易日的日度主力净额/净额/成交额，供表格迷你柱与点击弹窗使用

> 趋势"增强"指主力净额在增加（含流出收窄），"减弱"指流入减少或流出扩大，**不代表当日资金的正负**。当日正负看"今日净流入"列的颜色。

### 板块/个股评分增强（`board_metrics.py`）

在资金流与 AI 排序之外，补一套**纯客观评分**（不生成买卖建议，操作建议一律由 LLM 出）：

**图1 · 板块评分（满分 100，再乘生命周期系数）**：3/5 日资金流强度 30 分、MA20/MA60 板块广度 30 分（成分股站上均线比例，防「少数股拉指数」）、3/5 日涨幅动量 15 分、资金/涨幅/广度变化 15 分、数据质量 10 分、新闻热度 ±4 分、人气拥挤最多扣 10 分、隔夜风险最多扣 10 分。生命周期按题材持续天数给启动 1.0 / 发酵 1.1 / 高潮 0.8 / 退潮 0.5 系数。结果随统一快照一起供 WorkBuddy 排序读取，并在点开行业的龙头表头展示强度、广度、拥挤与阶段。

**图2 · 板内选龙头（板内分位加权）**：5 日涨幅分位 20%、3 日涨幅分位 12%、5 日净流入排名 20%、净流入占成交额 12%、成交额分位 6% + 换手分位 6%、连续流入天数 8%、跑赢板块天数 6%、启动早晚 4%、持续领涨 4%、下跌修复 2%。硬门槛：5 日累计资金为正、至少 3 日流入、跑赢板块、强度靠前、资金领涨或容量中军、净流入占成交 ≥3%、非封板。按分数输出龙头/中军/弹性角色标签。成交额用**板内分位**而非绝对值，避免大市值股永久霸榜。

数据源全部复用 data-infra 现有表（`industry_flow` / `stock_daily` / `sw_industry_map` / `limit_up_event` / `market_breadth_daily` / `sector_news`），不新拉数据。行业代码统一为带市场前缀，日线查询用裸码；全市场 31 行业约 1.7 秒算完，缓存 5 分钟。前端在点开行业后、成分股相对资金流表上方展示龙头评分表；短线候选表增加「板内排名」列作标注（不改后排观察分）。

### 行业位置研判（`position.py`）

资金流只回答"钱往哪走"，不回答"现在这个位置能不能追"。位置研判用**行业成分股等权合成的行业日 K**补上这一环，输出「位置研判」列，回答**能不能追 / 要不要减仓**。

**合成日 K 口径**：从本地 `stock_daily` 取成分股 `qfq_close`，算每日收益率等权平均后累成净值曲线（起点 100），开高低用成分股开/高/低相对前收的等权收益累成，量能用成分股成交量加总。**与涨跌幅完全同口径、零网络依赖、31 行业覆盖 100%**。实测银行 12-18 合成涨跌 +0.181%，与看板 +0.18% 一致。

**五个维度**：
- **位置分位**：现价在近 20 根合成日 K 的高低区间中所处位置（0=最低，100=最高）
- **EMA 结构**：**EMA20 / EMA50 / EMA60** 三条均线的数值与现价相对位置、多头/空头/纠缠排列
- **RSI**：>70 偏超买（追高性价比低），<30 偏超卖
- **近段动能**：最近 5 根 K 累计涨跌
- **量能**：最后一根 / 近 20 根均量

**输出**：观察优先级分数、重点观察/等待确认/风险规避状态和通俗依据，并保留原行业位置研判（可低吸 / 不追高·等回踩 / 减仓警惕 / 观望 / 规避）。评分综合资金强度与持续性、价格确认和行业位置；位置偏高、涨幅过快或资金转弱会降低优先级。

## 板块 AI 排序与跟踪闭环（`llm_sector.py`）

规则观察分只回答「今天资金强不强」，AI 排序补上「为什么强、能不能持续、规则分是否漏掉催化」：

- **统一输入快照（解决时点错配）**：`sector_snapshot.py` 一轮采集把三类数据拉到同一时点，写进 data-infra `sector_input_snapshot`，各自记录真实采集时刻（资金流/新闻/涨停），统一 `asof`。三方采集时刻相差都在阈值内（默认 3 分钟）才标 `aligned=1`；**AI 只读 aligned=1 且未超龄的快照**（默认 20 分钟），从不再现场抓新闻。任一源失败则该源时刻留空 → `aligned=0`，留档但不研判。
- **输入**：① 31 行业资金/涨跌/趋势/位置（取自同一轮 `fund_flow.build(force_cache=True)`，**不含成分股 Top5**）；② 同轮回采的最近 48 小时新闻（同花顺 7x24 带 `field` 行业/概念标签与关联个股、东方财富快讯）；③ 当日盘中涨停原因、题材词频与涨停个股。新闻关联个股与涨停名单合并成候选池（最多 80 只，代码统一补市场前缀），名称与行业用成分股映射内部补全，不喂给模型。
- **输出**：31 行业完整排名（1–31），每行业给方向（看多/中性/谨慎）、置信度、催化摘要、判断理由、风险。由 WorkBuddy 自动化产出，经 `sector_order.py commit` 校验 31 行业全覆盖、行业名一致、rank 1–31 不重复后原子写入 `sector_llm.json`（`source=workbuddy`）；校验失败保留上一份，页面自动回退规则观察分。
- **排序决策**：WorkBuddy 排名与规则观察分并列展示；表格显示 `WorkBuddy 序 + 相对规则排名变化`（↑ 表示上调），展开行业可看催化/理由/风险与图1客观强度条、图2板内个股评分 Top10。
- **调度（固定时点，盘中运行）**：交易日按 `sector_schedule.json` 在 **11:00 / 14:30** 采集统一快照（仅连续竞价时段 09:30-11:30 / 13:00-15:00），每时点当天只触发一次，状态写 `sector_schedule_state.json`；`catch_up_min`（默认 15 分钟）补跑最近一个到期时点。配套的 WorkBuddy 自动化「板块排序 · 11:02（WorkBuddy）」「板块排序 · 14:32（WorkBuddy）」顺延 2 分钟读已落盘的快照做排序并落盘（避免同分钟抢跑）；若两者都缺失，页面回退规则分并提示「WorkBuddy 排序未生成」。配置可在 `sector_schedule.json` 修改，或调用 `GET/POST /api/sector/schedule` 热更新（无需重启）：
  | 字段 | 含义 | 默认 |
  |---|---|---|
  | `enabled` | 总开关 | `true` |
  | `times` | 固定快照采集时点（仅连续竞价时段；WorkBuddy 排序自动化需同步） | `11:00 / 14:30` |
  | `catch_up_min` | 时点到期后的补跑窗口（分钟） | `15` |
  | `aligned_tol_min` | 三方采集时刻对齐阈值（分钟） | `3` |
  | `max_snap_age_min` | 快照最大可用年龄（分钟），超龄跳过 | `20` |
  | `limitup_fallback` | 涨停 reason 盘中缺失降级：`news_fields`（用题材词频/新闻兜底）\| `skip`（本轮不出个股） | `news_fields` |
  | `news_hours` / `pages_ths` / `pages_em` | 新闻窗口与抓取页数 | `48 / 3 / 2` |
  | `force_flow` | 采集时是否穿透当日资金流缓存 | `true` |
- **各输入的刷新频率**：三类数据现在由同一轮采集**同时刷新**（默认每个固定时点一次），不再各自为政：
  - 资金流：`force_cache=True` 穿透当日资金流/行情缓存重拉，不触发全量 backfill；其余时间 `fund_flow.json` 随评分任务 00:00/12:00 重建，前端每 2 分钟只读该文件。
  - 新闻：采集时增量抓同花顺 3 页 + 东财 2 页，按 id 去重入库，再读回 48 小时窗口；研判阶段只读库，不再现场抓。
  - 涨停：采集时用当日交易日盘中抓取涨停池（同花顺 `date=今日`），不再等盘后回填；盘后 `daily_backfill.py` 的 `emotion` 步骤仍照常回填历史。
- **降级**：① 任一源失败 → 未对齐 → 跳过本轮采集；② 涨停 reason 盘中为空/滞后 → 用当日真实题材词频兜底（默认），不出个股时设 `limitup_fallback=skip`；③ WorkBuddy 排序自动化未运行或 `sector_order.py commit` 校验失败 → 保留上一份排序，当日无新排序时页面回退规则观察分并标注「WorkBuddy 排序未生成」；④ 快照超龄 → 跳过。
- **手动入口**：点「✦ AI 研判」或 `python3 llm_sector.py refresh --force` 都是「立即采一轮 + 研判」；`POST /api/sector/snapshot/collect` 只采集不研判（审计/调试）；`python3 sector_snapshot.py collect` 等价 CLI。
- **落库验证**：每次成功研判写入 data-infra `sector_judgement(_item)`（快照只追加，表头 `top5_stocks_json` 保存当日个股 Top5，旧库自动加列），工作台刷新时自动回填 T+1/3/5 收益（行业等权，基准为 31 行业等权平均）；`/api/sector/track` 可查 AI Top5 与规则 Top5 的平均超额、胜率，以及 AI 上调/下调组的表现。个股 Top5 暂未纳入收益回填。
- **新闻源**：同花顺 7x24 已同时接入工作台消息流（`fetch_news.py`），行业催化明细走 data-infra 新闻表（标签更完整）。

> 模型输出仅用于研究归因与排序参考，不构成投资建议；所有数字来源于规则层快照，模型不得编造。

## 短线情绪候选（`short_term.py`）

候选以**后排观察**为定位，不追连板高标。流程为：市场阶段先确定风险环境 → 热点概念和行业板块确定主线 → 个股资金与价格位置筛选 → 解释入选理由和风险。情绪处于冰点、退潮或高潮派发时，名单仍用于跟踪，但页面标记为只观察。

- **市场情绪**：data-infra 的涨停家数、炸板率、连板梯队、晋级率、昨日涨停收益与双轴阶段评分。若评分日期没有跟上市场广度，候选保持只观察状态。
- **板块/概念**：板块观察分来自申万一级行业；热点概念来自当日涨停原因验证过的题材，并展示板块涨跌、涨跌家数、资金净流入/成交额及成分股。概念热度以价格和涨跌广度为底，再加入资金净流入占成交比例。
- **个股过滤**：要求主力净流入、资金净额/成交额达标、有热度不低且没有明显净流出的题材关系、成交额不太低、当日涨幅不过热；排除 ST、上市不足 90 天、一字板和二板以上标的，并要求个股资金、日线、题材快照日期一致。
- **排序**：个股主力资金占成交比 34%、概念热度 28%、行业观察分 23%、价格位置/动量 10%、流动性 5%；概念热度含板块净流入/成交比例，市场阶段和同日可执行的大盘资金脉冲再调整总分。候选展示收盘数据日期、近 5 日涨幅、成交额、换手、入选理由和风险。
- **刷新**：短线页面每 2 分钟重新排序本地快照；盘后新增行情、涨停原因和概念数据由 data-infra 的 `scripts/refresh_short_term.py` 更新。刷新说明见 [data-infra README](/Users/yans67/Documents/小盘量化/data-infra/README.md)。
- **跟踪复盘（闭环）**：每次生成候选时调用 data-infra `quantdata.sentiment.shortterm.record_snapshot()` 把当时快照只追加写入 `sentiment_history.sqlite3`（`short_term_snapshot` 表头 + `short_term_candidate` 明细）。同一交易日候选（代码/排名/评分/阶段）完全一致时自动去重，数据补刷导致候选变化才追加新快照；统计按交易日取当天最新一份。随后 `evaluate()` 为已到期的周期回填个股 `qfq_close` 收益、全 A 等权基准收益与超额（`short_term_signal_return`，派生可重算，默认只补缺失项）；`daily_backfill.py` 的 `shortterm` 步骤兜底。
- **页面展示**：短线页「跟踪复盘」区展示 T+1/T+3/T+5 的 Top3 / Top5 / 全部候选胜率（跑赢全 A 等权占比）、平均超额与 Top3 平均收益；下方按交易日列出最近快照的候选明细与各周期收益/超额，未到期显示「待回填」，点个股看日 K。`GET /api/short-term/track?days=90` 返回统计与明细。详细口径见 data-infra `docs/short-term-tracking-design.md`。

**点击研判标签弹窗**（对齐盯盘弹窗风格，左右分栏；点遮罩/关闭/Esc 收起）：
- **左栏 K 线**：成分股等权合成日 K（LightweightCharts，涨红跌绿）+ EMA20/50/60 三线 + 支撑/压力虚线；下方现价/支撑/压力/动能胶囊与图例
- **右栏大白话**：一句话结论（如"资金在撤、位置又高，持仓的逢高减，别恋战"）+ 条件式操作建议（"若…则…否则…"，如"若次日回踩 EMA20 不破且资金延续 → 可低吸小仓试探；若跌破 EMA50 → 逻辑失效"）+ 全部判断依据
- 顶部胶囊：位置分位 / RSI / 均线结构 / EMA20·50·60 数值；合成 K 线数据（60 根 + 三条 EMA 序列）写在 `position.detail.chart`，前端直接绘制，零额外请求

> 早期版本用板块代理 ETF 的 60 分钟 K 线研判，但 31 个一级行业多数没有对应 ETF、且 ETF 与申万行业成分权重不同；改为合成日 K 后行业覆盖 100%、口径与涨跌幅统一，且符合"收盘确认、次日执行"铁律（日 K 粒度足够）。资金流个股点开 K 线弹窗仍可切 5/15/60 分钟。

> **铁律**：只用收盘后已定稿的 K 线，信号**次日开盘执行**，不依赖盘中时点优势。辅助参考，不构成投资建议。

### 盘前简报（可配置 + 卡片推送）

**左侧边栏 →「盘前简报」独立模块**（不再内嵌在板块观察页），三栏：**关注板块**（主力净额达标 + 趋势增强）、**异动个股**（跨板块资金强度 Top）、**风险提示**（主力大幅流出或"价涨钱走"背离）；页面下方展示推送配置（开关 / 时间 / 渠道 / 门槛 / 上次推送）。数据仍来自 `/api/fundflow` 的 `premarket` 字段，与板块观察同源。

配置在 `monitor_rules.json` 的 `fund_flow.premarket`：
```json
"premarket": {
  "enabled": true,
  "focus_sectors": 3, "focus_stocks": 5,
  "min_main_yi": 0.3, "min_stock_intensity": 3, "min_risk_main_yi": 1.0,
  "push": {"enabled": true, "channel": "wecom", "time": "08:30"}
}
```
- `enabled=false` 时不生成简报；`push.enabled=true` 时在**交易日**按 `time` 定点推送（同日去重，支持 30 分钟补跑窗口）
- 自动推送会校验简报 `data_date` 必须等于上一交易日且 `is_final=true`，否则跳过，避免推送旧数据；手动推送默认同样校验，可传 `allow_stale=true` 显式跳过
- `channel` 支持 `wecom` / `mail` / `both`，走现有通知渠道配置
- 点看板「推送简报」可手动推送一次（忽略同日去重）

### 成分股相对资金流 Top10（点击板块名展开）

**为什么要用"相对"指标**：绝对净流入额天然偏向大市值股票——茅台 1.9 万亿市值流入 19 亿，强度其实远不如 87 亿市值流入 1.28 亿的金徽酒。只看绝对额会被巨头霸榜，看不出资金对小盘股的真实推动。

**核心指标 = 资金强度**：

```
资金强度(‰) = 主力净额 ÷ 流通市值 × 1000
```

即每 100 元流通市值里主力净买入多少元，天然剔除市值规模差异。以白酒板块真实数据为例：

| 口径 | 第1名 | 说明 |
|---|---|---|
| 绝对净额（旧） | 贵州茅台 +19.06亿 | 1.9万亿市值霸榜，金徽酒强度是它14倍却排第2 |
| **资金强度（默认）** | 金徽酒 +14.7‰ | 茅台降到第10，小盘股资金推动力真实浮现 |
| 主力净占比 | 金徽酒 +34.8% | 主力净额÷成交额，介于两者之间 |

**明细表字段**：排名、个股、涨跌、主力净额、资金强度‰、主力净占比、流通市值、成交额、换手率。展开后可在右上角切换排序口径（**资金强度 / 净占比 / 绝对额**）直观对比。**点个股名弹日 K 线图**（复用盯盘 K 线弹窗，默认日线，可切 5/15/60 分钟；60 分钟无数据自动切日 K）。

**数据源**：新浪全市场个股资金流（`ssl_bkzj_ssggzj`，单页上限6000需翻页，实际6460只，缓存1小时）+ 新浪全市场行情 `getHQNodeData?node=hs_a` 分页（含流通市值 `nmc`、换手率、涨跌幅，缓存1小时）；成分股名单来自本地申万映射 `sw_industry.sqlite3`（板块→申万条件写在 `monitor_rules.json` 的 `sectors[].sw`，原 `stock_rank.nodes` 已删除）。

资金流随服务启动抓取，点「刷新资金流」可手动更新（穿透缓存）。前端每2分钟轮询 JSON，但数据本身只在构建时变化——首次构建会 backfill 历史，较慢。

---

## 配置

`server.py` 顶部 `CONFIG`：

```python
CONFIG = {
    "host": "0.0.0.0",
    "port": 8899,
    "news_interval_seconds": 300, # 消息抓取间隔（5 分钟）
    "monitor_enabled": True,      # 盘中盯盘助手开关
}
```

刷新节奏在 `monitor_rules.json` 的 `refresh` 段（单位：秒）：

```json
"refresh": {
  "quote_seconds": 60,              // 报价线程周期（交易时段）
  "analysis_seconds": 60,           // 兼容保留（研判由报价线程同步触发）
  "quotes_ttl_seconds": 180,        // 超过此值认为报价过期，研判自行拉取
  "daily_kline_ttl_seconds": 1800,  // 日K缓存（盘中不变）
  "intraday_kline_ttl_seconds": 45  // 分钟K缓存（最新一根在生长）
}
```

盯盘助手也可以单独运行：

```bash
python3 monitor.py --once          # 立即巡检一次（不发邮件）
python3 monitor.py --test-mail     # 发测试邮件 / 预览邮件内容
python3 monitor.py --loop          # 独立启动定时盯盘（不依赖 Web 服务；检测到 server 在运行会拒绝启动）
python3 quotes.py                  # 单独拉一次报价，打印结果
python3 fetch_news.py              # 单次抓取消息并评分（--loop 在 server 运行时同样会被拒绝）
```

> 修改 `monitor_rules.json` 中的调度节奏、盘前推送开关/时间后需重启服务生效；板块时点与策略通过 `sector_schedule.json` 或 `POST /api/sector/schedule` 可热更新。

---

## API

| 端点 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 工作台页面（左侧可收起侧边栏导航；支持 `#news` / `#monitor` / `#stock` / `#fund` / `#premarket` 深链） |
| `/api/data` | GET | 最新数据（消息 + 评分 + 刷新信息） |
| `/api/refresh` | POST | 手动刷新：重抓消息 + 重算评分 + 重建资金流 |
| `/api/watchlist` | GET | 自选股清单（仅 A 股）+ 技术面研判 + 报价状态 |
| `/api/watchlist/search?q=` | GET | A 股搜索建议（`items` 仅返回 `market_id == "cn"`）：支持代码、中文名、拼音、部分关键词，附 `markets` 市场能力清单 |
| `/api/watchlist/add` | POST | 添加自选股 `{code, name?}`，自动识别市场 |
| `/api/watchlist/remove` | POST | 删除自选股 `{key}` |
| `/api/watchlist/refresh` | POST | 手动刷新自选股报价与研判 |
| `/api/quotes` | GET | 60 秒级报价（A股 + `age_seconds`），前端局部更新价格 |
| `/api/monitor/tech` | GET | 研判 + 本轮异动 + 报价快照（前端主数据源） |
| `/api/monitor/inspect` | POST | 手动触发一次巡检（不发邮件） |
| `/api/monitor/log` | GET | 巡检审计日志（前端不再展示，供核对） |
| `/api/monitor/mail/config` | GET | 邮件配置状态（不泄露密码） |
| `/api/monitor/mail/test` | POST | 发测试邮件 |
| `/api/fundflow` | GET | 板块观察与盘前简报数据（含数据日期与定稿标记）；附带最近一次 AI 排序 `llm` 与板块/个股评分增强 `board`（`sectors` 图1 评分 + `leaders` 图2 板内排名，仅同数据日生效） |
| `/api/fundflow/refresh` | POST | 手动刷新资金流（穿透缓存） |
| `/api/sector/llm/refresh` | POST | 手动采集一轮对齐快照（不再调 DeepSeek）；排序由 WorkBuddy 11:02 / 14:32 自动化完成 |
| `/api/sector/track` | GET | AI 排序快照的 T+1/3/5 回填命中率统计 `?days=60` |
| `/api/short-term` | GET | 短线情绪候选（只读 data-infra 本地快照；`?refresh=1` 强制重排；生成时自动落库候选快照并回填 T+N，响应附紧凑 `tracking` 统计） |
| `/api/short-term/track` | GET | 短线候选历史快照的 T+N 回填与命中率统计（`?days=60`，含最近快照候选明细与收益/超额） |
| `/api/fundflow/premarket/push` | POST | 手动推送盘前简报 `{force, channel, allow_stale}`，默认 force=true、allow_stale=false |
| `/api/fundflow/premarket/config` | GET | 盘前简报配置与上次推送时间 |

---

## 免责声明

本项目仅用于个人研究学习，所有数据与评分均为程序化推断，**不构成任何投资建议**。数据来自公开接口，可能有延迟或不准确，据此交易风险自担。
