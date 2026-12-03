"""SOX 做多马丁网格的锁死参数（当前 v0.7 平滑凯利 + 局部跟价网格）。

设计契约见 doc/sox_martin_v0.md。只做多、每单独立 TP、全仓强平建模。

v0.7（平滑凯利，治"一个下跌卡没预算"；保留 v0.6 局部网格+guard+探针+地板）：
v0.6 病灶——日采样+全历史经验凯利+对数目标尾部敏感 → 预算在 500/50 猛跳；
单根跳空大跌的极端负 unit_r 使大 f 无效（1+f×r≤0），一个下跌就把预算卡到探针。
三项平滑（旧预设钉 window=0/interval=144/lambda=0 完整复现 v0.6）：
1. kelly_window=60（滚动样本窗）：经验凯利只用最近 60 个 unit_r 样本
   （0=全历史旧语义），更快忘记旧崩溃，反弹恢复快。
2. sample_interval_bars=1008（周采样，10m 一周）：聚合极端样本更平滑
   （v0.5 已证周采样 derisk 学费 -13.5 vs 日采样 -77）。
3. kelly_ema_lambda=0.5（f_raw 指数平滑）：f_ema=(1-λ)×f_raw+λ×f_ema_prev
   （首点 f_ema=f_raw）；f_used=min(max_pct, f_ema×kelly_fraction×confidence)。
   λ=0 不平滑（旧版）。探针底仓仍兜底；平滑只缓降落速度，不取消保护。
联动定夺（lead 批准 2026-12-04）：min_samples 反映日历证据时长——周样本每个覆盖 7×
时间，所需个数应更少。未显式指定时 min_samples=max(5, ceil(1440/interval))：
周采样 1008→5（修 10 周未审批暖机裸奔）、日采样 144→10（v0.6 语义不变）。
v0.4/v0.5/v0.6 预设显式钉 10、v0.3 钉 30（旧金样不动）。

v0.6（局部跟价网格 + 凯利层，用户确认的正解）：凯利装错了几何——v0.2+ 全范围预留梯
是崩溃捕捉器（牛市闲置），v0.1 局部跟价档位才是收入工具（牛市天天做T）。v0.6 把
v0.5 的凯利/探针/地板/guard/derisk machinery 接到 channel 模式几何上：
- range_mode="channel"：rung_k = mid − k×width 每根重算（跟价，v0.1 几何），
  TP = entry + tp_widths×width_at_entry（冻结，默认 1.0，忽略 tp_mode）。
- kelly_enabled=True（v0.5 全套）：每档名义 = 预算×w_k/5（归一权重，channel 方向
  k=1 顶档/k=5 最深档，decay<1 顶档最大深档递减）；进场门 总名义+新档 ≤
  min(预算, 权益×max_total_leverage=3)；名义>预算×1.1 → deepest-first derisk；
  预算恒≥探针 probe_pct=0.05。exposure_floor=0.10、sample_interval=144、
  kelly_fraction=0.5、min_samples=10、warmup_pct=0.30、max_strategy_pct=0.5。
- gate_mode="guard"：日线护栏锁崩溃段新档（复用 sox_channel.daily_guard_map）。
- channel 不需要 reanchor（mid 自然跟价）：reanchor 参数在 channel 下忽略。
``v05_params()``/``v04_params()``/``v03_params()``/``v02_params()``/``v01_params()``
预设完整复现旧版（v0.1=channel+凯利关；v0.2-v0.5=full+各自凯利配置）。

v0.5（修凯利单向陷阱门，保留 v0.4 其余架构）：病灶——暖机后 f_raw=0 → 预算 0 →
空仓 → avg_exposure<1e-6 无新样本 → f_raw 永远基于旧噪声样本 → 永久 0（BTC 实证
2.3 年仅 2 单、归零 853 次）。两项结构修复：
1. probe_pct=0.05（永久探针底仓）：过暖机后预算 = 参考权益 ×
   min(max_strategy_pct, max(f_used, probe_pct))——永不彻底空仓 → 样本持续 →
   正期望段凯利可重新放大。把文章暖机扩展为永久探针；与文章「答案可以是零」
   有意偏离（承担恒定小风险换学习能力）。probe_pct=0 退回文章纯语义。
2. exposure_floor=0.10（敞口地板）：unit_r 分母 = max(avg_exposure, exposure_floor)，
   阻止小敞口把日收益噪声放大（暖机敞口 0.1 → 噪声 10× → 波动拖累主导 f_raw=0）。
   原始 avg_exposure<1e-6 仍跳过（地板只用于非零样本的分母）。exposure_floor=0
   退回原 eps 行为。
``v04_params()``/``v03_params()``/``v02_params()``/``v01_params()`` 预设全部钉
probe_pct=0/exposure_floor=0，完整复现旧版。

v0.4（针对 v0.3+ema 量化缺点 W1-W5 的四项改动，保留 v0.3 架构与凯利层）：
1. gate_mode="guard"：复用 sox_channel.daily_guard_map(bar_minutes=10, sma=10,
   drift_days=5)——日线 close<SMA10 且 5 日漂移<0 锁全部新档（只做多）；只用已收完
   日线（day<D），不足 10 根中性放行。替代 EMA10m 门（只挡崩溃，放行震荡）。
2. 凯利冷启动放宽：warmup_pct=0.30、min_samples=10、kelly_fraction=0.50
   （v0.3 预设保留 0.10/30/0.25）；confidence=min(1,n/(2×min_samples)) 随 min_samples 联动。
3. tp_mode="atr"：TP_distance = max(tp_pct×entry, ATR14_at_entry×atr_tp_mult)，
   ATR 是价格单位（不再乘 entry）；ATR14 用 10m TR Wilder 递推，进场用**前一根**收盘后
   的 ATR（无前视），冻结于成交；ATR 未就绪（<14 根）回退 pct 距离。tp_mode="pct" 保留
   v0.3 行为。
4. reanchor 扩展：guard 模式下空仓+护栏未锁+收盘>锚即可锚上移重建梯（原要求 EMA
   健康）；凯利样本/预算/采样节奏延续不重置。
``v03_params()``/``v02_params()``/``v01_params()`` 预设完整复现旧版。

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

SOX_MARTIN_VERSION = "v0.7"
SOX_MARTIN_VERSIONS = ("v0.1", "v0.2", "v0.3", "v0.4", "v0.5", "v0.6", "v0.7")
RANGE_MODES = ("channel", "full")
GATE_MODES = ("none", "ema", "guard")
TP_MODES = ("pct", "atr")
DEFAULT_LADDER_FRACTIONS = (0.2, 0.4, 0.6, 0.8, 1.0)
# v0.4 guard 门锁死口径（契约）：复用 sox_channel.daily_guard_map 的默认参数。
GUARD_SMA = 10
GUARD_DRIFT_DAYS = 5
# v0.4 ATR TP 锁死口径：ATR14（10m TR，Wilder 递推）。
ATR_PERIOD = 14


@dataclass(frozen=True)
class SoxMartinParams:
    """全部数字。``evaluated_params`` 返回 v0.7 默认值（channel 局部跟价几何 +
    v0.5 凯利全套 + guard 门 + max_total_leverage=3 + 三项平滑 window60/interval1008/λ0.5）；
    ``v06_params`` 复现 v0.6（channel + 凯利，日采样/全历史/无平滑），
    ``v05_params`` 复现 v0.5（full + probe/floor），``v04_params``/``v03_params``/
    ``v02_params``/``v01_params`` 预设钉 probe_pct=0/exposure_floor=0；
    v01-v06 预设全部钉 kelly_window=0/sample_interval_bars=144/kelly_ema_lambda=0，
    完整复现旧版。"""

    length: int = 20
    rung_count: int = 5
    tp_widths: float = 1.0
    max_total_leverage: float = 3.0  # v0.6 默认 3（凯利预算是主约束；旧预设钉 1.0）
    martin_mult: float = 1.0
    mmr: float = 0.005
    cost_multiple: float = 4.0
    fee_maker: float = 0.0002
    fee_taker: float = 0.0005
    slippage_bps: float = 2.0
    equity: Decimal = Decimal("1000")
    range_mode: str = "channel"  # v0.6 默认局部跟价几何（v0.2-v0.5 预设钉 "full"）
    ladder_fractions: tuple[float, ...] = DEFAULT_LADDER_FRACTIONS
    tp_pct: float = 0.05
    version: str = SOX_MARTIN_VERSION
    # --- v0.3 凯利资金预算层（kelly_enabled=False 时全部旁路，v0.2 语义一字不动） ---
    kelly_enabled: bool = True
    sample_interval_bars: int = 1008  # v0.7 默认周采样（10m×1008）；旧预设钉 144（每日）
    kelly_fraction: float = 0.50  # v0.4 放宽：半凯利（v0.3 预设 0.25）
    max_strategy_pct: float = 0.5  # f_used 上限（整套策略最多半个权益）
    # v0.7 联动定夺（lead 批准 2026-12-04）：None=按采样间隔自动解析——
    # min_samples = max(5, ceil(1440/interval))（≈10 天日历证据、至少 5 个样本）：
    # 周采样 1008→5（5 周证据）、日采样 144→10（v0.6 语义）。显式传入则尊重覆盖。
    # v0.3 预设钉 30；v0.4/v0.5/v0.6 预设钉 10（旧金样不动）。
    min_samples: int | None = None  # confidence=min(1,n/(2×min_samples))
    warmup_pct: float = 0.30  # v0.4 放宽（v0.3 预设 0.10）；n<min_samples 预算=参考权益×warmup_pct
    rebalance_buffer: float = 0.10  # 名义 > 预算×(1+buffer) 才减仓（防噪声换手）
    # --- v0.3 可选层 / v0.4 默认开启 ---
    weight_decay: float = 1.0  # 1.0=等权；0.85=文章衰减权重（顶档最大深档递减，归一化均值1）
    gate_mode: str = "guard"  # v0.4 默认日线护栏门；"none"=纯马丁；"ema"=EMA20≥EMA50 且 close≥EMA50
    reanchor: bool = True  # v0.4 默认开：空仓+门健康锚上移重建梯；channel 模式忽略（mid 自然跟价）
    ema_fast: int = 20
    ema_slow: int = 50
    # --- v0.4 ATR TP（tp_mode="pct" 保留 v0.3 行为；channel 模式忽略 tp_mode） ---
    tp_mode: str = "atr"  # "pct"=entry×(1+tp_pct)；"atr"=entry+max(tp_pct×entry, ATR14×atr_tp_mult)
    atr_tp_mult: float = 1.0  # ATR（价格单位）倍数
    # --- v0.5 凯利瘫痪修复（旧预设钉 0 退回原语义） ---
    probe_pct: float = 0.05  # 永久探针底仓：过暖机后预算=ref×min(max_strategy_pct, max(f_used, probe_pct))
    exposure_floor: float = 0.10  # unit_r 分母地板：max(avg_exposure, floor)；原始 avg<1e-6 仍跳过
    # --- v0.7 平滑凯利（旧预设钉 window=0/interval=144/lambda=0 退回 v0.6 语义） ---
    kelly_window: int = 60  # 滚动样本窗：经验凯利只用最近 N 个 unit_r（0=全历史旧语义）
    kelly_ema_lambda: float = 0.5  # f_ema=(1-λ)×f_raw+λ×f_ema_prev（首点=f_raw）；0=不平滑

    def __post_init__(self) -> None:
        # v0.7 min_samples 联动：未显式指定时按采样间隔解析（周采样 5 / 日采样 10）。
        if self.min_samples is None:
            interval = self.sample_interval_bars if self.sample_interval_bars >= 1 else 1
            object.__setattr__(self, "min_samples", max(5, (1440 + interval - 1) // interval))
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
        if self.tp_mode not in TP_MODES:
            raise ValueError(f"tp_mode 只能是 {TP_MODES}")
        if self.atr_tp_mult <= 0:
            raise ValueError("atr_tp_mult 必须为正")
        if not 0 <= self.probe_pct <= 1:
            raise ValueError("probe_pct 必须在 [0, 1] 内（0=退回文章纯语义）")
        if self.exposure_floor < 0:
            raise ValueError("exposure_floor 不能为负（0=退回原 eps 行为）")
        if self.kelly_window < 0:
            raise ValueError("kelly_window 不能为负（0=全历史旧语义）")
        if not 0 <= self.kelly_ema_lambda < 1:
            raise ValueError("kelly_ema_lambda 必须在 [0, 1) 内（0=不平滑；1=永久冻结首点，无意义）")


def evaluated_params(**overrides: Any) -> SoxMartinParams:
    """锁死的 v0.7 默认：channel 局部跟价几何（v0.1）+ v0.5 凯利全套（保护）+ 三项平滑：

    - range_mode="channel"：rung_k = mid − k×width 每根重算（跟价），
      TP = entry + tp_widths×width_at_entry（冻结，tp_widths=1.0，忽略 tp_mode）。
    - kelly_enabled=True：每档名义 = 预算×w_k/5（归一权重）；进场门 总名义+新档 ≤
      min(预算, 权益×max_total_leverage=3)；名义>预算×1.1 → deepest-first derisk。
    - v0.5 全套：probe_pct=0.05（预算恒≥探针）、exposure_floor=0.10、
      kelly_fraction=0.5、warmup_pct=0.30、max_strategy_pct=0.5。
    - v0.7 三项平滑：kelly_window=60（滚动样本窗）、sample_interval=1008（周采样）、
      kelly_ema_lambda=0.5（f_ema 指数平滑，f_used=min(max_pct, f_ema×fraction×conf)）。
    - v0.7 联动定夺（lead 批准）：min_samples 未显式指定时按采样间隔解析
      max(5, ceil(1440/interval))——周采样 1008→5、日采样 144→10（v0.6 语义）。
    - gate_mode="guard"：日线护栏锁崩溃段新档。无 SL；强平检查保留。
    - channel 不需要 reanchor（mid 自然跟价）：reanchor 参数在 channel 下忽略。
    """
    return SoxMartinParams(**overrides)


# v0.2-v0.5 几何钉（v0.6+ 数据类默认已是 channel/lev3；旧版全范围梯 + lev1 完整复现）。
_FULL_LOCKED = dict(range_mode="full", max_total_leverage=1.0)
# v0.7 平滑关闭钉（v0.1-v0.6 预设全部钉 window=0/interval=144/lambda=0，完整复现旧版语义）。
_V07_OFF = dict(kelly_window=0, sample_interval_bars=144, kelly_ema_lambda=0.0)


def v06_params(**overrides: Any) -> SoxMartinParams:
    """v0.6 预设：channel 局部跟价几何 + v0.5 凯利全套（probe0.05/floor0.10/guard/
    tp_widths1.0/lev3），日采样 144/全历史 window=0/无平滑 lambda=0，完整复现 v0.6 金样。

    v0.6 金样与 v0.6 单测用它构造，冻结值一字不动。
    """
    base = dict(version="v0.6", min_samples=10, **_V07_OFF)
    base.update(overrides)
    return SoxMartinParams(**base)


def v05_params(**overrides: Any) -> SoxMartinParams:
    """v0.5 预设：full 全范围梯 + v0.4 架构（guard/atr/0.30/10/0.50/reanchor）+
    probe_pct=0.05/exposure_floor=0.10（凯利瘫痪修复），完整复现 v0.5 金样。

    v0.5 金样与 v0.5 单测用它构造，冻结值一字不动。
    """
    base = dict(version="v0.5", min_samples=10, **_FULL_LOCKED, **_V07_OFF)
    base.update(overrides)
    return SoxMartinParams(**base)


# v0.3 锁死值（预设复现旧金样；v0.4 数据类默认已放宽）。
_V03_LOCKED = dict(
    gate_mode="none", tp_mode="pct", reanchor=False,
    warmup_pct=0.10, min_samples=30, kelly_fraction=0.25,
)
# v0.5 修复关闭钉（v0.1-v0.4 预设全部钉 0，完整复现旧版语义）。
_V05_OFF = dict(probe_pct=0.0, exposure_floor=0.0)


def v04_params(**overrides: Any) -> SoxMartinParams:
    """v0.4 预设：guard 门 + ATR TP + 放宽冷启动 0.30/10/0.50 + reanchor，
    probe_pct=0/exposure_floor=0（凯利单向陷阱门原样，瘫痪对照基线）。

    v0.4 金样与 v0.4 单测用它构造，冻结值一字不动。
    """
    base = dict(version="v0.4", min_samples=10, **_FULL_LOCKED, **_V05_OFF, **_V07_OFF)
    base.update(overrides)
    return SoxMartinParams(**base)


def v03_params(**overrides: Any) -> SoxMartinParams:
    """v0.3 预设：凯利预算层 + derisk，冷启动 0.10/30/0.25、无门、pct TP、不重锚，
    probe_pct=0/exposure_floor=0。

    v0.3 金样与 v0.3 单测用它构造，冻结值一字不动。
    """
    base = dict(version="v0.3", **_FULL_LOCKED, **_V03_LOCKED, **_V05_OFF, **_V07_OFF)
    base.update(overrides)
    return SoxMartinParams(**base)


def v02_params(**overrides: Any) -> SoxMartinParams:
    """v0.2 预设：全范围预留网格，**凯利关闭**，完整复现旧金样。

    固定预留预算（初始权益×lev/5 锚定时固定）+ 预留保证帽，无凯利门/无 derisk/
    无门/无重锚/pct TP/等权，probe_pct=0/exposure_floor=0。
    v0.2 金样与旧单测用它构造，冻结值一字不动。
    """
    base = dict(version="v0.2", kelly_enabled=False, **_FULL_LOCKED, **_V03_LOCKED, **_V05_OFF, **_V07_OFF)
    base.update(overrides)
    return SoxMartinParams(**base)


def v01_params(**overrides: Any) -> SoxMartinParams:
    """v0.1 预设：channel 档位（mid−k×width 随中枢滚动）+ width TP，凯利关闭。

    每档名义 = 当前权益×lev/5×归一化马丁权重（复利）；TP = entry + tp_widths×width_at_entry。
    probe_pct=0/exposure_floor=0。v0.1 金样与旧单测用它构造，冻结值一字不动。
    """
    base = dict(
        range_mode="channel", max_total_leverage=1.0, version="v0.1",
        kelly_enabled=False, **_V03_LOCKED, **_V05_OFF, **_V07_OFF,
    )
    base.update(overrides)
    return SoxMartinParams(**base)


__all__ = [
    "ATR_PERIOD",
    "DEFAULT_LADDER_FRACTIONS",
    "GATE_MODES",
    "GUARD_DRIFT_DAYS",
    "GUARD_SMA",
    "RANGE_MODES",
    "SOX_MARTIN_VERSION",
    "SOX_MARTIN_VERSIONS",
    "TP_MODES",
    "SoxMartinParams",
    "evaluated_params",
    "v01_params",
    "v02_params",
    "v03_params",
    "v04_params",
    "v05_params",
    "v06_params",
]