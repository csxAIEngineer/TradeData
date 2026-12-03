"""把 Binance USD-M 合约 5 分钟 K 线写入 ClickHouse，并合成 10 分钟。

币安合约没有原生 10m interval：拉 5m，两根 UTC 对齐的 5m 合成一根 10m
（复用 ``aggregate_10m``，缺任意一半不生成）。标的加 ``-PERP`` 后缀
（``SOXLUSDT`` → ``SOXLUSDT-PERP``），与现货 ``SOXLBUSDT`` 等分开，不会覆盖现货档。
5m / 10m 两档都写 ``market.bars``，freq 记 ``5m`` / ``10m``。

    uv run dataprice perp-backfill --symbol SOXLUSDT --start 2026-05-15

再拉一次幂等：ReplacingMergeTree 按入库时间覆盖同一根。不读 API key。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime

from dataprice.config import Settings
from dataprice.contracts import Bar, require_name
from dataprice.feed.binance_history import insert_bars
from dataprice.feed.binance_klines import aggregate_10m
from dataprice.feed.binance_rest import GetJson, fetch_perp_klines
from dataprice.market.repo import MarketRepository, market_session
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

PERP_INTERVAL = "5m"
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{5,20}$")


@dataclass(frozen=True)
class PerpBackfillResult:
    symbol: str
    bars_5m: int
    bars_10m: int
    first_open: datetime | None
    last_open: datetime | None


def backfill_perp(
    symbol: str,
    *,
    interval: str = PERP_INTERVAL,
    start: datetime,
    end: datetime | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
    repo: MarketRepository | None = None,
    get_json: GetJson | None = None,
    sleep_s: float = 0.05,
) -> PerpBackfillResult:
    """拉合约 5m → 合成 10m → 两档都写 market.bars（标的加 -PERP 后缀）。

    ``end`` 缺省到 ``now``。只收已完成根；上市前没有数据的时段自然为空。
    """
    base = require_name(symbol, "标的").strip()
    if base.endswith("-PERP"):
        base = base[: -len("-PERP")]
    if _SYMBOL_RE.fullmatch(base) is None:
        raise ValueError(f"Binance 合约标的应为大写字母数字（如 SOXLUSDT），收到 {symbol!r}")
    if interval != PERP_INTERVAL:
        raise ValueError("目前只下载 5m。10m 由两根 5m 合成，不单独下")
    start = ensure_aware(start)
    now = ensure_aware(now or datetime.now(UTC))
    end = ensure_aware(end) if end is not None else now
    if start >= end:
        raise ValueError("start 必须早于 end")
    stored_symbol = f"{base}-PERP"
    bars = fetch_perp_klines(
        base,
        interval=interval,
        start=start,
        end=end,
        now=now,
        get_json=get_json,
        sleep_s=sleep_s,
    )
    if not bars:
        raise RuntimeError(
            f"{stored_symbol} 没有取到 5m K 线（{start:%Y-%m-%d} → {end:%Y-%m-%d}）。"
            "检查标的在币安合约的上市时间"
        )
    bars = [replace(bar, symbol=stored_symbol) for bar in bars]
    tens = aggregate_10m(bars)
    stored_5m = _store(bars, repo=repo, settings=settings)
    stored_10m = _store(tens, repo=repo, settings=settings) if tens else 0
    log.info(
        "%s 合约写入 5m %s 根、10m %s 根，%s → %s",
        stored_symbol,
        stored_5m,
        stored_10m,
        bars[0].exchange_ts.isoformat(),
        bars[-1].exchange_ts.isoformat(),
    )
    return PerpBackfillResult(
        symbol=stored_symbol,
        bars_5m=stored_5m,
        bars_10m=stored_10m,
        first_open=bars[0].exchange_ts,
        last_open=bars[-1].exchange_ts,
    )


def _store(
    rows: list[Bar],
    *,
    repo: MarketRepository | None,
    settings: Settings | None,
) -> int:
    if repo is not None:
        return insert_bars(repo, rows)
    with market_session(settings) as session:
        return insert_bars(session, rows)
