"""SOX 做多马丁网格 v0.5（v0.4 架构 + 永久探针底仓 probe_pct + 敞口地板 exposure_floor）。

契约 doc/sox_martin_v0.md。双权益曲线（已实现 + 逐 bar 标记）是报告的生命线。
v0.5 修凯利单向陷阱门：过暖机后预算=ref×min(max_strategy_pct, max(f_used, probe_pct))
恒>0 → 样本持续 → 正期望段可重新放大；unit_r 分母=max(avg_exposure, exposure_floor)。
v0.4（guard 门 + ATR TP + 放宽冷启动 + reanchor，瘫痪对照）/v0.3（凯利预算层原默认）/
v0.2（固定预留，凯利关闭）/v0.1（channel 档位 + width TP）语义由
``v04_params()``/``v03_params()``/``v02_params()``/``v01_params()`` 预设完整复现
（全部钉 probe_pct=0/exposure_floor=0）。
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
]