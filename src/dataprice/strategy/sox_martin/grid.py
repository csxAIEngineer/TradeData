"""马丁网格档位与权重。纯函数，不连数据库。

v0.1（channel）：通道指标与 sox_channel/sox_grid 同源（mid/width 都是 SMA20 前移一根），
直接复用 ``channel_series``；买档 = mid − k×width 随中枢滚动。
v0.2（full）：``anchored_rungs`` 锚定全范围——rung_k = P0 × ladder_fractions[k]，
P0 = 交易窗口首根收盘，固定不重锚、不随 mid/width 滚动；``full_budgets`` 每档预留
预算 = 初始权益×lev/rung_count，锚定时固定（TP 利润复利进权益但不改预留）。
路径分段/下穿判定两版都复用 sox_grid 的 ``segments``/``entry_crosses``。
**无斜率门**：不用 grid_series 的 in_range 判定。

马丁权重：w_k = m^(k-1) 归一化到 **均值 1**（Σw = rung_count），保证总名义
= 权益×max_total_leverage。m=1 等权（每档 w=1 → 名义 = 权益×lev/rung_count）；
m>1 深档加倍、浅档减缩——真正的马丁，总部署不变，参数保留默认不启用。
full 模式 k=1 是最深档（fractions 递增），权重按深度反向取（深档拿大权重）。

成本护栏与 sox_grid 不同：这里比较的是 **TP 距离**（channel: tp_widths×width_at_entry；
full: entry×tp_pct）≥ cost_multiple×(maker+maker)×entry，不满足该档不挂。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Sequence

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
    """买档 down_k = mid − k×width（只做多，没有卖档）。v0.1 channel 模式。"""
    return rung_level(mid, width, "buy", k)


def anchored_rungs(p0: Decimal, fractions: Sequence[float]) -> tuple[Decimal, ...]:
    """v0.2 全范围档位：rung_k = P0 × fractions[k]（k=1 最深，末档=顶档）。

    P0 = 交易窗口第一根 bar 收盘，锚定后固定——不随 mid/width 滚动、不重锚。
    默认 fractions (0.2,0.4,0.6,0.8,1.0) 覆盖 0→P0，顶档=P0 开局即成交。
    """
    if p0 <= 0:
        raise ValueError("锚定价 P0 必须为正")
    return tuple(q_px(p0 * Decimal(str(f))) for f in fractions)


def full_budgets(
    equity: Decimal, leverage: float, rung_count: int, mult: float = 1.0
) -> tuple[Decimal, ...]:
    """v0.2 每档预留预算 = 初始权益 × leverage / rung_count × 马丁权重，锚定时固定。

    TP 利润复利进权益但不改预留预算（保守预留语义）。m=1 等权（每档 20%）；
    m>1 时深档（k 小）拿大权重——与 channel 模式 k 大权重大的方向相反，按深度对齐。
    """
    weights = martin_weights(mult, rung_count)
    base = equity * Decimal(str(leverage)) / Decimal(rung_count)
    return tuple(base * weights[rung_count - k] for k in range(1, rung_count + 1))


def tp_cost_guard_ok(tp_dist: Decimal, entry: Decimal, *, cost_multiple: float, fee_maker: float) -> bool:
    """TP 距离 ≥ cost_multiple×(maker+maker)×entry（entry=档位价）。"""
    min_dist = Decimal(str(cost_multiple)) * Decimal(str(fee_maker + fee_maker)) * entry
    return tp_dist >= min_dist


def tp_price(entry: Decimal, tp_dist: Decimal) -> Decimal:
    """TP = entry + tp_widths×width_at_entry，冻结。"""
    return q_px(entry + tp_dist)


__all__ = [
    "ChannelPoint",
    "anchored_rungs",
    "buy_rung",
    "channel_series",
    "entry_crosses",
    "full_budgets",
    "martin_weights",
    "segments",
    "tp_cost_guard_ok",
    "tp_price",
]