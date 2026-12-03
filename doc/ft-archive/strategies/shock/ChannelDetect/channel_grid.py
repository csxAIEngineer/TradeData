"""Working entry point for the price-channel book.

Edits belong in Sma Channel Strategy V1.1 (``sma_channel_strategy_v1_1``).
Sma Channel Strategy V1.0 is frozen in ``sma_channel_strategy_v1_0``.
"""

from ChannelDetect.sma_channel_strategy_v1_1 import (
    MAX_SIDE_EXPOSURE,
    NAME,
    block_bootstrap,
    simulate,
    summarize_monte_carlo,
)

__all__ = [
    "NAME",
    "MAX_SIDE_EXPOSURE",
    "simulate",
    "block_bootstrap",
    "summarize_monte_carlo",
]
