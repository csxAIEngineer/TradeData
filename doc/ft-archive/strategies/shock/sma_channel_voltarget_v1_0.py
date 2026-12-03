"""sma_channel_strategy_v1_1 的波动率目标杠杆变体。

只覆盖 leverage()；通道几何、进出场、档位、48h 冷静期、费用口径全部继承 v1_1，
原策略文件零改动。

原版杠杆锁 10x，而 5 宽度止损的价格距离随标的波动缩放：SOXL/SOXS 这类 3x ETF
的 width/price ≈ 1.7%，止损距离 ~8.4% 落在 10x 逐仓强平线（~8.6%）之外——
2026-05→12 的合约回测里 13 笔强平把 1000 USDT 打到 0.455。本变体把单笔风险归一化：

    leverage = min(10, 交易所上限, TARGET_STOP_RISK / (RANGE_STOP_WIDTHS × width/mid))

即"5 宽度止损 ≈ 保证金的 25%"在任何标的上恒成立：SOXL 自动降到 ~3x，
BTC（width/price ≈ 0.35%）仍触 10x 上限，与原行为一致。
宽度缺失时保守取 2x。杠杆下限 1x。

注意：名义目标（权益×10/档数）在低杠杆下会受钱包余额封顶，实际总敞口随之下降，
这是风险归一化的自然结果，不是额外改动。
"""

from sma_channel_strategy_v1_1 import (
    MAX_SIDE_EXPOSURE,
    RANGE_STOP_WIDTHS,
    sma_channel_strategy_v1_1,
)

TARGET_STOP_RISK = 0.25
FALLBACK_LEVERAGE = 2.0


class sma_channel_voltarget_v1_0(sma_channel_strategy_v1_1):
    """波动率目标杠杆：止损风险恒定 ≈ 保证金的 25%，其余语义与 v1_1 完全一致。"""

    def leverage(
        self,
        pair: str,
        current_time,
        current_rate: float,
        proposed_leverage: float,
        max_leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        cap = float(min(MAX_SIDE_EXPOSURE, max_leverage))
        width = self._row_value(pair, current_time, "fill_width")
        mid = self._row_value(pair, current_time, "fill_mid") or current_rate
        if width is None or width <= 0 or not mid or mid <= 0:
            return min(FALLBACK_LEVERAGE, cap)
        target = TARGET_STOP_RISK / (RANGE_STOP_WIDTHS * (width / mid))
        return float(max(1.0, min(cap, target)))
