"""sox_channel freq plumbing：query_bars 用 freq、日线护栏 bar_minutes 换算、CLI --freq。

不连接数据库：monkeypatch market_session。10m 护栏行为用合成 12 天 10m 数据验证
（前 10 天平台 100，第 11 天崩到 90，第 12 天护栏锁多）；另用尾盘收回变体证明
bar_minutes 换算错会采错日线 close、翻转护栏结论。60m 金样在 test_sox_channel_golden.py，不动。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

import dataprice.market.repo as repo_module
import dataprice.strategy.sox_channel.backtest as backtest
from dataprice.cli import main as cli_main
from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_channel.backtest import SoxResult, run_sox_channel, run_stored_sox_channel
from dataprice.strategy.sox_channel.channel import (
    NEUTRAL_GUARD,
    channel_series,
    daily_guard_map,
    entry_signal,
    regime_series,
)
from dataprice.strategy.sox_channel.params import evaluated_params
from dataprice.timeutil import UTC

DAY0 = datetime(2026, 6, 1, tzinfo=UTC)
BARS_PER_DAY = 144  # 10m


def _ten_min_candles() -> list[Candle]:
    """12 天 10m：days 0-9 平台 100；day 10 线性崩到 90；day 11 平台 90 + 刺穿/反抽。"""
    candles: list[Candle] = []
    for day in range(12):
        for i in range(BARS_PER_DAY):
            ts = DAY0 + timedelta(days=day, minutes=10 * i)
            if day < 10:
                o, h, l, c = 100.0, 100.3, 99.7, 100.0
            elif day == 10:
                o = 100.0 if i == 0 else candles[-1].close
                c = 100.0 - 10.0 * (i + 1) / BARS_PER_DAY
                h, l = max(o, c) + 0.1, min(o, c) - 0.1
            else:
                o, h, l, c = 90.0, 90.3, 89.7, 90.0
                if i == 40:  # 深刺穿收回 → range 多信号（应被日线护栏拦下）
                    o, h, l, c = 90.0, 90.3, 85.0, 88.5
                elif i == 41:
                    o, h, l, c = 88.5, 90.3, 88.2, 90.0
                elif i == 60:  # 反抽收回 → range 空信号（护栏不锁空）
                    o, h, l, c = 90.0, 95.5, 89.7, 91.5
                elif i == 61:
                    o, h, l, c = 91.5, 91.8, 89.7, 90.0
            candles.append(Candle(ts, o, h, l, c, 1.0))
    return candles


def _frame(candles: list[Candle]) -> pd.DataFrame:
    return pd.DataFrame(
        [(bar.open_ts, bar.open, bar.high, bar.low, bar.close, bar.volume) for bar in candles],
        columns=["exchange_ts", "open", "high", "low", "close", "volume"],
    )


class _FakeRepo:
    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame
        self.calls: list[tuple] = []

    def query_bars(self, symbols, freq, start, end):
        self.calls.append((tuple(symbols), freq, start, end))
        return self._frame

    def query_mark_bars(self, symbol, start, end):
        return pd.DataFrame()

    def query_funding_rates(self, symbol, start, end):
        return pd.DataFrame()


def _install(monkeypatch, repo: _FakeRepo) -> None:
    @contextmanager
    def fake_session(settings=None):
        yield repo

    monkeypatch.setattr(repo_module, "market_session", fake_session)


def test_stored_default_freq_is_60m(monkeypatch):
    candles = [Candle(DAY0 + timedelta(hours=i), 100.0, 100.3, 99.7, 100.0, 1.0) for i in range(200)]
    repo = _FakeRepo(_frame(candles))
    _install(monkeypatch, repo)
    start = DAY0 + timedelta(days=5)
    result = run_stored_sox_channel(symbol="SOXLUSDT-PERP", start=start, end=DAY0 + timedelta(days=8))
    assert repo.calls[0][1] == "60m"
    assert repo.calls[0][2] == start - timedelta(days=60)  # WARMUP_DAYS 不变
    assert result.bars == 200


def test_stored_freq_10m_queries_and_guard_minutes(monkeypatch):
    candles = _ten_min_candles()
    repo = _FakeRepo(_frame(candles))
    _install(monkeypatch, repo)
    seen: dict = {}
    real_guard = backtest.daily_guard_map

    def spy_guard(seq, **kwargs):
        seen.update(kwargs)
        return real_guard(seq, **kwargs)

    monkeypatch.setattr(backtest, "daily_guard_map", spy_guard)
    start = DAY0 + timedelta(days=11)
    end = DAY0 + timedelta(days=12)
    result = run_stored_sox_channel(symbol="SOXLUSDT-PERP", start=start, end=end, freq="10m")
    assert repo.calls[0][1] == "10m"
    assert seen["bar_minutes"] == 10
    # stored 与纯函数 bar_minutes=10 逐笔一致。
    pure = run_sox_channel(candles, evaluated_params(), trade_start=start, bar_minutes=10)
    assert result.trades == pure.trades
    assert str(result.final_equity) == str(pure.final_equity)


def test_stored_invalid_freq_rejected_before_query(monkeypatch):
    repo = _FakeRepo(pd.DataFrame())
    _install(monkeypatch, repo)
    with pytest.raises(ValueError, match="只支持"):
        run_stored_sox_channel(symbol="SOXLUSDT-PERP", start=DAY0, end=DAY0 + timedelta(days=1), freq="15m")
    assert repo.calls == []


def test_daily_guard_10m_blocks_longs_after_crash():
    candles = _ten_min_candles()
    crash_next = (DAY0 + timedelta(days=11)).date()
    guards10 = daily_guard_map(candles, bar_minutes=10)
    assert guards10[crash_next].long_blocked
    assert not guards10[crash_next].short_blocked


def test_guard_bar_minutes_changes_daily_close_sampling():
    """bar_minutes 换算错 → 日线 close 采样错 → 护栏判断翻转。

    变体：day 10 崩到 90 后最后一根 10m（23:50）收回 100。
    bar_minutes=10：日线 close=100 → 中性；bar_minutes=60：只取整点根，
    日线 close=23:00 那根的 ~90.3 → 锁多。同一份数据，两种结论。
    """
    candles = _ten_min_candles()
    idx = 10 * BARS_PER_DAY + 143
    prev = candles[idx - 1].close
    candles[idx] = Candle(candles[idx].open_ts, prev, 100.3, prev - 0.1, 100.0, 1.0)
    crash_next = (DAY0 + timedelta(days=11)).date()
    guards10 = daily_guard_map(candles, bar_minutes=10)
    guards60 = daily_guard_map(candles, bar_minutes=60)
    assert guards10[crash_next] == NEUTRAL_GUARD
    assert guards60[crash_next].long_blocked


def test_stored_10m_guard_blocks_long_but_allows_short(monkeypatch):
    candles = _ten_min_candles()
    start = DAY0 + timedelta(days=11)
    end = DAY0 + timedelta(days=12)
    # 刺穿那根在 neutral 护栏下确实是多信号，且 regime 是 range。
    points = channel_series(candles, length=20)
    regimes = regime_series(points, length=20)
    dip = 11 * BARS_PER_DAY + 40
    assert regimes[dip] == "range"
    assert entry_signal(candles[dip], points[dip], regimes[dip], NEUTRAL_GUARD) == "buy"

    repo = _FakeRepo(_frame(candles))
    _install(monkeypatch, repo)
    result = run_stored_sox_channel(symbol="SOXLUSDT-PERP", start=start, end=end, freq="10m")
    assert result.trades, "护栏不锁空，反抽空单应成交"
    assert all(trade.side == "sell" for trade in result.trades)
    assert not any(
        trade.side == "buy" and trade.entry_ts.astimezone(UTC).date() == start.date()
        for trade in result.trades
    )


def _empty_result() -> SoxResult:
    return SoxResult(
        trades=(),
        bars=3,
        skipped=0,
        first_open=DAY0,
        last_open=DAY0 + timedelta(hours=2),
        first_close=100.0,
        last_close=100.0,
        initial_equity=Decimal("1000"),
        final_equity=Decimal("1000"),
        equity_curve=(Decimal("1000"),),
    )


def test_cli_freq_choice_rejects_15m():
    with pytest.raises(SystemExit) as exc:
        cli_main(["sox-channel-backtest", "--freq", "15m"])
    assert exc.value.code == 2


def test_cli_freq_passed_to_stored(monkeypatch):
    seen: dict = {}

    def fake_stored(**kwargs):
        seen.update(kwargs)
        return _empty_result()

    monkeypatch.setattr(backtest, "run_stored_sox_channel", fake_stored)
    cli_main(["sox-channel-backtest", "--freq", "10m", "--start", "2026-10-01"])
    assert seen["freq"] == "10m"
    assert seen["start"] == datetime(2026, 10, 1, tzinfo=UTC)
    cli_main(["sox-channel-backtest", "--start", "2026-10-01"])
    assert seen["freq"] == "60m"


def test_cli_perp_backfill_parses_window(monkeypatch):
    import dataprice.feed.perp_history as perp_history

    seen: dict = {}

    def fake_backfill(symbol, **kwargs):
        seen["symbol"] = symbol
        seen.update(kwargs)
        return perp_history.PerpBackfillResult(
            symbol=f"{symbol}-PERP",
            bars_5m=4,
            bars_10m=2,
            first_open=DAY0,
            last_open=DAY0 + timedelta(minutes=15),
        )

    monkeypatch.setattr(perp_history, "backfill_perp", fake_backfill)
    cli_main(["perp-backfill", "--symbol", "SOXLUSDT", "--start", "2026-05-15"])
    assert seen["symbol"] == "SOXLUSDT"
    assert seen["start"] == datetime(2026, 5, 15, tzinfo=UTC)
    assert seen["end"] is None and seen["interval"] == "5m"
    cli_main(
        ["perp-backfill", "--symbol", "SOXSUSDT", "--start", "2026-07-16", "--end", "2026-12-01"]
    )
    assert seen["end"] == datetime(2026, 12, 1, tzinfo=UTC)


def test_cli_perp_backfill_bad_interval_exits(monkeypatch):
    import dataprice.feed.perp_history as perp_history

    def fake_backfill(symbol, **kwargs):
        raise ValueError("目前只下载 5m。10m 由两根 5m 合成，不单独下")

    monkeypatch.setattr(perp_history, "backfill_perp", fake_backfill)
    with pytest.raises(SystemExit) as exc:
        cli_main(["perp-backfill", "--symbol", "SOXLUSDT", "--start", "2026-05-15", "--interval", "10m"])
    assert exc.value.code == 2
