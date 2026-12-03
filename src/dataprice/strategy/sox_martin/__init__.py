"""SOX 做多马丁网格 v0.3（v0.2 全范围预留梯 + 凯利资金预算层 + 风控减仓层）。

契约 doc/sox_martin_v0.md。双权益曲线（已实现 + 逐 bar 标记）是报告的生命线。
v0.2（固定预留，凯利关闭）/v0.1（channel 档位 + width TP）语义由
``v02_params()``/``v01_params()`` 预设完整复现。
"""

from dataprice.strategy.sox_martin.backtest import (
    KellyPoint,
    LiquidationEvent,
    OpenInventory,
    SoxMartinResult,
    SoxMartinTrade,
    run_sox_martin,
    run_stored_sox_martin,
)
from dataprice.strategy.sox_martin.params import (
    SoxMartinParams,
    evaluated_params,
    v01_params,
    v02_params,
)
from dataprice.strategy.sox_martin.report import format_martin_scan, format_sox_martin_report

__all__ = [
    "KellyPoint",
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
    "v02_params",
]