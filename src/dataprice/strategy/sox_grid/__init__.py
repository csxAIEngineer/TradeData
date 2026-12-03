"""SOX 中枢网格 v0.1。震荡确认后市价网格、动态中枢止盈、斜率门+pause+名义帽趋势保护。

信号不读数据库。``run_stored_sox_grid`` 才从 ``market.bars``、``market.mark_bars``
和 ``market.funding_rates`` 取数。设计契约见 doc/sox_grid_v0.md。
"""

from dataprice.strategy.sox_grid.backtest import (
    FundingEvent,
    SoxGridResult,
    SoxGridTrade,
    run_sox_grid,
    run_stored_sox_grid,
)
from dataprice.strategy.sox_grid.params import SoxGridParams
from dataprice.strategy.sox_grid.params import evaluated_params as sox_grid_params
from dataprice.strategy.sox_grid.report import format_slope_scan, format_sox_grid_report

__all__ = [
    "FundingEvent",
    "SoxGridParams",
    "SoxGridResult",
    "SoxGridTrade",
    "format_slope_scan",
    "format_sox_grid_report",
    "run_sox_grid",
    "run_stored_sox_grid",
    "sox_grid_params",
]
