# SOX 滚动 AR(1) 体制择时 v0.1（sox_regime）

文献背书：2504.20116（Compounding Beyond Volatility Drag）——LETF 在动量体制（AR(1) φ>0）
复利增强、均值回归体制（φ<0）损耗；用滚动 AR(1) 系数做体制检测器，趋势跟随。
这是文献直接推荐、且与我们"体制决定论"实证一致的方向。

## 规则
- **体制检测**：标的日对数收益滚动窗 W 估 AR(1) 系数 φ（OLS 含截距，只用 ≤t 数据，无前视）。
  φ > phi_thresh → 动量体制；否则均值回归体制。
- **趋势方向**：日收盘 vs SMA_trend（上方=up，下方=down）。
- **仓位（SOXL perp，日频再平衡于收盘）**：
  - 动量 + up → +lev（多 SOXL）
  - 动量 + down → −lev（空 SOXL，等价多 SOXS 方向）
  - 均值回归 → 0（空仓，避 LETF 损耗）
- 直接交易 SOXLUSDT-PERP 多空（自有杠杆），不持 ETF+现金（2106 两基金定理启示）。
- 成本：换手 taker 费 + 滑点；持仓资金费（funding_rates）；日频再平衡。

## 参数（v0.1 默认，扫描对象）
ar_window=60（日）、phi_thresh=0.0、trend_sma=20、leverage=1.0、fee_taker=0.0005、slippage_bps=2。
扫描：window{20,60,120} × phi_thresh{0,0.1,0.2} × trend_sma{20,50} × lev{1,2,3}。

## 验收
- 单测：AR(1) 估计正确性（已知 φ 的合成 AR 序列回收）、体制信号、趋势方向、无前视、空仓段。
- 金样：合成 AR(1) 体制切换序列逐笔冻结。
- 活库四窗口：SOXL 2026-05-15→今 / SOXS 2026-07-16→今 / BTC 牛市 2023-03-16→2024-03-20 /
  BTC 负漂移 2024-08-01→今。对照买入持有 / sox_channel(60m) / sox_martin v0.7。
- 指标用 evaluate.py（Sharpe/Sortino/Calmar/DD/年化）。
- 参数邻域稳定性 + 体制检测有效性（φ 与后续收益的关系）。
- 裁决：是否优于网格/通道；体制择时是否捕获动量复利、避开震荡损耗。

数据：SOXL/SOXS/BTC USDT-PERP 10m 已备好（日收益从 10m UTC 日收盘聚合）。
