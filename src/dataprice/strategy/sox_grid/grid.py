"""中枢、斜率门和网格档位。纯函数，不连数据库。

通道指标与 sox_channel 同源（mid/width 都是 SMA20 前移一根），直接复用
``channel_series``。斜率门：drift = mid[t] − mid[t−length]，|drift| ≤ slope_max×width
才视为震荡区间、允许新挂单。所有指标只用 ≤ t 的 bar（无前视）。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

from dataprice.contracts import Side, q_px
from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_channel.channel import ChannelPoint, channel_series


@dataclass(frozen=True)
class GridPoint:
    """t 处的网格状态。mid/width 已 shift(1)；drift 用 mid[t]−mid[t−length]。"""

    mid: float
    width: float
    drift: float
    in_range: bool


def grid_series(
    candles: Sequence[Candle], *, length: int = 20, slope_max: float = 1.0
) -> tuple[GridPoint | None, ...]:
    """t < 2×length（drift 解不出来）记 None。

    in_range = |drift| ≤ slope_max×width。width=0 时 drift 必为 0（平台），仍记 in_range。
    """
    if length < 2:
        raise ValueError("length 至少为 2")
    if slope_max <= 0:
        raise ValueError("slope_max 必须为正")
    points = channel_series(candles, length=length)
    out: list[GridPoint | None] = [None] * len(candles)
    for t in range(2 * length, len(candles)):
        point = points[t]
        base = points[t - length]
        if point is None or base is None:
            continue
        drift = point.mid - base.mid
        in_range = abs(drift) <= slope_max * point.width
        out[t] = GridPoint(mid=point.mid, width=point.width, drift=drift, in_range=in_range)
    return tuple(out)


def rung_level(mid: Decimal, width: Decimal, side: Side, k: int) -> Decimal:
    """买档 down_k = mid − k×width；卖档 up_k = mid + k×width。"""
    step = Decimal(k) * width
    return q_px(mid - step if side == "buy" else mid + step)


def rung_label(side: Side, k: int) -> str:
    return f"{'down' if side == 'buy' else 'up'}_{k}"


def cost_guard_ok(level: Decimal, mid: Decimal, *, cost_multiple: float, fee_maker: float) -> bool:
    """档位到当根 mid 距离 ≥ cost_multiple×(maker+maker)×entry（entry≈档位价）。"""
    dist = abs(level - mid)
    min_dist = Decimal(str(cost_multiple)) * Decimal(str(fee_maker + fee_maker)) * level
    return dist >= min_dist


def segments(open_: float, high: float, low: float, close: float) -> list[tuple[float, float]]:
    """路径分段：绿 O→L→H→C，红 O→H→L→C（沿用归档参考语义）。"""
    points = (open_, low, high, close) if close >= open_ else (open_, high, low, close)
    return list(zip(points, points[1:]))


def entry_crosses(p0: Decimal, p1: Decimal, level: Decimal, side: Side) -> bool:
    """买档下穿触及（p1 ≤ level ≤ p0，下行段）；卖档上穿触及（p0 ≤ level ≤ p1，上行段）。"""
    if side == "buy":
        return p0 > p1 and p1 <= level <= p0
    return p1 > p0 and p0 <= level <= p1


__all__ = [
    "ChannelPoint",
    "GridPoint",
    "channel_series",
    "cost_guard_ok",
    "entry_crosses",
    "grid_series",
    "rung_label",
    "rung_level",
    "segments",
]
