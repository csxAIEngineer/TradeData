"""OKX books5 长连接。

回调只把报价放进 BatchBuffer。另一个任务大约每秒调用 insert_quotes_validated
（报价在入缓冲前已校验，落库不再重复 validate）。整个 run_feed 生命周期复用
一个 ClickHouse client，写入失败才丢弃重建。写入失败把批次放回缓冲再退避。
单源超过 3 秒没有新报价只打日志。停机时做一次带短超时的最终 flush。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from datetime import datetime

from websockets.asyncio.client import connect

from dataprice.buffer import BatchBuffer, BufferFull
from dataprice.config import Settings, get_settings
from dataprice.contracts import BookQuote
from dataprice.feed.okx import (
    APP_PING_INTERVAL_SEC,
    BACKOFF_MAX,
    BACKOFF_MIN,
    MAX_AGE_SEC,
    OKX_URL,
    OPEN_TIMEOUT_SEC,
    PING_INTERVAL_SEC,
    PING_TIMEOUT_SEC,
    SILENCE_TIMEOUT_SEC,
    QuoteLiveness,
    parse_okx_books,
    push_quote,
    subscribe_message,
)
from dataprice.market.repo import MarketRepository, market_session
from dataprice.market.validate import validate_quote
from dataprice.timeutil import UTC

log = logging.getLogger(__name__)

FLUSH_INTERVAL_SEC = 1.0
QUOTE_WATERMARK = 100_000
# 解析/验证失败 WARNING 与写入量 INFO 的汇总窗口。
LOG_SUMMARY_INTERVAL_SEC = 60.0
# 停机最终 flush 的等待上限；超时只记日志。
FINAL_FLUSH_TIMEOUT_SEC = 5.0

_FAILURE_LABELS = {"parse": "解析失败", "invalid": "报价无效", "full": "缓冲已满丢弃"}


class _FailureLog:
    """解析/验证失败 WARNING 限速：窗口内第一条立即带详情，之后按窗口汇总计数。"""

    def __init__(self, interval: float = LOG_SUMMARY_INTERVAL_SEC) -> None:
        self._interval = interval
        self._window_start: float | None = None
        self._counts: dict[str, int] = {}
        self._details: dict[str, str] = {}

    def record(self, kind: str, detail: str) -> None:
        now = time.monotonic()
        detail = detail[:200]
        self._counts[kind] = self._counts.get(kind, 0) + 1
        self._details[kind] = detail
        if self._window_start is None:
            log.warning("[okx] %s: %s", _FAILURE_LABELS[kind], detail)
            self._window_start = now
            return
        elapsed = now - self._window_start
        if elapsed < self._interval:
            return
        parts = [
            f"{_FAILURE_LABELS[kind_]} {count} 次(最近: {self._details[kind_]})"
            for kind_, count in self._counts.items()
        ]
        log.warning("[okx] 近 %.0fs 失败汇总: %s", elapsed, "；".join(parts))
        self._window_start = now
        self._counts = {}
        self._details = {}


class _RepoHolder:
    """run_feed 生命周期内持有一个 ClickHouse client；写入失败后丢弃，下次取用时重建。

    clickhouse-connect 的 HTTP client 可跨线程复用，flush 在工作线程里取用。
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._stack = contextlib.ExitStack()
        self._repo: MarketRepository | None = None

    def get(self) -> MarketRepository:
        if self._repo is None:
            self._repo = self._stack.enter_context(market_session(self._settings))
        return self._repo

    def discard(self) -> None:
        """写入失败后丢弃旧 client（可能已坏），下次 get() 重建。"""
        self._repo = None
        self._close_stack()

    def close(self) -> None:
        self._repo = None
        self._close_stack()

    def _close_stack(self) -> None:
        stack, self._stack = self._stack, contextlib.ExitStack()
        try:
            stack.close()
        except Exception as exc:
            log.warning("[okx] 关闭 ClickHouse 连接异常: %s", exc)


async def run_feed(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    buffer: BatchBuffer[BookQuote] = BatchBuffer(QUOTE_WATERMARK)
    health = QuoteLiveness()
    stop = asyncio.Event()
    holder = _RepoHolder(settings)
    log.info("开始订阅 OKX books5，写入 ClickHouse %s.quotes", settings.clickhouse_db)
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(run_okx(buffer, health), name="okx")
            group.create_task(flush_forever(buffer, holder, stop), name="flush")
            group.create_task(watch_quiet(health, stop), name="quiet")
    finally:
        stop.set()
        await _final_flush(buffer, holder)
        holder.close()


async def run_okx(buffer: BatchBuffer[BookQuote], health: QuoteLiveness) -> None:
    """单源长连接：协议层 ping、应用层 ping、静默超时、退避重连。"""
    backoff = BACKOFF_MIN
    failures = _FailureLog()
    while True:
        try:
            async with connect(
                OKX_URL,
                ping_interval=PING_INTERVAL_SEC,
                ping_timeout=PING_TIMEOUT_SEC,
                open_timeout=OPEN_TIMEOUT_SEC,
                max_queue=4096,
            ) as ws:
                await ws.send(subscribe_message())
                log.info("[okx] 已连接")
                backoff = BACKOFF_MIN
                health.connected(time.monotonic())
                stopped = asyncio.Event()
                heartbeat = asyncio.create_task(_app_ping(ws, stopped))
                try:
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=SILENCE_TIMEOUT_SEC)
                        except TimeoutError:
                            log.warning("[okx] 静默超时，主动重连")
                            break
                        _ingest(raw, buffer, health, failures)
                finally:
                    stopped.set()
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
                    health.disconnected()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[okx] 连接异常: %s，%.1fs 后重连", exc, backoff)
        delay = backoff + random.uniform(0, backoff * 0.3)
        await asyncio.sleep(delay)
        backoff = min(backoff * 2, BACKOFF_MAX)


def _ingest(
    raw: str | bytes,
    buffer: BatchBuffer[BookQuote],
    health: QuoteLiveness,
    failures: _FailureLog,
) -> None:
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    now = datetime.now(UTC)
    try:
        quotes = parse_okx_books(text, now)
    except Exception as exc:
        failures.record("parse", f"{exc} | {text[:200]}")
        return
    arrived = time.monotonic()
    for quote in quotes:
        try:
            validate_quote(quote)
        except ValueError as exc:
            failures.record("invalid", str(exc))
            continue
        try:
            accepted = push_quote(buffer, quote, now)
        except BufferFull:
            failures.record("full", quote.symbol)
            continue
        if accepted:
            health.mark(quote.symbol, arrived)
        else:
            log.debug("[okx] %s 报价已超过 %.0f 秒，不入缓冲", quote.symbol, MAX_AGE_SEC)


async def _app_ping(ws, stopped: asyncio.Event) -> None:
    while not stopped.is_set():
        try:
            await asyncio.wait_for(stopped.wait(), timeout=APP_PING_INTERVAL_SEC)
        except TimeoutError:
            pass
        else:
            return
        try:
            await ws.send("ping")
        except Exception:
            return


async def flush_forever(
    buffer: BatchBuffer[BookQuote],
    holder: _RepoHolder,
    stop: asyncio.Event,
) -> None:
    backoff = BACKOFF_MIN
    written_total = 0
    window_start = time.monotonic()
    while not stop.is_set():
        try:
            written = await asyncio.to_thread(_flush_once, buffer, holder)
        except Exception as exc:
            log.warning("[okx] 买卖一价写入失败: %s，%.1fs 后重试", exc, backoff)
            holder.discard()
            delay = backoff + random.uniform(0, backoff * 0.3)
            if await _wait(stop, delay):
                return
            backoff = min(backoff * 2, BACKOFF_MAX)
            continue
        backoff = BACKOFF_MIN
        if written:
            written_total += written
            log.debug("写入 %s 条买卖一价", written)
        now = time.monotonic()
        if written_total and now - window_start >= LOG_SUMMARY_INTERVAL_SEC:
            log.info("[okx] 近 %.0fs 写入 %s 条买卖一价", now - window_start, written_total)
            written_total = 0
            window_start = now
        if await _wait(stop, FLUSH_INTERVAL_SEC):
            return


def _flush_once(buffer: BatchBuffer[BookQuote], holder: _RepoHolder) -> int:
    if len(buffer) == 0:
        return 0
    repo = holder.get()
    rows = buffer.take()
    if not rows:
        return 0
    try:
        # 报价入缓冲前已逐条 validate_quote，这里不再重复校验。
        return repo.insert_quotes_validated(rows)
    except Exception:
        buffer.prepend(rows)
        raise


async def _final_flush(buffer: BatchBuffer[BookQuote], holder: _RepoHolder) -> None:
    """停机时尽力把缓冲余量落库：短超时，失败只记日志不抛。"""
    if len(buffer) == 0:
        return
    try:
        written = await asyncio.wait_for(
            asyncio.to_thread(_flush_once, buffer, holder),
            timeout=FINAL_FLUSH_TIMEOUT_SEC,
        )
    except Exception as exc:
        log.warning("[okx] 停机最终写入失败，%s 条报价未落库: %s", len(buffer), exc)
        return
    if written:
        log.info("[okx] 停机最终写入 %s 条买卖一价", written)


async def watch_quiet(health: QuoteLiveness, stop: asyncio.Event) -> None:
    announced: set[str] = set()
    while not stop.is_set():
        if await _wait(stop, FLUSH_INTERVAL_SEC):
            return
        quiet = health.quiet_symbols(time.monotonic())
        current = set(quiet)
        for symbol in quiet:
            if symbol not in announced:
                log.warning("[okx] %s 超过 %.0f 秒没有新报价", symbol, MAX_AGE_SEC)
        announced = current


async def _wait(stop: asyncio.Event, timeout: float) -> bool:
    """等到 stop 或超时。返回 True 表示该停了。"""
    try:
        await asyncio.wait_for(stop.wait(), timeout=timeout)
    except TimeoutError:
        return False
    return True


def main() -> None:
    try:
        asyncio.run(run_feed())
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("行情订阅已停止")
