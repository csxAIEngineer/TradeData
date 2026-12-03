"""freqtrade feather 迁移：命名映射、坏行跳过、三类文件分流。不连 ClickHouse。"""

from datetime import datetime

import pandas as pd
import pytest

from dataprice.feed.ft_import import bars_from_frame, import_ft_data, parse_ft_file, perp_symbol
from dataprice.timeutil import UTC

RECEIVED = datetime(2026, 12, 3, tzinfo=UTC)


def test_perp_symbol_mapping():
    assert perp_symbol("BTC_USDT_USDT") == "BTCUSDT-PERP"
    assert perp_symbol("SOXL_USDT_USDT") == "SOXLUSDT-PERP"
    assert perp_symbol("XAU_USDT_USDT") == "XAUUSDT-PERP"
    with pytest.raises(ValueError):
        perp_symbol("BTCUSDT")


def test_parse_ft_file(tmp_path):
    fut = parse_ft_file(tmp_path / "BTC_USDT_USDT-1h-futures.feather")
    assert fut.symbol == "BTCUSDT-PERP" and fut.freq == "60m" and fut.kind == "futures"
    mark = parse_ft_file(tmp_path / "SOXL_USDT_USDT-1h-mark.feather")
    assert mark.kind == "mark" and mark.freq == "60m"
    funding = parse_ft_file(tmp_path / "SOXL_USDT_USDT-1h-funding_rate.feather")
    assert funding.kind == "funding_rate"
    assert parse_ft_file(tmp_path / "BTC_USDT_USDT-1h-futures.csv") is None
    assert parse_ft_file(tmp_path / "leverage_tiers_USDT.json") is None
    four_h = parse_ft_file(tmp_path / "BTC_USDT_USDT-4h-futures.feather")
    assert four_h.freq == "4h"


def test_bars_from_frame_skips_bad_rows():
    frame = pd.DataFrame(
        {
            "date": [datetime(2026, 5, 15, 14, tzinfo=UTC), datetime(2026, 5, 15, 15, tzinfo=UTC)],
            "open": [100.0, 100.0],
            "high": [110.0, 90.0],  # 第二行 high < open，坏行
            "low": [90.0, 80.0],
            "close": [105.0, 85.0],
            "volume": [1.0, 1.0],
        }
    )
    bars, skipped = bars_from_frame(frame, symbol="SOXLUSDT-PERP", freq="60m", received_at=RECEIVED)
    assert len(bars) == 1 and skipped == 1
    assert bars[0].symbol == "SOXLUSDT-PERP"
    assert bars[0].freq == "60m"
    assert bars[0].exchange_ts == datetime(2026, 5, 15, 14, tzinfo=UTC)


class _Repo:
    def __init__(self):
        self.bars = []
        self.mark = []
        self.funding = []

    def insert_bars(self, batch):
        self.bars.extend(batch)
        return len(batch)

    def insert_mark_bars(self, frame):
        self.mark.append(frame)
        return len(frame)

    def insert_funding_rates(self, frame):
        self.funding.append(frame)
        return len(frame)


def test_import_routes_three_kinds(tmp_path):
    ohlc = pd.DataFrame(
        {
            "date": [datetime(2026, 5, 15, 14, tzinfo=UTC)],
            "open": [100.0],
            "high": [110.0],
            "low": [90.0],
            "close": [105.0],
            "volume": [1.0],
        }
    )
    ohlc.to_feather(tmp_path / "SOXL_USDT_USDT-1h-futures.feather")
    ohlc.to_feather(tmp_path / "SOXL_USDT_USDT-1h-mark.feather")
    pd.DataFrame(
        {"date": [datetime(2026, 5, 15, tzinfo=UTC)], "funding_rate": [0.0001]}
    ).to_feather(tmp_path / "SOXL_USDT_USDT-1h-funding_rate.feather")

    repo = _Repo()
    counts = import_ft_data(tmp_path, repo=repo, now=RECEIVED)
    assert counts["bars"] == 1 and counts["mark"] == 1 and counts["funding"] == 1
    assert repo.bars[0].symbol == "SOXLUSDT-PERP"
    assert repo.mark[0]["symbol"].iloc[0] == "SOXLUSDT-PERP"
    assert repo.funding[0]["funding_rate"].iloc[0] == pytest.approx(0.0001)


def test_import_empty_dir_raises(tmp_path):
    with pytest.raises(RuntimeError, match="没有可迁移"):
        import_ft_data(tmp_path, repo=_Repo())
    with pytest.raises(FileNotFoundError):
        import_ft_data(tmp_path / "missing", repo=_Repo())
