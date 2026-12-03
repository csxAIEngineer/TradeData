"""马丁网格档位与权重。纯函数，不连数据库。

通道指标与 sox_channel/sox_grid 同源（mid/width 都是 SMA20 前移一根），直接复用
``channel_series``；路径分段/下穿判定复用 sox_grid 的 ``segments``/``entry_crosses``。
**无斜率门**：不用 grid_series 的 in_range 判定，通道有值即可挂档。

马丁权重：w_k = m^(k-1) 归一化到 **均值 1**（Σw = rung_count），保证总名义
= 权益×max_total_leverage。m=1 等权（每档 w=1 → 名义 = 权益×lev/rung_count）；
m>1 深档加倍、浅档减缩——真正的马丁，总部署不变，参数保留默认不启用。

成本护栏与 sox_grid 不同：这里比较的是 **TP 距离**（tp_widths×width_at_entry）
≥ cost_multiple×(maker+maker)×entry，不满足该档不挂。
"""

from __future__ import annotations

from decimal import Decimal

from dataprice.contracts import q_px
from dataprice.strategy.sox_channel.channel import ChannelPoint, channel_series
from dataprice.strategy.sox_grid.grid import entry_crosses, rung_level, segments


def martin_weights(mult: float, rung_count: int) -> tuple[Decimal, ...]:
    """归一化马丁权重（均值 1）：w_k = m^(k-1) × rung_count / Σ_j m^(j-1)。

    m=1 → 全 1（每档名义 = 权益×lev/rung_count，总名义 = 权益×lev）；
    m>1 → 深档加倍、浅档减缩，Σw = rung_count 保持总部署不变。
    """
    if rung_count < 1:
        raise ValueError("rung_count 至少为 1")
    if mult < 1:
        raise ValueError("martin_mult 至少为 1")
    m = Decimal(str(mult))
    raw = [m ** (k - 1) for k in range(1, rung_count + 1)]
    total = sum(raw)
    return tuple(w * Decimal(rung_count) / total for w in raw)


def buy_rung(mid: Decimal, width: Decimal, k: int) -> Decimal:
    """买档 down_k = mid − k×width（只做多，没有卖档）。"""
    return rung_level(mid, width, "buy", k)


def tp_cost_guard_ok(tp_dist: Decimal, entry: Decimal, *, cost_multiple: float, fee_maker: float) -> bool:
    """TP 距离 ≥ cost_multiple×(maker+maker)×entry（entry=档位价）。"""
    min_dist = Decimal(str(cost_multiple)) * Decimal(str(fee_maker + fee_maker)) * entry
    return tp_dist >= min_dist


def tp_price(entry: Decimal, tp_dist: Decimal) -> Decimal:
    """TP = entry + tp_widths×width_at_entry，冻结。"""
    return q_px(entry + tp_dist)


__all__ = [
    "ChannelPoint",
    "buy_rung",
    "channel_series",
    "entry_crosses",
    "martin_weights",
    "segments",
    "tp_cost_guard_ok",
    "tp_price",
]