"""把任意 Binance 现货标的的 K 线写入 ClickHouse ``market.bars``。

面向新上市的代币化股票（如 ``SOXLBUSDT`` / ``SOXSBUSDT``），也适用于其它
有 vision 文件的现货标的。``BTCUSDT`` 仍走 ``binance-backfill``（5m + 合成 10m），
这里拒绝它，避免两条路径写重。

    uv run dataprice bn-backfill --symbol SOXLBUSDT --months 6 --freq 30m --freq 60m

下载走 data.binance.vision 的月文件 / 日文件，校验和与跳过逻辑和 BTC 现货一致。
新标的上市前的月份没有文件，404 记入跳过名单，不中断。周期映射：库里统一记
``5m`` / ``30m`` / ``60m``，vision  URL 里 60m 写成 ``1h``。选 5m 时同时写入
能配齐的 10m（两根 UTC 对齐的 5m 合成，缺一半不生成）。

再拉一次幂等：ReplacingMergeTree 按入库时间覆盖同一根。不读 API key。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from dataprice.config import Settings
from dataprice.contracts import Bar, require_name
from dataprice.feed.binance_history import insert_bars
from dataprice.feed.binance_klines import BINANCE_SPOT, aggregate_10m, parse_spot_kline_zip
from dataprice.feed.flow_history import default_get_bytes
from dataprice.feed.vision import fetch_archives
from dataprice.market.repo import MarketRepository, market_session
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

GetBytes = Callable[[str], bytes | None]
DEFAULT_MONTHS = 6
# 库内周期 -> vision URL 周期。其余周期不支持，避免和策略层的 freq 约定漂移。
VISION_FREQ = {"5m": "5m", "30m": "30m", "60m": "1h"}
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{5,20}$")


@dataclass(frozen=True)
class SpotSymbolResult:
    symbol: str
    written: dict[str, int]
    first_open: datetime | None
    last_open: datetime | None
    skipped: tuple[str, ...]


def backfill_binance_spot(
    *,
    symbol: str,
    freqs: Sequence[str] = ("30m", "60m"),
    months: int = DEFAULT_MONTHS,
    now: datetime | None = None,
    settings: Settings | None = None,
    repo: MarketRepository | None = None,
    get_bytes: GetBytes | None = None,
    sleep_s: float = 0.05,
) -> SpotSymbolResult:
    """拉取并写入。返回每个周期写入的根数（含 5m 合成的 10m）和跳过的文件。"""
    symbol = require_name(symbol, "标的")
    if symbol == "BTCUSDT":
        raise ValueError("BTCUSDT 请用 binance-backfill，避免两条路径写重")
    if _SYMBOL_RE.fullmatch(symbol) is None:
        raise ValueError(f"Binance 现货标的应为大写字母数字（如 SOXLBUSDT），收到 {symbol!r}")
    selected = _freqs(freqs)
    if months < 1:
        raise ValueError("months 必须 >= 1")
    end = ensure_aware(now or datetime.now(UTC))
    start = end - timedelta(days=months * 30)
    fetch = get_bytes or default_get_bytes
    written: dict[str, int] = {}
    skipped: list[str] = []
    first_open: datetime | None = None
    last_open: datetime | None = None
    for freq in selected:
        bars, missed = fetch_symbol_bars(
            symbol=symbol,
            freq=freq,
            start=start,
            end=end,
            get_bytes=fetch,
            sleep_s=sleep_s,
            received_at=end,
        )
        skipped.extend(missed)
        if not bars:
            raise RuntimeError(f"{symbol} {freq} 没有取到 K 线。跳过: {', '.join(missed) or '没有文件'}")
        written[freq] = _store(bars, repo=repo, settings=settings)
        if freq == "5m":
            tens = aggregate_10m(bars)
            if tens:
                written["10m"] = _store(tens, repo=repo, settings=settings)
        first_open = bars[0].exchange_ts if first_open is None else min(first_open, bars[0].exchange_ts)
        last_open = bars[-1].exchange_ts if last_open is None else max(last_open, bars[-1].exchange_ts)
        log.info(
            "%s %s 写入 %s 根，%s → %s",
            symbol,
            freq,
            written[freq],
            bars[0].exchange_ts.isoformat(),
            bars[-1].exchange_ts.isoformat(),
        )
    if skipped:
        log.info("%s 跳过 %s 个缺失文件: %s", symbol, len(skipped), ", ".join(skipped))
    return SpotSymbolResult(
        symbol=symbol,
        written=written,
        first_open=first_open,
        last_open=last_open,
        skipped=tuple(skipped),
    )


def fetch_symbol_bars(
    *,
    symbol: str,
    freq: str,
    start: datetime,
    end: datetime,
    get_bytes: GetBytes,
    sleep_s: float = 0.05,
    received_at: datetime | None = None,
) -> tuple[list[Bar], tuple[str, ...]]:
    """下载一个周期。月文件缺失自动回退日文件；上市前全缺的月份只记月文件名。"""
    if freq not in VISION_FREQ:
        raise ValueError(f"只支持 {', '.join(VISION_FREQ)}，收到 {freq}")
    start = ensure_aware(start)
    end = ensure_aware(end)
    received_at = ensure_aware(received_at or end)
    blobs, skipped = fetch_archives(
        symbol,
        VISION_FREQ[freq],
        start,
        end,
        root=BINANCE_SPOT,
        get_bytes=get_bytes,
        sleep_s=sleep_s,
    )
    collected: list[Bar] = []
    for _url, blob in blobs:
        collected.extend(
            parse_spot_kline_zip(
                blob,
                symbol=symbol,
                freq=freq,
                received_at=received_at,
                start=start,
                end=end,
            )
        )
    return _dedupe(collected), skipped


def _freqs(freqs: Sequence[str]) -> tuple[str, ...]:
    if not freqs:
        raise ValueError("至少要一个周期")
    selected: list[str] = []
    for freq in freqs:
        key = "60m" if freq.strip().lower() in {"1h", "60m", "1hr"} else freq.strip().lower()
        if key not in VISION_FREQ:
            raise ValueError(f"只支持 5m、30m 和 60m（1h），收到 {freq}")
        if key not in selected:
            selected.append(key)
    return tuple(selected)


def _store(
    rows: Sequence[Bar],
    *,
    repo: MarketRepository | None,
    settings: Settings | None,
) -> int:
    if repo is not None:
        return insert_bars(repo, rows)
    with market_session(settings) as session:
        return insert_bars(session, rows)


def _dedupe(rows: Sequence[Bar]) -> list[Bar]:
    by_ts: dict[datetime, Bar] = {}
    for row in rows:
        by_ts[row.exchange_ts] = row
    return [by_ts[key] for key in sorted(by_ts)]
