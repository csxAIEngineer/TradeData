"""月分区表按年分批写入，避免单块超过 100 个分区。不连 ClickHouse。"""

from datetime import date

import pandas as pd

from dataprice.market.repo import MarketRepository


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, pd.DataFrame]] = []

    def insert_df(self, table: str, frame: pd.DataFrame) -> None:
        self.calls.append((table, frame))


def test_macro_daily_spans_decades_in_yearly_chunks():
    client = _Client()
    repo = MarketRepository(client)
    frame = pd.DataFrame(
        {
            "series_id": ["tips_10y"] * 4,
            "obs_date": [date(2003, 1, 2), date(2003, 6, 3), date(2004, 1, 2), date(2026, 12, 1)],
            "close": [1.0, 2.0, 3.0, 4.0],
            "source": ["fred"] * 4,
        }
    )
    assert repo.insert_macro_daily(frame) == 4
    assert [table for table, _ in client.calls] == ["macro_daily"] * 3
    for _table, chunk in client.calls:
        years = {obs.year for obs in chunk["obs_date"]}
        assert len(years) == 1
    assert sum(len(chunk) for _table, chunk in client.calls) == 4


def test_gate_table_chunks_by_effective_date_year():
    client = _Client()
    repo = MarketRepository(client)
    frame = pd.DataFrame(
        {
            "version": ["v0.1"] * 3,
            "effective_date": [date(2025, 12, 31), date(2026, 1, 1), date(2026, 6, 1)],
            "gate": [1, 0, 1],
        }
    )
    assert repo.insert_factor_macro_gate(frame) == 3
    assert len(client.calls) == 2
    assert all(table == "factor_macro_gate" for table, _ in client.calls)


def test_empty_frame_writes_nothing():
    client = _Client()
    repo = MarketRepository(client)
    assert repo.insert_macro_daily(pd.DataFrame()) == 0
    assert repo.insert_factor_macro_gate(pd.DataFrame()) == 0
    assert client.calls == []
