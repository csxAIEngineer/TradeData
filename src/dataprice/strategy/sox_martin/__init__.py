"""SOX 做多马丁网格 v0.2（全范围预留网格）：只做多、永不止损、每单独立 TP、全仓强平建模。

契约 doc/sox_martin_v0.md。双权益曲线（已实现 + 逐 bar 标记）是报告的生命线。
v0.1（channel 档位 + width TP）语义由 ``v01_params()`` 预设完整复现。
"""

from dataprice.strategy.sox_martin.backtest import (
    LiquidationEvent,
    OpenInventory,
    SoxMartinResult,
    SoxMartinTrade,
    run_sox_martin,
    run_stored_sox_martin,
)
from dataprice.strategy.sox_martin.params import SoxMartinParams, evaluated_params, v01_params
from dataprice.strategy.sox_martin.report import format_martin_scan, format_sox_martin_report

__all__ = [
    "LiquidationEvent",
    "OpenInventory",
    "SoxMartinParams",
    "SoxMartinResult",
    "SoxMartinTrade",
    "evaluated_params",
    "format_martin_scan",
    "format_sox_martin_report",
    "run_sox_martin",
    "run_stored_sox_martin",
    "v01_params",
]