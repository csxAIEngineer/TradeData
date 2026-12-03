"""vision 共享下载层：月文件缺失回退日文件、跳过名单、校验和。不访问网络。"""

import io
import zipfile
from datetime import datetime

import pytest

from dataprice.feed.binance_klines import BINANCE_SPOT
from dataprice.feed.vision import fetch_archives
from dataprice.timeutil import UTC

NOV = datetime(2026, 11, 1, tzinfo=UTC)
DEC = datetime(2026, 12, 1, tzinfo=UTC)


def test_missing_month_falls_back_to_daily_files():
    seen: list[str] = []

    def get_bytes(url: str) -> bytes | None:
        seen.append(url)
        if url.endswith(".CHECKSUM"):
            return None
        if "/monthly/" in url:
            return None
        return _blob()

    blobs, skipped = fetch_archives(
        "SOXLBUSDT", "1h", NOV, DEC, root=BINANCE_SPOT, get_bytes=get_bytes, sleep_s=0
    )
    assert skipped == ()
    assert len(blobs) == 30
    assert all("/daily/" in url for url, _ in blobs)
    assert any(url.endswith("SOXLBUSDT-1h-2026-11.zip") for url in seen)


def test_month_with_no_daily_files_reports_only_the_month():
    blobs, skipped = fetch_archives(
        "SOXLBUSDT", "1h", NOV, DEC, root=BINANCE_SPOT, get_bytes=lambda _url: None, sleep_s=0
    )
    assert blobs == []
    assert skipped == ("SOXLBUSDT-1h-2026-11.zip",)


def test_partial_daily_coverage_lists_only_missing_days():
    def get_bytes(url: str) -> bytes | None:
        if url.endswith(".CHECKSUM"):
            return None
        if "/monthly/" in url or url.endswith("2026-11-15.zip"):
            return None
        return _blob()

    blobs, skipped = fetch_archives(
        "SOXLBUSDT", "1h", NOV, DEC, root=BINANCE_SPOT, get_bytes=get_bytes, sleep_s=0
    )
    assert len(blobs) == 29
    assert skipped == ("SOXLBUSDT-1h-2026-11-15.zip",)


def test_fallback_days_are_clipped_to_the_window():
    seen: list[str] = []

    def get_bytes(url: str) -> bytes | None:
        seen.append(url)
        return None

    fetch_archives(
        "SOXLBUSDT",
        "1h",
        datetime(2026, 11, 10, tzinfo=UTC),
        DEC,
        root=BINANCE_SPOT,
        get_bytes=get_bytes,
        sleep_s=0,
    )
    daily = [url for url in seen if "/daily/" in url]
    assert daily[0].endswith("2026-11-10.zip")
    assert not any("2026-11-09" in url for url in daily)
    assert len(daily) == 21


def test_bad_checksum_in_fallback_is_fatal():
    def get_bytes(url: str) -> bytes | None:
        if url.endswith(".CHECKSUM"):
            return b"0" * 64
        if "/monthly/" in url:
            return None
        return _blob()

    with pytest.raises(ValueError, match="校验和不匹配"):
        fetch_archives(
            "SOXLBUSDT", "1h", NOV, DEC, root=BINANCE_SPOT, get_bytes=get_bytes, sleep_s=0
        )


def _blob() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("klines.csv", "1793516400000,1,2,1,1.5,10,0,15,1,0,0,0\n")
    return buffer.getvalue()
