"""SOX 做多马丁网格的回测（v0.1 channel / v0.2 full）。判断本身不读库。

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

双权益曲线：realized_curve 每笔平仓后记一点（含强平单）；mark_curve 每根 bar
收盘记一点（含暖机段；强平那根记残值）。两条曲线的差就是马丁的幻觉来源。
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
from dataprice.strategy.sox_martin.grid import (
    anchored_rungs,
    buy_rung,
    channel_series,
    entry_crosses,
    full_budgets,
    martin_weights,
    segments,
    tp_cost_guard_ok,
    tp_price,
)
from dataprice.strategy.sox_martin.params import SoxMartinParams, evaluated_params
from dataprice.timeutil import ensure_aware

log = logging.getLogger(__name__)

ExitReason = Literal["target", "liquidation"]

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
    anchor_price: Decimal | None = None
    rung_levels: tuple[Decimal, ...] = ()
    rung_budgets: tuple[Decimal, ...] = ()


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
    levels: tuple[Decimal, ...] = ()
    budgets: tuple[Decimal, ...] = ()
    if full:
        for bar in candles:
            if trade_start is None or bar.open_ts >= trade_start:
                anchor_price = _px(bar.close)
                levels = anchored_rungs(anchor_price, params.ladder_fractions)
                budgets = full_budgets(
                    params.equity, params.max_total_leverage, params.rung_count, params.martin_mult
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

    def try_open(k: int, bar: Candle, index: int, mid_d: Decimal, width_d: Decimal) -> None:
        nonlocal cap_rejects, cost_skips, peak, peak_notional
        if equity <= 0:
            return
        level = levels[k - 1] if full else buy_rung(mid_d, width_d, k)
        if level <= 0:
            return
        # full: TP 距离 = entry×tp_pct；channel: tp_widths×width_at_entry。
        tp_dist = level * Decimal(str(params.tp_pct)) if full else Decimal(str(params.tp_widths)) * width_d
        if not tp_cost_guard_ok(
            tp_dist, level, cost_multiple=params.cost_multiple, fee_maker=params.fee_maker
        ):
            cost_skips += 1
            return
        if full:
            # 预留预算锚定时固定（初始权益×lev/5），TP 利润复利进权益但不改预留。
            notional = budgets[k - 1]
            # qty 向下取整：保证名义 ≤ 预算（HALF_UP 可能把名义抬过预算，
            # 五档合计超帽发丝级拒掉最深档——预留保证语义下不允许）。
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

        mark_curve.append(mark_equity)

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
    "LiquidationEvent",
    "OpenInventory",
    "SoxMartinResult",
    "SoxMartinTrade",
    "parse_time",
    "run_sox_martin",
    "run_stored_sox_martin",
]