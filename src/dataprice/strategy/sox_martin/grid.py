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

v0.3 新增：``rung_weights``/``budget_rung_notionals``（凯利预算按权重拆到各档，
weight_decay<1 顶档最大深档递减）；``ema_update``/``trend_healthy``（可选 ema 门与
reanchor 的趋势健康判定，递推只用 ≤t 收盘）。

v0.4 新增：``true_range``/``atr_update``（ATR14 Wilder 递推，tp_mode="atr" 的
TP_distance = max(tp_pct×entry, ATR14_at_entry×atr_tp_mult)，ATR 是价格单位，
进场用前一根收盘后的 ATR，冻结于成交）。guard 门直接复用 sox_channel.daily_guard_map。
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
    equity: Decimal,
    leverage: float,
    rung_count: int,
    mult: float = 1.0,
    weight_decay: float = 1.0,
) -> tuple[Decimal, ...]:
    """v0.2 每档预留预算 = 初始权益 × leverage / rung_count × 权重，锚定时固定。

    TP 利润复利进权益但不改预留预算（保守预留语义）。m=1 等权（每档 20%）；
    m>1 时深档（k 小）拿大权重——与 channel 模式 k 大权重大的方向相反，按深度对齐。
    weight_decay<1（v0.3 可选）：raw_k = (m×decay)^(rung_count−k)，顶档（k 大）权重
    最大、深档递减（文章明确拒绝马丁加倍），归一化均值 1。decay=1 走原路径一字不动。
    """
    if not 0 < weight_decay <= 1:
        raise ValueError("weight_decay 必须在 (0, 1] 内")
    base = equity * Decimal(str(leverage)) / Decimal(rung_count)
    if weight_decay == 1.0:
        weights = martin_weights(mult, rung_count)
        return tuple(base * weights[rung_count - k] for k in range(1, rung_count + 1))
    factor = Decimal(str(mult)) * Decimal(str(weight_decay))
    raw = [factor ** (rung_count - k) for k in range(1, rung_count + 1)]
    total = sum(raw)
    return tuple(base * (w * Decimal(rung_count) / total) for w in raw)


def rung_weights(mult: float, weight_decay: float, rung_count: int) -> tuple[Decimal, ...]:
    """full 模式每档权重（归一化均值 1，Σw = rung_count）。

    raw_k = (mult×weight_decay)^(rung_count−k)：k=1 最深档指数最大，k=rung_count
    顶档指数 0。mult=1/decay=1 → 全 1 等权；decay=0.85 → 顶档最大深档递减（文章口径）；
    mult>1 → 深档加倍（传统马丁，默认不启用）。凯利预算按此权重拆分到各档。
    """
    if rung_count < 1:
        raise ValueError("rung_count 至少为 1")
    if mult < 1:
        raise ValueError("martin_mult 至少为 1")
    if not 0 < weight_decay <= 1:
        raise ValueError("weight_decay 必须在 (0, 1] 内")
    factor = Decimal(str(mult)) * Decimal(str(weight_decay))
    raw = [factor ** (rung_count - k) for k in range(1, rung_count + 1)]
    total = sum(raw)
    return tuple(w * Decimal(rung_count) / total for w in raw)


def channel_rung_weights(mult: float, weight_decay: float, rung_count: int) -> tuple[Decimal, ...]:
    """v0.6 channel 模式凯利权重（归一化均值 1，Σw = rung_count）。

    channel 几何 k=1 是顶档（mid−width，最浅）、k=rung_count 是最深档（与 full 相反）。
    raw_k = (mult×weight_decay)^(k−1)：decay<1 顶档最大深档递减（文章口径），
    mult>1 深档加倍（v0.1 马丁方向）。等价于 full ``rung_weights`` 按深度反转。
    mult=1/decay=1 → 全 1 等权（v0.6 默认）。
    """
    return tuple(reversed(rung_weights(mult, weight_decay, rung_count)))


def budget_rung_notionals(
    budget: Decimal, rung_count: int, mult: float = 1.0, weight_decay: float = 1.0
) -> tuple[Decimal, ...]:
    """v0.3 凯利模式每档名义 = 当前预算 × w_k / rung_count（权重均值 1 → 合计=预算）。

    文章 §5：凯利管总预算，层资金按权重在预算内拆分（暖机 10% 也拆到五层，
    消除「固定预留 > 暖机预算 → 永久空仓 → 无样本」死锁）。引擎再对每档取
    min(此值, v0.2 固定预留预算) 保证不超预留。
    """
    weights = rung_weights(mult, weight_decay, rung_count)
    return tuple(budget * w / Decimal(rung_count) for w in weights)


def ema_update(prev: float | None, close: float, period: int) -> float:
    """EMA 递推：α=2/(period+1)，首根用收盘种子。只用 ≤t 的收盘，无前视。"""
    if period < 1:
        raise ValueError("EMA 周期至少为 1")
    if prev is None:
        return close
    alpha = 2.0 / (period + 1.0)
    return alpha * close + (1.0 - alpha) * prev


def true_range(high: float, low: float, prev_close: float | None) -> float:
    """TR = max(H−L, |H−C_prev|, |L−C_prev|)；首根无前收盘 → H−L。只用 ≤t 数据。"""
    if prev_close is None:
        return high - low
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def atr_update(
    prev_atr: float | None, seed_sum: float, seen: int, tr: float, period: int
) -> tuple[float | None, float]:
    """Wilder ATR 递推（v0.4 tp_mode="atr"，契约注明 Wilder 口径）。

    seen = 已见 TR 根数（不含当前）。返回 (新 ATR, 新种子和)：
    - seen+1 < period：ATR=None（未就绪），种子和累加；
    - seen+1 == period：首根 ATR = 前 period 根 TR 简单均值（Wilder 种子）；
    - 之后：ATR = (prev×(period−1) + TR)/period。
    引擎在 bar 收盘后递推；bar t 的进场用 t−1 收盘后的 ATR（无前视），冻结于成交。
    """
    if period < 1:
        raise ValueError("ATR 周期至少为 1")
    seen += 1
    if seen < period:
        return None, seed_sum + tr
    if seen == period or prev_atr is None:
        return (seed_sum + tr) / period, seed_sum + tr
    return (prev_atr * (period - 1) + tr) / period, seed_sum


def trend_healthy(
    ema_fast: float | None,
    ema_slow: float | None,
    close: float | None,
    bars_seen: int,
    slow_period: int,
) -> bool:
    """趋势健康 = FastEMA ≥ SlowEMA 且 Close ≥ SlowEMA；暖机不足（<slow_period 根）视为不健康。

    引擎在 bar t 的进场判定用 t−1 收盘后的 EMA 状态（避免 bar 内前视）；
    reanchor 在 bar t 收盘判定可用当根收盘（重建只影响后续 bar）。
    """
    if bars_seen < slow_period or ema_fast is None or ema_slow is None or close is None:
        return False
    return ema_fast >= ema_slow and close >= ema_slow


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
    "atr_update",
    "budget_rung_notionals",
    "buy_rung",
    "channel_rung_weights",
    "channel_series",
    "ema_update",
    "entry_crosses",
    "full_budgets",
    "martin_weights",
    "rung_weights",
    "segments",
    "tp_cost_guard_ok",
    "tp_price",
    "trend_healthy",
    "true_range",
]