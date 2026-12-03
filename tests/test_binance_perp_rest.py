"""Binance USD-M 合约 REST 历史：fapi URL、startTime/endTime 分页、只收已完成根。不访问网络。"""

from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from dataprice.feed.binance_rest import BINANCE_FAPI_KLINES, fetch_perp_klines
from dataprice.timeutil import UTC

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
START = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
STEP = 300_000  # 5m


def _row(open_ms: int, close: str = "105") -> list:
    return [open_ms, "100", "110", "90", close, "1.5", open_ms + STEP - 1, "150", 10, "0", "0", "0"]


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _paged_fetch(seen: list[str]):
    """按 URL 的 startTime/endTime/limit 生成连续 5m 行，模拟真实分页。"""

    def get_json(url: str):
        seen.append(url)
        query = parse_qs(urlsplit(url).query)
        cursor = int(query["startTime"][0])
        end = int(query["endTime"][0])
        limit = int(query["limit"][0])
        rows = []
        while cursor < end and len(rows) < limit:
            rows.append(_row(cursor))
            cursor += STEP
        return rows

    return get_json


def test_fapi_url_and_pagination():
    seen: list[str] = []
    end = START.replace(minute=25)  # 5 根，limit=2 → 3 页
    bars = fetch_perp_klines(
        "SOXLUSDT", start=START, end=end, limit=2, now=NOW, get_json=_paged_fetch(seen), sleep_s=0
    )
    assert len(bars) == 5
    assert [bar.exchange_ts.minute for bar in bars] == [0, 5, 10, 15, 20]
    assert all(bar.freq == "5m" and bar.symbol == "SOXLUSDT" for bar in bars)
    assert len(seen) == 3
    for url in seen:
        assert url.startswith(BINANCE_FAPI_KLINES)
        assert "fapi.binance.com" in url and "symbol=SOXLUSDT" in url and "interval=5m" in url
    starts = [int(parse_qs(urlsplit(url).query)["startTime"][0]) for url in seen]
    assert starts == [_ms(START), _ms(START) + 2 * STEP, _ms(START) + 4 * STEP]
    assert all(int(parse_qs(urlsplit(url).query)["endTime"][0]) == _ms(end) for url in seen)
    assert all(int(parse_qs(urlsplit(url).query)["limit"][0]) == 2 for url in seen)


def test_only_completed_bars_collected():
    now = datetime(2026, 12, 3, 10, 32, tzinfo=UTC)  # 10:30 那根未走完
    start = datetime(2026, 12, 3, 10, 20, tzinfo=UTC)
    rows = [_row(_ms(start)), _row(_ms(start) + STEP), _row(_ms(start) + 2 * STEP)]
    bars = fetch_perp_klines(
        "SOXLUSDT", start=start, end=now, now=now, get_json=lambda _url: rows, sleep_s=0
    )
    assert [bar.exchange_ts.minute for bar in bars] == [20, 25]


def test_end_clamped_to_now():
    seen: list[str] = []
    end = NOW.replace(hour=23)  # 超过 now 的部分截断到 now
    bars = fetch_perp_klines(
        "SOXLUSDT", start=START, end=end, now=NOW, get_json=_paged_fetch(seen), sleep_s=0
    )
    assert bars and bars[-1].exchange_ts < NOW
    assert all(int(parse_qs(urlsplit(url).query)["endTime"][0]) == _ms(NOW) for url in seen)


def test_unsorted_and_duplicate_rows_deduped():
    base = _ms(START)
    rows = [_row(base + 2 * STEP), _row(base), _row(base + STEP), _row(base + STEP)]
    bars = fetch_perp_klines(
        "SOXLUSDT",
        start=START,
        end=START.replace(minute=15),
        now=NOW,
        get_json=lambda _url: rows,
        sleep_s=0,
    )
    assert [bar.exchange_ts.minute for bar in bars] == [0, 5, 10]


def test_bad_rows_skipped_and_empty_batch_stops():
    base = _ms(START)
    rows = ["not-a-row", [1, 2, 3], [base, "100", "110", "90", "105", "1.5", "bad", "150"], _row(base)]
    bars = fetch_perp_klines(
        "SOXLUSDT",
        start=START,
        end=START.replace(minute=5),
        now=NOW,
        get_json=lambda _url: rows,
        sleep_s=0,
    )
    assert len(bars) == 1
    assert fetch_perp_klines(
        "SOXLUSDT", start=START, end=NOW, now=NOW, get_json=lambda _url: [], sleep_s=0
    ) == []


def test_hour_interval_maps_to_60m():
    seen: list[str] = []
    hour = 3_600_000
    start = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    end = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    def get_json(url: str):
        seen.append(url)
        query = parse_qs(urlsplit(url).query)
        cursor = int(query["startTime"][0])
        rows = []
        while cursor < int(query["endTime"][0]) and len(rows) < int(query["limit"][0]):
            rows.append([cursor, "100", "110", "90", "105", "1.5", cursor + hour - 1, "150"])
            cursor += hour
        return rows

    bars = fetch_perp_klines(
        "SOXLUSDT", interval="1h", start=start, end=end, now=NOW, get_json=get_json, sleep_s=0
    )
    assert len(bars) == 2 and all(bar.freq == "60m" for bar in bars)
    assert "interval=1h" in seen[0]


def test_validation():
    with pytest.raises(ValueError, match="只支持"):
        fetch_perp_klines("SOXLUSDT", interval="10m", start=START, end=NOW, now=NOW)
    with pytest.raises(ValueError, match="limit"):
        fetch_perp_klines("SOXLUSDT", start=START, end=NOW, now=NOW, limit=0)
    with pytest.raises(ValueError, match="limit"):
        fetch_perp_klines("SOXLUSDT", start=START, end=NOW, now=NOW, limit=1501)
    with pytest.raises(ValueError, match="start 必须早于 end"):
        fetch_perp_klines("SOXLUSDT", start=NOW, end=START, now=NOW)
    with pytest.raises(ValueError, match="不是数组"):
        fetch_perp_klines(
            "SOXLUSDT", start=START, end=NOW, now=NOW, get_json=lambda _url: {"code": -1}
        )
