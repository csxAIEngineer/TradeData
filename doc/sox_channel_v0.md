# SOX 通道震荡 v0.1（sox_channel）

原生运行在 dataPrice：ClickHouse 数据 + 纯 Python 回测，不依赖 freqtrade。
标的 `SOXLUSDT-PERP`（币安 TradFi 永续，1h），多空双向，顺序单仓。
设计依据：旧 channel（freqtrade sma_channel v1_1）在 SOXL/SOXS 合约上的实证失败，
以及 2026-10→12 的 SOX 价格行为。参数锁在 `sox_channel.params.evaluated_params()`。

## 为什么重新设计（旧 channel 的三个死因）

1. **固定 10x + 宽度缩放止损 → 强平**：5 宽度止损在 SOXL 上中位 8.4% 价格距离，
   落在 10x 逐仓强平线（~8.6%）之外。2026-05→12 回测 13 笔强平，账户 -99.95%。
2. **熊市反弹误判 up → 接飞刀**：20 根漂移的 regime 过滤在暴跌段把反弹当上涨趋势，
   反复做多。SOXL 多头 26 笔 -1110 USDT 是全部亏损来源；同期日线是明确下跌。
3. **2:5 盈亏比需要 71% 胜率**：实际 67%，期望天然为负。止盈 2 宽度太近、止损 5 宽度太远。

SOX 价格行为（2026-10-01→12-03，SOXLUSDT-PERP）：148.64 → 41.44（-72.1%），
区间 [24.66, 169.82]；1h regime 分布 up 38% / down 42% / range 21%；
width/price 中位 2.4%（BTC 的 ~7 倍）。这不是震荡市，是带暴力反弹的崩溃。
用户主观预期后市走震荡——策略必须**在震荡里赚钱、在趋势里保命**，两个状态都要覆盖。

## 规则

### 通道（继承旧指标，已验证）
- `mid = SMA20((H+L)/2)` 前移一根；`width = (SMA20(H) − SMA20(L))` 前移一根
- 档位 `up_k = mid + k×width`，`down_k = mid − k×width`，k=1..5
- 全部只用已收盘 bar，shift(1) 防前视

### regime（快层，1h，沿用旧滞回逻辑）
- `drift = mid[t] − mid[t−20]`
- drift > width → up；drift < −width → down；up 中 drift ≤ 0 或 down 中 drift ≥ 0 → range
- range 是主战场（用户预期），trend 只做顺势

### 日线护栏（慢层，反接飞刀，新增）
- 1h 合成 UTC 日线（复用 sniper.resample.to_daily），只用**已收完**的日线（t-1 生效）
- `long_blocked = 日线close < SMA10(日线close) 且 5日漂移 < 0`
- `short_blocked = 日线close > SMA10 且 5日漂移 > 0`
- 1h regime 与日线护栏冲突时，冲突方向不开仓。暴跌段日线护栏锁死多头——
  旧策略的 -1110 亏损引擎在这里被切断

### 进场（信号在已收盘 bar t，成交价 = t 收盘 ± 滑点，sniper 口径）
- **range**：low 刺穿 down_3 且 close 收回 down_3 上方 → 做多（护栏未锁多）；
  high 刺穿 up_3 且 close 收回 up_3 下方 → 做空（护栏未锁空）
- **trend**：up 且护栏未锁多：low 刺穿 down_4 且 close 收回 → 做多；down 对称做空
- 同根多空都成立 → 放弃（旧约定）
- 成本护栏：止盈距离 ≥ 4×(maker+taker)×entry，否则跳过
- 持仓期间的新信号忽略（顺序单仓）；止损平仓后 24h 不开新仓

### 出场（进场时冻结，下一根起路径判定，sniper 机制）
- **range 单**：TP = 进场时 mid（回归中轨，~3 宽度）；SL = entry ∓ 1.5×width
  → 盈亏比 ~2:1，保本胜率 33%（旧策略要 71%）
- **trend 单**：TP = entry ± 2×width；SL = entry ∓ 3×width
- 下一根开盘跳空穿止损 → 按开盘价；跳空穿目标 → 按目标价；同根先碰止损按止损
- 样本结束未平 → 按最后收盘记 `end`（收尾，不是规则出场）

### 风险（波动率目标，从构造上杜绝强平）
- 每笔风险现金 = 当前权益 × 1.5%（复利）
- qty = 风险现金 / |entry − SL|；名义上限 = 权益 × 3（杠杆帽 3x）
- width/price 2.4% 时 range 止损 ~3.6% 价格距离 → 名义 ~0.42× 权益，
  强平距离（3x 逐仓 ~33%）远在止损之外，**强平不可能先于止损**
- 资金费：持仓期间每个 funding 时点按 rate×qty×mark 计，多头付正费率、空头收正费率。
  **SOXL/SOXS 的 funding 有非零值**（旧回测 48 笔中 23 笔含资金费），必须建模，不可忽略

### 费用
- 进场 taker 0.05%（收盘市价）+ 不利滑点 2bps；止盈 maker 0.02%（挂单）；
  止损/end taker 0.05% + 滑点 2bps

## 锁死参数（v0.1）

| 参数 | 值 | 参数 | 值 |
| --- | --- | --- | --- |
| length | 20 | range_band | 3 |
| bands | 5 | trend_band | 4 |
| range_sl_widths | 1.5 | trend_tp_widths | 2.0 |
| trend_sl_widths | 3.0 | range_tp | mid（冻结） |
| risk_fraction | 0.015 | max_leverage | 3.0 |
| pause_hours | 24 | guard_sma | 10 |
| guard_drift_days | 5 | cost_multiple | 4.0 |
| fee_maker | 0.0002 | fee_taker | 0.0005 |
| slippage_bps | 2.0 | equity | 1000 |

命令行只覆盖 fee/slippage/equity/窗口。改规则 = 新版本号 + 新金样。

## 回测口径

- 默认窗口 2026-10-01 起（用户指定）；暖机多取 60 天（通道 40 根 + 日线护栏 10 天）
- 成交只从窗口起点记；暖机 bar 只算指标
- 权益复利；报告：笔数/胜率/净盈亏/平均R/出场分布/多空分布/regime 分布/最大回撤/杠杆分布
- 已知边界：单标的顺序单仓，信号挤在一起时后面的不出现；不模拟强平（构造上不可达）；
  代币化标的 24/7 交易，美股休市时段流动性薄，1h 通道在休市段可能失真

## 验收

- 单元测试不连库：通道值/regime 滞回/日线护栏/进场信号/出场优先级与跳空/尺寸帽/
  成本护栏/pause/无前视
- 合成数据金样：锁定参数下逐笔冻结（仿 test_sniper_golden 纪律）
- 活库回测：2026-10-01→今 与 2026-05-15→今 两个窗口，对照旧 channel 的 -76%/-99%