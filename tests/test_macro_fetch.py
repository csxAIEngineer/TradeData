"""FRED graph CSV 新旧表头都能解析。不访问网络。"""

from datetime import date

import pytest

from dataprice.strategy.sniper.fetch import parse_fred_csv


def test_new_observation_date_header():
    points = parse_fred_csv(
        "DFII10", "observation_date,DFII10\n2026-12-01,1.9\n2026-12-02,.\n2026-12-03,2.0\n"
    )
    assert [(p.obs_date, p.close) for p in points] == [
        (date(2026, 12, 1), 1.9),
        (date(2026, 12, 3), 2.0),
    ]


def test_legacy_date_header_still_works():
    points = parse_fred_csv("DFII10", "DATE,DFII10\n2026-12-01,1.9\n")
    assert len(points) == 1
    assert points[0].close == 1.9


def test_weekend_rows_are_dropped():
    points = parse_fred_csv(
        "DFII10", "observation_date,DFII10\n2026-12-05,1.0\n2026-12-07,1.1\n"
    )
    assert [p.obs_date for p in points] == [date(2026, 12, 7)]


def test_wrong_series_or_missing_date_column_raises():
    with pytest.raises(ValueError, match="FRED CSV"):
        parse_fred_csv("DFII10", "observation_date,VIX\n2026-12-01,1\n")
    with pytest.raises(ValueError, match="FRED CSV"):
        parse_fred_csv("DFII10", "foo,DFII10\n2026-12-01,1\n")
