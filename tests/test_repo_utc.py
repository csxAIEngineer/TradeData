"""repo 时间转换与 FINAL SETTINGS。假 client，不连 ClickHouse。"""

from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from dataprice.contracts import Bar, BookQuote, TakerFlow, Tick
from dataprice.market import repo as repo_mod
from dataprice.market.repo import MarketRepository, _localize

UTC = timezone.utc
SH = timezone(timedelta(hours=8))
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
START = datetime(2024, 1, 1, tzinfo=UTC)
END = datetime(2024, 1, 2, tzinfo=UTC)


class FakeClient:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, pd.DataFrame]] = []
        self.queries: list[tuple[str, dict]] = []

    def insert_df(self, table: str, frame: pd.DataFrame) -> None:
        self.inserts.append((table, frame))

    def query_df(self, sql: str, parameters=None) -> pd.DataFrame:
        self.queries.append((sql, parameters))
        return pd.DataFrame()


def test_all_final_queries_skip_cross_partition_merge():
    client = FakeClient()
    repo = MarketRepository(client)
    repo.query_bars(["BTC-USDT"], "30m", START, END)
    repo.query_ticks(["BTC-USDT"], START, END)
    repo.query_quotes(["BTC-USDT"], START, END)
    repo.query_taker_flow(["BTC-USDT"], "30m", START, END, source="binance-um")
    repo.query_macro_daily(date(2024, 1, 1), date(2024, 1, 2))
    repo.query_factor_macro_gate("v0.1", date(2024, 1, 1), date(2024, 1, 2))
    assert len(client.queries) == 6
    for sql, _ in client.queries:
        assert "FINAL" in sql
        assert "SETTINGS do_not_merge_across_partitions_select_final = 1" in sql
        assert sql.index("ORDER BY") < sql.index("SETTINGS")


def test_localize_returns_utc_frame_without_copy():
    frame = pd.DataFrame(
        {"exchange_ts": pd.to_datetime(["2024-01-01"], utc=True), "x": [1.0]}
    )
    assert _localize(frame) is frame


def test_localize_converts_non_utc_and_naive_preserving_ns():
    ts = pd.Timestamp("2024-01-01 00:00:00.000000001", tz="Asia/Shanghai")
    frame = pd.DataFrame(
        {
            "exchange_ts": pd.Series([ts], dtype=object),
            "local_recv_ts": pd.Series([datetime(2024, 1, 1)], dtype=object),
        }
    )
    out = _localize(frame)
    assert str(out["exchange_ts"].dtype.tz) == "UTC"
    assert int(out["exchange_ts"].iloc[0].value) == int(ts.value)
    assert str(out["local_recv_ts"].dtype.tz) == "UTC"
    assert out["local_recv_ts"].iloc[0] == pd.Timestamp("2024-01-01", tz="UTC")


def test_insert_bars_vectorized_utc_keeps_nanoseconds():
    exchange = pd.Timestamp("2024-01-01 00:00:00.000000001", tz="Asia/Shanghai")
    recv = datetime(2024, 1, 1, 0, 0, 0, 123456, tzinfo=SH)
    bar = Bar("BTC-USDT", "30m", exchange, recv, 10.0, 11.0, 9.0, 10.5, 1.5, 16.2)
    client = FakeClient()
    repo = MarketRepository(client)
    assert repo.insert_bars([bar]) == 1
    table, frame = client.inserts[0]
    assert table == "bars"
    assert str(frame["exchange_ts"].dtype.tz) == "UTC"
    assert int(frame["exchange_ts"].iloc[0].value) == int(exchange.value)
    assert int(frame["local_recv_ts"].iloc[0].value) == int(pd.Timestamp(recv).value)
    assert str(frame["ingest_ts"].dtype.tz) == "UTC"


def test_insert_ticks_handles_mixed_timezones_per_row():
    t1 = Tick(
        "BTC-USDT", "t1", datetime(2024, 1, 1, tzinfo=SH), NOW, 10.0, 1.0, "buy"
    )
    t2 = Tick(
        "BTC-USDT", "t2", NOW, datetime(2024, 1, 1, tzinfo=SH), 10.0, 1.0, "sell"
    )
    client = FakeClient()
    repo = MarketRepository(client)
    assert repo.insert_ticks([t1, t2]) == 2
    _, frame = client.inserts[0]
    expected = pd.Timestamp("2023-12-31 16:00", tz="UTC")  # 2024-01-01 00:00 +08:00
    assert frame["exchange_ts"].iloc[0] == expected
    assert frame["local_recv_ts"].iloc[1] == expected
    assert frame["exchange_ts"].iloc[1] == pd.Timestamp(NOW)


def test_insert_quotes_and_flow_utc_columns():
    quote = BookQuote("BTC-USDT", "okx", datetime(2024, 1, 1, tzinfo=SH), NOW, 10.0, 10.2)
    flow = TakerFlow(
        "BTC-USDT", "binance-um", "30m", datetime(2024, 1, 1, tzinfo=SH), NOW, 1.0, 0.5, 1.5, 3
    )
    client = FakeClient()
    repo = MarketRepository(client)
    assert repo.insert_quotes([quote]) == 1
    assert repo.insert_taker_flow([flow]) == 1
    for _, frame in client.inserts:
        assert str(frame["exchange_ts"].dtype.tz) == "UTC"
        assert frame["exchange_ts"].iloc[0] == pd.Timestamp("2023-12-31 16:00", tz="UTC")


def test_bars_frame_still_rejects_naive_timestamp():
    bar = Bar("BTC-USDT", "30m", datetime(2024, 1, 1), NOW, 10.0, 11.0, 9.0, 10.5, 1.5, 16.2)
    with pytest.raises(ValueError, match="时区"):
        repo_mod._bars_frame([bar])