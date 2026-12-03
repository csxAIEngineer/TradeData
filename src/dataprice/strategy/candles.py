"""K 线。只有价格和时间，不连数据库。TPO 回测从 ``market.bars`` 读入。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from dataprice.timeutil import ensure_aware


@dataclass(frozen=True)
class Candle:
    """``open_ts`` 是这根 K 线的开盘时间，必须带时区。"""

    open_ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        ensure_aware(self.open_ts)
        if self.high < self.low:
            raise ValueError("high 小于 low")
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise ValueError("open/close 超出 high/low")
        if self.volume < 0:
            raise ValueError("volume 不能为负")


def candles_from_frame(frame: pd.DataFrame) -> list[Candle]:
    """读 ``market.bars`` 查询结果。需要 exchange_ts、open、high、low、close。"""
    if frame.empty:
        return []
    missing = {"exchange_ts", "open", "high", "low", "close"} - set(frame.columns)
    if missing:
        raise ValueError(f"K 线缺少列: {sorted(missing)}")
    volume_col = "volume" if "volume" in frame.columns else None
    candles: list[Candle] = []
    for row in frame.itertuples(index=False):
        ts = row.exchange_ts
        if isinstance(ts, pd.Timestamp):
            ts = ts.to_pydatetime()
        candles.append(
            Candle(
                open_ts=ts,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(getattr(row, volume_col)) if volume_col else 0.0,
            )
        )
    return candles


def assert_sorted(candles: list[Candle] | tuple[Candle, ...]) -> None:
    # 逐对比较，不做 candles[1:] 切片复制；判定与旧 zip 写法一致。
    for index in range(1, len(candles)):
        if candles[index].open_ts <= candles[index - 1].open_ts:
            raise ValueError("K 线必须按 open_ts 严格升序")
