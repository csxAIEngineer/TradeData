"""R4：GateCalendar 窗口预计算 + bisect 切片与朴素参照逐值一致。不连接数据库。"""

from __future__ import annotations

import bisect
import random
from datetime import date, timedelta

from dataprice.strategy.sniper.macro_gate import (
    EffectiveGate,
    GateCalendar,
    MacroBook,
    MacroPoint,
    _window,
    risk_on_component,
)
from dataprice.strategy.sniper.params import MACRO_FACTORS, MACRO_GATE_VERSION, SniperParams


def _naive_window(points, obs, lookback):
    """旧实现：每次重建 dates 列表。参照用。"""
    dates = [point.obs_date for point in points]
    end = bisect.bisect_right(dates, obs)
    start = max(0, end - lookback)
    return points[start:end]


def _weekdays(count: int, start: date = date(2015, 1, 1)) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _long_book(n: int = 2000) -> MacroBook:
    rng = random.Random(42)
    days = _weekdays(n)
    series = {}
    for offset, name in enumerate(MACRO_FACTORS):
        value = 100.0
        points = []
        for i, day in enumerate(days):
            value += rng.uniform(-1.0, 1.0)
            if i % 17 == offset:  # 每条序列不同的缺口
                continue
            points.append(MacroPoint(day, value))
        series[name] = tuple(points)
    return MacroBook(**series)


def _ref_closed(effective: date, obs: date) -> EffectiveGate:
    return EffectiveGate(
        effective_date=effective,
        obs_date=obs,
        score=None,
        gate=0,
        version=MACRO_GATE_VERSION,
    )


def _ref_score(book: MacroBook, obs: date, params: SniperParams) -> EffectiveGate:
    """朴素参照：逐 obs 日重建窗口，复刻旧 _score。"""
    levels: dict[str, float] = {}
    components: dict[str, float] = {}
    for name in MACRO_FACTORS:
        window = _naive_window(getattr(book, name), obs, params.macro_lookback)
        if len(window) < params.macro_min_obs:
            return _ref_closed(obs, obs)
        latest = window[-1]
        if (obs - latest.obs_date).days > params.macro_max_stale_days:
            return _ref_closed(obs, obs)
        levels[name] = latest.close
        components[name] = risk_on_component([point.close for point in window])
    score = sum(components.values()) / len(MACRO_FACTORS)
    return EffectiveGate(
        effective_date=obs,
        obs_date=obs,
        score=score,
        gate=1 if score >= params.theta else 0,
        version=params.macro_version,
        level_dxy=levels["dxy"],
        level_tips_10y=levels["tips_10y"],
        level_hy_oas=levels["hy_oas"],
        level_vix=levels["vix"],
        component_dxy=components["dxy"],
        component_tips_10y=components["tips_10y"],
        component_hy_oas=components["hy_oas"],
        component_vix=components["vix"],
    )


def test_window_slice_matches_naive_on_long_series():
    book = _long_book()
    params = SniperParams()
    for name in MACRO_FACTORS:
        points = getattr(book, name)
        dates = tuple(point.obs_date for point in points)
        probes = [points[0].obs_date - timedelta(days=1)]
        probes += [point.obs_date for point in points[::7]]
        probes += [points[-1].obs_date + timedelta(days=5)]
        # 缺口日（不在序列里的日期）也要一致
        probes += [d + timedelta(days=1) for d in dates[::23]]
        for obs in probes:
            assert _window(points, dates, obs, params.macro_lookback) == _naive_window(
                points, obs, params.macro_lookback
            ), (name, obs)


def test_window_truncates_to_lookback():
    book = _long_book(300)
    params = SniperParams()
    points = book.dxy
    dates = tuple(point.obs_date for point in points)
    for i in range(len(points)):
        window = _window(points, dates, points[i].obs_date, params.macro_lookback)
        expected = points[max(0, i + 1 - params.macro_lookback) : i + 1]
        assert window == expected
        assert len(window) == min(i + 1, params.macro_lookback)


def test_calendar_scores_match_naive_reference_on_long_series():
    book = _long_book()
    params = SniperParams()
    calendar = GateCalendar(book, params)
    assert len(calendar.obs_dates) == 2000
    for i, obs in enumerate(calendar.obs_dates):
        # _rows 是 _score 的直接输出，必须与朴素参照逐字段一致
        assert calendar._rows[obs] == _ref_score(book, obs, params), obs
        if i > 0:
            # on() 用严格更早的 obs 依据；首个 obs 日按规则返回 None
            prev = calendar.obs_dates[i - 1]
            row = calendar.on(obs)
            ref = _ref_score(book, prev, params)
            assert row is not None
            assert row.effective_date == obs
            assert (row.obs_date, row.score, row.gate) == (ref.obs_date, ref.score, ref.gate)
    assert calendar.on(calendar.obs_dates[0]) is None


def test_calendar_on_weekends_and_stale_days_match_reference():
    book = _long_book(400)
    params = SniperParams()
    calendar = GateCalendar(book, params)
    first, last = calendar.obs_dates[0], calendar.obs_dates[-1]
    day = first - timedelta(days=3)
    while day <= last + timedelta(days=20):
        row = calendar.on(day)
        if day.weekday() >= 5 or row is None or row.score is None:
            day += timedelta(days=1)
            continue
        # 工作日且开门/关门有分数时，obs 依据必须与朴素参照一致
        assert row.obs_date in calendar.obs_dates
        ref = _ref_score(book, row.obs_date, params)
        assert row.score == ref.score
        assert row.gate == ref.gate
        day += timedelta(days=1)
    assert calendar.on(first - timedelta(days=1)) is None