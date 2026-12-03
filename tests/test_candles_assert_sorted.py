"""F33：assert_sorted 逐对比较，行为与旧 zip 切片写法一致。不连接数据库。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from dataprice.strategy.candles import Candle, assert_sorted
from dataprice.timeutil import UTC


def _bar(offset: int) -> Candle:
    ts = datetime(2026, 1, 5, tzinfo=UTC) + timedelta(minutes=offset)
    return Candle(ts, 100.0, 102.0, 98.0, 100.0, 1.0)


def test_sorted_list_and_tuple_pass():
    bars = [_bar(i * 30) for i in range(1000)]
    assert_sorted(bars)
    assert_sorted(tuple(bars))


def test_empty_and_single_pass():
    assert_sorted([])
    assert_sorted(())
    assert_sorted([_bar(0)])


def test_equal_timestamps_raise():
    with pytest.raises(ValueError, match="严格升序"):
        assert_sorted([_bar(0), _bar(0)])


def test_descending_raises():
    with pytest.raises(ValueError, match="严格升序"):
        assert_sorted([_bar(30), _bar(0)])


def test_disorder_anywhere_raises():
    bars = [_bar(i * 30) for i in range(100)]
    bars[57], bars[58] = bars[58], bars[57]
    with pytest.raises(ValueError, match="严格升序"):
        assert_sorted(bars)