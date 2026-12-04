"""半导体指数合成与 XSOXL/XSOXS 对冲套利。纯函数研究模块，不连库。

做空约束（侦察实证）：成分股与 XSMH 可保证金做空；XSOXL/XSOXS 不可做空。
可行结构：
1. CE 套利（2504 §342）：多 XSOXL + 空 3×篮子。买入持有捕获累积复利效应 CE；
   日频再平衡版本捕获每日跟踪偏差（两者不同，见 arb 模块）。
2. 篮子 vs XSMH 基差（等权篮子 vs MVIS 市值权 ETF）。
3. 等权再平衡溢价（constant-mix vs 买入持有）。
4. XSOXL vs 3×XSMH（ICE vs MVIS + 复利）。
"""

from dataprice.strategy.sox_index.basket import (
    CAP_WEIGHTS,
    basket_buy_hold_returns,
    basket_returns,
    compounding_effect,
    equal_weights,
    rebalancing_premium,
)
from dataprice.strategy.sox_index.arb import (
    ArbResult,
    backtest_ce_arb,
    backtest_basis_arb,
    backtest_rebalance_premium,
)

__all__ = [
    "CAP_WEIGHTS",
    "basket_buy_hold_returns",
    "basket_returns",
    "compounding_effect",
    "equal_weights",
    "rebalancing_premium",
    "ArbResult",
    "backtest_ce_arb",
    "backtest_basis_arb",
    "backtest_rebalance_premium",
]
