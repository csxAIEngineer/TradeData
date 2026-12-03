"""SOX 做多马丁网格的回测（v0.1 channel / v0.2 full / v0.3 凯利预算层）。判断本身不读库。

只做多、永不止损、每单独立 TP、全仓强平建模（契约 doc/sox_martin_v0.md）。
多仓并发账本比 sox_grid 简单（无 SL、无 pause、无斜率门、无日线护栏），但多了
**逐 bar 标记权益**和**全仓强平**——马丁报告的生命线。

v0.2（range_mode="full"）差量：档位锚定全范围——P0 = 交易窗口第一根 bar 收盘
（trade_start 处锚定，固定不重锚），rung_k = P0×ladder_fractions[k]，不随 mid/width
滚动、不依赖通道暖机；每档预算 = 初始权益×lev/rung_count **锚定时固定**（TP 利润
复利进权益但不改预留预算），qty = 档预算/档位价（向下取整保证名义≤预算）；
TP = entry×(1+tp_pct)。**预留保证帽**：总名义帽 = 初始权益（锚定时）×lev 固定，
资金费/浮亏造成的权益微降不拒预留档；强平检查仍用当前标记权益（真实风险边界不变，
lev>1 时权益下降使有效杠杆略升、强平略早——预留语义的自然代价）。
v0.1（channel）路径逐字保留：档位 = mid−k×width 随中枢滚动，TP = entry+tp_widths×width，
每档名义 = 当前权益×lev/rung_count×马丁权重（复利），帽 = 当前权益×lev。

路径分段事件处理沿用 sox_grid：绿 O→L→H→C、红 O→H→L→C；同价出场先于入场；
开仓段不自平（本段新开的仓不在出场快照里）；本段平仓重新武装的档位不在入场
快照里（需新的路径下穿才再进，做T循环）。

出场只有两种：
- TP = entry + tp_widths×width_at_entry **冻结**。路径上穿 → maker 平；
  开盘跳空穿 TP → 按 TP 价平（有利跳空按目标价，maker 无滑点）。
- 全仓强平：每根 bar 收盘，标记权益 = 已实现权益 + Σqty×(close−entry)；
  ≤ mmr×总名义 → 全部按收盘 taker+滑点强平，记 liquidation 事件，**回测终止**。
样本末未平：**不强平**，按最后收盘标记，记 open_inventory（已实现曲线不含它们）。

资金费（与 sox_grid 的平仓时结算不同，按契约逐时点计入已实现权益）：
每根 bar 开盘处理 [open_ts, open_ts+10m) 内的 funding 时点，对 entry_ts < ev.ts
的在持仓按 rate×qty×mark 扣减已实现权益（多头付正费率），累计到该仓的
funding_accrued；平仓单 pnl = 毛利 − 双边费用（**不含资金费**，资金费已单独扣），
trade.funding_paid 记录该仓持仓期间被扣的合计，供审计。强平后终止，后续 funding 不计。

尺寸（channel）：每档名义 = 权益 × max_total_leverage / rung_count × 归一化马丁权重；
总名义帽 = 权益 × max_total_leverage（当前权益，复利），超限拒新档计数。
权益复利：每笔 TP 平仓后权益 += pnl。

双权益曲线：realized_curve 每笔平仓后记一点（含强平/derisk 单）；mark_curve 每根 bar
收盘记一点（含暖机段；强平那根记残值；derisk 那根记减仓后标记）。两条曲线的差就是
马丁的幻觉来源。

v0.3（kelly_enabled=True）差量：v0.2 网格层（档价/TP/做T循环/预留帽）保留，上面加
凯利预算层 + 风控减仓层（契约 v0.3 章节，FMZ 文章 §4-5）：
- 采样：锚定根收盘记基线（标记权益/名义），此后每 sample_interval_bars=144 根采样。
  unit_r = (E_t/E_{t-1}−1)/avg_exposure，exp=名义/初始权益（固定）；avg_exposure<1e-6
  的区间不产生样本（基线仍推进）。只用 ≤t 数据，无前视。
- 预算：f_raw=经验凯利 argmax mean(log(1+f×r))（f∈[0,1] 步长 0.01，1+f×r≤0 无效，
  全不优于空仓→0）；confidence=min(1,n/60)；f_used=min(0.5, f_raw×0.25×confidence)；
  n≥30 预算=初始权益×f_used，n<30 暖机预算=初始权益×0.10。
- 尺寸（实现定夺 2026-12-03，lead 批准）：凯利开启时每档名义 = min(当前预算×w_k/5,
  v0.2 固定预留预算)。文章 §5 层资金按权重在总预算内拆分；固定预留 200>暖机 100
  会死锁（永久拒档→永久空仓→无样本）。凯利关闭时固定预留语义一字不动。
- 进场门：已有名义+新档名义 ≤ min(凯利预算, v0.2 预留帽)；预算不足计 budget_rejects
  （区别于 cap_rejects）。gate_mode="ema" 时另需趋势健康（EMA20≥EMA50 且
  close≥EMA50，用**前一根**收盘后的 EMA 状态判定，暖机不足视为不健康），拒档计
  gate_rejects。
- 减仓：采样点名义 > 预算×(1+rebalance_buffer=0.10) → 从 entry 最低档（最深）逐批
  按采样根收盘 taker+滑点平到预算内，reason="derisk"，pnl 如实（可负）。减仓走路径
  账本（register_close：权益/已实现曲线/档位释放），采样根 mark 曲线记减仓后标记。
- reanchor=True：bar 收盘空仓 + 趋势健康（当根收盘 EMA）+ 收盘 > 当前锚 → 锚上移
  现价重建梯（只上移），预算/凯利样本延续，计 reanchors。
- 强平检查仍在采样/减仓之前（真实风险边界不变）；强平终止则不再采样。

v0.4（契约 v0.4 章节，四项改动，v0.3 架构与凯利层语义不变）：
- gate_mode="guard"：复用 sox_channel.daily_guard_map(candles, bar_minutes=10,
  sma=10, drift_days=5)——会话日 D 只看 day<D 的已收完日线，close<SMA10 且 5 日漂移<0
  → long_blocked 锁全部新档（只做多）；不足 10 根已收完日线中性放行。拒档计 gate_rejects。
- 冷启动放宽（参数默认）：warmup_pct=0.30、min_samples=10、kelly_fraction=0.50；
  confidence=min(1,n/(2×min_samples)) 随 min_samples 联动（kelly.py 已参数化）。
- tp_mode="atr"（full 模式）：TP_distance = max(tp_pct×entry, ATR14_at_entry×atr_tp_mult)。
  ATR 是**价格单位**（不乘 entry）；ATR14 用 10m TR **Wilder 递推**（前 14 根简单均值
  种子，之后 (prev×13+TR)/14），bar 收盘后递推，bar t 进场用 t−1 收盘后的 ATR（无前视），
  **冻结于成交**（后续 ATR 不改已成交目标）。ATR 未就绪（<14 根）回退 pct 距离。
  tp_mode="pct" 保留 v0.3 行为；channel 模式忽略 tp_mode（width TP 一字不动）。
- reanchor 扩展：guard 模式下空仓 + 护栏未锁 + 收盘>锚即可锚上移重建梯（不再要求
  EMA 健康）；none/ema 模式仍要求 EMA 健康。凯利样本/预算/采样节奏延续不重置。
- 工程修正（v0.4，适用所有模式）：重锚只在交易窗口内（index ≥ anchor_index）——
  暖机段收盘不得对比未来 P0（原 v0.3 reanchor 在暖机趋势健康时会在交易开始前重锚，
  属前视；v0.3 金样 reanchor=False 不受影响，冻结值原样通过）。

v0.5（契约 v0.5 章节，修凯利单向陷阱门，其余架构一字不动）：
- probe_pct（永久探针底仓）：kelly_budget 过暖机后返回 ref×min(max_strategy_pct,
  max(f_used, probe_pct))——f_raw=0 不再彻底空仓，进场门/减仓用此预算 → 恒有小额
  敞口 → 样本持续 → 正期望段预算重新放大。probe_pct=0 退回原语义（旧预设钉 0）。
- exposure_floor（敞口地板）：unit_r_sample 分母 = max(avg_exposure, exposure_floor)；
  原始 avg_exposure<1e-6 仍跳过（地板只用于非零样本的分母）。exposure_floor=0 退回原行为。

v0.6（契约 v0.6 章节，局部跟价网格 + 凯利层：channel 几何 + v0.5 资金层）：
- range_mode="channel" + kelly_enabled=True：档位 rung_k = mid−k×width 每根重算
  （跟价，v0.1 几何一字不动），但尺寸/进场门/derisk 走凯利预算（v0.5 资金层）：
  每档名义 = 预算×w_k/rung_count（channel 方向权重：k=1 顶档/k=N 最深档，
  decay<1 顶档最大深档递减）；qty 向下取整保证名义≤预算（同 v0.2 预留口径，
  避免 HALF_UP 发丝级超预算拒档）。
- 进场门：总名义+新档 ≤ min(预算, 当前权益×max_total_leverage)（channel 帽仍是
  当前权益×lev 复利收缩，v0.1 原样；v0.6 默认 lev=3，凯利预算是主约束）。
- 采样基线：channel 无锚定根——用**交易窗口第一根 bar** 收盘记基线（与 full 锚定根
  同语义），此后每 sample_interval_bars 根采样；unit_r/经验凯利/confidence/探针/
  地板/derisk 全部复用 v0.5 路径。
- TP = entry + tp_widths×width_at_entry（冻结，忽略 tp_mode）；guard 门/强平检查/
  资金费/双曲线/末库存/无前视沿用。channel 不需要 reanchor（mid 自然跟价），
  reanchor 参数在 channel 下忽略（reanchors 恒 0）。

v0.7（契约 v0.7 章节，平滑凯利，治"一个下跌卡没预算"；v0.6 几何/资金层一字不动）：
- kelly_window=60（滚动样本窗）：经验凯利只用最近 window 个 unit_r 样本
  （0=全历史旧语义）；n/confidence/暖机判定用**参与估计的样本数**（≤window）。
  更快忘记旧崩溃，反弹恢复快。样本全量保留在 kelly_returns（审计），估计只取尾窗。
- sample_interval_bars=1008（周采样）：聚合极端样本更平滑；采样节奏/基线语义不变。
- kelly_ema_lambda=0.5（f_raw 指数平滑）：backtest 维护 f_ema 状态，
  f_ema=(1-λ)×f_raw+λ×f_ema_prev（首点 f_ema=f_raw）；
  f_used=min(max_pct, f_ema×kelly_fraction×confidence)。λ=0 不平滑（f_used 直接用
  f_raw，旧路径逐笔一致）。KellyPoint.f_ema 记录平滑状态（λ=0 时 None）。
  kelly_zero_count 仍按**原始 f_raw=0** 计数（归零判定语义不变）；探针底仓仍兜底，
  平滑只缓降落速度，不取消保护。采样点即使区间无样本（r=None）也照常重算
  f_raw/f_ema/预算（与旧路径一致，EMA 状态跨采样点延续）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Literal, Sequence

from dataprice.config import Settings
from dataprice.contracts import QTY_QUANT, q_cash, q_px, q_qty
from dataprice.strategy.candles import Candle, assert_sorted, candles_from_frame
from dataprice.strategy.sox_channel.backtest import (
    FundingEvent,
    _fee,
    _funding_events,
    _px,
    _slip,
    parse_time,
)
from dataprice.strategy.sox_channel.channel import NEUTRAL_GUARD, daily_guard_map
from dataprice.strategy.sox_martin.grid import (
    anchored_rungs,
    atr_update,
    buy_rung,
    channel_rung_weights,
    channel_series,
    ema_update,
    entry_crosses,
    full_budgets,
    martin_weights,
    rung_weights,
    segments,
    tp_cost_guard_ok,
    tp_price,
    trend_healthy,
    true_range,
)
from dataprice.strategy.sox_martin.kelly import (
    empirical_kelly,
    kelly_budget,
    kelly_f_used,
    unit_r_sample,
)
from dataprice.strategy.sox_martin.params import (
    ATR_PERIOD,
    GUARD_DRIFT_DAYS,
    GUARD_SMA,
    SoxMartinParams,
    evaluated_params,
)
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

ExitReason = Literal["target", "liquidation", "derisk"]

# stored 回测在 start 之前多取 60 天暖机（10m×20 通道），交易仍从 start 起。
WARMUP_DAYS = 60
MARTIN_FREQ = "10m"
BAR_MINUTES = 10


@dataclass(frozen=True)
class SoxMartinTrade:
    rung: str
    entry_index: int
    exit_index: int
    entry_ts: datetime
    exit_ts: datetime
    entry: Decimal
    exit: Decimal
    qty: Decimal
    target: Decimal
    reason: ExitReason
    pnl: Decimal  # 毛利 − 双边费用；资金费已逐时点单独扣已实现权益，不在此重复
    funding_paid: Decimal  # 该仓持仓期间被扣的资金费合计（审计用）
    leverage_used: float


@dataclass(frozen=True)
class LiquidationEvent:
    """全仓强平。ts 是触发那根 bar 的收盘时刻；残值可能≈0（甚至为负，费用所致）。"""

    ts: datetime
    bar_index: int
    mark_equity: Decimal  # 触发时的标记权益
    total_notional: Decimal
    positions_closed: int
    residual_equity: Decimal  # 强平后已实现权益


@dataclass(frozen=True)
class OpenInventory:
    """样本末未平库存（不强平）。floating_pnl 按最后收盘标记，负数即浮亏。"""

    count: int
    notional: Decimal
    floating_pnl: Decimal
    last_close: Decimal
    rungs: tuple[str, ...]


@dataclass(frozen=True)
class KellyPoint:
    """一个凯利采样点（采样根收盘）。mark_equity/notional 是减仓前的采样值；
    derisk_closed 是该点减仓平掉的档数；budget/f_used 是该点之后的生效预算。"""

    bar_index: int
    ts: datetime  # 采样根收盘时刻
    n_samples: int  # 参与估计的样本数（v0.7 滚动窗下 ≤ kelly_window）
    f_raw: float  # 原始经验凯利（尾窗样本）；归零计数按它
    f_used: float
    budget: Decimal
    mark_equity: Decimal
    notional: Decimal
    derisk_closed: int
    # v0.7 f_raw 指数平滑状态（f_ema=(1-λ)×f_raw+λ×f_ema_prev，首点=f_raw）；
    # λ=0（旧预设）不维护平滑，恒 None。f_used 由 f_ema 折扣（λ>0 时）。
    f_ema: float | None = None


@dataclass(frozen=True)
class SoxMartinResult:
    trades: tuple[SoxMartinTrade, ...]
    bars: int  # 输入 K 线总数
    processed_bars: int  # 实际处理的 bar 数（强平终止时 < bars）
    first_open: datetime
    last_open: datetime  # 最后一根处理的 bar
    initial_equity: Decimal
    final_equity: Decimal  # 已实现权益（不含末库存浮亏）
    final_mark_equity: Decimal  # 最后一根处理 bar 的标记权益（含末库存浮亏/强平残值）
    realized_curve: tuple[Decimal, ...]  # 每笔平仓后（首点=初始权益）
    mark_curve: tuple[Decimal, ...]  # 每根处理 bar 收盘
    peak_concurrent: int
    peak_notional: Decimal
    cap_rejects: int
    cost_skips: int
    funding_total: Decimal  # 全部扣进已实现权益的资金费
    max_float_loss: Decimal  # 逐 bar 最大浮亏（已实现 − 标记，取正）
    liquidation: LiquidationEvent | None
    open_inventory: OpenInventory | None
    # v0.2 full 模式锚定信息（channel 模式为 None/空）：P0、固定档位表、固定预留预算。
    # reanchor 时 anchor_price/rung_levels 是最后一次锚定（rung_budgets 仍按初始权益）。
    anchor_price: Decimal | None = None
    rung_levels: tuple[Decimal, ...] = ()
    rung_budgets: tuple[Decimal, ...] = ()
    # v0.3 凯利层（kelly_enabled=False 时全为 0/空/None）。
    budget_rejects: int = 0  # 预算不足拒档（区别于 cap_rejects 预留帽拒档）
    gate_rejects: int = 0  # 门拒档（v0.3 ema 趋势门 / v0.4 guard 日线护栏）
    kelly_points: tuple[KellyPoint, ...] = ()
    kelly_zero_count: int = 0  # 采样点 f_raw=0（凯利归零）次数
    reanchors: int = 0
    final_budget: Decimal | None = None  # 结束时生效预算（暖机期=暖机预算）
    final_f_used: float | None = None  # 最后一次采样算出的 f_used（无采样=0）


@dataclass
class _Position:
    rung: str
    rung_key: int
    entry: Decimal
    qty: Decimal
    target: Decimal
    leverage_used: float
    entry_index: int
    entry_ts: datetime
    funding_accrued: Decimal = Decimal("0")


def run_sox_martin(
    candles: Sequence[Candle],
    params: SoxMartinParams | None = None,
    *,
    funding: Sequence[FundingEvent] = (),
    trade_start: datetime | None = None,
) -> SoxMartinResult:
    """纯函数回测。``candles`` 是 10m K 线；``funding`` 是已解析 mark 的时点序列。

    ``trade_start`` 之前的 bar 只算指标，不记成交。最后一根不开新档。
    强平触发即终止；样本末未平记 open_inventory，不强平。
    """
    params = params or evaluated_params()
    if not candles:
        raise ValueError("没有 10m K 线，不能跑 SOX 做多马丁网格")
    assert_sorted(candles)
    if trade_start is not None:
        ensure_aware(trade_start)
    points = channel_series(candles, length=params.length)
    weights = martin_weights(params.martin_mult, params.rung_count)
    events = tuple(sorted(funding, key=lambda ev: ev.ts))
    for ev in events:
        ensure_aware(ev.ts)

    # v0.2 full：锚定 P0 = 交易窗口第一根 bar 收盘（固定不重锚）。档位与预留预算
    # 在锚定时一次性固定；只用锚定根自己的收盘，入场只发生在锚定根及之后（无前视）。
    full = params.range_mode == "full"
    anchor_price: Decimal | None = None
    anchor_index: int | None = None
    levels: tuple[Decimal, ...] = ()
    budgets: tuple[Decimal, ...] = ()
    if full:
        for i, bar in enumerate(candles):
            if trade_start is None or bar.open_ts >= trade_start:
                anchor_price = _px(bar.close)
                anchor_index = i
                levels = anchored_rungs(anchor_price, params.ladder_fractions)
                budgets = full_budgets(
                    params.equity,
                    params.max_total_leverage,
                    params.rung_count,
                    params.martin_mult,
                    weight_decay=params.weight_decay,
                )
                break

    equity = params.equity
    realized_curve: list[Decimal] = [equity]
    mark_curve: list[Decimal] = []
    trades: list[SoxMartinTrade] = []
    open_positions: list[_Position] = []
    occupied: set[int] = set()
    cap_rejects = 0
    cost_skips = 0
    peak = 0
    peak_notional = Decimal("0")
    funding_total = Decimal("0")
    max_float_loss = Decimal("0")
    liquidation: LiquidationEvent | None = None
    ev_ptr = 0
    processed = 0
    last_bar = candles[0]

    # --- v0.3 凯利层状态（kelly_enabled=False 时全部旁路） ---
    kelly = params.kelly_enabled
    ref_equity = params.equity  # 参考权益 = 初始权益，固定（exp 的分母）
    kelly_returns: list[float] = []
    budget = kelly_budget(
        ref_equity, 0, 0.0,
        min_samples=params.min_samples, warmup_pct=params.warmup_pct,
        probe_pct=params.probe_pct, max_strategy_pct=params.max_strategy_pct,
    ) if kelly else Decimal("0")
    f_used_now = 0.0
    f_ema: float | None = None  # v0.7 f_raw 指数平滑状态（λ=0 不维护，恒 None）
    prev_sample_mark: Decimal | None = None
    prev_sample_notional = Decimal("0")
    kelly_points: list[KellyPoint] = []
    kelly_zero_count = 0
    budget_rejects = 0
    gate_rejects = 0
    reanchors = 0
    # 凯利模式每档名义 = 当前预算×权重/5（权重均值1）。full 再对每档取 min(固定预留)；
    # v0.6 channel 无固定预留，权重按 channel 深度方向（k=1 顶档/k=N 最深档）。
    if kelly:
        kelly_weights = (
            rung_weights(params.martin_mult, params.weight_decay, params.rung_count)
            if full
            else channel_rung_weights(params.martin_mult, params.weight_decay, params.rung_count)
        )
    else:
        kelly_weights = ()
    # v0.6 channel 采样基线：无锚定根，用交易窗口第一根 bar（与 full 锚定根同语义）。
    sample_base_index: int | None = anchor_index
    if kelly and not full:
        for i, bar in enumerate(candles):
            if trade_start is None or bar.open_ts >= trade_start:
                sample_base_index = i
                break
    # --- v0.3 可选 ema 门 / reanchor 的 EMA 状态（递推只用 ≤t 收盘） ---
    # v0.4：guard 模式的 reanchor 用护栏判定，不需要 EMA。
    # v0.6：channel 忽略 reanchor（mid 自然跟价），不需要为它维护 EMA。
    ema_needed = params.gate_mode == "ema" or (
        params.reanchor and full and params.gate_mode != "guard"
    )
    ema_fast_val: float | None = None
    ema_slow_val: float | None = None
    ema_close: float | None = None  # 最近一根**已完成** bar 的收盘
    ema_bars_seen = 0
    # --- v0.4 guard 门：复用 sox_channel 日线护栏（会话日 D 只用 day<D 已收完日线） ---
    guard_map = (
        daily_guard_map(candles, bar_minutes=BAR_MINUTES, sma=GUARD_SMA, drift_days=GUARD_DRIFT_DAYS)
        if params.gate_mode == "guard"
        else {}
    )

    def guard_blocked(bar: Candle) -> bool:
        return guard_map.get(bar.open_ts.astimezone(UTC).date(), NEUTRAL_GUARD).long_blocked

    # --- v0.4 ATR TP 状态（Wilder 递推，bar 收盘后更新；进场用前一根收盘后的 ATR） ---
    atr_needed = full and params.tp_mode == "atr"
    atr_val: float | None = None
    atr_seed = 0.0
    atr_seen = 0
    tr_prev_close: float | None = None

    def open_notional() -> Decimal:
        return sum((p.qty * p.entry for p in open_positions), Decimal("0"))

    def register_close(closed: SoxMartinTrade, pos: _Position) -> None:
        nonlocal equity
        trades.append(closed)
        equity = q_cash(equity + closed.pnl)
        realized_curve.append(equity)
        occupied.discard(pos.rung_key)
        open_positions.remove(pos)

    def close_tp(pos: _Position, bar: Candle, index: int) -> None:
        exit_px = pos.target  # maker，无滑点；跳空也按 TP 价
        entry_fee = _fee(pos.qty, pos.entry, params.fee_maker)
        exit_fee = _fee(pos.qty, exit_px, params.fee_maker)
        pnl = q_cash(pos.qty * (exit_px - pos.entry) - entry_fee - exit_fee)
        register_close(
            SoxMartinTrade(
                rung=pos.rung,
                entry_index=pos.entry_index,
                exit_index=index,
                entry_ts=pos.entry_ts,
                exit_ts=bar.open_ts,
                entry=pos.entry,
                exit=exit_px,
                qty=pos.qty,
                target=pos.target,
                reason="target",
                pnl=pnl,
                funding_paid=q_cash(pos.funding_accrued),
                leverage_used=pos.leverage_used,
            ),
            pos,
        )

    def close_derisk(pos: _Position, bar: Candle, index: int, exit_px: Decimal) -> None:
        """v0.3 风控减仓：采样根收盘 taker+滑点平掉最深档，pnl 如实（可负）。"""
        entry_fee = _fee(pos.qty, pos.entry, params.fee_maker)
        exit_fee = _fee(pos.qty, exit_px, params.fee_taker)
        pnl = q_cash(pos.qty * (exit_px - pos.entry) - entry_fee - exit_fee)
        register_close(
            SoxMartinTrade(
                rung=pos.rung,
                entry_index=pos.entry_index,
                exit_index=index,
                entry_ts=pos.entry_ts,
                exit_ts=bar.open_ts + timedelta(minutes=BAR_MINUTES),
                entry=pos.entry,
                exit=exit_px,
                qty=pos.qty,
                target=pos.target,
                reason="derisk",
                pnl=pnl,
                funding_paid=q_cash(pos.funding_accrued),
                leverage_used=pos.leverage_used,
            ),
            pos,
        )

    def try_open(k: int, bar: Candle, index: int, mid_d: Decimal, width_d: Decimal) -> None:
        nonlocal cap_rejects, cost_skips, peak, peak_notional, budget_rejects, gate_rejects
        if equity <= 0:
            return
        level = levels[k - 1] if full else buy_rung(mid_d, width_d, k)
        if level <= 0:
            return
        # v0.4 guard 门：日线护栏锁买档（只做多即锁全部新档）；只用已收完日线，无前视。
        if params.gate_mode == "guard" and guard_blocked(bar):
            gate_rejects += 1
            return
        # v0.3 可选 ema 门：用前一根收盘后的 EMA 状态（bar 内不前视当根收盘）。
        if params.gate_mode == "ema" and not trend_healthy(
            ema_fast_val, ema_slow_val, ema_close, ema_bars_seen, params.ema_slow
        ):
            gate_rejects += 1
            return
        # full: TP 距离 = entry×tp_pct；v0.4 atr 模式 = max(pct 距离, ATR14×atr_tp_mult)
        # （ATR 价格单位，用前一根收盘后的 ATR，冻结于成交；未就绪回退 pct）。
        # channel: tp_widths×width_at_entry（忽略 tp_mode）。
        if full:
            tp_dist = level * Decimal(str(params.tp_pct))
            if params.tp_mode == "atr" and atr_val is not None:
                tp_dist = max(tp_dist, Decimal(str(atr_val)) * Decimal(str(params.atr_tp_mult)))
        else:
            tp_dist = Decimal(str(params.tp_widths)) * width_d
        if not tp_cost_guard_ok(
            tp_dist, level, cost_multiple=params.cost_multiple, fee_maker=params.fee_maker
        ):
            cost_skips += 1
            return
        if full:
            if kelly:
                # v0.3：每档名义 = min(当前预算×w_k/5, v0.2 固定预留)（lead 批准定夺）。
                notional = min(
                    budget * kelly_weights[k - 1] / Decimal(params.rung_count), budgets[k - 1]
                )
                if notional <= 0:
                    budget_rejects += 1  # 凯利预算归零：网格无权自行扩预算
                    return
            else:
                # 预留预算锚定时固定（初始权益×lev/5），TP 利润复利进权益但不改预留。
                notional = budgets[k - 1]
            # qty 向下取整：保证名义 ≤ 预算（HALF_UP 可能把名义抬过预算，
            # 五档合计超帽发丝级拒掉最深档——预留保证语义下不允许）。
            qty = (notional / level).quantize(QTY_QUANT, rounding=ROUND_DOWN)
        elif kelly:
            # v0.6 channel+凯利：每档名义 = 预算×w_k/5（归一权重，无固定预留）。
            notional = budget * kelly_weights[k - 1] / Decimal(params.rung_count)
            if notional <= 0:
                budget_rejects += 1  # 凯利预算归零：网格无权自行扩预算
                return
            # qty 向下取整保证名义 ≤ 预算（同 v0.2/v0.3 口径，避免发丝级超预算拒档）。
            qty = (notional / level).quantize(QTY_QUANT, rounding=ROUND_DOWN)
        else:
            notional = (
                equity * Decimal(str(params.max_total_leverage)) / Decimal(params.rung_count) * weights[k - 1]
            )
            qty = q_qty(notional / level)
        if qty <= 0:
            return
        # full: 帽 = 初始权益（锚定时）×lev，固定——预留部署无条件保证，
        # 资金费/浮亏造成的权益微降不拒预留档（lead 定夺 2026-12-03）。
        # channel: 帽 = 当前权益×lev（v0.1 原样，复利收缩）。
        cap = (params.equity if full else equity) * Decimal(str(params.max_total_leverage))
        if open_notional() + qty * level > cap:
            cap_rejects += 1
            return
        # v0.3 凯利进场门：已有名义 + 新档名义 ≤ 预算（full 与预留帽 / v0.6 channel
        # 与当前权益×lev 帽双重约束，即 ≤ min(预算, 帽)）。
        if kelly and open_notional() + qty * level > budget:
            budget_rejects += 1
            return
        pos = _Position(
            rung=f"down_{k}",
            rung_key=k,
            entry=level,
            qty=qty,
            target=tp_price(level, tp_dist),
            leverage_used=float(qty * level / equity),
            entry_index=index,
            entry_ts=bar.open_ts,
        )
        open_positions.append(pos)
        occupied.add(k)
        peak = max(peak, len(open_positions))
        peak_notional = max(peak_notional, open_notional())

    for index, bar in enumerate(candles):
        processed = index + 1
        last_bar = bar
        bar_end = bar.open_ts + timedelta(minutes=BAR_MINUTES)

        # 资金费：本根 bar 区间 [open_ts, open_ts+10m) 内的时点，对 entry_ts < ev.ts
        # 的在持仓扣已实现权益。先于本根出场处理 → 本根平掉的仓仍付 ts==open_ts 的
        # funding（与 (entry_ts, exit_ts] 口径一致）。
        while ev_ptr < len(events) and events[ev_ptr].ts < bar_end:
            ev = events[ev_ptr]
            ev_ptr += 1
            for pos in open_positions:
                if pos.entry_ts < ev.ts:
                    cost = q_cash(ev.rate * pos.qty * ev.mark)
                    equity = q_cash(equity - cost)
                    pos.funding_accrued += cost
                    funding_total = q_cash(funding_total + cost)

        point = points[index]
        mid_d = _px(point.mid) if point is not None else Decimal("0")
        width_d = _px(point.width) if point is not None else Decimal("0")
        # full 模式档位/TP 不依赖通道（无需暖机）；channel 模式沿用通道有值且 width>0。
        context_ok = full or (point is not None and point.width > 0)

        # 开盘跳空穿 TP：已有仓按 TP 价 maker 平（有利跳空按目标价）。
        if context_ok:
            open_d = _px(bar.open)
            for pos in list(open_positions):
                if open_d >= pos.target:
                    close_tp(pos, bar, index)

        can_enter_bar = (
            context_ok
            and (trade_start is None or bar.open_ts >= trade_start)
            and equity > 0
            and index + 1 < len(candles)
        )
        if context_ok:
            for p0, p1 in segments(bar.open, bar.high, bar.low, bar.close):
                if p0 == p1:
                    continue
                p0d, p1d = _px(p0), _px(p1)
                downward = p1d < p0d
                # 分段起点快照：出场用已有仓（开仓段不自平），入场用武装档位
                # （本段平仓重新武装的档位需新的路径下穿）。
                evts: list[tuple[Decimal, int, tuple]] = []
                for pos in open_positions:
                    if p0d < pos.target <= p1d:
                        evts.append((pos.target, 0, ("exit", pos)))
                if can_enter_bar:
                    for k in range(1, params.rung_count + 1):
                        if k in occupied:
                            continue
                        level = levels[k - 1] if full else buy_rung(mid_d, width_d, k)
                        if entry_crosses(p0d, p1d, level, "buy"):
                            evts.append((level, 1, ("entry", k)))
                evts.sort(key=lambda e: (e[0] if not downward else -e[0], e[1]))
                for _price, typ, payload in evts:
                    if typ == 0:
                        close_tp(payload[1], bar, index)
                    else:
                        try_open(payload[1], bar, index, mid_d, width_d)

        # 逐 bar 收盘：标记权益 + 全仓强平检查（唯一风控边界）。
        close_d = _px(bar.close)
        floating = sum((p.qty * (close_d - p.entry) for p in open_positions), Decimal("0"))
        mark_equity = q_cash(equity + floating)
        float_loss = equity - mark_equity
        if float_loss > max_float_loss:
            max_float_loss = q_cash(float_loss)
        total_notional = open_notional()
        if open_positions and mark_equity <= Decimal(str(params.mmr)) * total_notional:
            exit_px = _slip(close_d, "sell", params.slippage_bps)
            exit_ts = bar_end  # 强平发生在收盘
            liq_count = len(open_positions)
            for pos in sorted(open_positions, key=lambda p: (p.entry_index, p.rung_key)):
                entry_fee = _fee(pos.qty, pos.entry, params.fee_maker)
                exit_fee = _fee(pos.qty, exit_px, params.fee_taker)
                pnl = q_cash(pos.qty * (exit_px - pos.entry) - entry_fee - exit_fee)
                register_close(
                    SoxMartinTrade(
                        rung=pos.rung,
                        entry_index=pos.entry_index,
                        exit_index=index,
                        entry_ts=pos.entry_ts,
                        exit_ts=exit_ts,
                        entry=pos.entry,
                        exit=exit_px,
                        qty=pos.qty,
                        target=pos.target,
                        reason="liquidation",
                        pnl=pnl,
                        funding_paid=q_cash(pos.funding_accrued),
                        leverage_used=pos.leverage_used,
                    ),
                    pos,
                )
            liquidation = LiquidationEvent(
                ts=exit_ts,
                bar_index=index,
                mark_equity=mark_equity,
                total_notional=q_cash(total_notional),
                positions_closed=liq_count,
                residual_equity=equity,
            )
            mark_curve.append(equity)  # 强平那根记残值
            break

        # --- v0.3 凯利层：基线/采样/预算更新/deepest-first 减仓（强平检查之后） ---
        # v0.6：channel 用交易窗口第一根 bar 作基线（sample_base_index），full 用锚定根。
        if kelly and sample_base_index is not None:
            if index == sample_base_index:
                # 基线根收盘记基线（full 含顶档开局成交后的浮亏），此后每 interval 根采样。
                prev_sample_mark = mark_equity
                prev_sample_notional = total_notional
            elif (
                index > sample_base_index
                and (index - sample_base_index) % params.sample_interval_bars == 0
                and prev_sample_mark is not None
            ):
                sample_mark = mark_equity  # 减仓前采样（含全部库存浮亏，诚实口径）
                sample_notional = total_notional
                r = unit_r_sample(
                    prev_sample_mark, sample_mark, prev_sample_notional, sample_notional, ref_equity,
                    exposure_floor=params.exposure_floor,
                )
                if r is not None:
                    kelly_returns.append(r)
                # v0.7 滚动样本窗：经验凯利只用最近 kelly_window 个样本
                # （0=全历史旧语义）；n/confidence/暖机判定用参与估计的样本数。
                samples = (
                    kelly_returns[-params.kelly_window:]
                    if params.kelly_window > 0
                    else kelly_returns
                )
                n = len(samples)
                f_raw = empirical_kelly(samples)
                # v0.7 f_raw 指数平滑：首点 f_ema=f_raw；λ=0 不平滑（旧路径）。
                if params.kelly_ema_lambda > 0:
                    f_ema = (
                        f_raw
                        if f_ema is None
                        else (1.0 - params.kelly_ema_lambda) * f_raw
                        + params.kelly_ema_lambda * f_ema
                    )
                    f_smooth = f_ema
                else:
                    f_smooth = f_raw
                f_used_now = kelly_f_used(
                    f_smooth,
                    n,
                    kelly_fraction=params.kelly_fraction,
                    max_strategy_pct=params.max_strategy_pct,
                    min_samples=params.min_samples,
                )
                budget = kelly_budget(
                    ref_equity, n, f_used_now,
                    min_samples=params.min_samples, warmup_pct=params.warmup_pct,
                    probe_pct=params.probe_pct, max_strategy_pct=params.max_strategy_pct,
                )
                if f_raw == 0.0:
                    kelly_zero_count += 1
                derisk_closed = 0
                if total_notional > budget * (Decimal("1") + Decimal(str(params.rebalance_buffer))):
                    # 从 entry 最低档（最深）逐批 taker+滑点平到预算内（采样根收盘执行）。
                    exit_px = _slip(close_d, "sell", params.slippage_bps)
                    for pos in sorted(open_positions, key=lambda p: (p.entry, p.entry_index)):
                        if open_notional() <= budget:
                            break
                        close_derisk(pos, bar, index, exit_px)
                        derisk_closed += 1
                    floating = sum(
                        (p.qty * (close_d - p.entry) for p in open_positions), Decimal("0")
                    )
                    mark_equity = q_cash(equity + floating)
                    total_notional = open_notional()
                kelly_points.append(
                    KellyPoint(
                        bar_index=index,
                        ts=bar_end,
                        n_samples=n,
                        f_raw=f_raw,
                        f_used=f_used_now,
                        budget=budget,
                        mark_equity=sample_mark,
                        notional=sample_notional,
                        derisk_closed=derisk_closed,
                        f_ema=f_ema,
                    )
                )
                # 基线推进到减仓后状态（下一区间不重复计已实现亏损）。
                prev_sample_mark = mark_equity
                prev_sample_notional = total_notional

        mark_curve.append(mark_equity)

        # --- v0.3 可选层：EMA 递推（当根收盘完成后）+ reanchor（只上移，样本延续） ---
        if ema_needed:
            c = float(bar.close)
            ema_fast_val = ema_update(ema_fast_val, c, params.ema_fast)
            ema_slow_val = ema_update(ema_slow_val, c, params.ema_slow)
            ema_close = c
            ema_bars_seen += 1
        # --- v0.4 ATR14 Wilder 递推（当根收盘完成后；下一根进场才用得到） ---
        if atr_needed:
            tr = true_range(float(bar.high), float(bar.low), tr_prev_close)
            tr_prev_close = float(bar.close)
            atr_val, atr_seed = atr_update(atr_val, atr_seed, atr_seen, tr, ATR_PERIOD)
            atr_seen += 1
        if (
            params.reanchor
            and full
            and anchor_price is not None
            and anchor_index is not None
            and index >= anchor_index  # 只在交易窗口内重锚（暖机段收盘不得对比未来 P0）
            and not open_positions
            and close_d > anchor_price
        ):
            # v0.4：guard 模式护栏未锁即可重锚（不要求 EMA 健康）；none/ema 仍要求 EMA 健康。
            if params.gate_mode == "guard":
                gate_ok = not guard_blocked(bar)
            else:
                gate_ok = trend_healthy(
                    ema_fast_val, ema_slow_val, ema_close, ema_bars_seen, params.ema_slow
                )
            if gate_ok:
                # 空仓 + 门健康 + 现价高于锚 → 锚上移重建梯；预算/凯利样本/采样节奏延续。
                anchor_price = close_d
                levels = anchored_rungs(anchor_price, params.ladder_fractions)
                reanchors += 1

    open_inventory: OpenInventory | None = None
    if liquidation is None and open_positions:
        close_d = _px(last_bar.close)
        floating = q_cash(
            sum((p.qty * (close_d - p.entry) for p in open_positions), Decimal("0"))
        )
        open_inventory = OpenInventory(
            count=len(open_positions),
            notional=q_cash(open_notional()),
            floating_pnl=floating,
            last_close=close_d,
            rungs=tuple(p.rung for p in sorted(open_positions, key=lambda p: p.rung_key)),
        )

    return SoxMartinResult(
        trades=tuple(trades),
        bars=len(candles),
        processed_bars=processed,
        first_open=candles[0].open_ts,
        last_open=last_bar.open_ts,
        initial_equity=params.equity,
        final_equity=equity,
        final_mark_equity=mark_curve[-1] if mark_curve else params.equity,
        realized_curve=tuple(realized_curve),
        mark_curve=tuple(mark_curve),
        peak_concurrent=peak,
        peak_notional=q_cash(peak_notional),
        cap_rejects=cap_rejects,
        cost_skips=cost_skips,
        funding_total=funding_total,
        max_float_loss=max_float_loss,
        liquidation=liquidation,
        open_inventory=open_inventory,
        anchor_price=anchor_price,
        rung_levels=levels,
        rung_budgets=budgets,
        budget_rejects=budget_rejects,
        gate_rejects=gate_rejects,
        kelly_points=tuple(kelly_points),
        kelly_zero_count=kelly_zero_count,
        reanchors=reanchors,
        final_budget=budget if kelly else None,
        final_f_used=f_used_now if kelly else None,
    )


def run_stored_sox_martin(
    *,
    symbol: str = "SOXLUSDT-PERP",
    start: datetime,
    end: datetime,
    params: SoxMartinParams | None = None,
    settings: Settings | None = None,
) -> SoxMartinResult:
    """从 ClickHouse 读 10m、mark_bars 和 funding_rates。K 线多取 60 天，交易仍从 start 起。"""
    from dataprice.market.repo import market_session

    params = params or evaluated_params()
    ensure_aware(start)
    ensure_aware(end)
    price_start = start - timedelta(days=WARMUP_DAYS)
    with market_session(settings) as repo:
        frame = repo.query_bars([symbol], MARTIN_FREQ, price_start, end)
        mark_frame = repo.query_mark_bars(symbol, price_start, end)
        funding_frame = repo.query_funding_rates(symbol, price_start, end)
    candles = tuple(candles_from_frame(frame))
    if not candles:
        raise RuntimeError(
            f"ClickHouse 里没有 {symbol} {MARTIN_FREQ}。先执行: "
            f"uv run dataprice perp-backfill --symbol {symbol.removesuffix('-PERP')} --start <上市日>"
        )
    events = _funding_events(candles, mark_frame, funding_frame)
    return run_sox_martin(candles, params, funding=events, trade_start=start)


__all__ = [
    "FundingEvent",
    "KellyPoint",
    "LiquidationEvent",
    "OpenInventory",
    "SoxMartinResult",
    "SoxMartinTrade",
    "parse_time",
    "run_sox_martin",
    "run_stored_sox_martin",
]