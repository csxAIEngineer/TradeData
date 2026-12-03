"""R6：band 单次计算与改前逐字段一致；F11：低覆盖完整日只诊断不收紧。不连接数据库。

期望值冻结自改动前的实现（2026-12-03），构造数据含零成交量根，
覆盖 volume>0 先更新 sums 再算带、volume<=0 用旧 sums 两条分支。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

from dataprice.strategy.candles import Candle
from dataprice.strategy.tpo_vwap import (
    TpoVwapParams,
    format_tpo_vwap_report,
    run_tpo_vwap,
)
from dataprice.timeutil import UTC

FLAT = (100.0, 102.0, 98.0, 100.0, 1.0)
QUIET = (100.0, 101.0, 99.0, 100.0, 1.0)
RECLAIM = (100.0, 101.0, 97.0, 100.5, 10.0)
D1, D2, D3 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)


def _session(day, overrides=None, n=48):
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    overrides = overrides or {}
    out = []
    for i in range(n):
        o, h, l, c, v = overrides.get(i, FLAT)
        out.append(Candle(start + timedelta(minutes=30 * i), o, h, l, c, v))
    return out


def _zero(**kw):
    return replace(TpoVwapParams(tick=1, fee_bps=0, slippage_bps=0), **kw)


def _freeze(trade):
    return (
        trade.side,
        trade.entry_index,
        trade.exit_index,
        trade.entry_ts.isoformat(),
        trade.exit_ts.isoformat(),
        str(trade.entry),
        str(trade.exit),
        str(trade.qty),
        repr(trade.stop),
        repr(trade.target),
        trade.reason,
        str(trade.pnl),
        repr(trade.r_multiple),
        trade.bias,
        trade.anchor_touch,
    )


def _candles_a():
    over = {0: RECLAIM, 2: (100.0, 101.0, 99.0, 100.0, 0.0), 3: (100.0, 103.0, 97.0, 100.0, 1.0)}
    over.update({i: QUIET for i in range(4, 48)})
    return _session(D1) + _session(D2, over)


def _candles_b():
    over = {
        0: RECLAIM,
        1: (100.0, 101.5, 100.0, 101.5, 10.0),
        2: (100.0, 101.2, 100.0, 101.0, 0.0),
        3: (100.0, 102.0, 100.0, 102.0, 0.0),
    }
    over.update({i: QUIET for i in range(4, 48)})
    return _session(D1) + _session(D2, over)


def _candles_c():
    over = {0: RECLAIM}
    over.update({i: QUIET for i in range(1, 48)})
    over[10] = (100.0, 101.0, 99.0, 100.0, 0.0)
    d3 = {0: QUIET, 1: (100.0, 102.0, 100.0, 101.0, 1.0), 2: (100.0, 101.0, 99.0, 100.0, 0.0)}
    d3.update({i: QUIET for i in range(3, 48)})
    return _session(D1) + _session(D2, over) + _session(D3, d3)


def test_single_band_computation_keeps_trades_bit_identical():
    expected_a = [
        ('buy', 48, 49, '2026-01-06T00:00:00+00:00', '2026-01-06T00:30:00+00:00', '100.500000', '102.000000', '0.0100', '97.6', '102.0', 'target', '0.0150', '0.5172413793103439', 'inside', True),
    ]
    expected_b = [
        ('buy', 48, 51, '2026-01-06T00:00:00+00:00', '2026-01-06T01:30:00+00:00', '100.500000', '101.500000', '0.0100', '97.6', '102.0', 'target', '0.0100', '0.34482758620689585', 'inside', True),
    ]
    expected_c = [
        ('buy', 48, 97, '2026-01-06T00:00:00+00:00', '2026-01-07T00:30:00+00:00', '100.500000', '102.000000', '0.0100', '97.6', '102.0', 'target', '0.0150', '0.5172413793103439', 'inside', True),
        ('sell', 98, 99, '2026-01-07T01:00:00+00:00', '2026-01-07T01:30:00+00:00', '100.000000', '99.500000', '0.0100', '101.2', '99.5', 'target', '0.0050', '0.4166666666666657', 'inside', True),
    ]
    for candles, params, expected, sessions in (
        (_candles_a(), _zero(), expected_a, 2),
        (_candles_b(), _zero(scale_at_band=True), expected_b, 2),
        (_candles_c(), _zero(hold_overnight=True), expected_c, 3),
    ):
        result = run_tpo_vwap(candles, params)
        assert result.sessions == sessions
        assert [_freeze(t) for t in result.trades] == expected


def _sparse_day(day: date, minutes=(0, 60, 1410)) -> list[Candle]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return [
        Candle(start + timedelta(minutes=m), 100.0, 102.0, 98.0, 100.0, 1.0)
        for m in minutes
    ]


def test_low_coverage_complete_day_is_counted_but_still_complete():
    candles = _session(D1) + _sparse_day(D2) + _session(D3)
    result = run_tpo_vwap(candles, _zero())
    # 判定不收紧：D2 首尾齐全仍算完整日
    assert result.sessions == 3
    assert result.low_coverage_sessions == 1
    text = format_tpo_vwap_report(result, _zero())
    assert "低覆盖完整日 1 个" in text
    assert "每日 48 根" in text


def test_full_coverage_reports_zero_and_keeps_report_text_clean():
    result = run_tpo_vwap(_session(D1) + _session(D2), _zero())
    assert result.low_coverage_sessions == 0
    assert "低覆盖完整日" not in format_tpo_vwap_report(result, _zero())


def test_incomplete_day_is_not_counted_as_low_coverage():
    # 缺日终根：不完整，也不属于“低覆盖完整日”
    partial = _session(D2, n=24)
    result = run_tpo_vwap(_session(D1) + partial, _zero())
    assert result.sessions == 1
    assert result.low_coverage_sessions == 0


def test_low_coverage_uses_bar_minutes_expectation():
    params = TpoVwapParams(tick=1, fee_bps=0, slippage_bps=0, bar_minutes=5)
    start = datetime(2026, 1, 5, tzinfo=UTC)
    sparse = [
        Candle(start + timedelta(minutes=m), 100.0, 102.0, 98.0, 100.0, 1.0)
        for m in (0, 300, 23 * 60 + 55)
    ]
    result = run_tpo_vwap(sparse, params)
    assert result.sessions == 1
    assert result.low_coverage_sessions == 1
    assert "每日 288 根" in format_tpo_vwap_report(result, params)