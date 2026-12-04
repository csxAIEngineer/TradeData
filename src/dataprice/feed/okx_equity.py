"""OKX 代币化股票/ETF（X 前缀）历史回补。日线为主，复用 OKX K 线分页。

    uv run dataprice okx-equity-backfill --symbols XNVDA-USDT,XSOXL-USDT --freq 1d

标的用 OKX 原名入库（XNVDA-USDT），与现货加密（BTC-USDT）和合约（-PERP）区分。
这些标的只有现货/保证金，无 SWAP；做空走保证金（借券成本另计）。
幂等：ReplacingMergeTree 按入库时间覆盖同一根。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Sequence

from dataprice.config import Settings
from dataprice.contracts import require_name
from dataprice.feed.binance_history import insert_bars
from dataprice.feed.history import default_get_json, fetch_okx_bars
from dataprice.feed.okx_candles import okx_bar
from dataprice.market.repo import MarketRepository, market_session
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

DEFAULT_START = datetime(2026, 7, 1, tzinfo=UTC)


def backfill_okx_equity(
    symbols: Sequence[str],
    *,
    freq: str = "1d",
    start: datetime | None = None,
    end: datetime | None = None,
    settings: Settings | None = None,
    repo: MarketRepository | None = None,
    sleep_s: float = 0.11,
) -> dict[str, int]:
    """拉取并写入。返回每个标的写入根数。上市前的时段自然无数据。"""
    okx_bar(freq)  # 校验周期
    if not symbols:
        raise ValueError("至少要一个标的")
    start = ensure_aware(start or DEFAULT_START)
    end = ensure_aware(end or datetime.now(UTC))
    if end <= start:
        raise ValueError("end 必须晚于 start")
    written: dict[str, int] = {}
    for symbol in symbols:
        symbol = require_name(symbol, "标的")
        bars = fetch_okx_bars(symbol, freq, start, end, get_json=default_get_json, sleep_s=sleep_s)
        if not bars:
            log.warning("%s %s 没有取到 K 线（可能尚未上市）", symbol, freq)
            written[symbol] = 0
            continue
        if repo is not None:
            count = insert_bars(repo, bars)
        else:
            with market_session(settings) as session:
                count = insert_bars(session, bars)
        written[symbol] = count
        log.info(
            "%s %s 写入 %s 根，%s → %s",
            symbol, freq, count,
            bars[0].exchange_ts.date(), bars[-1].exchange_ts.date(),
        )
    return written
