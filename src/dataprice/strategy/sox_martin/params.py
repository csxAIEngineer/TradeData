"""SOX 做多马丁网格 v0.1 的锁死参数。

设计契约见 doc/sox_martin_v0.md。只做多、永不止损、每单独立 TP、全仓强平建模。
通道同源（mid/width = SMA20 前移一根），买档 down_1..down_5，路径下穿 maker 买入，
TP = entry + tp_widths×width_at_entry 冻结，路径上穿 maker 平。无斜率门、无日线护栏、
无 pause——纯马丁，风控只剩总名义帽和全仓强平。

每档名义 = 权益 × max_total_leverage / rung_count × 归一化马丁权重（m^(k-1)，m=1 等权）；
总名义帽 = 权益 × max_total_leverage，超限拒新档；权益复利（每笔 TP 平仓后 += pnl）。
每根 bar 收盘检查标记权益 ≤ mmr×总名义 → 全部按收盘 taker+滑点强平，回测终止。

tp_widths / max_total_leverage 是扫描对象（默认 1.0 / 1.0），其余数字锁死。
改规则 = 新版本号 + 新金样。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

SOX_MARTIN_VERSION = "v0.1"


@dataclass(frozen=True)
class SoxMartinParams:
    """全部数字。``evaluated_params`` 返回 v0.1 默认值。"""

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
        if self.version != SOX_MARTIN_VERSION:
            raise ValueError(f"版本只能是 {SOX_MARTIN_VERSION}")


def evaluated_params() -> SoxMartinParams:
    """锁死的 v0.1。不要按回测成交改这些数（tp_widths/max_total_leverage 是显式扫描对象）。

    买档 down_1..down_5 = mid − k×width，每档一笔，TP 平仓后重新武装需新下穿。
    TP = entry + 1×width_at_entry（冻结，maker）；开盘跳空穿 TP 按 TP 价。永不止损。
    每档名义 = 权益 × 1.0 / 5 × 归一化马丁权重；总名义帽 = 权益 × 1.0。
    标记权益 ≤ 0.005×总名义 → 全仓按收盘 taker+滑点强平，回测终止。
    成本护栏：TP 距离 ≥ 4×(maker+maker)×entry。
    """
    return SoxMartinParams()


__all__ = ["SOX_MARTIN_VERSION", "SoxMartinParams", "evaluated_params"]