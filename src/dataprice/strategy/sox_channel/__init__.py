"""SOX 通道震荡 v0.1。range 震荡回归中轨、trend 顺势、日线护栏反接飞刀、波动率目标风险。

信号不读数据库。``run_stored_sox_channel`` 才从 ``market.bars``、``market.mark_bars``
和 ``market.funding_rates`` 取数。设计契约见 doc/sox_channel_v0.md。
"""

from dataprice.strategy.sox_channel.backtest import (
    FundingEvent,
    SoxResult,
    SoxTrade,
    run_sox_channel,
    run_stored_sox_channel,
)
from dataprice.strategy.sox_channel.params import SoxChannelParams
from dataprice.strategy.sox_channel.params import evaluated_params as sox_channel_params
from dataprice.strategy.sox_channel.report import format_sox_channel_report

__all__ = [
    "FundingEvent",
    "SoxChannelParams",
    "SoxResult",
    "SoxTrade",
    "format_sox_channel_report",
    "run_sox_channel",
    "run_stored_sox_channel",
    "sox_channel_params",
]
