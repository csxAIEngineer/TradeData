"""SOX 无杠杆多头日频择时 v0.1（契约 doc/sox_unlev_v0.md）。

无杠杆、多头、空仓部分现金 0 收益、无借券。变体 V0 买入持有 / V1 φ 体制择时 /
V2 SMA 趋势 / V3 波动率目标(≤1) / V4 双动量。信号 t 收盘、t+1 生效（无前视）。
"""

from dataprice.strategy.sox_unlev.backtest import (
    SoxUnlevResult,
    load_basket_returns,
    load_real_returns,
    run_sox_unlev,
    run_unlev,
)
from dataprice.strategy.sox_unlev.params import (
    SOX_UNLEV_VERSION,
    VARIANTS,
    SoxUnlevParams,
    evaluated_params,
)
from dataprice.strategy.sox_unlev.report import (
    buy_hold_curve,
    format_sox_unlev_report,
    performance_metrics,
)

__all__ = [
    "SOX_UNLEV_VERSION",
    "VARIANTS",
    "SoxUnlevParams",
    "SoxUnlevResult",
    "buy_hold_curve",
    "evaluated_params",
    "format_sox_unlev_report",
    "load_basket_returns",
    "load_real_returns",
    "performance_metrics",
    "run_sox_unlev",
    "run_unlev",
]
