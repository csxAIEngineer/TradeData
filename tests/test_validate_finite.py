"""bar/tick 的 NaN/Inf 拒绝。不连接 ClickHouse。"""

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from dataprice.contracts import Bar, Tick
from dataprice.market.validate import validate_bar, validate_tick

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
NAN = float("nan")
INF = float("inf")


def _bar(**overrides) -> Bar:
    base = Bar(
        symbol="BTC-USDT",
        freq="30m",
        exchange_ts=NOW,
        local_recv_ts=NOW,
        open=10.0,
        high=11.0,
        low=9.0,
        close=10.5,
        volume=1.5,
        amount=16.2,
    )
    return replace(base, **overrides)


def _tick(**overrides) -> Tick:
    base = Tick(
        symbol="BTC-USDT",
        trade_id="t1",
        exchange_ts=NOW,
        local_recv_ts=NOW,
        price=10.0,
        volume=1.5,
        side="buy",
    )
    return replace(base, **overrides)


def test_valid_bar_and_tick_still_pass():
    bar = _bar()
    tick = _tick()
    assert validate_bar(bar) is bar
    assert validate_tick(tick) is tick


@pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume", "amount"])
@pytest.mark.parametrize("bad", [NAN, INF, -INF], ids=["nan", "inf", "-inf"])
def test_bar_rejects_non_finite(field, bad):
    with pytest.raises(ValueError, match="有限"):
        validate_bar(_bar(**{field: bad}))


@pytest.mark.parametrize("field", ["price", "volume"])
@pytest.mark.parametrize("bad", [NAN, INF, -INF], ids=["nan", "inf", "-inf"])
def test_tick_rejects_non_finite(field, bad):
    with pytest.raises(ValueError, match="有限"):
        validate_tick(_tick(**{field: bad}))


def test_bar_range_checks_still_apply():
    with pytest.raises(ValueError, match="high 小于 low"):
        validate_bar(_bar(high=8.0))
    with pytest.raises(ValueError, match="不能为负"):
        validate_bar(_bar(volume=-1.0))


def test_tick_price_volume_checks_still_apply():
    with pytest.raises(ValueError, match="不合法"):
        validate_tick(_tick(price=0.0))
    with pytest.raises(ValueError, match="不合法"):
        validate_tick(_tick(volume=-1.0))