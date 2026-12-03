"""sniper 监听状态评估：可行动信号、持仓、关门。构造数据，不连库。"""

import json
from dataclasses import asdict
from datetime import date, datetime, timedelta

import pytest

import dataprice.strategy.sniper.watch as watch
from dataprice.strategy.candles import Candle
from dataprice.strategy.sniper.backtest import SniperView, run_sniper
from dataprice.strategy.sniper.macro_gate import MacroBook, MacroPoint
from dataprice.strategy.sniper.params import evaluated_params
from dataprice.timeutil import UTC


def _h4(day: date, hour: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(datetime(day.year, day.month, day.day, hour, tzinfo=UTC), o, h, l, c, 1.0)


def _path(*tail: Candle) -> list[Candle]:
    """2025-03-25 起横盘，04-01 三根冲动留下看涨缺口 [90,100]，信号收 102 低 98。"""
    bars: list[Candle] = []
    day = date(2025, 3, 25)
    while day <= date(2025, 3, 31):
        for hour in (0, 4, 8, 12, 16, 20):
            bars.append(_h4(day, hour, 94.0, 96, 93, 94.0))
        day += timedelta(days=1)
    bars.append(_h4(date(2025, 4, 1), 0, 88, 90, 86, 89))
    bars.append(_h4(date(2025, 4, 1), 4, 91, 99, 91, 98))
    bars.append(_h4(date(2025, 4, 1), 8, 100, 104, 100, 103))
    bars.append(_h4(date(2025, 4, 1), 12, 102, 106, 98, 102))
    bars.extend(tail)
    return bars


def _daily() -> list[Candle]:
    start = date(2024, 11, 2)
    bars = []
    for i in range(162):
        close = 50.0 + 2.0 * i
        day = start + timedelta(days=i)
        bars.append(Candle(datetime(day.year, day.month, day.day, tzinfo=UTC), close, close + 0.5, close - 0.5, close, 1.0))
    return bars


def _macro(descending: bool = True) -> MacroBook:
    days = []
    cursor = date(2024, 9, 2)
    while cursor <= date(2025, 4, 12):
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    sign = -0.5 if descending else 0.5
    points = tuple(MacroPoint(day, 1000.0 + sign * i) for i, day in enumerate(days))
    return MacroBook(dxy=points, tips_10y=points, hy_oas=points, vix=points)


def _patch_view(monkeypatch, bars, macro):
    daily = _daily()
    result = run_sniper(bars, daily, evaluated_params(), macro=macro)
    view = SniperView(bars_4h=tuple(bars), daily=tuple(daily), result=result, macro=macro, gates=None)
    monkeypatch.setattr(watch, "load_stored_sniper_view", lambda **_kw: view)
    return view


def test_actionable_signal_when_flat_gate_open_bias_long(monkeypatch):
    _patch_view(monkeypatch, _path(), _macro())
    state = watch.evaluate_watch("SOXLBUSDT", now=datetime(2025, 4, 1, 16, 0, tzinfo=UTC))
    assert state.gate == 1
    assert state.bias == "long"
    assert state.holding is None
    assert state.retest is not None and state.retest["side"] == "buy"
    assert state.actionable is True
    json.dumps(asdict(state))  # 可序列化


def test_holding_position_is_not_actionable(monkeypatch):
    quiet = _h4(date(2025, 4, 1), 16, 103, 107, 99, 104)
    _patch_view(monkeypatch, _path(quiet), _macro())
    state = watch.evaluate_watch("SOXLBUSDT", now=datetime(2025, 4, 1, 20, 0, tzinfo=UTC))
    assert state.holding is not None and state.holding["side"] == "buy"
    assert state.actionable is False


def test_closed_gate_blocks_action(monkeypatch):
    _patch_view(monkeypatch, _path(), _macro(descending=False))
    state = watch.evaluate_watch("SOXLBUSDT", now=datetime(2025, 4, 1, 16, 0, tzinfo=UTC))
    assert state.gate == 0
    assert state.retest is not None
    assert state.actionable is False


def test_watch_validation():
    with pytest.raises(ValueError, match="interval"):
        watch.run_watch(interval_s=5)
    with pytest.raises(ValueError, match="months"):
        watch.run_watch(months=0)
    with pytest.raises(ValueError, match="标的"):
        watch.run_watch(())
