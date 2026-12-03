"""Binance 现货 REST 实时 K 线。补 vision 文件尚未发布的最近时段。

vision 的日文件要等 UTC 日结束才发布，月文件有时延迟更久。监听最近行情走
``/api/v3/klines``：只收已完成的 K 线（close_time 已过），当前未走完的那根不收。
解析复用 vision CSV 的同一套校验（``parse_spot_kline_csv``），入库周期记 ``60m``。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from dataprice.contracts import Bar, require_name
from dataprice.feed.binance_klines import parse_spot_kline_csv
from dataprice.feed.flow_history import default_get_bytes
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

BINANCE_REST_KLINES = "https://api.binance.com/api/v3/klines"
GetJson = Callable[[str], dict | list]
# REST interval -> 库内 freq。监听只用 1h。
REST_INTERVALS = {"1h": "60m", "30m": "30m", "5m": "5m"}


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


def _default_get_json(url: str) -> dict | list:
    blob = default_get_bytes(url)
    if blob is None:
        raise RuntimeError(f"Binance REST 404: {url}")
    return json.loads(blob)
