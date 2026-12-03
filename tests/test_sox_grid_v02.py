"""SOX 中枢网格 v0.2 新规则单测：SL1w 盈亏比 + 日线护栏。不连接数据库。

v0.1 语义的几何/账本测试在 test_sox_grid.py（v01_params 基座），这里只测两处差量：
1. SL = entry ∓ 1×width（浅档 1:1、深档 3:1）；
2. 日线护栏（复用 sox_channel.daily_guard_map，bar_minutes=10）只拦新挂单，
   已有仓按原 TP/SL 走完；不足 10 根已收完日线中性。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_channel.channel import daily_guard_map
from dataprice.strategy.sox_grid.backtest import run_sox_grid
from dataprice.strategy.sox_grid.params import SoxGridParams, evaluated_params, v01_params
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)
BARS_PER_DAY = 144


def _c(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(minutes=10 * i), o, h, l, c, 1.0)


def _flat(n: int, price: float = 100.0, wick: float = 0.5) -> list[Candle]:
    return [_c(i, price, price + wick, price - wick, price) for i in range(n)]


def _zero_v02() -> SoxGridParams:
    return replace(evaluated_params(), fee_maker=0.0, fee_taker=0.0, slippage_bps=0.0)


# ---- 版本与预设 ----


def test_v02_defaults_and_v01_preset():
    p = evaluated_params()
    assert p.version == "v0.2"
    assert p.sl_widths == 1.0
    assert p.guard_enabled is True
    assert p.guard_sma == 10
    assert p.guard_drift_days == 5
    old = v01_params()
    assert old.version == "v0.1"
    assert old.sl_widths == 2.0
    assert old.guard_enabled is False
    # 除两处规则差量外其余参数完全一致
    assert replace(p, sl_widths=2.0, guard_enabled=False, version="v0.1") == old


def test_v02_only_two_rule_deltas_from_v01():
    a, b = evaluated_params(), v01_params()
    diff = {f.name for f in a.__dataclass_fields__.values() if getattr(a, f.name) != getattr(b, f.name)}
    assert diff == {"version", "sl_widths", "guard_enabled"}


# ---- SL = 1×width ----


def test_v02_stop_is_one_width_from_entry():
    # 平台 width=1：down_1=99，v0.2 stop=98（v0.1 是 97）。bar61 开 97.9 跳空穿 SL。
    bars = _flat(60) + [_c(60, 100, 100, 98.5, 99), _c(61, 97.9, 98.0, 97.5, 97.8)]
    result = run_sox_grid(bars, _zero_v02())
    assert len(result.trades) == 1
    t = result.trades[0]
    assert t.rung == "down_1"
    assert t.entry == Decimal("99")
    assert t.stop == Decimal("98")
    assert t.reason == "stop"
    assert t.exit == Decimal("97.9")


def test_v02_r_multiples_shallow_1to1_deep_3to1():
    # 对称 V 形 bar：六档全开、全部回 mid 平。零费用下 R = k×width / (1×width) = k。
    bars = _flat(60) + [_c(60, 100, 103, 97, 100), _c(61, 100, 100.5, 99.5, 100)]
    result = run_sox_grid(bars, _zero_v02())
    assert len(result.trades) == 6
    assert all(t.reason == "target" for t in result.trades)
    by_rung = {t.rung: t.r_multiple for t in result.trades}
    assert by_rung == {
        "down_1": 1.0, "down_2": 2.0, "down_3": 3.0,
        "up_1": 1.0, "up_2": 2.0, "up_3": 3.0,
    }


def test_v02_short_history_guard_neutral():
    # 62 根 10m 不足一天 → 没有已收完日线 → 护栏中性，照常成交。
    bars = _flat(60) + [_c(60, 100, 103, 97, 100), _c(61, 100, 100.5, 99.5, 100)]
    result = run_sox_grid(bars, _zero_v02())
    assert len(result.trades) == 6
    assert result.guard_blocks == 0


# ---- 日线护栏 ----


def _decline_bars() -> list[Candle]:
    """10 天平台 100 + 6 天缓跌（0.02/根，斜率门内）：日线 close<SMA10 且 5 日漂移<0。

    每 24 根一个 dip（触 down 档）/rally（触 up 档）。缓跌段 |drift20|=0.4 < width≈0.82，
    斜率门放行 → 买档被拦只能归因于日线护栏。
    """
    bars = _flat(10 * BARS_PER_DAY)
    price = 100.0
    for i in range(10 * BARS_PER_DAY, 16 * BARS_PER_DAY):
        o = price
        c = o - 0.02
        h, l = o + 0.4, c - 0.4
        if i % 24 == 12:
            l = o - 2.5  # dip 触 down_1..3
        elif i % 24 == 0:
            h = o + 2.5  # rally 触 up_1..3
        bars.append(_c(i, o, h, l, c))
        price = c
    return bars


def test_v02_guard_blocks_longs_in_slow_decline_not_shorts():
    bars = _decline_bars()
    guards = daily_guard_map(bars, bar_minutes=10, sma=10, drift_days=5)
    blocked_days = {d for d, g in guards.items() if g.long_blocked}
    assert blocked_days, "缓跌段应出现锁买日"
    assert all(not guards[d].short_blocked for d in blocked_days)

    result = run_sox_grid(bars, _zero_v02())
    assert result.guard_blocks > 0
    # 锁买日没有任何新多单；卖档不受影响。
    buys_blocked = [
        t for t in result.trades
        if t.side == "buy" and t.entry_ts.astimezone(UTC).date() in blocked_days
    ]
    assert buys_blocked == []
    sells_blocked = [
        t for t in result.trades
        if t.side == "sell" and t.entry_ts.astimezone(UTC).date() in blocked_days
    ]
    assert sells_blocked, "锁买日卖档应照常成交"

    # 关掉护栏（其余同 v0.2）→ 同样的日子有多单：拦截归因于护栏而非斜率门。
    unguarded = run_sox_grid(bars, replace(_zero_v02(), guard_enabled=False))
    buys_off = [
        t for t in unguarded.trades
        if t.side == "buy" and t.entry_ts.astimezone(UTC).date() in blocked_days
    ]
    assert buys_off, "关护栏后锁买日应有多单（证明斜率门没拦）"
    assert unguarded.guard_blocks == 0


def test_v02_guard_does_not_touch_existing_positions():
    bars = _decline_bars()
    # 确定性构造：day10 最后一根（1583，中性日）dip 开多；1584..1590 窄幅（不触 mid/SL）；
    # 1591（day11，锁买日）rally 回 mid → 多单按原 TP 走完。收盘价链不变 → 护栏判定不变。
    p = bars[1583].open
    bars[1583] = _c(1583, p, p + 0.4, p - 2.5, p - 0.02)
    price = p - 0.02
    for i in range(1584, 1591):
        bars[i] = _c(i, price, price + 0.05, price - 0.12, price - 0.02)
        price -= 0.02
    bars[1591] = _c(1591, price, price + 2.5, price - 0.42, price - 0.02)

    guards = daily_guard_map(bars, bar_minutes=10, sma=10, drift_days=5)
    blocked_days = {d for d, g in guards.items() if g.long_blocked}
    assert bars[1591].open_ts.astimezone(UTC).date() in blocked_days
    assert bars[1583].open_ts.astimezone(UTC).date() not in blocked_days

    result = run_sox_grid(bars, _zero_v02())
    carried = [
        t for t in result.trades
        if t.side == "buy" and t.entry_index == 1583
    ]
    assert carried, "中性日最后一根 dip 应开多"
    # 锁买日里这些仓不被冻结/强平，按原 TP 在 1591 出场。
    assert all(t.exit_index == 1591 and t.reason == "target" for t in carried)
    assert all(t.exit_ts.astimezone(UTC).date() in blocked_days for t in carried)


def test_v02_guard_matches_channel_map_and_v01_has_no_guard():
    bars = _decline_bars()
    on = run_sox_grid(bars, _zero_v02())
    off = run_sox_grid(bars, replace(_zero_v02(), guard_enabled=False))
    assert on.guard_blocks > 0
    assert off.guard_blocks == 0
    # v0.1 预设同样不启用护栏（SL2w 语义下的对照）。
    v01 = run_sox_grid(bars, replace(v01_params(), fee_maker=0.0, fee_taker=0.0, slippage_bps=0.0))
    assert v01.guard_blocks == 0
