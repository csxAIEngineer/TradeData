"""ClickHouse 批量写入和区间查询。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Iterator, Sequence

import clickhouse_connect
import pandas as pd
from clickhouse_connect.driver.client import Client

from dataprice.buffer import BatchBuffer
from dataprice.config import Settings, get_settings
from dataprice.contracts import Bar, BookQuote, TakerFlow, Tick
from dataprice.market.validate import validate_bar, validate_quote, validate_taker_flow, validate_tick
from dataprice.timeutil import clock_ns, ensure_aware

_BAR_COLUMNS = [
    "symbol",
    "freq",
    "exchange_ts",
    "local_recv_ts",
    "ingest_ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
]

_TICK_COLUMNS = [
    "symbol",
    "trade_id",
    "exchange_ts",
    "local_recv_ts",
    "ingest_ts",
    "price",
    "volume",
    "side",
]

_QUOTE_COLUMNS = [
    "symbol",
    "source",
    "exchange_ts",
    "local_recv_ts",
    "ingest_ts",
    "bid",
    "ask",
    "price",
    "spread_bps",
]

_FLOW_COLUMNS = [
    "symbol",
    "source",
    "freq",
    "exchange_ts",
    "local_recv_ts",
    "ingest_ts",
    "buy_volume",
    "sell_volume",
    "volume",
    "trade_count",
]


class MarketRepository:
    def __init__(self, client: Client) -> None:
        self._client = client

    def insert_bars(self, bars: Sequence[Bar]) -> int:
        if not bars:
            return 0
        frame = _bars_frame([validate_bar(bar) for bar in bars])
        self._client.insert_df("bars", frame)
        return len(frame)

    def insert_ticks(self, ticks: Sequence[Tick]) -> int:
        if not ticks:
            return 0
        frame = _ticks_frame([validate_tick(tick) for tick in ticks])
        self._client.insert_df("ticks", frame)
        return len(frame)

    def insert_quotes(self, quotes: Sequence[BookQuote]) -> int:
        if not quotes:
            return 0
        frame = _quotes_frame([validate_quote(quote) for quote in quotes])
        self._client.insert_df("quotes", frame)
        return len(frame)

    def insert_quotes_validated(self, quotes: Sequence[BookQuote]) -> int:
        """供已逐条 validate_quote 的调用方（feed runner）使用，跳过重复校验。

        帧构造、时间戳转换与 insert_quotes 完全一致；未校验的调用方仍应走 insert_quotes。
        """
        if not quotes:
            return 0
        frame = _quotes_frame(quotes)
        self._client.insert_df("quotes", frame)
        return len(frame)

    def insert_taker_flow(self, rows: Sequence[TakerFlow]) -> int:
        if not rows:
            return 0
        frame = _flow_frame([validate_taker_flow(row) for row in rows])
        self._client.insert_df("taker_flow", frame)
        return len(frame)

    def query_bars(
        self,
        symbols: Sequence[str],
        freq: str,
        start: datetime,
        end: datetime,
    ) -> pd.DataFrame:
        if not symbols:
            raise ValueError("symbols 不能为空")
        ensure_aware(start)
        ensure_aware(end)
        frame = self._client.query_df(
            """
            SELECT symbol, freq, exchange_ts, local_recv_ts, ingest_ts,
                   open, high, low, close, volume, amount
            FROM bars FINAL
            WHERE freq = {freq:String}
              AND symbol IN {symbols:Array(String)}
              AND exchange_ts >= {start:DateTime64(9, 'UTC')}
              AND exchange_ts < {end:DateTime64(9, 'UTC')}
            ORDER BY symbol, exchange_ts
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={
                "freq": freq,
                "symbols": list(symbols),
                "start": _utc_naive(start),
                "end": _utc_naive(end),
            },
        )
        return _localize(frame)

    def query_ticks(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
    ) -> pd.DataFrame:
        if not symbols:
            raise ValueError("symbols 不能为空")
        ensure_aware(start)
        ensure_aware(end)
        frame = self._client.query_df(
            """
            SELECT symbol, trade_id, exchange_ts, local_recv_ts, ingest_ts,
                   price, volume, side
            FROM ticks FINAL
            WHERE symbol IN {symbols:Array(String)}
              AND exchange_ts >= {start:DateTime64(9, 'UTC')}
              AND exchange_ts < {end:DateTime64(9, 'UTC')}
            ORDER BY symbol, exchange_ts, trade_id
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={
                "symbols": list(symbols),
                "start": _utc_naive(start),
                "end": _utc_naive(end),
            },
        )
        return _localize(frame)

    def query_quotes(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
    ) -> pd.DataFrame:
        if not symbols:
            raise ValueError("symbols 不能为空")
        ensure_aware(start)
        ensure_aware(end)
        frame = self._client.query_df(
            """
            SELECT symbol, source, exchange_ts, local_recv_ts, ingest_ts,
                   bid, ask, price, spread_bps
            FROM quotes FINAL
            WHERE symbol IN {symbols:Array(String)}
              AND exchange_ts >= {start:DateTime64(9, 'UTC')}
              AND exchange_ts < {end:DateTime64(9, 'UTC')}
            ORDER BY symbol, source, exchange_ts, local_recv_ts
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={
                "symbols": list(symbols),
                "start": _utc_naive(start),
                "end": _utc_naive(end),
            },
        )
        return _localize(frame)

    def query_taker_flow(
        self,
        symbols: Sequence[str],
        freq: str,
        start: datetime,
        end: datetime,
        *,
        source: str,
    ) -> pd.DataFrame:
        if not symbols:
            raise ValueError("symbols 不能为空")
        ensure_aware(start)
        ensure_aware(end)
        frame = self._client.query_df(
            """
            SELECT symbol, source, freq, exchange_ts, local_recv_ts, ingest_ts,
                   buy_volume, sell_volume, volume, trade_count
            FROM taker_flow FINAL
            WHERE freq = {freq:String}
              AND source = {source:String}
              AND symbol IN {symbols:Array(String)}
              AND exchange_ts >= {start:DateTime64(9, 'UTC')}
              AND exchange_ts < {end:DateTime64(9, 'UTC')}
            ORDER BY symbol, exchange_ts
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={
                "freq": freq,
                "source": source,
                "symbols": list(symbols),
                "start": _utc_naive(start),
                "end": _utc_naive(end),
            },
        )
        return _localize(frame)

    def insert_macro_daily(self, frame: pd.DataFrame) -> int:
        return self._insert_by_year("macro_daily", frame, "obs_date")

    def insert_factor_macro_gate(self, frame: pd.DataFrame) -> int:
        return self._insert_by_year("factor_macro_gate", frame, "effective_date")

    def _insert_by_year(self, table: str, frame: pd.DataFrame, date_col: str) -> int:
        """按年分批写入月分区表。

        宏观历史一次回补横跨几十年（几百个月分区），单个 INSERT 块超过
        ClickHouse ``max_partitions_per_insert_block``（默认 100）会被拒绝。
        按年切块后每块至多 12 个分区，保留服务端守卫不动。
        """
        if frame.empty:
            return 0
        years = pd.to_datetime(frame[date_col]).dt.year
        total = 0
        for year in sorted(years.unique()):
            chunk = frame.loc[years == year]
            self._client.insert_df(table, chunk)
            total += len(chunk)
        return total

    def query_macro_daily(self, start: date, end: date) -> pd.DataFrame:
        """``end`` 不含。给 MacroGate 的原始日频。"""
        return self._client.query_df(
            """
            SELECT series_id, obs_date, close, source
            FROM macro_daily FINAL
            WHERE obs_date >= {start:Date}
              AND obs_date < {end:Date}
            ORDER BY series_id, obs_date
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={"start": start, "end": end},
        )

    def query_factor_macro_gate(self, version: str, start: date, end: date) -> pd.DataFrame:
        """读合成的门。``end`` 不含。"""
        return self._client.query_df(
            """
            SELECT version, effective_date, obs_date, score, gate,
                   level_dxy, level_tips_10y, level_hy_oas, level_vix,
                   component_dxy, component_tips_10y, component_hy_oas, component_vix
            FROM factor_macro_gate FINAL
            WHERE version = {version:String}
              AND effective_date >= {start:Date}
              AND effective_date < {end:Date}
            ORDER BY effective_date
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={"version": version, "start": start, "end": end},
        )

    def insert_mark_bars(self, frame: pd.DataFrame) -> int:
        if frame.empty:
            return 0
        return self._insert_by_year("mark_bars", frame, "exchange_ts")

    def insert_funding_rates(self, frame: pd.DataFrame) -> int:
        if frame.empty:
            return 0
        return self._insert_by_year("funding_rates", frame, "exchange_ts")

    def query_mark_bars(self, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
        ensure_aware(start)
        ensure_aware(end)
        frame = self._client.query_df(
            """
            SELECT symbol, exchange_ts, open, high, low, close
            FROM mark_bars FINAL
            WHERE symbol = {symbol:String}
              AND exchange_ts >= {start:DateTime64(9, 'UTC')}
              AND exchange_ts < {end:DateTime64(9, 'UTC')}
            ORDER BY exchange_ts
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={
                "symbol": symbol,
                "start": _utc_naive(start),
                "end": _utc_naive(end),
            },
        )
        return _localize(frame)

    def query_funding_rates(self, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
        ensure_aware(start)
        ensure_aware(end)
        frame = self._client.query_df(
            """
            SELECT symbol, exchange_ts, funding_rate
            FROM funding_rates FINAL
            WHERE symbol = {symbol:String}
              AND exchange_ts >= {start:DateTime64(9, 'UTC')}
              AND exchange_ts < {end:DateTime64(9, 'UTC')}
            ORDER BY exchange_ts
            SETTINGS do_not_merge_across_partitions_select_final = 1
            """,
            parameters={
                "symbol": symbol,
                "start": _utc_naive(start),
                "end": _utc_naive(end),
            },
        )
        return _localize(frame)

    def delete_symbol(self, table: str, symbol: str) -> None:
        if table not in ("bars", "ticks", "quotes", "taker_flow"):
            raise ValueError(table)
        self._client.command(
            f"DELETE FROM {table} WHERE symbol = {{symbol:String}}",
            parameters={"symbol": symbol},
        )


def flush_bars(buffer: BatchBuffer[Bar], repo: MarketRepository) -> int:
    rows = buffer.take()
    if not rows:
        return 0
    try:
        return repo.insert_bars(rows)
    except Exception:
        buffer.prepend(rows)
        raise


def flush_ticks(buffer: BatchBuffer[Tick], repo: MarketRepository) -> int:
    rows = buffer.take()
    if not rows:
        return 0
    try:
        return repo.insert_ticks(rows)
    except Exception:
        buffer.prepend(rows)
        raise


def flush_quotes(buffer: BatchBuffer[BookQuote], repo: MarketRepository) -> int:
    rows = buffer.take()
    if not rows:
        return 0
    try:
        return repo.insert_quotes(rows)
    except Exception:
        buffer.prepend(rows)
        raise


def _bars_frame(bars: Sequence[Bar]) -> pd.DataFrame:
    ingest = _ns_to_utc(clock_ns())
    return _utc_columns(pd.DataFrame(
        [
            (
                bar.symbol,
                bar.freq,
                bar.exchange_ts,
                bar.local_recv_ts,
                ingest,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
                bar.amount,
            )
            for bar in bars
        ],
        columns=_BAR_COLUMNS,
    ))


def _ticks_frame(ticks: Sequence[Tick]) -> pd.DataFrame:
    ingest = _ns_to_utc(clock_ns())
    return _utc_columns(pd.DataFrame(
        [
            (
                tick.symbol,
                tick.trade_id,
                tick.exchange_ts,
                tick.local_recv_ts,
                ingest,
                tick.price,
                tick.volume,
                tick.side,
            )
            for tick in ticks
        ],
        columns=_TICK_COLUMNS,
    ))


def _flow_frame(rows: Sequence[TakerFlow]) -> pd.DataFrame:
    ingest = _ns_to_utc(clock_ns())
    return _utc_columns(pd.DataFrame(
        [
            (
                row.symbol,
                row.source,
                row.freq,
                row.exchange_ts,
                row.local_recv_ts,
                ingest,
                row.buy_volume,
                row.sell_volume,
                row.volume,
                row.trade_count,
            )
            for row in rows
        ],
        columns=_FLOW_COLUMNS,
    ))


def _quotes_frame(quotes: Sequence[BookQuote]) -> pd.DataFrame:
    ingest = _ns_to_utc(clock_ns())
    return _utc_columns(pd.DataFrame(
        [
            (
                quote.symbol,
                quote.source,
                quote.exchange_ts,
                quote.local_recv_ts,
                ingest,
                quote.bid,
                quote.ask,
                quote.price,
                quote.spread_bps,
            )
            for quote in quotes
        ],
        columns=_QUOTE_COLUMNS,
    ))


def _utc_columns(frame: pd.DataFrame) -> pd.DataFrame:
    """写入侧按列向量化转 UTC，保持纳秒精度；朴素时间仍然拒绝。"""
    for column in ("exchange_ts", "local_recv_ts"):
        values = frame[column]
        if not values.map(lambda v: getattr(v, "tzinfo", None) is not None).all():
            raise ValueError("时间戳必须带时区")
        frame[column] = pd.to_datetime(values, utc=True)
    return frame


def _ns_to_utc(ns: int) -> pd.Timestamp:
    return pd.Timestamp(int(ns), tz="UTC")


def _utc_naive(value: datetime) -> datetime:
    """clickhouse-connect 的 DateTime64 参数用 UTC 无时区 datetime。"""
    aware = ensure_aware(value).astimezone(timezone.utc)
    return aware.replace(tzinfo=None)


def _localize(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame
    for column in ("exchange_ts", "local_recv_ts", "ingest_ts"):
        if column not in frame.columns:
            continue
        dtype = frame[column].dtype
        if isinstance(dtype, pd.DatetimeTZDtype) and str(dtype.tz) == "UTC":
            continue
        frame[column] = pd.to_datetime(frame[column], utc=True)
    return frame


@contextmanager
def market_session(settings: Settings | None = None) -> Iterator[MarketRepository]:
    settings = settings or get_settings()
    client = clickhouse_connect.get_client(
        host=settings.clickhouse_host,
        port=settings.clickhouse_http_port,
        username=settings.clickhouse_user,
        password=settings.clickhouse_password,
        database=settings.clickhouse_db,
    )
    try:
        yield MarketRepository(client)
    finally:
        client.close()
