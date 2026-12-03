"""SOX 通道震荡 v0.1 的锁死参数。

设计契约见 doc/sox_channel_v0.md。range 单回归中轨（TP = 进场时 mid，冻结），
trend 单顺势（TP = 2 宽度，SL = 3 宽度）。每笔风险现金 = 当前权益 × risk_fraction（复利），
名义帽 = 权益 × max_leverage。日线护栏 SMA10 + 5 日漂移，只用已收完日线。

命令行只覆盖 fee/slippage/equity/窗口。改规则 = 新版本号 + 新金样。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

SOX_CHANNEL_VERSION = "v0.1"


@dataclass(frozen=True)
class SoxChannelParams:
    """v0.1 的全部数字。``evaluated_params`` 返回这份默认值。"""

    length: int = 20
    bands: int = 5
    range_band: int = 3
    trend_band: int = 4
    range_sl_widths: float = 1.5
    trend_tp_widths: float = 2.0
    trend_sl_widths: float = 3.0
    risk_fraction: float = 0.015
    max_leverage: float = 3.0
    pause_hours: int = 24
    guard_sma: int = 10
    guard_drift_days: int = 5
    cost_multiple: float = 4.0
    fee_maker: float = 0.0002
    fee_taker: float = 0.0005
    slippage_bps: float = 2.0
    equity: Decimal = Decimal("1000")
    version: str = SOX_CHANNEL_VERSION

    def __post_init__(self) -> None:
        if self.length < 2:
            raise ValueError("length 至少为 2")
        if self.bands < 1:
            raise ValueError("bands 至少为 1")
        if not 1 <= self.range_band <= self.bands:
            raise ValueError("range_band 必须在 1..bands 内")
        if not 1 <= self.trend_band <= self.bands:
            raise ValueError("trend_band 必须在 1..bands 内")
        if self.range_sl_widths <= 0 or self.trend_tp_widths <= 0 or self.trend_sl_widths <= 0:
            raise ValueError("止损/止盈宽度必须为正")
        if not 0 < self.risk_fraction <= 1:
            raise ValueError("risk_fraction 必须在 (0, 1] 内")
        if self.max_leverage < 1:
            raise ValueError("max_leverage 至少为 1")
        if self.pause_hours < 0:
            raise ValueError("pause_hours 不能为负")
        if self.guard_sma < 2:
            raise ValueError("guard_sma 至少为 2")
        if self.guard_drift_days < 1:
            raise ValueError("guard_drift_days 至少为 1")
        if self.cost_multiple < 0:
            raise ValueError("cost_multiple 不能为负")
        if self.fee_maker < 0 or self.fee_taker < 0 or self.slippage_bps < 0:
            raise ValueError("费用和滑点不能为负")
        if self.equity <= 0:
            raise ValueError("equity 必须为正")
        if self.version != SOX_CHANNEL_VERSION:
            raise ValueError(f"版本只能是 {SOX_CHANNEL_VERSION}")


def evaluated_params() -> SoxChannelParams:
    """锁死的 v0.1。不要按回测成交改这些数。

    range 单 TP = 进场时 mid（冻结），SL = entry ∓ 1.5×width；
    trend 单 TP = entry ± 2×width，SL = entry ∓ 3×width。
    每笔风险现金 = 权益 × 0.015，名义帽 = 权益 × 3。止损后 24h 不开新仓。
    """
    return SoxChannelParams()
