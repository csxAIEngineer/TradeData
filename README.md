# TradeData

BTC-USDT 量化策略研究。行情进 ClickHouse，因子面板用 ArcticDB，账本用 PostgreSQL。当前锁定的策略是一击必杀 v0.1：宏观门过滤环境，日线定偏向，4H 回踩 ICT 区域，逐仓控制仓位。

另一条研究是 TPO 价值区加当日 VWAP 收回，走 `dataprice backtest`，规则在 `doc/tpo_vwap_mikilab.md`。两条回测互不调用。

## 策略架构

一击必杀的规则在 `doc/sniper_yiji_bisha.md`。参数锁在 `sniper.evaluated_params()`。

| 层 | 作用 | 锁死值 |
| --- | --- | --- |
| L0 MacroGate | DXY、10Y TIPS、HY OAS、VIX 等权。因子不高于自己最近 63 个收盘的中位数记 1。分数达到 θ 才允许开新仓。门关掉时不平掉已有仓 | θ = 0.55，版本 v0.1 |
| L1 日线偏向 | 已收完的 UTC 日。做多要 HH/HL 或收盘站上前 20 根高点，并且收盘在 EMA50 之上。做空对称。当天收盘从下一日的 4H 才生效 | EMA50，结构 20 日，分形左右各 2 根 |
| L2 ICT 区域回踩 | 4H 回踩订单块或公允价值缺口。影线进区、不破远端、收盘回到有利一侧。止损在这根影线外 | 进场区只有这两类 |
| L3 风险管理 | 逐仓。保证金 = 权益 × 0.20，杠杆 20，名义大约是权益的 4 倍。目标按账户 R = 3 来解，解不出来就跳过 | `margin_mode=isolated`，`margin_fraction=0.20`，`leverage=20`，`min_account_rr=3.0` |

日线 EMA 只参与 L1。L2 不使用均线，也不使用 ATR。摆动高低点只参与日线偏向。

默认权益 10000，每边手续费 5 个基点，每边不利滑点 2 个基点。命令行只覆盖手续费和滑点。

## 回测方法

`dataprice sniper-backtest` 跑的是顺序单仓。同时只持有一笔，持仓期间的新回踩不进成交，平仓之后才看后面的 4H。胜率和净盈亏是账户路径，信号挤在一起时后面的信号不会出现。

独立信号用同一套进场、止损和目标，但每根合格回踩各自走到出场，不因为前面还有仓而跳过。它描述信号本身的分布。v0.1 没有第二条命令输出独立信号，避免把信号统计当成可以下单的权益曲线。两条结果的差别来自持仓占用。

回测从下一根 4H 才看出场。同一根先碰止损就按止损走。数据结束时还敞着的仓按最后一根收盘记 `end`，这是收尾，不是策略出场。没有资金费、维持保证金和强平。逐仓 20 倍时，价格逆向大约 5% 就接近交易所强平距离；影线止损可以比这更远，实盘会在模型止损之前被平掉。

仓库里没有附带 sniper 的历史成交表。净盈亏以本机跑完 `sniper-backtest` 的输出为准。单元测试不连接数据库。

## 数据

存储只绑在本机。连接参数放在仓库根目录的 `.env`，模板是 `.env.example`。`.env` 不进版本库。历史 K 线走交易所公开接口，拉行情不需要密钥。

```shell
make install
make up
make bootstrap
make health
make test
```

| 命令 | 作用 |
| --- | --- |
| `make backfill` | 从 OKX 拉 BTC-USDT 的 30m 和 60m，写入 `market.bars` |
| `make binance-backfill` | 从 Binance 现货拉 BTCUSDT 5m，并合成 10m |
| `make soxl-backfill` | 拉 SOXLBUSDT/SOXSBUSDT 代币化 ETF 的 5m/30m/60m（5m 合成 10m） |
| `dataprice ft-import` | 把 freqtrade feather 数据一次性迁入 ClickHouse（见下） |
| `make flow-backfill` | 从 Binance USD-M 拉 30m 主动买卖量 |
| `make backtest` | 用已入库 K 线跑 TPO + 当日 VWAP |
| `make sniper-backtest` | 用 60m 和宏观门跑一击必杀 |
| `make sniper-chart` | 提示如何把同一笔顺序单仓画成 HTML |
| `make sniper-web` | 本机打开图表页面，结果写到 `var/sniper-web` |
| `make sniper-watch` | 常驻监听 SOXLBUSDT/SOXSBUSDT 的 sniper 策略状态，三层对齐时告警 |
| `make sox-channel` | SOX 通道震荡 v0.1 回测（SOXLUSDT-PERP，默认 2026-10-01 起） |
| `make down` | 停止容器，数据卷保留 |

一击必杀要先有 60 分钟 K 线，再有宏观日频：

```shell
uv run dataprice backfill --symbol BTC-USDT --freq 60m --months 24
uv run dataprice macro-backfill --csv macro.csv
uv run dataprice sniper-backtest --symbol BTC-USDT --months 24 --fee-bps 5 --slippage-bps 2
uv run dataprice sniper-chart --symbol BTC-USDT --months 24 --limit 400 --output /tmp/btc.sniper.html
```

`sniper-chart` 用同一次顺序单仓画 4H K 线和日线偏向。时间窗、`--limit` 和 HTML 路径可以改。策略参数不能从这条命令改。生成的 HTML 不要提交。用法在 `doc/sniper_chart.md`。

本机页面：

```shell
uv run dataprice sniper-web
```

浏览器打开 http://127.0.0.1:8765/ 。每次结果写到 `var/sniper-web/<运行编号>/`，里面是 `chart.html`、`trades.json`、`trades.csv`、`params.json` 和 `summary.json`。

宏观 CSV 三列：`series_id,obs_date,close`。序列名是 `dxy`、`tips_10y`、`hy_oas`、`vix`，日期是工作日。本机能访问 FRED 和 Yahoo 时可以 `uv run dataprice macro-backfill --fetch`。10Y TIPS 是 FRED `DFII10`，HY OAS 是 FRED `BAMLH0A0HYM2`，DXY 是 Yahoo `DX-Y.NYB`，VIX 是 Yahoo `^VIX`。拉不到就改 CSV。

60 分钟在内存里收成 UTC 对齐的 4H 和日线，缺一根就不合成那一根。K 线多取回测起点前 120 天，宏观多取 400 天，用来暖日线 EMA 和 63 日宏观中位数。成交只从 `--months` 窗口里记。

### 代币化股票（SOXL / SOXS）

SOXL/SOXS 是 Direxion 半导体 3 倍做多/做空 ETF。Binance 现货有对应的代币化标的 `SOXLBUSDT`（2026-07-07 起）和 `SOXSBUSDT`（2026-07-29 起）；OKX 的 `XSOXL-USDT`/`XSOXS-USDT` 上市更晚，历史更短。回补走 Binance 官方 vision 文件：

```shell
uv run dataprice bn-backfill --symbol SOXLBUSDT --months 6 --freq 5m --freq 30m --freq 60m
uv run dataprice bn-backfill --symbol SOXSBUSDT --months 6 --freq 5m --freq 30m --freq 60m
```

或 `make soxl-backfill` 一次拉两只。库内周期统一记 `5m`/`30m`/`60m`（vision URL 里 60m 是 `1h`），选 5m 时同时写入能配齐的 10m。月文件缺失（vision 有时延迟发布整月）自动回退该月日文件；上市前的月份没有任何文件，记入跳过名单，不中断。标的按交易所原名入库，和 `BTC-USDT`/`BTCUSDT` 互不覆盖。`BTCUSDT` 仍走 `binance-backfill`，`bn-backfill` 会拒绝它。

注意：代币化标的的价格跟踪 underlying ETF，但交易所近乎全天成交，美股休市时段的 K 线流动性薄。underlying 本身的长历史日线（2010 年起，Yahoo 源）在 `var/soxl-soxs/`，与这里的交易所 K 线是两份数据。

监听这两只标的的策略状态：

```shell
uv run dataprice sniper-watch --symbols SOXLBUSDT,SOXSBUSDT --interval 300 --months 3
```

每轮从 Binance REST 补已完成的 60m K 线（vision 文件要等 UTC 日结束才发布），再走与 `sniper-backtest` 相同的 stored view 评估宏观门、日线偏向、最近一根已完成 4H 的回踩和顺序单仓持仓。状态写到 `var/sniper-watch/<标的>.json`；空仓 + 门开 + 偏向匹配 + 回踩同时成立时打 WARNING。参数锁死 v0.1，只监听不下单。

### freqtrade 迁移

freqtrade 的数据和策略已迁入本仓库（freqtrade 目录可删除）：

- **数据**：`uv run dataprice ft-import --source <freqtrade futures 数据目录>` 一次性迁入。合约标的加 `-PERP` 后缀（`BTC_USDT_USDT` → `BTCUSDT-PERP`），与现货 `BTCUSDT`/`SOXLBUSDT` 区分。futures K 线进 `market.bars`（1h 记 60m，4h 记 4h），标记价进 `market.mark_bars`，资金费进 `market.funding_rates`（005 迁移）。已迁入 BTC/ETH/SOL/XRP/BNB/XAU/XAG/SOXL/SOXS 九个合约标的，182 万根 K 线。
- **策略源码归档**：`doc/ft-archive/strategies/`（channel v1_1、voltarget 变体、grid、hybrid、tsmom 及 ChannelDetect 研究组）；配置在 `doc/ft-archive/configs/`。
- **回测结果/数据库/杠杆表归档**：`var/ft-archive/`（本地保存，不进版本库）。
- channel 策略的原生移植在 `dataprice.strategy.channel`，验收标准是逐笔复现 freqtrade 导出结果。

### SOX 通道震荡 v0.1

旧 freqtrade channel 在 SOXL/SOXS 合约上实证失败（固定 10x + 宽度缩放止损 → 13 笔强平；
熊市反弹接飞刀；2:5 盈亏比要 71% 胜率）。重新设计的原生策略在 `dataprice.strategy.sox_channel`，
规则与依据见 `doc/sox_channel_v0.md`：range 淡出回归中轨（盈亏比 ~2:1）、日线护栏锁飞刀、
波动率目标尺寸（杠杆帽 3x，构造上杜绝强平）、资金费建模。

```shell
uv run dataprice sox-channel-backtest --start 2026-10-01
uv run dataprice sox-channel-backtest --start 2026-05-15   # 全历史对照
```

## 代码分层

- `dataprice.hotpath`：内存里的持仓、额度和出站队列。判断没有数据库调用。
- `dataprice.session`：开盘前把 PostgreSQL 快照载入内存，另一个线程把成交写回账本。落盘幂等：重复订单/成交不重复动账；同一批连续失败 3 次移入死信（`outbox.dead_letters`）并记 ERROR，放行后续事件。
- `dataprice.market`：ClickHouse 的 K 线和逐笔。
- `dataprice.strategy`：TPO + VWAP，以及一击必杀。信号不读库。
- `dataprice.factors`：ArcticDB 因子面板。`write` 返回版本号，回测用这个版本号或写入时刻做 as-of。
- `dataprice.ledger`：账户、流水、持仓、限额、订单和成交。

行情表按 Asia/Shanghai 的月份分区。交易所时间、本地接收时间、入库时间分开存。数据库选型写在 `doc/量化系统数据库选型.md`。

## 维护

机器重启后，两个数据库容器会自己起来。行情进程不会跟着起来，需要再执行一次 `make feed`，新价格才会继续写入。ClickHouse 只监听本机端口。
