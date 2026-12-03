"""R5：bias 的 bisect 化与线性参照在随机数据上逐字段一致。不连接数据库。"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta

from dataprice.strategy.candles import Candle
from dataprice.strategy.sniper.bias import (
    DailyBias,
    _swings,
    bias_for_session,
    daily_bias,
    ema_close,
)
from dataprice.strategy.sniper.params import SniperParams
from dataprice.timeutil import UTC


def _random_bars(n: int, seed: int) -> list[Candle]:
    rng = random.Random(seed)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    bars: list[Candle] = []
    base = 100.0
    for i in range(n):
        base += rng.uniform(-3.0, 3.0)
        low = base - rng.uniform(0.0, 2.0)
        high = base + rng.uniform(0.0, 2.0)
        open_ = rng.uniform(low, high)
        close = rng.uniform(low, high)
        bars.append(Candle(start + timedelta(days=i), open_, high, low, close, 1.0))
    return bars


def _naive_daily_bias(bars, params: SniperParams) -> tuple[DailyBias, ...]:
    """旧实现参照：每根日线对全部 pivot 做列表推导。"""
    dates = [bar.open_ts.astimezone(UTC).date() for bar in bars]
    closes = [bar.close for bar in bars]
    averages = ema_close(closes, params.ema_span)
    swing_highs, swing_lows = _swings(bars, params.pivot_k)
    rows: list[DailyBias] = []
    for index, bar in enumerate(bars):
        known_highs = [p for p in swing_highs if p + params.pivot_k <= index]
        known_lows = [p for p in swing_lows if p + params.pivot_k <= index]

        def higher(pivots, field):
            return len(pivots) >= 2 and getattr(bars[pivots[-1]], field) > getattr(bars[pivots[-2]], field)

        def lower(pivots, field):
            return len(pivots) >= 2 and getattr(bars[pivots[-1]], field) < getattr(bars[pivots[-2]], field)

        hh_hl = higher(known_highs, "high") and higher(known_lows, "low")
        lh_ll = lower(known_highs, "high") and lower(known_lows, "low")
        above = below = False
        if index >= params.structure_days:
            prior = bars[index - params.structure_days : index]
            above = bar.close > max(item.high for item in prior)
            below = bar.close < min(item.low for item in prior)
        ema = averages[index]
        bias = "flat"
        if ema is not None:
            long_ok = (hh_hl or above) and bar.close > ema
            short_ok = (lh_ll or below) and bar.close < ema
            if long_ok and not short_ok:
                bias = "long"
            elif short_ok and not long_ok:
                bias = "short"
        rows.append(
            DailyBias(
                day=dates[index],
                bias=bias,
                close=bar.close,
                ema=ema,
                hh_hl=hh_hl,
                lh_ll=lh_ll,
                above_prior_high=above,
                below_prior_low=below,
            )
        )
    return tuple(rows)


def _naive_bias_for_session(rows, session: date) -> DailyBias | None:
    chosen = None
    for row in rows:
        if row.day >= session:
            break
        chosen = row
    return chosen


def test_daily_bias_matches_linear_reference_on_random_data():
    for seed in (7, 19, 2026):
        bars = _random_bars(300, seed)
        for params in (SniperParams(), SniperParams(ema_span=5, structure_days=3, pivot_k=1)):
            assert daily_bias(bars, params) == _naive_daily_bias(bars, params), (seed, params)


def test_bias_for_session_matches_linear_reference():
    bars = _random_bars(120, 11)
    rows = daily_bias(bars, SniperParams(ema_span=5, structure_days=3, pivot_k=1))
    first, last = rows[0].day, rows[-1].day
    sessions = [first - timedelta(days=1), first, last, last + timedelta(days=1)]
    sessions += [row.day for row in rows]
    sessions += [row.day + timedelta(days=1) for row in rows[::5]]
    for session in sessions:
        assert bias_for_session(rows, session) == _naive_bias_for_session(rows, session), session
    assert bias_for_session([], date(2026, 1, 1)) is None


def test_bias_for_session_never_uses_same_day_row():
    bars = _random_bars(60, 3)
    rows = daily_bias(bars, SniperParams(ema_span=5))
    for row in rows:
        chosen = bias_for_session(rows, row.day)
        assert chosen is None or chosen.day < row.day