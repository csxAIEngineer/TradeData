"""SOX 滚动 AR(1) 体制择时趋势跟随 v0.1（契约 doc/sox_regime_v0.md，文献 2504.20116）。"""

from dataprice.strategy.sox_regime.backtest import (
    SoxRegimeResult,
    run_sox_regime,
    run_stored_sox_regime,
)
from dataprice.strategy.sox_regime.params import SoxRegimeParams, evaluated_params
from dataprice.strategy.sox_regime.regime import (
    RegimeSignal,
    regime_position,
    regime_signals,
    rolling_ar1,
    sma_series,
)
from dataprice.strategy.sox_regime.report import format_sox_regime_report

__all__ = [
    "RegimeSignal",
    "SoxRegimeParams",
    "SoxRegimeResult",
    "evaluated_params",
    "format_sox_regime_report",
    "regime_position",
    "regime_signals",
    "rolling_ar1",
    "run_sox_regime",
    "run_stored_sox_regime",
    "sma_series",
]
