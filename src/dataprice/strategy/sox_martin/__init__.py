"""SOX 做多马丁网格 v0.6（channel 局部跟价几何 + v0.5 凯利/探针/地板/guard 资金层）。

契约 doc/sox_martin_v0.md。双权益曲线（已实现 + 逐 bar 标记）是报告的生命线。
v0.6 = 局部跟价档位（mid−k×width 每根重算，width TP）+ 凯利预算审批（每档名义=预算×w_k/5，
进场门≤min(预算, 权益×lev3)，deepest-first derisk，预算恒≥探针 0.05）+ guard 日线护栏。
v0.5（full + 探针底仓 + 敞口地板）/v0.4（guard + ATR TP + 放宽冷启动 + reanchor，瘫痪对照）/
v0.3（凯利预算层原默认）/v0.2（固定预留，凯利关闭）/v0.1（channel 档位 + width TP，凯利关闭）
语义由 ``v05_params()``/``v04_params()``/``v03_params()``/``v02_params()``/``v01_params()``
预设完整复现（v0.1-v0.4 钉 probe_pct=0/exposure_floor=0；v0.2-v0.5 钉 full/lev1）。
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
    v03_params,
    v04_params,
    v05_params,
)
from dataprice.strategy.sox_martin.report import (
    format_martin_scan,
    format_martin_v04_scan,
    format_martin_v05_scan,
    format_sox_martin_report,
)

__all__ = [
    "KellyPoint",
    "LiquidationEvent",
    "OpenInventory",
    "SoxMartinParams",
    "SoxMartinResult",
    "SoxMartinTrade",
    "evaluated_params",
    "format_martin_scan",
    "format_martin_v04_scan",
    "format_martin_v05_scan",
    "format_sox_martin_report",
    "run_sox_martin",
    "run_stored_sox_martin",
    "v01_params",
    "v02_params",
    "v03_params",
    "v04_params",
    "v05_params",
]