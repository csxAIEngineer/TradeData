"""把 freqtrade 的 feather 数据一次性迁入 ClickHouse。

    uv run dataprice ft-import --source ../freqtrade/user_data/data/binance/futures

合约标的加 ``-PERP`` 后缀（``BTC_USDT_USDT`` → ``BTCUSDT-PERP``），与现货
``BTCUSDT``/``SOXLBUSDT`` 区分。三类文件：

- ``*-futures.feather`` → ``market.bars``（1h 记 60m，4h 记 4h）
- ``*-mark.feather`` → ``market.mark_bars``（标记价，强平建模用）
- ``*-funding_rate.feather`` → ``market.funding_rates``

幂等：ReplacingMergeTree 按入库时间覆盖同一根。坏行跳过并计数，不中断。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

from dataprice.config import Settings
from dataprice.contracts import Bar
from dataprice.feed.binance_history import insert_bars
from dataprice.market.repo import MarketRepository, market_session
from dataprice.market.validate import validate_bar
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

FT_FREQ = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "4h": "4h", "1d": "1d"}
_MARK_COLUMNS = ["symbol", "exchange_ts", "ingest_ts", "open", "high", "low", "close"]
_FUNDING_COLUMNS = ["symbol", "exchange_ts", "ingest_ts", "funding_rate"]


@dataclass(frozen=True)
class FtFile:
    path: Path
    symbol: str
    freq: str | None
    kind: str


def perp_symbol(pair_token: str) -> str:
    """``BTC_USDT_USDT`` → ``BTCUSDT-PERP``。"""
    parts = pair_token.split("_")
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"不认识 freqtrade 标的: {pair_token}")
    return f"{parts[0]}{parts[1]}-PERP"


def parse_ft_file(path: Path) -> FtFile | None:
    stem = path.stem
    pieces = stem.split("-")
    if len(pieces) != 3 or path.suffix != ".feather":
        return None
    pair_token, tf, kind = pieces
    if kind not in ("futures", "mark", "funding_rate"):
        return None
    if kind == "futures":
        if tf not in FT_FREQ:
            return None
        freq = FT_FREQ[tf]
    else:
        if tf not in FT_FREQ:
            return None
        freq = FT_FREQ[tf]
    try:
        symbol = perp_symbol(pair_token)
    except ValueError:
        return None
    return FtFile(path=path, symbol=symbol, freq=freq, kind=kind)


def bars_from_frame(
    frame: pd.DataFrame, *, symbol: str, freq: str, received_at: datetime
) -> tuple[list[Bar], int]:
    """feather 帧 → Bar 列表。坏行跳过并计数。"""
    received_at = ensure_aware(received_at)
    bars: list[Bar] = []
    skipped = 0
    for row in frame.itertuples(index=False):
        try:
            stamp = pd.Timestamp(row.date)
            if stamp.tzinfo is None:
                stamp = stamp.tz_localize("UTC")
            exchange_ts = stamp.to_pydatetime().astimezone(UTC)
            bar = Bar(
                symbol=symbol,
                freq=freq,
                exchange_ts=exchange_ts,
                local_recv_ts=received_at,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume),
                amount=0.0,
            )
            bars.append(validate_bar(bar))
        except (TypeError, ValueError, AttributeError):
            skipped += 1
    return bars, skipped


def import_ft_data(
    source: Path,
    *,
    settings: Settings | None = None,
    repo: MarketRepository | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """迁移目录下全部 feather。返回各类写入行数。"""
    source = Path(source)
    if not source.is_dir():
        raise FileNotFoundError(f"数据目录不存在: {source}")
    received_at = ensure_aware(now or datetime.now(UTC))
    files = [ft for path in sorted(source.glob("*.feather")) if (ft := parse_ft_file(path))]
    if not files:
        raise RuntimeError(f"{source} 下没有可迁移的 feather 文件")
    counts = {"bars": 0, "mark": 0, "funding": 0, "skipped": 0}
    with _session(repo, settings) as session:
        for ft in files:
            frame = pd.read_feather(ft.path)
            if ft.kind == "futures":
                bars, skipped = bars_from_frame(
                    frame, symbol=ft.symbol, freq=ft.freq, received_at=received_at
                )
                counts["skipped"] += skipped
                if bars:
                    counts["bars"] += insert_bars(session, bars)
            elif ft.kind == "mark":
                mark = _mark_frame(frame, ft.symbol, received_at)
                counts["mark"] += session.insert_mark_bars(mark)
            else:
                funding = _funding_frame(frame, ft.symbol, received_at)
                counts["funding"] += session.insert_funding_rates(funding)
            log.info("已迁 %s (%s %s)", ft.path.name, ft.symbol, ft.kind)
    return counts


def _mark_frame(frame: pd.DataFrame, symbol: str, received_at: datetime) -> pd.DataFrame:
    rows = []
    for row in frame.itertuples(index=False):
        stamp = pd.Timestamp(row.date)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        rows.append(
            (
                symbol,
                stamp.to_pydatetime().astimezone(UTC),
                received_at,
                float(row.open),
                float(row.high),
                float(row.low),
                float(row.close),
            )
        )
    return pd.DataFrame(rows, columns=_MARK_COLUMNS)


def _funding_frame(frame: pd.DataFrame, symbol: str, received_at: datetime) -> pd.DataFrame:
    rows = []
    for row in frame.itertuples(index=False):
        stamp = pd.Timestamp(row.date)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        rows.append(
            (symbol, stamp.to_pydatetime().astimezone(UTC), received_at, float(row.funding_rate))
        )
    return pd.DataFrame(rows, columns=_FUNDING_COLUMNS)


class _session:
    def __init__(self, repo: MarketRepository | None, settings: Settings | None) -> None:
        self._repo = repo
        self._settings = settings
        self._cm = None

    def __enter__(self) -> MarketRepository:
        if self._repo is not None:
            return self._repo
        self._cm = market_session(self._settings)
        return self._cm.__enter__()

    def __exit__(self, *exc) -> None:
        if self._cm is not None:
            self._cm.__exit__(*exc)
