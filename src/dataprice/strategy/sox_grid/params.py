"""SOX 中枢网格 v0.1 的锁死参数。

设计契约见 doc/sox_grid_v0.md。震荡确认（|drift| ≤ slope_max×width）后在中枢两侧
挂 3 档买/3 档卖，回到动态中枢平（TP=当根 mid），SL=entry∓2×width 冻结。
每档风险现金 = 当前权益 × risk_fraction（复利），总名义帽 = 权益 × max_leverage。
任一止损后 pause_hours 不开新档。

命令行只覆盖 slope_max/fee/slippage/equity/窗口。改规则 = 新版本号 + 新金样。
slope_max 是扫描对象（默认 1.0），其余数字锁死。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

SOX_GRID_VERSION = "v0.1"


@dataclass(frozen=True)
class SoxGridParams:
    """v0.1 的全部数字。``evaluated_params`` 返回这份默认值。"""

    length: int = 20
    rung_count: int = 3
    slope_max: float = 1.0
    sl_widths: float = 2.0
    risk_fraction: float = 0.005
    max_leverage: float = 3.0
    pause_hours: int = 6
    cost_multiple: float = 4.0
    fee_maker: float = 0.0002
    fee_taker: float = 0.0005
    slippage_bps: float = 2.0
    equity: Decimal = Decimal("1000")
    version: str = SOX_GRID_VERSION

    def __post_init__(self) -> None:
        if self.length < 2:
            raise ValueError("length 至少为 2")
        if self.rung_count < 1:
            raise ValueError("rung_count 至少为 1")
        if self.slope_max <= 0:
            raise ValueError("slope_max 必须为正")
        if self.sl_widths <= 0:
            raise ValueError("sl_widths 必须为正")
        if not 0 < self.risk_fraction <= 1:
            raise ValueError("risk_fraction 必须在 (0, 1] 内")
        if self.max_leverage < 1:
            raise ValueError("max_leverage 至少为 1")
        if self.pause_hours < 0:
            raise ValueError("pause_hours 不能为负")
        if self.cost_multiple < 0:
            raise ValueError("cost_multiple 不能为负")
        if self.fee_maker < 0 or self.fee_taker < 0 or self.slippage_bps < 0:
            raise ValueError("费用和滑点不能为负")
        if self.equity <= 0:
            raise ValueError("equity 必须为正")
        if self.version != SOX_GRID_VERSION:
            raise ValueError(f"版本只能是 {SOX_GRID_VERSION}")


def evaluated_params() -> SoxGridParams:
    """锁死的 v0.1。不要按回测成交改这些数（slope_max 是显式扫描对象）。

    买档 down_1..down_3 = mid − k×width，卖档 up_1..up_3 = mid + k×width。
    TP = 当根动态 mid（maker），SL = entry ∓ 2×width_at_entry（冻结，taker+滑点）。
    每档风险现金 = 权益 × 0.005，总名义帽 = 权益 × 3。止损后 6h 不开新档。
    成本护栏：档位到 mid 距离 ≥ 4×(maker+maker)×entry。
    """
    return SoxGridParams()
