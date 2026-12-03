"""通道、regime、日线护栏和进场信号。纯函数，不连数据库。

所有指标只用 ≤ t 的 bar（无前视）：
- mid/width 是 SMA20 前移一根（shift(1)），t 处只用 t-20..t-1 这 20 根。
- regime 漂移 = mid[t] − mid[t−20]，需要 t ≥ 2×length 才有值；滞回沿用旧逻辑。
- 日线护栏只用已收完日线：会话日 D 只看 day < D 的日线（to_daily 缺根不合成）。
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from typing import Literal, Sequence

from dataprice.contracts import Side
from dataprice.strategy.candles import Candle
from dataprice.strategy.sniper.resample import to_daily
from dataprice.timeutil import UTC

Regime = Literal["up", "down", "range"]


@dataclass(frozen=True)
class ChannelPoint:
    """t 处的通道值，已经 shift(1)：来自 t-20..t-1 这 20 根已收盘 bar。"""

    mid: float
    width: float


def channel_series(candles: Sequence[Candle], *, length: int = 20) -> tuple[ChannelPoint | None, ...]:
    """mid = SMA_length((H+L)/2) 前移一根；width = (SMA_length(H) − SMA_length(L)) 前移一根。

    t < length 时没有足够的已收盘 bar，记 None。
    """
    if length < 1:
        raise ValueError("length 至少为 1")
    out: list[ChannelPoint | None] = [None] * len(candles)
    for t in range(length, len(candles)):
        # 窗口是 t-length..t-1（shift(1)），全部是已收盘 bar。直接求和，避免滚动误差。
        window = candles[t - length : t]
        sum_hl = sum((bar.high + bar.low) / 2.0 for bar in window)
        sum_h = sum(bar.high for bar in window)
        sum_l = sum(bar.low for bar in window)
        out[t] = ChannelPoint(mid=sum_hl / length, width=(sum_h - sum_l) / length)
    return tuple(out)


def regime_series(points: Sequence[ChannelPoint | None], *, length: int = 20) -> tuple[Regime | None, ...]:
    """drift = mid[t] − mid[t−length]。drift > width → up；drift < −width → down。

    滞回：up 中 drift ≤ 0 → range；down 中 drift ≥ 0 → range；其余沿用前一个 regime。
    t < 2×length（drift 解不出来）记 None。
    """
    out: list[Regime | None] = [None] * len(points)
    prev: Regime = "range"
    for t in range(len(points)):
        point = points[t]
        if point is None or t < 2 * length:
            continue
        base = points[t - length]
        if base is None:
            continue
        drift = point.mid - base.mid
        width = point.width
        if drift > width:
            regime: Regime = "up"
        elif drift < -width:
            regime = "down"
        elif prev == "up" and drift <= 0:
            regime = "range"
        elif prev == "down" and drift >= 0:
            regime = "range"
        else:
            regime = prev
        out[t] = regime
        prev = regime
    return tuple(out)


@dataclass(frozen=True)
class DailyGuard:
    long_blocked: bool
    short_blocked: bool


NEUTRAL_GUARD = DailyGuard(long_blocked=False, short_blocked=False)


def daily_guard_map(
    candles: Sequence[Candle],
    *,
    bar_minutes: int = 60,
    sma: int = 10,
    drift_days: int = 5,
) -> dict[date, DailyGuard]:
    """会话日 D 的护栏只用 day < D 的已收完日线。

    long_blocked = 日线close < SMA_sma 且 drift_days 日漂移 < 0；short_blocked 对称。
    已收完日线不足 sma 根 → 中性（不锁）。漂移基准缺失 → 漂移按 0（不锁）。
    """
    daily = to_daily(candles, bar_minutes=bar_minutes)
    days = [bar.open_ts.astimezone(UTC).date() for bar in daily]
    closes = [bar.close for bar in daily]
    sessions = sorted({bar.open_ts.astimezone(UTC).date() for bar in candles})
    out: dict[date, DailyGuard] = {}
    for session in sessions:
        n = bisect_left(days, session)  # day < session 的已收完日线根数
        if n < sma:
            out[session] = NEUTRAL_GUARD
            continue
        window = closes[n - sma : n]
        avg = sum(window) / sma
        last = closes[n - 1]
        base_index = n - 1 - drift_days
        drift = last - closes[base_index] if base_index >= 0 else 0.0
        out[session] = DailyGuard(
            long_blocked=last < avg and drift < 0,
            short_blocked=last > avg and drift > 0,
        )
    return out


def entry_signal(
    bar: Candle,
    point: ChannelPoint | None,
    regime: Regime | None,
    guard: DailyGuard,
    *,
    range_band: int = 3,
    trend_band: int = 4,
) -> Side | None:
    """range：刺穿 down_k/up_k 且收盘收回 → 做多/做空。trend：只做顺势，k=trend_band。

    同根多空都成立 → 放弃。护栏锁住的方向不开仓。width ≤ 0 不做。
    """
    if point is None or regime is None or point.width <= 0:
        return None
    k = range_band if regime == "range" else trend_band
    down_k = point.mid - k * point.width
    up_k = point.mid + k * point.width
    long_raw = bar.low < down_k and bar.close > down_k
    short_raw = bar.high > up_k and bar.close < up_k
    if regime == "up":
        short_raw = False
    elif regime == "down":
        long_raw = False
    if long_raw and short_raw:
        return None
    if long_raw and not guard.long_blocked:
        return "buy"
    if short_raw and not guard.short_blocked:
        return "sell"
    return None
