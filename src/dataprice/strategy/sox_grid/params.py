"""SOX 中枢网格的锁死参数（当前 v0.2）。

设计契约见 doc/sox_grid_v0.md。震荡确认（|drift| ≤ slope_max×width）后在中枢两侧
挂 3 档买/3 档卖，回到动态中枢平（TP=当根 mid），SL=entry∓sl_widths×width 冻结。
每档风险现金 = 当前权益 × risk_fraction（复利），总名义帽 = 权益 × max_leverage。
任一止损后 pause_hours 不开新档。

v0.2 相对 v0.1 只改两处规则：
1. sl_widths 2.0 → 1.0（浅档 TP1w/SL1w=1:1，深档 TP3w/SL1w=3:1，保本胜率 ~50%+成本）；
2. 日线护栏（复用 sox_channel.daily_guard_map，bar_minutes=10）：日线 close<SMA10 且
   5 日漂移<0 锁买档，对称锁卖档；只用已收完日线，不足 10 根中性；只拦新挂单。

v0.1 语义通过 ``v01_params()`` 预设完整复现（sl_widths=2.0，guard_enabled=False）。
命令行只覆盖 version/slope_max/fee/slippage/equity/窗口。改规则 = 新版本号 + 新金样。
slope_max 是扫描对象（默认 1.0），其余数字锁死。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

SOX_GRID_VERSION = "v0.2"
SOX_GRID_VERSIONS = ("v0.1", "v0.2")


@dataclass(frozen=True)
class SoxGridParams:
    """全部数字。``evaluated_params`` 返回 v0.2 默认值；``v01_params`` 复现 v0.1。"""

    length: int = 20
    rung_count: int = 3
    slope_max: float = 1.0
    sl_widths: float = 1.0
    risk_fraction: float = 0.005
    max_leverage: float = 3.0
    pause_hours: int = 6
    cost_multiple: float = 4.0
    fee_maker: float = 0.0002
    fee_taker: float = 0.0005
    slippage_bps: float = 2.0
    equity: Decimal = Decimal("1000")
    guard_enabled: bool = True
    guard_sma: int = 10
    guard_drift_days: int = 5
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
        if self.guard_sma < 2:
            raise ValueError("guard_sma 至少为 2")
        if self.guard_drift_days < 1:
            raise ValueError("guard_drift_days 至少为 1")
        if self.version not in SOX_GRID_VERSIONS:
            raise ValueError(f"版本只能是 {SOX_GRID_VERSIONS}")


def evaluated_params() -> SoxGridParams:
    """锁死的 v0.2。不要按回测成交改这些数（slope_max 是显式扫描对象）。

    买档 down_1..down_3 = mid − k×width，卖档 up_1..up_3 = mid + k×width。
    TP = 当根动态 mid（maker），SL = entry ∓ 1×width_at_entry（冻结，taker+滑点）。
    日线护栏：close<SMA10 且 5 日漂移<0 锁买档，对称锁卖档；只拦新挂单。
    每档风险现金 = 权益 × 0.005，总名义帽 = 权益 × 3。止损后 6h 不开新档。
    成本护栏：档位到 mid 距离 ≥ 4×(maker+maker)×entry。
    """
    return SoxGridParams()


def v01_params() -> SoxGridParams:
    """v0.1 预设：SL=2×width、无日线护栏，其余与 v0.2 相同。v0.1 金样用它复现。"""
    return SoxGridParams(sl_widths=2.0, guard_enabled=False, version="v0.1")
