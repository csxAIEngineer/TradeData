"""Binance 现货 REST 实时 K 线。补 vision 文件尚未发布的最近时段。

vision 的日文件要等 UTC 日结束才发布，月文件有时延迟更久。监听最近行情走
``/api/v3/klines``：只收已完成的 K 线（close_time 已过），当前未走完的那根不收。
解析复用 vision CSV 的同一套校验（``parse_spot_kline_csv``），入库周期记 ``60m``。

合约（USD-M futures）历史走 ``fetch_perp_klines``：``fapi.binance.com/fapi/v1/klines``，
startTime/endTime 分页（limit 最大 1500），同样只收已完成根。合约没有原生 10m，
10m 由调用方拉 5m 后用 ``aggregate_10m`` 合成。现货路径行为不变。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from dataprice.contracts import Bar, require_name
from dataprice.feed.binance_klines import parse_spot_kline_csv
from dataprice.feed.flow_history import default_get_bytes
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

BINANCE_REST_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_FAPI_KLINES = "https://fapi.binance.com/fapi/v1/klines"
GetJson = Callable[[str], dict | list]
# REST interval -> 库内 freq。监听只用 1h。
REST_INTERVALS = {"1h": "60m", "30m": "30m", "5m": "5m"}
# 合约 klines 单页上限（现货是 1000）。
PERP_MAX_LIMIT = 1500


def fetch_completed_klines(
    symbol: str,
    *,
    interval: str = "1h",
    limit: int = 200,
    now: datetime | None = None,
    get_json: GetJson | None = None,
) -> list[Bar]:
    """拉最近 ``limit`` 根里已完成的 K 线，按开盘时间升序。"""
    symbol = require_name(symbol, "标的")
    if interval not in REST_INTERVALS:
        raise ValueError(f"只支持 {', '.join(REST_INTERVALS)}，收到 {interval}")
    if not 1 <= limit <= 1000:
        raise ValueError("limit 必须在 1 到 1000")
    now = ensure_aware(now or datetime.now(UTC))
    freq = REST_INTERVALS[interval]
    fetch = get_json or _default_get_json
    url = f"{BINANCE_REST_KLINES}?symbol={symbol}&interval={interval}&limit={limit}"
    payload = fetch(url)
    if not isinstance(payload, list):
        raise ValueError(f"Binance REST 响应不是数组: {str(payload)[:200]}")
    now_ms = int(now.timestamp() * 1000)
    lines: list[str] = []
    for row in payload:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        try:
            close_ms = int(row[6])
        except (TypeError, ValueError):
            continue
        if close_ms >= now_ms:
            continue  # 未完成的当前根不收
        lines.append(",".join(str(field) for field in row[:8]))
    if not lines:
        return []
    minutes = {"5m": 5, "30m": 30, "60m": 60}[freq]
    start = now - timedelta(minutes=minutes * (limit + 1))
    return parse_spot_kline_csv(
        "\n".join(lines),
        symbol=symbol,
        freq=freq,
        received_at=now,
        start=start,
        end=now,
    )


def fetch_perp_klines(
    symbol: str,
    *,
    interval: str = "5m",
    start: datetime,
    end: datetime,
    limit: int = PERP_MAX_LIMIT,
    now: datetime | None = None,
    get_json: GetJson | None = None,
    sleep_s: float = 0.05,
) -> list[Bar]:
    """按 startTime/endTime 分页拉 Binance USD-M 合约已完成 K 线，开盘时间升序去重。

    只收 close_time 已过的根；``end`` 超过 ``now`` 的部分自动截断。标的用 API 原名
    （如 ``SOXLUSDT``），入库的 ``-PERP`` 后缀由调用方（perp_history）负责。
    """
    symbol = require_name(symbol, "标的")
    if interval not in REST_INTERVALS:
        raise ValueError(f"只支持 {', '.join(REST_INTERVALS)}，收到 {interval}")
    if not 1 <= limit <= PERP_MAX_LIMIT:
        raise ValueError(f"limit 必须在 1 到 {PERP_MAX_LIMIT}")
    start = ensure_aware(start)
    end = ensure_aware(end)
    if start >= end:
        raise ValueError("start 必须早于 end")
    now = ensure_aware(now or datetime.now(UTC))
    freq = REST_INTERVALS[interval]
    step_ms = {"5m": 5, "30m": 30, "60m": 60}[freq] * 60_000
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(min(end, now).timestamp() * 1000)
    now_ms = int(now.timestamp() * 1000)
    fetch = get_json or _default_get_json
    lines: list[str] = []
    cursor = start_ms
    while cursor < end_ms:
        url = (
            f"{BINANCE_FAPI_KLINES}?symbol={symbol}&interval={interval}"
            f"&startTime={cursor}&endTime={end_ms}&limit={limit}"
        )
        payload = fetch(url)
        if not isinstance(payload, list):
            raise ValueError(f"Binance 合约 REST 响应不是数组: {str(payload)[:200]}")
        if not payload:
            break
        batch_max_open: int | None = None
        for row in payload:
            if not isinstance(row, (list, tuple)) or len(row) < 8:
                continue
            try:
                open_ms = int(row[0])
                close_ms = int(row[6])
            except (TypeError, ValueError):
                continue
            if batch_max_open is None or open_ms > batch_max_open:
                batch_max_open = open_ms
            if close_ms >= now_ms:
                continue  # 未完成的当前根不收
            if not start_ms <= open_ms < end_ms:
                continue
            lines.append(",".join(str(field) for field in row[:8]))
        if batch_max_open is None:
            break
        next_cursor = batch_max_open + step_ms
        if next_cursor <= cursor:
            break  # 防御：游标必须前进，避免死循环
        cursor = next_cursor
        if cursor < end_ms:
            time.sleep(sleep_s)
    if not lines:
        return []
    bars = parse_spot_kline_csv(
        "\n".join(lines),
        symbol=symbol,
        freq=freq,
        received_at=now,
        start=start,
        end=min(end, now),
    )
    by_ts: dict[datetime, Bar] = {bar.exchange_ts: bar for bar in bars}
    return [by_ts[key] for key in sorted(by_ts)]


def _default_get_json(url: str) -> dict | list:
    blob = default_get_bytes(url)
    if blob is None:
        raise RuntimeError(f"Binance REST 404: {url}")
    return json.loads(blob)
