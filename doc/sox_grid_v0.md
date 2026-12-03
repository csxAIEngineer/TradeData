# SOX 中枢网格 v0.1（sox_grid，10m）

原生 dataPrice 策略。标的 `SOXLUSDT-PERP` 10m（ClickHouse 已有 29,080 根）。
用户规则：① 10m 中枢斜率在阈值内 → 视为短期震荡区间；② 区间内低于中枢买、
回到中枢平；高于中枢卖、回到中枢平。阈值未定 → 显式参数 + 敏感性扫描。

## 与 sox_channel 的关系

通道指标同源（mid/width），但打法相反：sox_channel 等**刺穿外档收回**才进场（保守、单仓）；
sox_grid 在**震荡确认后市价网格**，中轨附近就开始挂单（密集、多仓）。网格必须自带
趋势保护——旧 channel 实证：无保护网格在 -72% 崩溃里死得最惨。

## 规则

### 中枢与斜率（震荡判定）
- `mid = SMA20((H+L)/2)` 前移一根；`width = (SMA20(H) − SMA20(L))` 前移一根（10m×20 = 200 分钟跨度）
- 斜率 = `drift = mid[t] − mid[t−20]`，归一化 `drift / width`
- **震荡区间**：`|drift| ≤ slope_max × width`。slope_max 默认 1.0（与 60m regime 边界同量级），
  扫描 {0.5, 0.75, 1.0, 1.5, 2.0} 供用户选择
- 斜率出界 → 只停新挂单，已有仓位按原 TP/SL 走完（不强制平仓，避免趋势初段来回打脸）

### 网格档位（进场）
- 震荡区间内，买档 `down_1/down_2/down_3`，卖档 `up_1/up_2/up_3`（各 3 档，rung_count=3）
- bar 路径触及档位 → 按档位价限价成交（maker）；每档每侧同时只挂一笔，平仓后重新武装
- 同根路径事件排序：已有仓出场先于新挂单（同价出场优先）；当根新开的仓，开仓那段不能平它，
  后续分段可以（沿用旧 channel 的 entry_candle 语义，纯函数见 doc/ft-archive 归档源）

### 出场
- **TP = 回到中枢**：多单 high ≥ 当根 mid、空单 low ≤ 当根 mid → 按 mid 限价平（maker）。
  mid 是**动态当根值**（"回到中枢"的字面语义；震荡判定下 mid 近似走平）
- **SL = entry ∓ 2.0×width_at_entry**（冻结；down_3 多单止损≈down_5），taker + 滑点
- 开盘跳空穿 SL → 按开盘价；跳空穿 TP → 按 mid；同根先碰 SL 按 SL
- 样本末未平 → 最后收盘 taker，reason=end

### 风险（网格的命门）
- 每档风险现金 = 权益 × 0.5%（risk_fraction，比 sox_channel 的 1.5% 小——档位多）
- qty = 风险现金 / |entry − SL|；**总名义帽 = 权益 × 3**（所有未平仓位合计，超限拒新档）
- 任一止损后 pause 6h 不开新档（pause_hours）
- 资金费：持仓期间每个 funding 时点 rate×qty×mark，多头付正费率
- 费用：挂单/TP maker 0.0002，SL/end taker 0.0005 + 滑点 2bps
- 成本护栏：档位到 mid 距离 ≥ 4×(maker+maker)×entry，否则该档不挂

## 锁死参数（v0.1，slope_max 除外——它是扫描对象）

| 参数 | 值 | 参数 | 值 |
| --- | --- | --- | --- |
| length | 20 | rung_count | 3 |
| slope_max | 1.0（扫描） | sl_widths | 2.0 |
| risk_fraction | 0.005 | max_leverage | 3.0 |
| pause_hours | 6 | fee_maker | 0.0002 |
| fee_taker | 0.0005 | slippage_bps | 2.0 |
| cost_multiple | 4.0 | equity | 1000 |

## 回测口径

- 窗口：2026-10-01 起（用户指定）+ 2026-05-15 全历史对照；暖机 60 天
- 多仓并发账本（区别于 sox_channel 顺序单仓）；权益复利
- 报告：笔数/胜率/净盈亏/平均R/最大回撤/出场分布/多空/并发持仓峰值/杠杆/funding/
  震荡区间占比；**slope_max 扫描表**（5 阈值 × 2 窗口）
- 已知边界：不模拟强平（3x 帽 + 2 宽度止损构造上远于强平线）；休市段 10m 流动性薄；
  动态 mid TP 在斜率出界瞬间可能追不上价格（SL 兜底）

## 验收

- 单测不连库：斜率判定/档位武装与占用/路径事件排序/动态 mid TP/跳空/总名义帽/pause/
  资金费/无前视
- 合成金样：固定种子 10m 序列（震荡段+趋势段），锁定参数逐笔冻结
- 活库：两窗口 + slope_max 扫描，对照 sox_channel 10m（-22.98%/+1.46%）与 60m 基准