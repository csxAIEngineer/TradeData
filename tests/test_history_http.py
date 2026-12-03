"""default_get_json 的 HTTP 错误分类与毫秒边界。注入假 urlopen，不访问网络。"""

import inspect
import json
import urllib.error
from datetime import datetime, timezone
from email.message import Message
from types import SimpleNamespace
from urllib.parse import urlparse

import pandas as pd
import pytest

from dataprice.feed import history
from dataprice.feed.history import backfill, default_get_json, fetch_okx_bars
from dataprice.timeutil import to_ns

URL = "https://okx.test/api/v5/market/candles?instId=BTC-USDT"
UTC = timezone.utc


class _Response:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(URL, code, "err", headers, None)


@pytest.fixture
def http(monkeypatch):
    calls: list[str] = []
    sleeps: list[float] = []
    monkeypatch.setattr(history.time, "sleep", lambda s: sleeps.append(s))

    def install(script: list) -> None:
        def fake_urlopen(request, timeout=None):
            calls.append(request.full_url)
            step = script[len(calls) - 1]
            if isinstance(step, Exception):
                raise step
            return _Response(step)

        monkeypatch.setattr(history.urllib.request, "urlopen", fake_urlopen)

    return SimpleNamespace(install=install, calls=calls, sleeps=sleeps)


def test_404_raises_immediately_without_retry(http):
    http.install([_http_error(404)])
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        default_get_json(URL)
    assert excinfo.value.code == 404
    assert len(http.calls) == 1
    assert http.sleeps == []


def test_other_http_errors_raise_immediately(http):
    http.install([_http_error(400)])
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        default_get_json(URL)
    assert excinfo.value.code == 400
    assert len(http.calls) == 1
    assert http.sleeps == []


def test_429_retries_with_backoff(http):
    ok = {"code": "0", "data": []}
    http.install([_http_error(429), ok])
    assert default_get_json(URL) == ok
    assert len(http.calls) == 2
    assert http.sleeps == [1]


def test_429_respects_retry_after_header(http):
    ok = {"code": "0", "data": []}
    http.install([_http_error(429, retry_after="3"), ok])
    assert default_get_json(URL) == ok
    assert http.sleeps == [3.0]


def test_retry_after_capped_at_60s(http):
    ok = {"code": "0", "data": []}
    http.install([_http_error(429, retry_after="120"), ok])
    assert default_get_json(URL) == ok
    assert http.sleeps == [60.0]


def test_retry_after_http_date_falls_back_to_backoff(http):
    ok = {"code": "0", "data": []}
    http.install([_http_error(429, retry_after="Wed, 21 Oct 2026 07:28:00 GMT"), ok])
    assert default_get_json(URL) == ok
    assert http.sleeps == [1]


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_transient_server_errors_retry(http, code):
    ok = {"code": "0", "data": []}
    http.install([_http_error(code), _http_error(code), ok])
    assert default_get_json(URL) == ok
    assert len(http.calls) == 3
    assert http.sleeps == [1, 2]


def test_urlerror_still_retries(http):
    ok = {"code": "0", "data": []}
    http.install([urllib.error.URLError("net down"), ok])
    assert default_get_json(URL) == ok
    assert http.sleeps == [1]


def test_code_50011_backoff_preserved(http):
    ok = {"code": "0", "data": []}
    http.install([{"code": "50011", "msg": "rate limit"}, ok])
    assert default_get_json(URL) == ok
    assert len(http.calls) == 2
    assert http.sleeps == [1]


def test_exhausted_attempts_raise_runtimeerror(http):
    http.install([_http_error(429)] * 3)
    with pytest.raises(RuntimeError, match="OKX 请求失败"):
        default_get_json(URL, attempts=3)
    assert len(http.calls) == 3


def test_default_sleep_matches_okx_public_rate_limit():
    assert inspect.signature(backfill).parameters["sleep_s"].default == 0.11
    assert inspect.signature(fetch_okx_bars).parameters["sleep_s"].default == 0.11


def _after(url: str) -> int | None:
    for part in urlparse(url).query.split("&"):
        if part.startswith("after="):
            return int(part.split("=", 1)[1])
    return None


def test_end_ms_uses_exact_ns_truncation_not_float():
    # 浮点路径会把 .999999999 秒进位到下一毫秒；to_ns 路径精确截断。
    end = pd.Timestamp("2024-01-02 00:00:00.999999999", tz="UTC")
    exact_ms = to_ns(end) // 1_000_000
    assert exact_ms == 1704153600999
    assert int(end.timestamp() * 1000) != exact_ms
    seen: list[str] = []

    def get_json(url: str) -> dict:
        seen.append(url)
        return {"code": "0", "data": []}

    bars = fetch_okx_bars(
        "BTC-USDT",
        "30m",
        datetime(2024, 1, 1, tzinfo=UTC),
        end,
        get_json=get_json,
        sleep_s=0,
    )
    assert bars == []
    assert seen
    assert all(_after(url) == exact_ms for url in seen)


def test_start_ms_uses_exact_ns_truncation_not_float():
    # start 精确到 …200999ms；浮点路径会进位成 …201000ms 并提前停止翻页。
    start = pd.Timestamp("2024-01-01 00:00:00.999999999", tz="UTC")
    assert to_ns(start) // 1_000_000 == 1704067200999
    row_ms = 1704067201000  # 2024-01-01 00:00:01.000，晚于精确 start_ms
    row = [str(row_ms), "10", "11", "9", "10.5", "1.5", "15", "16.2", "1"]
    seen: list[str] = []

    def get_json(url: str) -> dict:
        seen.append(url)
        if len(seen) == 1:
            return {"code": "0", "data": [row]}
        return {"code": "0", "data": []}

    bars = fetch_okx_bars(
        "BTC-USDT",
        "30m",
        start,
        datetime(2024, 1, 2, tzinfo=UTC),
        get_json=get_json,
        sleep_s=0,
    )
    assert len(bars) == 1
    # 精确 start_ms 下 oldest > start_ms，必须继续翻页并走历史接口。
    assert len(seen) == 3
    assert _after(seen[1]) == row_ms
    assert urlparse(seen[2]).path.endswith("/market/history-candles")