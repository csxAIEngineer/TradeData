"""Binance REST 实时 K 线：只收已完成根、周期映射、坏行跳过。不访问网络。"""

from datetime import datetime

import pytest

from dataprice.feed.binance_rest import fetch_completed_klines
from dataprice.timeutil import UTC

NOW = datetime(2026, 12, 3, 10, 30, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


def _row(open_ms: int, close_ms: int, close: str = "105") -> list:
    return [open_ms, "100", "110", "90", close, "1.5", close_ms, "150", 10, "0", "0", "0"]


def test_only_completed_bars_and_60m_mapping():
    seen: list[str] = []

    def get_json(url: str):
        seen.append(url)
        return [
            _row(NOW_MS - 5_400_000, NOW_MS - 1_800_000),  # 09:00→10:00 已完成
            _row(NOW_MS - 1_800_000, NOW_MS + 1_800_000),  # 10:00→11:00 未完成
        ]

    bars = fetch_completed_klines("SOXLBUSDT", get_json=get_json, now=NOW)
    assert len(bars) == 1
    assert bars[0].freq == "60m"
    assert bars[0].symbol == "SOXLBUSDT"
    assert bars[0].exchange_ts == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert bars[0].amount == pytest.approx(150)
    assert "symbol=SOXLBUSDT" in seen[0] and "interval=1h" in seen[0]


def test_bad_rows_are_skipped():
    rows = [
        "not-a-row",
        [1, 2, 3],
        [NOW_MS - 5_400_000, "100", "110", "90", "105", "1.5", "bad-close", "150"],
        _row(NOW_MS - 5_400_000, NOW_MS - 1_800_000),
    ]
    bars = fetch_completed_klines("SOXLBUSDT", get_json=lambda _url: rows, now=NOW)
    assert len(bars) == 1


def test_empty_and_validation():
    assert fetch_completed_klines("SOXLBUSDT", get_json=lambda _url: [], now=NOW) == []
    with pytest.raises(ValueError, match="只支持"):
        fetch_completed_klines("SOXLBUSDT", interval="15m", now=NOW)
    with pytest.raises(ValueError, match="limit"):
        fetch_completed_klines("SOXLBUSDT", limit=0, now=NOW)
    with pytest.raises(ValueError, match="不是数组"):
        fetch_completed_klines("SOXLBUSDT", get_json=lambda _url: {"code": -1}, now=NOW)
