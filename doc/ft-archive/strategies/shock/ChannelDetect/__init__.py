"""Price Channel tools for later strategies and charts.

JayRogers High-Low Difference Channels r2. The midline is a moving average of
hl2. Channel width is the same average of high minus the same average of low,
times the multiplier.
"""

from ChannelDetect._gen_price_channel import MA_TYPES, price_channel
from ChannelDetect.sma_channel_strategy_v1_0 import NAME as SMA_CHANNEL_V1_0
from ChannelDetect.sma_channel_strategy_v1_0 import simulate as simulate_sma_channel_v1_0
from ChannelDetect.sma_channel_strategy_v1_1 import NAME as SMA_CHANNEL_V1_1
from ChannelDetect.sma_channel_strategy_v1_1 import simulate as simulate_sma_channel_v1_1

__all__ = [
    "MA_TYPES",
    "price_channel",
    "SMA_CHANNEL_V1_0",
    "SMA_CHANNEL_V1_1",
    "simulate_sma_channel_v1_0",
    "simulate_sma_channel_v1_1",
]
