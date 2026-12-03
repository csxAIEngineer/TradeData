"""feed runner 常驻进程测试：假 websocket + 假 repo，不连真实网络/数据库。

环境没有 pytest-asyncio，async 场景统一用 asyncio.run 包在同步测试里跑。
注入点：runner.connect（websocket）、runner.market_session（ClickHouse 会话）、
runner 模块级常量（FLUSH_INTERVAL_SEC / BACKOFF_* / SILENCE_TIMEOUT_SEC 等）。
"""

import asyncio
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from dataprice.buffer import BatchBuffer
from dataprice.config import Settings
from dataprice.contracts import BookQuote
from dataprice.feed import runner
from dataprice.feed.okx import QuoteLiveness
from dataprice.feed.runner import (
    _FailureLog,
    _RepoHolder,
    _final_flush,
    _ingest,
    flush_forever,
    run_feed,
    run_okx,
    watch_quiet,
)
from dataprice.market import repo as repo_mod
from dataprice.market.repo import MarketRepository

UTC = timezone.utc
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
RUNNER_LOG = "dataprice.feed.runner"


def _quote(bid: float = 99.0, ask: float = 101.0) -> BookQuote:
    return BookQuote("BTC-USDT", "okx", NOW, NOW, bid, ask)


def _books_msg(symbol: str = "BTC-USDT", bid: str = "99", ask: str = "101") -> str:
    return json.dumps(
        {
            "arg": {"channel": "books5", "instId": symbol},
            "data": [
                {
                    "bids": [[bid, "1"]],
                    "asks": [[ask, "1"]],
                    "ts": str(int(time.time() * 1000)),
                }
            ],
        }
    )


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("条件在超时前未满足")
        await asyncio.sleep(0.005)


class FakeWebSocket:
    """按脚本吐消息；吐完后挂起，模拟静默。"""

    def __init__(self, messages=()):
        self._messages = list(messages)
        self.sent: list[str] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        if self._messages:
            return self._messages.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("recv 应已被取消")


class _FakeConnection:
    def __init__(self, ws: FakeWebSocket) -> None:
        self._ws = ws

    async def __aenter__(self) -> FakeWebSocket:
        return self._ws

    async def __aexit__(self, *exc) -> bool:
        self._ws.closed = True
        return False


class FakeConnect:
    """替换 runner.connect。factory(index) 返回 ws 或抛连接异常。"""

    def __init__(self, factory):
        self._factory = factory
        self.calls: list[dict] = []
        self.sockets: list[FakeWebSocket] = []

    def __call__(self, url, **kwargs):
        index = len(self.calls)
        self.calls.append(kwargs)
        ws = self._factory(index)
        self.sockets.append(ws)
        return _FakeConnection(ws)


class FakeRepo:
    """insert_quotes_validated 假件：前 fail_first 次抛错，成功批次记入 batches。"""

    def __init__(self, batches: list, fail_first: int = 0):
        self.batches = batches
        self._fail_first = fail_first
        self.calls = 0
        self.failed = threading.Event()  # 工作线程里 set，测试轮询

    def insert_quotes_validated(self, quotes):
        self.calls += 1
        if self.calls <= self._fail_first:
            self.failed.set()
            raise RuntimeError("clickhouse down")
        self.batches.append(list(quotes))
        return len(quotes)


class FakeSessions:
    """替换 runner.market_session，计数会话创建/关闭以验证 client 复用与重建。"""

    def __init__(self, repo):
        self.repo = repo
        self.opened = 0
        self.closed = 0

    @contextmanager
    def __call__(self, settings=None):
        self.opened += 1
        try:
            yield self.repo
        finally:
            self.closed += 1


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(runner, "FLUSH_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(runner, "BACKOFF_MIN", 0.01)
    monkeypatch.setattr(runner, "BACKOFF_MAX", 0.05)
    monkeypatch.setattr(runner, "SILENCE_TIMEOUT_SEC", 0.05)


# ---------------------------------------------------------------- P1-6 client 复用


def test_flush_reuses_single_client_across_flushes(monkeypatch, fast):
    batches: list = []
    sessions = FakeSessions(FakeRepo(batches))
    monkeypatch.setattr(runner, "market_session", sessions)
    buffer = BatchBuffer(100)
    holder = _RepoHolder(Settings())
    stop = asyncio.Event()

    async def scenario():
        task = asyncio.create_task(flush_forever(buffer, holder, stop))
        for i in range(3):
            buffer.add(_quote(bid=99.0 + i))
            await _wait_until(lambda: len(batches) == i + 1)
        stop.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(scenario())
    assert sessions.opened == 1  # 三次 flush 只建一个 client
    assert [len(batch) for batch in batches] == [1, 1, 1]
    assert len(buffer) == 0


def test_failed_batch_returns_in_order_and_client_rebuilt(monkeypatch, fast, caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)
    monkeypatch.setattr(runner, "BACKOFF_MIN", 0.2)  # 留足时间在重试前追加新报价
    batches: list = []
    repo = FakeRepo(batches, fail_first=1)
    sessions = FakeSessions(repo)
    monkeypatch.setattr(runner, "market_session", sessions)
    q1, q2, q3 = _quote(99.0), _quote(100.0), _quote(101.0)
    buffer = BatchBuffer(100)
    buffer.add(q1)
    buffer.add(q2)
    holder = _RepoHolder(Settings())
    stop = asyncio.Event()

    async def scenario():
        task = asyncio.create_task(flush_forever(buffer, holder, stop))
        while not repo.failed.is_set():
            await asyncio.sleep(0.005)
        buffer.add(q3)  # 失败批次应 prepend 在新报价之前
        await _wait_until(lambda: len(batches) == 1)
        stop.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(scenario())
    assert batches == [[q1, q2, q3]]  # 顺序不变
    assert sessions.opened == 2  # 失败后丢弃旧 client 并重建
    assert sessions.closed >= 1
    assert len(buffer) == 0
    assert "写入失败" in caplog.text


# ---------------------------------------------------------------- stop / 任务退出


def test_stop_ends_flush_and_quiet_tasks(monkeypatch, fast):
    monkeypatch.setattr(runner, "market_session", FakeSessions(FakeRepo([])))
    holder = _RepoHolder(Settings())
    stop = asyncio.Event()
    buffer = BatchBuffer(10)

    async def scenario():
        flush = asyncio.create_task(flush_forever(buffer, holder, stop))
        quiet = asyncio.create_task(watch_quiet(QuoteLiveness(), stop))
        await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(asyncio.gather(flush, quiet), 1)
        assert len(asyncio.all_tasks()) == 1  # 只剩 scenario 自己

    asyncio.run(scenario())


def test_run_feed_cancel_final_flush_and_all_tasks_exit(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=RUNNER_LOG)
    # 周期 flush 在测试期间不触发，余量全靠停机最终 flush。
    monkeypatch.setattr(runner, "FLUSH_INTERVAL_SEC", 3600.0)
    batches: list = []
    sessions = FakeSessions(FakeRepo(batches))
    monkeypatch.setattr(runner, "market_session", sessions)

    # 首次 flush 在启动时立即执行；等它（空缓冲）完成后才放行报价，
    # 保证余量只能由停机最终 flush 落库。
    first_flush_done = threading.Event()
    original_flush_once = runner._flush_once

    def tracked_flush(buffer, holder):
        try:
            return original_flush_once(buffer, holder)
        finally:
            first_flush_done.set()

    monkeypatch.setattr(runner, "_flush_once", tracked_flush)

    msg = _books_msg()

    class GatedWebSocket(FakeWebSocket):
        async def recv(self):
            while not first_flush_done.is_set():
                await asyncio.sleep(0.005)
            return await super().recv()

    fake = FakeConnect(lambda i: GatedWebSocket([msg, msg]))
    monkeypatch.setattr(runner, "connect", fake)

    captured: list[BatchBuffer] = []

    class CapturingBuffer(BatchBuffer):
        def __init__(self, watermark):
            super().__init__(watermark)
            captured.append(self)

    monkeypatch.setattr(runner, "BatchBuffer", CapturingBuffer)

    async def scenario():
        task = asyncio.create_task(run_feed(Settings()))
        await _wait_until(lambda: captured and len(captured[0]) == 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(asyncio.all_tasks()) == 1  # okx/flush/quiet/heartbeat 全退

    asyncio.run(scenario())
    assert len(batches) == 1 and len(batches[0]) == 2  # 最终 flush 落库
    assert sessions.opened == sessions.closed == 1  # client 已关闭
    assert "停机最终写入" in caplog.text


# ---------------------------------------------------------------- 静默超时 / 重连退避


def test_silence_timeout_triggers_reconnect(monkeypatch, fast, caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)
    fake = FakeConnect(lambda i: FakeWebSocket())
    monkeypatch.setattr(runner, "connect", fake)
    buffer = BatchBuffer(10)

    async def scenario():
        task = asyncio.create_task(run_okx(buffer, QuoteLiveness()))
        await _wait_until(lambda: len(fake.calls) >= 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(asyncio.all_tasks()) == 1  # heartbeat 也退了

    asyncio.run(scenario())
    assert "静默超时" in caplog.text
    assert fake.sockets[0].closed
    assert fake.sockets[0].sent  # 订阅消息已发


def test_connect_failure_backs_off_and_reconnects(monkeypatch, fast, caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)

    def factory(index):
        if index < 2:
            raise ConnectionError("refused")
        return FakeWebSocket([_books_msg()])

    fake = FakeConnect(factory)
    monkeypatch.setattr(runner, "connect", fake)
    buffer = BatchBuffer(10)

    async def scenario():
        task = asyncio.create_task(run_okx(buffer, QuoteLiveness()))
        await _wait_until(lambda: len(buffer) >= 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(fake.calls) >= 3
    assert "连接异常" in caplog.text


# ---------------------------------------------------------------- BufferFull / 日志限速


def test_buffer_full_drops_quote_with_rate_limited_warning(caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)
    buffer = BatchBuffer(1)
    failures = _FailureLog()
    _ingest(_books_msg(bid="99"), buffer, QuoteLiveness(), failures)
    _ingest(_books_msg(bid="100"), buffer, QuoteLiveness(), failures)
    _ingest(_books_msg(bid="101"), buffer, QuoteLiveness(), failures)
    assert len(buffer) == 1
    assert buffer.take()[0].bid == 99  # 丢后来者，保先到者
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # 限速：窗口内只立即告警第一条
    assert "缓冲已满" in warnings[0].getMessage()


def test_parse_and_validation_failures_warn_with_rate_limit(caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)
    buffer = BatchBuffer(10)
    failures = _FailureLog()
    health = QuoteLiveness()
    _ingest("not json", buffer, health, failures)
    _ingest("{bad", buffer, health, failures)
    _ingest(_books_msg(bid="101", ask="99"), buffer, health, failures)  # 交叉盘，验证失败
    assert len(buffer) == 0
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # 升 WARNING 但限速
    assert "解析失败" in warnings[0].getMessage()
    # 窗口到期后的下一条失败输出汇总计数，保持可诊断性。
    failures._window_start -= 61
    _ingest("not json again", buffer, health, failures)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    summary = warnings[1].getMessage()
    assert "失败汇总" in summary
    assert "解析失败 3 次" in summary
    assert "报价无效 1 次" in summary


def test_write_logs_debug_with_periodic_info_summary(monkeypatch, fast, caplog):
    caplog.set_level(logging.DEBUG, logger=RUNNER_LOG)
    monkeypatch.setattr(runner, "LOG_SUMMARY_INTERVAL_SEC", 0.05)
    batches: list = []
    monkeypatch.setattr(runner, "market_session", FakeSessions(FakeRepo(batches)))
    buffer = BatchBuffer(100)
    holder = _RepoHolder(Settings())
    stop = asyncio.Event()

    async def scenario():
        task = asyncio.create_task(flush_forever(buffer, holder, stop))
        buffer.add(_quote())
        await _wait_until(lambda: len(batches) == 1)
        await asyncio.sleep(0.06)
        buffer.add(_quote())
        await _wait_until(lambda: len(batches) == 2)
        stop.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(scenario())
    per_flush = [r for r in caplog.records if r.getMessage().startswith("写入")]
    assert per_flush and all(r.levelno == logging.DEBUG for r in per_flush)
    summaries = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO and "条买卖一价" in r.getMessage()
    ]
    assert summaries  # 每秒 INFO 降为窗口汇总 INFO


# ---------------------------------------------------------------- P2-24 最终 flush


def test_final_flush_failure_only_logs(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)

    @contextmanager
    def broken_session(settings=None):
        raise ConnectionError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(runner, "market_session", broken_session)
    buffer = BatchBuffer(10)
    buffer.add(_quote())
    holder = _RepoHolder(Settings())
    asyncio.run(_final_flush(buffer, holder))  # 不抛
    assert len(buffer) == 1
    assert "停机最终写入失败" in caplog.text


def test_final_flush_timeout_only_logs(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=RUNNER_LOG)
    monkeypatch.setattr(runner, "FINAL_FLUSH_TIMEOUT_SEC", 0.05)

    class SlowRepo:
        def insert_quotes_validated(self, quotes):
            time.sleep(0.2)
            return len(quotes)

    monkeypatch.setattr(runner, "market_session", FakeSessions(SlowRepo()))
    buffer = BatchBuffer(10)
    buffer.add(_quote())
    holder = _RepoHolder(Settings())
    asyncio.run(_final_flush(buffer, holder))  # 超时不抛
    assert "停机最终写入失败" in caplog.text


def test_final_flush_empty_buffer_opens_no_connection(monkeypatch):
    sessions = FakeSessions(FakeRepo([]))
    monkeypatch.setattr(runner, "market_session", sessions)
    holder = _RepoHolder(Settings())
    asyncio.run(_final_flush(BatchBuffer(10), holder))
    assert sessions.opened == 0


# ---------------------------------------------------------------- repo 新入口


class FakeClient:
    def __init__(self):
        self.inserts: list[tuple[str, pd.DataFrame]] = []

    def insert_df(self, table: str, frame: pd.DataFrame) -> None:
        self.inserts.append((table, frame))


def test_insert_quotes_validated_skips_revalidation_keeps_frame(monkeypatch):
    client = FakeClient()
    repo = MarketRepository(client)
    sh = timezone(timedelta(hours=8))
    quote = BookQuote("BTC-USDT", "okx", datetime(2026, 6, 1, tzinfo=sh), NOW, 10.0, 10.2)
    assert repo.insert_quotes([quote]) == 1
    baseline = client.inserts[0][1]

    def boom(_quote):
        raise AssertionError("insert_quotes_validated 不应重复 validate")

    monkeypatch.setattr(repo_mod, "validate_quote", boom)
    assert repo.insert_quotes_validated([quote]) == 1
    table, frame = client.inserts[1]
    assert table == "quotes"
    # 除 ingest_ts（落库时钟）外逐列一致：对外行为与时间戳精度不变。
    for column in ("symbol", "source", "exchange_ts", "local_recv_ts", "bid", "ask", "price", "spread_bps"):
        pd.testing.assert_series_equal(frame[column], baseline[column])
    assert str(frame["exchange_ts"].dtype.tz) == "UTC"
    assert frame["exchange_ts"].iloc[0] == pd.Timestamp("2026-05-31 16:00", tz="UTC")
    assert str(frame["ingest_ts"].dtype.tz) == "UTC"
    assert repo.insert_quotes_validated([]) == 0
    assert len(client.inserts) == 2


def test_insert_quotes_still_validates():
    client = FakeClient()
    repo = MarketRepository(client)
    crossed = BookQuote("BTC-USDT", "okx", NOW, NOW, 11.0, 10.0)
    with pytest.raises(ValueError, match="bid"):
        repo.insert_quotes([crossed])
    assert client.inserts == []
