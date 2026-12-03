"""SOX 通道震荡 v0.1 的规则单测。不连接数据库。

覆盖 doc 验收清单：通道值 / regime 滞回 / 日线护栏锁多锁空 / range·trend 进场 /
出场优先级与跳空 / 尺寸帽 / 成本护栏 / pause / 无前视 / 资金费。
规则测试多用零费用零滑点参数构造干净数字；金样另用锁定参数。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_channel.backtest import FundingEvent, SoxTrade, run_sox_channel
from dataprice.strategy.sox_channel.channel import (
    NEUTRAL_GUARD,
    ChannelPoint,
    DailyGuard,
    channel_series,
    daily_guard_map,
    entry_signal,
    regime_series,
)
from dataprice.strategy.sox_channel.params import SoxChannelParams, evaluated_params
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def _zero_params() -> SoxChannelParams:
    return SoxChannelParams(fee_maker=0.0, fee_taker=0.0, slippage_bps=0.0)


def _c(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(hours=i), o, h, l, c, 1.0)


def _series(n: int, overrides: dict[int, tuple[float, float, float, float]] | None = None,
            price: float = 100.0, wick: float = 0.5) -> list[Candle]:
    overrides = overrides or {}
    bars: list[Candle] = []
    for i in range(n):
        if i in overrides:
            o, h, l, c = overrides[i]
        else:
            o = c = price
            h = price + wick
            l = price - wick
        bars.append(_c(i, o, h, l, c))
    return bars


def _freeze(trades) -> list[tuple]:
    return [
        (
            t.side, t.entry_index, t.exit_index, t.entry_ts.isoformat(), t.exit_ts.isoformat(),
            str(t.entry), str(t.exit), str(t.qty), str(t.stop), str(t.target), t.reason,
            str(t.pnl), repr(t.r_multiple), t.regime_at_entry, repr(t.leverage_used), str(t.funding_paid),
        )
        for t in trades
    ]


# ---- 通道值 ----


def test_channel_values_are_shifted_sma20():
    bars = _series(25)  # close 100, high 100.5, low 99.5
    pts = channel_series(bars, length=20)
    assert pts[19] is None
    assert pts[20] is not None
    assert pts[20].mid == pytest.approx(100.0)
    assert pts[20].width == pytest.approx(1.0)  # SMA20(H)-SMA20(L) = 100.5-99.5
    # t 处只用 t-20..t-1：第 20 根的窗口是 0..19，全是 100。
    assert pts[24].mid == pytest.approx(100.0)


def test_channel_uses_only_prior_bars():
    bars = _series(30)
    pts = channel_series(bars, length=20)
    # 改动最后一根不影响它之前的通道值（shift(1)）。
    changed = bars[:-1] + [_c(29, 50, 200, 1, 50)]
    pts2 = channel_series(changed, length=20)
    assert pts[:29] == pts2[:29]


# ---- regime 滞回 ----


def _points_from_mids(mids: list[float], width: float = 1.0) -> list[ChannelPoint | None]:
    return [None if t < 20 else ChannelPoint(mid=mids[t], width=width) for t in range(len(mids))]


def test_regime_hysteresis_up_to_range_to_down():
    n = 70
    mids = [0.0] * n
    for t in range(40, 60):
        mids[t] = 10.0
    mids[60] = 10.0   # drift 0，up 中 drift<=0 → range
    mids[61] = 10.5   # drift 0.5，range 中 |drift|<=width → range
    mids[62] = 8.9    # drift -1.1 < -width → down
    mids[63] = 9.5    # drift -0.5，down 中 drift<0 → 沿用 down
    mids[64] = 10.0   # drift 0，down 中 drift>=0 → range
    regs = regime_series(_points_from_mids(mids), length=20)
    assert regs[39] is None
    assert regs[40] == "up"
    assert regs[59] == "up"
    assert regs[60] == "range"
    assert regs[61] == "range"
    assert regs[62] == "down"
    assert regs[63] == "down"
    assert regs[64] == "range"


def test_regime_up_holds_on_small_positive_drift():
    n = 62
    mids = [0.0] * n
    for t in range(40, 60):
        mids[t] = 10.0
    mids[60] = 10.5  # drift 0.5 in (0, width]，up 中 drift>0 → 沿用 up
    mids[61] = 10.6
    regs = regime_series(_points_from_mids(mids), length=20)
    assert regs[60] == "up"
    assert regs[61] == "up"


def test_regime_down_holds_on_small_negative_drift():
    n = 62
    mids = [0.0] * n
    for t in range(40, 60):
        mids[t] = -10.0
    mids[60] = -10.5  # drift -0.5 in [-width, 0)，down 中 drift<0 → 沿用 down
    regs = regime_series(_points_from_mids(mids), length=20)
    assert regs[40] == "down"
    assert regs[60] == "down"


# ---- 日线护栏 ----


def _daily_1h(closes: list[float]) -> list[Candle]:
    bars: list[Candle] = []
    for d, close in enumerate(closes):
        for h in range(24):
            ts = START + timedelta(days=d, hours=h)
            bars.append(Candle(ts, close, close + 0.5, close - 0.5, close, 1.0))
    return bars


def test_guard_locks_long_in_downturn():
    closes = [100.0 - 2.0 * i for i in range(15)]
    guards = daily_guard_map(_daily_1h(closes))
    g = guards[date(2026, 1, 15)]  # 第 14 天
    assert g.long_blocked is True
    assert g.short_blocked is False


def test_guard_locks_short_in_upturn():
    closes = [100.0 + 2.0 * i for i in range(15)]
    guards = daily_guard_map(_daily_1h(closes))
    g = guards[date(2026, 1, 15)]
    assert g.short_blocked is True
    assert g.long_blocked is False


def test_guard_neutral_when_fewer_than_sma_days():
    guards = daily_guard_map(_daily_1h([100.0] * 5))
    assert all(g == NEUTRAL_GUARD for g in guards.values())


def test_guard_session_does_not_use_its_own_day():
    base = [100.0 - 2.0 * i for i in range(15)]
    a = daily_guard_map(_daily_1h(base))
    altered = base[:-1] + [999.0]  # 只改最后一天
    b = daily_guard_map(_daily_1h(altered))
    # 第 14 天的护栏只用 day<14，不受第 14 天自身影响。
    assert a[date(2026, 1, 15)] == b[date(2026, 1, 15)]


# ---- 进场信号 ----


def test_range_long_and_short_signals():
    point = ChannelPoint(mid=100.0, width=1.0)
    long_bar = _c(0, 98, 99, 96, 98)     # low 96 < down_3 97，close 98 > 97
    short_bar = _c(0, 102, 104, 101, 102)  # high 104 > up_3 103，close 102 < 103
    assert entry_signal(long_bar, point, "range", NEUTRAL_GUARD) == "buy"
    assert entry_signal(short_bar, point, "range", NEUTRAL_GUARD) == "sell"


def test_both_sides_on_same_bar_gives_up():
    point = ChannelPoint(mid=100.0, width=1.0)
    bar = _c(0, 100, 104, 96, 100)  # 刺穿两边且收在中间
    assert entry_signal(bar, point, "range", NEUTRAL_GUARD) is None


def test_trend_only_follows_direction():
    point = ChannelPoint(mid=100.0, width=1.0)
    long_bar = _c(0, 97, 99, 95, 97)   # low 95 < down_4 96，close 97 > 96
    short_bar = _c(0, 103, 105, 101, 103)  # high 105 > up_4 104，close 103 < 104
    assert entry_signal(long_bar, point, "up", NEUTRAL_GUARD) == "buy"
    assert entry_signal(short_bar, point, "up", NEUTRAL_GUARD) is None
    assert entry_signal(short_bar, point, "down", NEUTRAL_GUARD) == "sell"
    assert entry_signal(long_bar, point, "down", NEUTRAL_GUARD) is None


def test_guard_blocks_direction():
    point = ChannelPoint(mid=100.0, width=1.0)
    long_bar = _c(0, 98, 99, 96, 98)
    assert entry_signal(long_bar, point, "range", DailyGuard(True, False)) is None
    short_bar = _c(0, 102, 104, 101, 102)
    assert entry_signal(short_bar, point, "range", DailyGuard(False, True)) is None


# ---- 出场优先级与跳空 ----

_RANGE_LONG = {60: (99, 99.5, 96, 98)}  # entry 98, stop 96.5, target 100


def test_target_exit():
    bars = _series(63, {**_RANGE_LONG, 61: (98, 101, 97.5, 100.5)})
    result = run_sox_channel(bars, _zero_params())
    assert len(result.trades) == 1
    t = result.trades[0]
    assert t.reason == "target"
    assert t.exit == Decimal("100")
    assert t.side == "buy"


def test_same_bar_stop_priority_over_target():
    bars = _series(63, {**_RANGE_LONG, 61: (98, 101, 96, 99)})
    t = run_sox_channel(bars, _zero_params()).trades[0]
    assert t.reason == "stop"
    assert t.exit == Decimal("96.5")


def test_gap_through_stop_fills_at_open():
    bars = _series(63, {**_RANGE_LONG, 61: (95, 96, 94, 95.5)})
    t = run_sox_channel(bars, _zero_params()).trades[0]
    assert t.reason == "stop"
    assert t.exit == Decimal("95")


def test_gap_through_target_fills_at_target():
    bars = _series(63, {**_RANGE_LONG, 61: (101, 102, 100.5, 101.5)})
    t = run_sox_channel(bars, _zero_params()).trades[0]
    assert t.reason == "target"
    assert t.exit == Decimal("100")


def test_slippage_direction_on_entry_and_stop():
    # 默认 2bps：买进场 +滑点，止损平多（sell）-滑点。
    bars = _series(63, {**_RANGE_LONG, 61: (98, 99, 96.4, 97)})
    t = run_sox_channel(bars, evaluated_params()).trades[0]
    assert t.entry == Decimal("98.019600")   # 98 * 1.0002
    # stop 从滑点后的 entry 算：98.0196 - 1.5 = 96.5196；平多 sell 再 -2bps。
    assert t.stop == Decimal("96.519600")
    assert t.exit == Decimal("96.500296")    # 96.5196 * 0.9998
    assert t.reason == "stop"
    assert t.pnl < 0


# ---- 尺寸帽 ----


def test_notional_cap_binds_leverage_to_3x():
    # width 0.2 → range SL 距离 0.3，风险数量 50，名义 4975 > 3000 → 封顶。
    bars = _series(63, {60: (99.4, 99.6, 99.3, 99.5), 61: (99.5, 100.1, 99.4, 100.0)},
                   wick=0.1)
    t = run_sox_channel(bars, _zero_params()).trades[0]
    assert t.leverage_used == pytest.approx(3.0, abs=1e-3)
    assert t.qty * t.entry <= Decimal("3000.01")


def test_risk_sizing_without_cap():
    bars = _series(63, {**_RANGE_LONG, 61: (98, 101, 97.5, 100.5)})
    t = run_sox_channel(bars, _zero_params()).trades[0]
    # risk_cash 15 / |98-96.5| = 10
    assert t.qty == Decimal("10.0000")
    assert t.leverage_used == pytest.approx(0.98)


# ---- 成本护栏 ----


def test_cost_guard_skips_too_close_target():
    params = SoxChannelParams(fee_maker=0.0002, fee_taker=0.0005, slippage_bps=0.0)
    # width 0.05，TP 距离 0.1 < 4*0.0007*99.9 ≈ 0.28 → 跳过。
    bars = _series(63, {60: (99.85, 99.95, 99.8, 99.9)}, wick=0.025)
    result = run_sox_channel(bars, params)
    assert result.trades == ()
    assert result.skipped == 1


# ---- pause ----

_FIRST_STOP = {60: (99, 99.5, 96, 98), 61: (98, 99, 96.4, 97)}


def test_pause_blocks_new_entry_within_24h():
    # 止损在 bar61，pause 到 bar85。bar84 的信号被拦。
    bars = _series(120, {**_FIRST_STOP, 84: (99, 99.5, 96, 98)})
    result = run_sox_channel(bars, _zero_params())
    assert len(result.trades) == 1
    assert result.trades[0].exit_index == 61


def test_pause_allows_entry_after_24h():
    bars = _series(120, {**_FIRST_STOP, 86: (99, 99.5, 96, 98), 87: (98, 101, 97.5, 100.5)})
    result = run_sox_channel(bars, _zero_params())
    assert len(result.trades) == 2
    assert result.trades[1].entry_index == 86


# ---- 资金费 ----


def test_funding_long_paid_and_boundaries():
    overrides = {
        60: (99, 99.5, 96, 98),
        61: (99, 99.3, 98.7, 99), 62: (99, 99.3, 98.7, 99),
        63: (99, 99.3, 98.7, 99), 64: (99, 99.3, 98.7, 99),
        65: (99, 100.5, 98.7, 100.2),
    }
    bars = _series(66, overrides)
    ts = lambda i: START + timedelta(hours=i)
    events = [
        FundingEvent(ts(60), Decimal("0.001"), Decimal("100")),  # entry_ts，排除
        FundingEvent(ts(63), Decimal("0.001"), Decimal("100")),  # 持仓内，+1
        FundingEvent(ts(65), Decimal("0.001"), Decimal("100")),  # exit_ts，含，+1
    ]
    t = run_sox_channel(bars, _zero_params(), funding=events).trades[0]
    assert t.reason == "target"
    assert t.funding_paid == Decimal("2.0000")
    assert t.pnl == Decimal("18.0000")  # 价差 20 - 资金费 2


def test_funding_short_received():
    overrides = {
        60: (102, 104, 101.5, 102),
        61: (101, 101.3, 100.7, 101), 62: (101, 101.3, 100.7, 101),
        63: (101, 101.3, 100.7, 101), 64: (101, 101.3, 100.7, 101),
        65: (101, 101.3, 99.5, 100.2),
    }
    bars = _series(66, overrides)
    events = [FundingEvent(START + timedelta(hours=63), Decimal("0.001"), Decimal("100"))]
    t = run_sox_channel(bars, _zero_params(), funding=events).trades[0]
    assert t.side == "sell"
    assert t.funding_paid == Decimal("-1.0000")
    assert t.pnl == Decimal("21.0000")  # 价差 20 + 收资金费 1


# ---- 收尾 / trade_start / 无前视 ----


def test_end_close_at_last_bar():
    overrides = {60: (99, 99.5, 96, 98), 61: (99, 99.3, 98.7, 99),
                 62: (99, 99.3, 98.7, 99), 63: (99, 99.3, 98.7, 99), 64: (99, 99.3, 98.7, 99)}
    bars = _series(65, overrides)
    t = run_sox_channel(bars, _zero_params()).trades[0]
    assert t.reason == "end"
    assert t.exit_index == 64
    assert t.exit == Decimal("99")


def test_trade_start_skips_warmup_signals():
    bars = _series(63, {**_RANGE_LONG, 61: (98, 101, 97.5, 100.5)})
    late = run_sox_channel(bars, _zero_params(), trade_start=START + timedelta(hours=61))
    assert late.trades == ()
    early = run_sox_channel(bars, _zero_params(), trade_start=START + timedelta(hours=50))
    assert len(early.trades) == 1


def test_no_lookahead_future_bars_do_not_change_history():
    bars = _series(200, {**_RANGE_LONG, 61: (98, 101, 97.5, 100.5)})
    full = run_sox_channel(bars, _zero_params())
    # 通道/regime 前缀与截断序列一致。
    assert channel_series(bars, length=20)[:100] == channel_series(bars[:100], length=20)
    pts = channel_series(bars, length=20)
    assert regime_series(pts, length=20)[:100] == regime_series(channel_series(bars[:100], length=20), length=20)
    # 改动 100 之后的 bar，不影响 exit_index<100 的历史成交。
    wild = bars[:100] + [_c(i, 50, 200, 1, 50) for i in range(100, 200)]
    modified = run_sox_channel(wild, _zero_params())
    early_full = [t for t in full.trades if t.exit_index < 100]
    early_mod = [t for t in modified.trades if t.exit_index < 100]
    assert early_full and _freeze(early_full) == _freeze(early_mod)
