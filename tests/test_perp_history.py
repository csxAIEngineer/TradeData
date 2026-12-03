"""合约 5m 回补 + 10m 合成入库：-PERP 后缀、配对、缺半不生成、幂等。不访问网络/数据库。"""

from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from dataprice.contracts import Bar
from dataprice.feed.perp_history import PerpBackfillResult, backfill_perp
from dataprice.timeutil import UTC

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
START = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)
STEP = 300_000


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _row(open_ms: int, open_: str = "100", high: str = "110", low: str = "90", close: str = "105") -> list:
    return [open_ms, open_, high, low, close, "1.5", open_ms + STEP - 1, "150", 10, "0", "0", "0"]


def _fetch(minutes: list[int], seen: list[str] | None = None):
    """只在给定分钟偏移生成 5m 行（模拟缺根）。"""
    rows = [_row(_ms(START) + m * 60_000) for m in minutes]

    def get_json(url: str):
        if seen is not None:
            seen.append(url)
        query = parse_qs(urlsplit(url).query)
        cursor = int(query["startTime"][0])
        end = int(query["endTime"][0])
        return [row for row in rows if cursor <= row[0] < end]

    return get_json


class _FakeRepo:
    def __init__(self) -> None:
        self.batches: list[list[Bar]] = []

    def insert_bars(self, bars) -> int:
        self.batches.append(list(bars))
        return len(bars)


def test_5m_stored_and_10m_synthesized_with_perp_suffix():
    seen: list[str] = []
    repo = _FakeRepo()
    result = backfill_perp(
        "SOXLUSDT",
        start=START,
        end=START.replace(minute=30),
        now=NOW,
        repo=repo,
        get_json=_fetch([0, 5, 10, 15, 20, 25], seen),
        sleep_s=0,
    )
    assert isinstance(result, PerpBackfillResult)
    assert result.symbol == "SOXLUSDT-PERP"
    assert result.bars_5m == 6 and result.bars_10m == 3
    assert result.first_open == START and result.last_open == START.replace(minute=25)
    # API URL 用原名，入库加 -PERP。
    assert all("symbol=SOXLUSDT&" in url and "-PERP" not in url for url in seen)
    fives, tens = repo.batches
    assert [bar.freq for bar in fives] == ["5m"] * 6
    assert [bar.freq for bar in tens] == ["10m"] * 3
    assert all(bar.symbol == "SOXLUSDT-PERP" for bar in fives + tens)
    assert [bar.exchange_ts.minute for bar in tens] == [0, 10, 20]
    first = tens[0]
    assert first.open == fives[0].open and first.close == fives[1].close
    assert first.high == max(fives[0].high, fives[1].high)
    assert first.low == min(fives[0].low, fives[1].low)
    assert first.volume == pytest.approx(fives[0].volume + fives[1].volume)
    assert first.amount == pytest.approx(fives[0].amount + fives[1].amount)


def test_missing_half_not_synthesized():
    repo = _FakeRepo()
    result = backfill_perp(
        "SOXLUSDT",
        start=START,
        end=START.replace(minute=30),
        now=NOW,
        repo=repo,
        get_json=_fetch([0, 5, 10, 20, 25]),  # 缺 00:15 → 00:10 那根 10m 不生成
        sleep_s=0,
    )
    assert result.bars_5m == 5 and result.bars_10m == 2
    tens = repo.batches[1]
    assert [bar.exchange_ts.minute for bar in tens] == [0, 20]


def test_accepts_perp_suffix_input():
    seen: list[str] = []
    repo = _FakeRepo()
    result = backfill_perp(
        "SOXLUSDT-PERP",
        start=START,
        end=START.replace(minute=10),
        now=NOW,
        repo=repo,
        get_json=_fetch([0, 5], seen),
        sleep_s=0,
    )
    assert result.symbol == "SOXLUSDT-PERP"
    assert all("symbol=SOXLUSDT&" in url for url in seen)


def test_rerun_is_deterministic_idempotent_rows():
    repo = _FakeRepo()
    kwargs = dict(
        start=START, end=START.replace(minute=20), now=NOW, repo=repo, get_json=_fetch([0, 5, 10, 15]), sleep_s=0
    )
    first = backfill_perp("SOXLUSDT", **kwargs)
    second = backfill_perp("SOXLUSDT", **kwargs)
    assert first == second
    assert repo.batches[0] == repo.batches[2] and repo.batches[1] == repo.batches[3]


def test_end_defaults_to_now():
    seen: list[str] = []
    repo = _FakeRepo()
    backfill_perp(
        "SOXLUSDT", start=START, now=NOW, repo=repo, get_json=_fetch([0, 5], seen), sleep_s=0
    )
    assert all(int(parse_qs(urlsplit(url).query)["endTime"][0]) == _ms(NOW) for url in seen)


def test_validation_and_empty():
    repo = _FakeRepo()
    with pytest.raises(ValueError, match="只下载 5m"):
        backfill_perp("SOXLUSDT", interval="10m", start=START, now=NOW, repo=repo)
    with pytest.raises(ValueError, match="大写字母数字"):
        backfill_perp("soxlusdt", start=START, now=NOW, repo=repo)
    with pytest.raises(ValueError, match="start 必须早于 end"):
        backfill_perp("SOXLUSDT", start=NOW, end=START, now=NOW, repo=repo)
    with pytest.raises(RuntimeError, match="没有取到"):
        backfill_perp(
            "SOXLUSDT", start=START, now=NOW, repo=repo, get_json=lambda _url: [], sleep_s=0
        )
    assert repo.batches == []
