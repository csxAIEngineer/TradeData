"""SOX 做多马丁网格的锁死参数（当前 v0.2 全范围预留网格）。

设计契约见 doc/sox_martin_v0.md。只做多、永不止损、每单独立 TP、全仓强平建模。

v0.2（range_mode="full"，用户修正）：档位锚定全范围——P0 = 交易窗口第一根 bar 收盘
（固定不重锚），rung_k = P0 × ladder_fractions[k]（默认 0.2/0.4/0.6/0.8/1.0，覆盖
0→P0，顶档=P0 开局即成交），档位不随 mid/width 滚动。每档预算 = 初始权益 ×
max_total_leverage / rung_count，**锚定时固定**（TP 利润复利进权益但不改预留预算），
qty = 档预算/档位价（向下取整保证名义≤预算；深档同币量更大，天然马丁）。
TP = entry×(1+tp_pct)，tp_pct 默认 0.05（扫描对象），maker，开盘跳空穿 TP 按 TP 价。
档 TP 后重新武装（档位价不变），价格再次下穿即再买（做T循环）。
**预留保证帽**：总名义帽 = 初始权益（锚定时）× max_total_leverage，固定不随当前权益
浮动——资金费/浮亏造成的权益微降不拒预留档；强平检查仍用当前标记权益
（lev>1 时权益下降使有效杠杆略升、强平略早，预留语义的自然代价）。

v0.1（range_mode="channel"）语义通过 ``v01_params()`` 预设完整复现：通道同源
（mid/width = SMA20 前移一根），买档 down_1..down_5 = mid − k×width 随中枢滚动，
TP = entry + tp_widths×width_at_entry 冻结，每档名义 = 当前权益×lev/5×马丁权重（复利）。

其余两版共用：无斜率门、无日线护栏、无 pause——纯马丁，风控只剩总名义帽和全仓强平
（每根 bar 收盘标记权益 ≤ mmr×总名义 → 全部按收盘 taker+滑点强平，回测终止；
1x 全范围预留在构造上不触发）。成本护栏：TP 距离 ≥ 4×(maker+maker)×entry。

tp_pct / max_total_leverage 是 v0.2 扫描对象（默认 0.05 / 1.0），其余数字锁死。
改规则 = 新版本号 + 新金样。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

SOX_MARTIN_VERSION = "v0.2"
SOX_MARTIN_VERSIONS = ("v0.1", "v0.2")
RANGE_MODES = ("channel", "full")
DEFAULT_LADDER_FRACTIONS = (0.2, 0.4, 0.6, 0.8, 1.0)


@dataclass(frozen=True)
class SoxMartinParams:
    """全部数字。``evaluated_params`` 返回 v0.2 默认值；``v01_params`` 复现 v0.1。"""

    length: int = 20
    rung_count: int = 5
    tp_widths: float = 1.0
    max_total_leverage: float = 1.0
    martin_mult: float = 1.0
    mmr: float = 0.005
    cost_multiple: float = 4.0
    fee_maker: float = 0.0002
    fee_taker: float = 0.0005
    slippage_bps: float = 2.0
    equity: Decimal = Decimal("1000")
    range_mode: str = "full"
    ladder_fractions: tuple[float, ...] = DEFAULT_LADDER_FRACTIONS
    tp_pct: float = 0.05
    version: str = SOX_MARTIN_VERSION

    def __post_init__(self) -> None:
        if self.length < 1:
            raise ValueError("length 至少为 1")
        if self.rung_count < 1:
            raise ValueError("rung_count 至少为 1")
        if self.tp_widths <= 0:
            raise ValueError("tp_widths 必须为正")
        if self.max_total_leverage <= 0:
            raise ValueError("max_total_leverage 必须为正")
        if self.martin_mult < 1:
            raise ValueError("martin_mult 至少为 1（1=等权，>1=加倍马丁）")
        if not 0 <= self.mmr < 1:
            raise ValueError("mmr 必须在 [0, 1) 内")
        if self.cost_multiple < 0:
            raise ValueError("cost_multiple 不能为负")
        if self.fee_maker < 0 or self.fee_taker < 0 or self.slippage_bps < 0:
            raise ValueError("费用和滑点不能为负")
        if self.equity <= 0:
            raise ValueError("equity 必须为正")
        if self.range_mode not in RANGE_MODES:
            raise ValueError(f"range_mode 只能是 {RANGE_MODES}")
        if self.tp_pct <= 0:
            raise ValueError("tp_pct 必须为正")
        if len(self.ladder_fractions) != self.rung_count:
            raise ValueError("ladder_fractions 长度必须等于 rung_count")
        prev = 0.0
        for f in self.ladder_fractions:
            if not 0 < f <= 1:
                raise ValueError("ladder_fractions 必须在 (0, 1] 内（覆盖 0→P0）")
            if f <= prev:
                raise ValueError("ladder_fractions 必须严格递增（k=1 最深，k=rung_count 顶档）")
            prev = f
        if self.version not in SOX_MARTIN_VERSIONS:
            raise ValueError(f"版本只能是 {SOX_MARTIN_VERSIONS}")


def evaluated_params() -> SoxMartinParams:
    """锁死的 v0.2 全范围预留网格。不要按回测成交改这些数（tp_pct/max_total_leverage 是显式扫描对象）。

    P0 = 交易窗口第一根 bar 收盘（固定不重锚）；rung_k = P0 × ladder_fractions[k]，
    默认 (0.2, 0.4, 0.6, 0.8, 1.0)——覆盖 0→P0 全范围，顶档=P0 开局即成交，不随中枢滚动。
    每档预算 = 初始权益 × 1.0 / 5，锚定时固定（TP 利润复利进权益但不改预留）；
    qty = 档预算/档位价。TP = entry × (1 + 0.05)（冻结，maker）；开盘跳空穿 TP 按 TP 价。
    档 TP 后重新武装（档位价不变），再次下穿即再买。永不止损。
    总名义帽 = 初始权益（锚定时）× 1.0 固定（预留保证）；当前标记权益 ≤ 0.005×总名义
    → 全仓 taker+滑点强平，回测终止（1x 构造上不触发）。成本护栏：TP 距离 ≥ 4×(maker+maker)×entry。
    """
    return SoxMartinParams()


def v01_params(**overrides: Any) -> SoxMartinParams:
    """v0.1 预设：channel 档位（mid−k×width 随中枢滚动）+ width TP，完整复现旧金样。

    每档名义 = 当前权益×lev/5×归一化马丁权重（复利）；TP = entry + tp_widths×width_at_entry。
    v0.1 金样与旧单测用它构造，冻结值一字不动。
    """
    return SoxMartinParams(range_mode="channel", version="v0.1", **overrides)


__all__ = [
    "DEFAULT_LADDER_FRACTIONS",
    "RANGE_MODES",
    "SOX_MARTIN_VERSION",
    "SOX_MARTIN_VERSIONS",
    "SoxMartinParams",
    "evaluated_params",
    "v01_params",
]