"""任意 Binance 现货标的回补：60m 映射 vision 1h、上市前缺月跳过、5m 合成 10m。不访问网络。"""

import io
import zipfile
from datetime import datetime

import pytest

from dataprice.feed.binance_spot import backfill_binance_spot, fetch_symbol_bars
from dataprice.timeutil import UTC

START = datetime(2025, 1, 1, tzinfo=UTC)
END = datetime(2025, 2, 1, tzinfo=UTC)
RECEIVED = datetime(2026, 12, 3, tzinfo=UTC)
MS_OPEN = 1_735_689_600_000


class _Repo:
    def __init__(self) -> None:
        self.rows: list = []

    def insert_bars(self, batch) -> int:
        self.rows.extend(batch)
        return len(batch)


def test_60m_uses_vision_1h_url_but_stores_60m():
    blob = _zip(f"{MS_OPEN},100,110,90,105,1.5,0,150,10,0.4,40,0\n")
    seen: list[str] = []

    def get_bytes(url: str) -> bytes | None:
        seen.append(url)
        if url.endswith(".CHECKSUM"):
            return None
        return blob

    bars, skipped = fetch_symbol_bars(
        symbol="SOXLBUSDT",
        freq="60m",
        start=START,
        end=END,
        get_bytes=get_bytes,
        sleep_s=0,
        received_at=RECEIVED,
    )
    assert skipped == ()
    assert len(bars) == 1
    assert bars[0].freq == "60m"
    assert bars[0].symbol == "SOXLBUSDT"
    assert bars[0].exchange_ts == START
    assert seen[0] == (
        "https://data.binance.vision/data/spot/monthly/klines/SOXLBUSDT/1h/SOXLBUSDT-1h-2025-01.zip"
    )


def test_pre_listing_month_is_skipped_not_fatal():
    blob = _zip(f"{MS_OPEN},100,110,90,105,1.5,0,150,10,0.4,40,0\n")

    def get_bytes(url: str) -> bytes | None:
        if url.endswith(".CHECKSUM"):
            return None
        if "2025-02" in url:
            return None
        return blob

    bars, skipped = fetch_symbol_bars(
        symbol="SOXLBUSDT",
        freq="60m",
        start=START,
        end=datetime(2025, 3, 1, tzinfo=UTC),
        get_bytes=get_bytes,
        sleep_s=0,
        received_at=RECEIVED,
    )
    assert skipped == ("SOXLBUSDT-1h-2025-02.zip",)
    assert len(bars) == 1


def test_bad_checksum_is_not_stored():
    blob = _zip(f"{MS_OPEN},100,110,90,105,1.5,0,150,10,0.4,40,0\n")

    def bad_checksum(url: str) -> bytes | None:
        if url.endswith(".CHECKSUM"):
            return b"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef  x\n"
        return blob

    with pytest.raises(ValueError, match="校验和不匹配"):
        fetch_symbol_bars(
            symbol="SOXLBUSDT",
            freq="60m",
            start=START,
            end=END,
            get_bytes=bad_checksum,
            sleep_s=0,
            received_at=RECEIVED,
        )


def test_backfill_refuses_btcusdt_and_non_binance_names():
    with pytest.raises(ValueError, match="binance-backfill"):
        backfill_binance_spot(symbol="BTCUSDT", get_bytes=lambda _url: None, sleep_s=0)
    with pytest.raises(ValueError, match="大写字母数字"):
        backfill_binance_spot(symbol="BTC-USDT", get_bytes=lambda _url: None, sleep_s=0)
    with pytest.raises(ValueError, match="只支持"):
        backfill_binance_spot(symbol="SOXLBUSDT", freqs=("15m",), get_bytes=lambda _url: None, sleep_s=0)


def test_5m_backfill_also_writes_paired_10m():
    rows = (
        f"{MS_OPEN},100,110,90,105,1,0,10,1,0,0,0\n"
        f"{MS_OPEN + 300_000},105,112,95,108,2,0,20,1,0,0,0\n"
        f"{MS_OPEN + 600_000},108,111,99,101,1,0,10,1,0,0,0\n"
    )
    blob = _zip(rows)
    repo = _Repo()

    def get_bytes(url: str) -> bytes | None:
        if url.endswith(".CHECKSUM"):
            return None
        return blob

    result = backfill_binance_spot(
        symbol="SOXLBUSDT",
        freqs=("1h", "5m"),
        months=1,
        now=datetime(2025, 1, 31, tzinfo=UTC),
        repo=repo,
        get_bytes=get_bytes,
        sleep_s=0,
    )
    assert result.written == {"60m": 3, "5m": 3, "10m": 1}
    tens = [row for row in repo.rows if row.freq == "10m"]
    assert len(tens) == 1
    assert tens[0].exchange_ts == START
    assert tens[0].close == pytest.approx(108)
    assert tens[0].volume == pytest.approx(3)
    assert result.first_open == START
    assert result.last_open is not None


def test_empty_download_raises():
    with pytest.raises(RuntimeError, match="没有取到"):
        backfill_binance_spot(
            symbol="SOXLBUSDT",
            months=1,
            now=END,
            get_bytes=lambda _url: None,
            sleep_s=0,
        )


def _zip(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SOXLBUSDT-1h-2025-01.csv", text)
    return buffer.getvalue()
