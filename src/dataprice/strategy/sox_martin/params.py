"""SOX 做多马丁网格的锁死参数（当前 v0.3 凯利资金预算层）。

设计契约见 doc/sox_martin_v0.md。只做多、每单独立 TP、全仓强平建模。

v0.3（凯利预算层 + 风控减仓层，参考 FMZ 文章）：v0.2 全范围预留梯（档价/TP/做T循环/
预留帽）保留，上面加凯利层——每 144 根 bar 采样标记权益（含浮亏）→ unit_r 序列 →
经验凯利 argmax mean(log(1+f×r)) → 折扣后 f_used 决定整套网格当前允许的总资金比例。
**凯利开启时每档名义 = min(当前预算 × 归一化权重/rung_count, v0.2 固定预留预算)**
（文章 §5：层资金按权重在当前总预算内拆分；固定预留 200 > 暖机预算 100 会死锁——
永远拒档→永远空仓→永远无样本。实现定夺 2026-12-03，已报 lead）。
进场门：已有名义 + 新档名义 ≤ min(凯利预算, v0.2 预留帽)，预算不足拒档计 budget_rejects。
采样点名义 > 预算×(1+rebalance_buffer) → 从 entry 最低档逐批 taker+滑点减仓（derisk，
pnl 如实可负）。可选层：weight_decay（0.85=文章衰减权重，顶档最大深档递减，归一化均值 1）、
gate_mode="ema"（EMA20≥EMA50 且 close≥EMA50 才许新档，用前一根收盘判定无前视）、
reanchor（空仓+趋势健康时锚上移现价重建梯，预算/凯利样本延续）。

v0.2（range_mode="full"，kelly_enabled=False）：档位锚定全范围——P0 = 交易窗口第一根
bar 收盘（固定不重锚），rung_k = P0 × ladder_fractions[k]（默认 0.2/0.4/0.6/0.8/1.0，
覆盖 0→P0，顶档=P0 开局即成交），档位不随 mid/width 滚动。每档预算 = 初始权益 ×
max_total_leverage / rung_count，**锚定时固定**（TP 利润复利进权益但不改预留预算），
qty = 档预算/档位价（向下取整保证名义≤预算；深档同币量更大，天然马丁）。
TP = entry×(1+tp_pct)，tp_pct 默认 0.05，maker，开盘跳空穿 TP 按 TP 价。
档 TP 后重新武装（档位价不变），价格再次下穿即再买（做T循环）。
**预留保证帽**：总名义帽 = 初始权益（锚定时）× max_total_leverage，固定不随当前权益
浮动；强平检查仍用当前标记权益。``v02_params()`` 预设完整复现（凯利关闭）。

v0.1（range_mode="channel"）语义通过 ``v01_params()`` 预设完整复现：通道同源
（mid/width = SMA20 前移一根），买档 down_1..down_5 = mid − k×width 随中枢滚动，
TP = entry + tp_widths×width_at_entry 冻结，每档名义 = 当前权益×lev/5×马丁权重（复利）。

共用：无 pause、无日线护栏；网格层无斜率门（v0.3 可选 ema 门是凯利层的趋势过滤，
默认 none 保留用户马丁本意）。风控 = 总名义帽 + 全仓强平（每根 bar 收盘标记权益 ≤
mmr×总名义 → 全部按收盘 taker+滑点强平，回测终止；1x 全范围预留在构造上不触发）
+ v0.3 凯利预算门与 derisk 减仓。成本护栏：TP 距离 ≥ 4×(maker+maker)×entry。

改规则 = 新版本号 + 新金样。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

SOX_MARTIN_VERSION = "v0.3"
SOX_MARTIN_VERSIONS = ("v0.1", "v0.2", "v0.3")
RANGE_MODES = ("channel", "full")
GATE_MODES = ("none", "ema")
DEFAULT_LADDER_FRACTIONS = (0.2, 0.4, 0.6, 0.8, 1.0)


@dataclass(frozen=True)
class SoxMartinParams:
    """全部数字。``evaluated_params`` 返回 v0.3 默认值（凯利开启）；
    ``v02_params``/``v01_params`` 预设完整复现旧版（凯利关闭）。"""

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
    # --- v0.3 凯利资金预算层（kelly_enabled=False 时全部旁路，v0.2 语义一字不动） ---
    kelly_enabled: bool = True
    sample_interval_bars: int = 144  # 10m×144 = 每日采样标记权益
    kelly_fraction: float = 0.25  # 四分之一凯利
    max_strategy_pct: float = 0.5  # f_used 上限（整套策略最多半个权益）
    min_samples: int = 30  # 暖机阈值；confidence = min(1, n/(2×min_samples))
    warmup_pct: float = 0.10  # n < min_samples 时预算 = 参考权益×warmup_pct
    rebalance_buffer: float = 0.10  # 名义 > 预算×(1+buffer) 才减仓（防噪声换手）
    # --- v0.3 可选层（默认值保留 v0.2 行为） ---
    weight_decay: float = 1.0  # 1.0=等权；0.85=文章衰减权重（顶档最大深档递减，归一化均值1）
    gate_mode: str = "none"  # "none"=纯马丁；"ema"=EMA20≥EMA50 且 close≥EMA50 才许新档
    reanchor: bool = False  # True=空仓+趋势健康时锚上移现价重建梯（预算/凯利样本延续）
    ema_fast: int = 20
    ema_slow: int = 50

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
        if self.sample_interval_bars < 1:
            raise ValueError("sample_interval_bars 至少为 1")
        if not 0 < self.kelly_fraction <= 1:
            raise ValueError("kelly_fraction 必须在 (0, 1] 内")
        if not 0 < self.max_strategy_pct <= 1:
            raise ValueError("max_strategy_pct 必须在 (0, 1] 内")
        if self.min_samples < 1:
            raise ValueError("min_samples 至少为 1")
        if not 0 <= self.warmup_pct <= 1:
            raise ValueError("warmup_pct 必须在 [0, 1] 内")
        if self.rebalance_buffer < 0:
            raise ValueError("rebalance_buffer 不能为负")
        if not 0 < self.weight_decay <= 1:
            raise ValueError("weight_decay 必须在 (0, 1] 内（1=等权，<1=深档衰减）")
        if self.gate_mode not in GATE_MODES:
            raise ValueError(f"gate_mode 只能是 {GATE_MODES}")
        if self.ema_fast < 1 or self.ema_slow < 1:
            raise ValueError("ema_fast/ema_slow 至少为 1")


def evaluated_params(**overrides: Any) -> SoxMartinParams:
    """锁死的 v0.3 默认：v0.2 全范围预留梯 + 凯利预算层（开启）+ derisk 减仓层。

    网格层沿用 v0.2（P0 锚定、档价 P0×fractions、TP=entry×(1+0.05)、做T循环、
    预留帽=初始权益×1.0）。凯利层：每 144 根采样标记权益 → unit_r → 经验凯利
    （f∈[0,1] 步长 0.01）→ f_used=min(0.5, f_raw×0.25×min(1,n/60))；
    n<30 暖机预算=初始权益×0.10。凯利开启时每档名义=min(预算×权重/5, 固定预留)，
    进场门 已有+新档 ≤ min(预算, 预留帽)；采样点名义>预算×1.10 → deepest-first
    taker+滑点减仓（derisk）。可选层默认关闭：weight_decay=1.0 等权、gate_mode=none、
    reanchor=False。强平/资金费/双曲线/末库存沿用 v0.2。
    """
    return SoxMartinParams(**overrides)


def v02_params(**overrides: Any) -> SoxMartinParams:
    """v0.2 预设：全范围预留网格，**凯利关闭**，完整复现旧金样。

    固定预留预算（初始权益×lev/5 锚定时固定）+ 预留保证帽，无凯利门/无 derisk/
    无 ema 门/无重锚/等权。v0.2 金样与旧单测用它构造，冻结值一字不动。
    """
    return SoxMartinParams(version="v0.2", kelly_enabled=False, **overrides)


def v01_params(**overrides: Any) -> SoxMartinParams:
    """v0.1 预设：channel 档位（mid−k×width 随中枢滚动）+ width TP，凯利关闭。

    每档名义 = 当前权益×lev/5×归一化马丁权重（复利）；TP = entry + tp_widths×width_at_entry。
    v0.1 金样与旧单测用它构造，冻结值一字不动。
    """
    return SoxMartinParams(range_mode="channel", version="v0.1", kelly_enabled=False, **overrides)


__all__ = [
    "DEFAULT_LADDER_FRACTIONS",
    "GATE_MODES",
    "RANGE_MODES",
    "SOX_MARTIN_VERSION",
    "SOX_MARTIN_VERSIONS",
    "SoxMartinParams",
    "evaluated_params",
    "v01_params",
    "v02_params",
]