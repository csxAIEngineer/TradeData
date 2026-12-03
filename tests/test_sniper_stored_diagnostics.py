"""F13/F4：load_stored_sniper_view 的诊断 WARNING。monkeypatch 掉库会话，不连接数据库。"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

import dataprice.market.repo as repo_module
import dataprice.strategy.sniper.backtest as backtest
from dataprice.strategy.sniper.macro_gate import MacroBook, MacroPoint
from dataprice.strategy.sniper.params import MACRO_FACTORS
from dataprice.strategy.sniper.store import factor_frame, materialize_book
from dataprice.timeutil import UTC

START = datetime(2026, 1, 6, tzinfo=UTC)
END = datetime(2026, 1, 8, tzinfo=UTC)


def _weekdays_ending(last: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = last
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _book(last: date, count: int, factors=MACRO_FACTORS) -> MacroBook:
    series = {}
    for name in MACRO_FACTORS:
        if name in factors:
            series[name] = tuple(
                MacroPoint(day, 100.0 + i * 0.1) for i, day in enumerate(_weekdays_ending(last, count))
            )
        else:
            series[name] = ()
    return MacroBook(**series)


def _macro_frame(book: MacroBook) -> pd.DataFrame:
    rows = [
        (name, point.obs_date, point.close)
        for name in MACRO_FACTORS
        for point in getattr(book, name)
    ]
    return pd.DataFrame(rows, columns=["series_id", "obs_date", "close"])


def _bars_frame() -> pd.DataFrame:
    start = datetime(2026, 1, 6, tzinfo=UTC)
    rows = []
    for i in range(48):
        ts = start + timedelta(hours=i)
        rows.append((ts, 100.0, 102.0, 98.0, 100.0, 1.0))
    return pd.DataFrame(rows, columns=["exchange_ts", "open", "high", "low", "close", "volume"])


class _FakeRepo:
    def __init__(self, macro: pd.DataFrame, gates: pd.DataFrame):
        self._macro = macro
        self._gates = gates

    def query_bars(self, symbols, freq, start, end):
        return _bars_frame()

    def query_macro_daily(self, start, end):
        return self._macro

    def query_factor_macro_gate(self, version, start, end):
        return self._gates


@pytest.fixture()
def captured(monkeypatch):
    """替换库会话并记录送入 sniper_intraday_view 的取门路径。"""
    holder: dict = {}

    def install(macro: pd.DataFrame, gates: pd.DataFrame):
        repo = _FakeRepo(macro, gates)

        @contextmanager
        def fake_session(settings=None):
            yield repo

        monkeypatch.setattr(repo_module, "market_session", fake_session)
        real = backtest.sniper_intraday_view

        def spy(candles, params, **kwargs):
            holder.update(kwargs)
            return real(candles, params, **kwargs)

        monkeypatch.setattr(backtest, "sniper_intraday_view", spy)
        return holder

    holder["install"] = install
    return holder


def _load():
    return backtest.load_stored_sniper_view(symbol="BTC-USDT", start=START, end=END)


def test_partial_book_warns_and_keeps_raw_book_priority(captured, caplog):
    book = _book(date(2026, 1, 5), 70, factors=("dxy",))
    holder = captured["install"](_macro_frame(book), pd.DataFrame())
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.backtest"):
        _load()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("四因子不齐" in m and "tips_10y" in m and "hy_oas" in m and "vix" in m for m in warnings)
    # 优先规则不变：book 非空仍走原始书现算
    assert holder["macro"] is not None
    assert holder["gates"] is None


def test_short_book_warns_on_insufficient_points(captured, caplog):
    book = _book(date(2026, 1, 5), 10)
    holder = captured["install"](_macro_frame(book), pd.DataFrame())
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.backtest"):
        _load()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("点数不足" in m and all(name in m for name in MACRO_FACTORS) for m in warnings)
    assert holder["macro"] is not None


def test_stale_book_tail_warns(captured, caplog):
    book = _book(date(2025, 12, 1), 70)
    captured["install"](_macro_frame(book), pd.DataFrame())
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.backtest"):
        _load()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("陈旧关门" in m and "2025-12-01" in m for m in warnings)


def test_healthy_book_has_no_warning(captured, caplog):
    book = _book(date(2026, 1, 7), 70)
    captured["install"](_macro_frame(book), pd.DataFrame())
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.backtest"):
        _load()
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_stored_gate_tail_gap_warns(captured, caplog):
    book = _book(date(2026, 1, 2), 70)
    gates = factor_frame(materialize_book(book))
    holder = captured["install"](pd.DataFrame(), gates)
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.backtest"):
        _load()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("stored 门只覆盖到" in m and "2026-01-07" in m and "macro_max_stale_days" in m for m in warnings)
    # 优先规则不变：空书走 stored 门
    assert holder["macro"] is None
    assert holder["gates"] is not None


def test_stored_gate_covering_tail_has_no_warning(captured, caplog):
    book = _book(date(2026, 1, 7), 70)
    gates = factor_frame(materialize_book(book))
    captured["install"](pd.DataFrame(), gates)
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.backtest"):
        _load()
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]