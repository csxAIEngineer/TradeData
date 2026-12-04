# SOXL/SOXS 相关量化文献综述（Agentero arXiv 调研，2026-12-04）

SOXL/SOXS = Direxion 半导体 3 倍做多/做空 **每日再平衡杠杆 ETF**。直接以其命名的论文极少，
相关文献在三条线：**杠杆 ETF 机制**、**网格交易**、**Kelly 仓位**。已导入 vault（papers/<id>）。

## 一、杠杆 ETF 机制（最直接对应 SOXL/SOXS）

| arXiv | 标题 | 与 SOXL/SOXS/本项目的关联 |
| --- | --- | --- |
| [2504.20116](https://arxiv.org/abs/2504.20116) | Compounding Effects in LETFs: Beyond the Volatility Drag Paradigm | **核心**：LETF 表现取决于收益自相关/体制，非仅波动损耗。动量市增强、均值回归市跑输。**为我们"体制决定网格盈亏"提供理论支撑** |
| [1610.09404](https://arxiv.org/abs/1610.09404) | Understanding the Tracking Errors of Commodity Leveraged ETFs (Guo & Leung) | 波动损耗基准 + "realized effective fee" + 策略回测方法论，可直接套 SOXL/SOXS |
| [2611.01392](https://arxiv.org/abs/2611.01392) | The Costs and Benefits of Leveraged ETFs | 波动损耗/费/融资成本；高波动标的 LETF 损耗更大——解释 SOXL/SOXS 结构性逆风 |
| [2301.03186](https://arxiv.org/abs/2301.03186) | Long-Term Returns Estimation of Leveraged Indexes and ETFs | 长期收益界；**-3x 反向 ETF（SOXS 类）跑赢做空标的的条件**量化 |
| [2106.14820](https://arxiv.org/abs/2106.14820) | Rational Pricing of Leveraged ETF Expense Ratios | 两基金定理：3x 产品不应与现金混合（若能交易标的）——支持我们交易 SOXL 永续而非 ETF+现金 |

## 二、网格交易（本项目策略主体）

| arXiv | 标题 | 关联 |
| --- | --- | --- |
| [2506.11921](https://arxiv.org/abs/2506.11921) | Dynamic Grid Trading: From Zero Expectation to Market Outperformance | **核心**：证明传统网格期望收益≈0（**与我们的评估裁决一致**）；动态重置网格跑赢。我们 v0.6 局部跟价网格即动态重置的一种 |
| [2211.12839](https://arxiv.org/abs/2211.12839) | Flexible Grid Trading Model Combined ANN and SSO | 网格+神经网络参数优化——Kelly 预算层之外的另一条参数自适应路线 |

## 三、Kelly 仓位（本项目预算层）

| arXiv | 标题 | 关联 |
| --- | --- | --- |
| [0903.2910](https://arxiv.org/abs/0903.2910) | Application of the Kelly Criterion to Ornstein-Uhlenbeck Processes | **均值回归（OU）过程的 Kelly**——网格即均值回归，此文给出其理论最优杠杆 |
| [2507.05994](https://arxiv.org/abs/2507.05994) | Generalized Kelly Criterion for Markets with Serial Dependence | 序列相关收益的广义 Kelly——我们的收益有体制自相关，标准 Kelly 误估，此文修正 |
| [1806.05293](https://arxiv.org/abs/1806.05293) | Generalized Framework for Applying Kelly to Stock Markets | 矩矩阵求逆的多资产 Kelly 实用框架 |

## 四、文献与本项目实证的对账

1. **网格零期望**：2506.11921 从理论证明传统网格期望≈0，与我们评估（交易层 PF 0.97/1.03/0.70、
   99% 胜率是马丁幻觉、bootstrap CI 含 0）**完全一致**。网格的 edge 不在 alpha，在风险管理。
2. **体制决定论**：2504.20116 的"动量增强/均值回归跑输"解释了我们 BTC 牛市 vs 负漂移/SOXL 崩溃
   的巨大表现差异——不是策略好坏，是体制。
3. **杠杆结构性逆风**：2611.01392/1610.09404 的波动损耗+融资成本，解释 SOXL/SOXS 长持的负漂移。
4. **方法对齐**：v0.7（局部跟价网格+平滑凯利+guard）≈ 2506.11921 动态重置 + 0903.2910 OU-Kelly
   + 2507.05994 序列相关 Kelly 的工程组合。

## 五、文献指向的下一步研究方向

- **动态网格间距**（2506.11921）：ATR 自适应间距 + 动态重置，替代固定 width 档位
- **OU-Kelly 最优分数**（0903.2910）：用均值回归速度/波动解析求 Kelly 分数，替代经验 argmax
- **体制切换复利模型**（2504.20116）：AR(1)/regime-switching 预测 SOXL/SOXS 何时适合网格
- **序列相关 Kelly**（2507.05994）：修正我们凯利层对自相关收益的低估

## 检索备注
- "martingale" 命中多为数学鞅（最优传输），与交易马丁无关，未导入
- 复合长查询返回空，单概念词（leveraged ETF / grid trading / Kelly criterion）命中佳
- 2106.14820 资产下载 404（条目已建）；2211.12839/0903.2910 无 TeX 但 PDF 可用