"""F12：Yahoo 当日临时点只告警不剔除。冻结“今天”，不连接网络。"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

import pytest

import dataprice.strategy.sniper.fetch as fetch

TODAY = date(2026, 1, 7)  # 周三
YESTERDAY = date(2026, 1, 6)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 7, 12, 0, tzinfo=tz or timezone.utc)


def _stamp(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())


def _payload(days):
    return {
        "chart": {
            "result": [
                {
                    "timestamp": [_stamp(d) for d in days],
                    "indicators": {"quote": [{"close": [100.0 + i for i in range(len(days))]}]},
                }
            ]
        }
    }


@pytest.fixture()
def frozen(monkeypatch):
    monkeypatch.setattr(fetch, "datetime", _FrozenDatetime)


def test_today_point_warns_but_is_kept(frozen, caplog):
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.fetch"):
        points = fetch.parse_yahoo_chart(_payload([YESTERDAY, TODAY]), "^VIX")
    assert [p.obs_date for p in points] == [YESTERDAY, TODAY]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("当日未收盘" in m and "临时值" in m and "^VIX" in m for m in warnings)


def test_closed_last_day_does_not_warn(frozen, caplog):
    with caplog.at_level(logging.WARNING, logger="dataprice.strategy.sniper.fetch"):
        points = fetch.parse_yahoo_chart(_payload([date(2026, 1, 5), YESTERDAY]), "^VIX")
    assert len(points) == 2
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]