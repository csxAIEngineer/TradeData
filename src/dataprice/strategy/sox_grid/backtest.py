"""SOX 中枢网格的回测（v0.1/v0.2 由 params 决定）。判断本身不读库。

多仓并发账本（区别于 sox_channel 顺序单仓）。每根 bar 用路径分段事件处理：
已有仓位的 TP/SL 出场 + 武装档位的入场，按分段内价格先后排序（同价出场先于入场），
顺序执行。当根新开的仓，开仓那段不能平它，后续分段可以（entry_segment 语义）。

TP 是**动态当根 mid**（"回到中枢"的字面语义），不是冻结价。SL = entry ∓ sl_widths×width_at_entry
冻结（v0.1=2.0，v0.2=1.0）。开盘跳空穿 SL → 按开盘价（taker+滑点）；跳空穿 mid → 按 mid
（maker）；同根 SL 优先。样本末未平 → 最后收盘 taker，reason=end。

v0.2 日线护栏（guard_enabled）：复用 sox_channel.daily_guard_map（bar_minutes=10），
日线 close<SMA10 且 5 日漂移<0 锁买档、对称锁卖档；只用已收完日线（day<D），不足
guard_sma 根中性。护栏只拦新挂单，已有仓按原 TP/SL 走完。

斜率出界只停新挂单，已有仓按原 TP/SL 走完。任一止损后 pause 6h 不开新档。
总名义帽 = 权益 × 3，超限拒新档。每档风险现金 = 权益 × 0.005（复利，每笔平仓后权益+=pnl）。

资金费复用 sox_channel 的 _funding_events 模式：(entry_ts, exit_ts] 内每个时点
rate×qty×mark，多头付正费率。mark 取 mark bar close，缺失回退 trade bar close。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, Sequence

from dataprice.config import Settings
from dataprice.contracts import Side, q_cash, q_px, q_qty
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
from dataprice.strategy.sox_grid.grid import (
    GridPoint,
    cost_guard_ok,
    entry_crosses,
    grid_series,
    rung_label,
    rung_level,
    segments,
)
from dataprice.strategy.sox_grid.params import SoxGridParams, evaluated_params
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

ExitReason = Literal["stop", "target", "end"]

# stored 回测在 start 之前多取 60 天暖机（10m×20 通道 + 20 根 drift），交易仍从 start 起。
WARMUP_DAYS = 60
GRID_FREQ = "10m"


@dataclass(frozen=True)
class SoxGridTrade:
    side: Side
    rung: str
    entry_index: int
    exit_index: int
    entry_ts: datetime
    exit_ts: datetime
    entry: Decimal
    exit: Decimal
    qty: Decimal
    stop: Decimal
    target_at_entry: Decimal
    reason: ExitReason
    pnl: Decimal
    r_multiple: float
    leverage_used: float
    funding_paid: Decimal


@dataclass(frozen=True)
class SoxGridResult:
    trades: tuple[SoxGridTrade, ...]
    bars: int
    first_open: datetime
    last_open: datetime
    first_close: float
    last_close: float
    initial_equity: Decimal
    final_equity: Decimal
    equity_curve: tuple[Decimal, ...]
    peak_concurrent: int
    range_bars: int
    grid_bars: int
    cap_rejects: int
    cost_skips: int
    guard_blocks: int = 0

    @property
    def range_ratio(self) -> float:
        return self.range_bars / self.grid_bars if self.grid_bars else 0.0


@dataclass
class _Position:
    side: Side
    rung: str
    rung_key: tuple[Side, int]
    entry: Decimal
    qty: Decimal
    stop: Decimal
    target_at_entry: Decimal
    risk_cash: Decimal
    leverage_used: float
    entry_index: int
    entry_ts: datetime


def run_sox_grid(
    candles: Sequence[Candle],
    params: SoxGridParams | None = None,
    *,
    funding: Sequence[FundingEvent] = (),
    trade_start: datetime | None = None,
) -> SoxGridResult:
    """纯函数回测。``candles`` 是 10m K 线；``funding`` 是已解析 mark 的时点序列。

    ``trade_start`` 之前的 bar 只算指标，不记成交。最后一根不开新档。
    """
    params = params or evaluated_params()
    if not candles:
        raise ValueError("没有 10m K 线，不能跑 SOX 中枢网格")
    assert_sorted(candles)
    if trade_start is not None:
        ensure_aware(trade_start)
    grid = grid_series(candles, length=params.length, slope_max=params.slope_max)
    guards = (
        daily_guard_map(
            candles, bar_minutes=10, sma=params.guard_sma, drift_days=params.guard_drift_days
        )
        if params.guard_enabled
        else {}
    )
    events = tuple(sorted(funding, key=lambda ev: ev.ts))
    for ev in events:
        ensure_aware(ev.ts)

    equity = params.equity
    curve: list[Decimal] = [equity]
    trades: list[SoxGridTrade] = []
    open_positions: list[_Position] = []
    occupied: set[tuple[Side, int]] = set()
    pause_until: datetime | None = None
    cap_rejects = 0
    cost_skips = 0
    guard_blocks = 0
    peak = 0
    range_bars = 0
    grid_bars = 0

    def register_close(closed: SoxGridTrade, pos: _Position, bar: Candle) -> None:
        nonlocal equity, pause_until
        trades.append(closed)
        equity = q_cash(equity + closed.pnl)
        curve.append(equity)
        occupied.discard(pos.rung_key)
        open_positions.remove(pos)
        if closed.reason == "stop":
            pause_until = bar.open_ts + timedelta(hours=params.pause_hours)

    def close_at(
        pos: _Position, bar: Candle, index: int, reason: ExitReason, raw: Decimal, maker: bool
    ) -> None:
        closed = _close_trade(pos, bar, index, reason, params, events, raw=raw, maker=maker)
        register_close(closed, pos, bar)

    def try_open(side: Side, k: int, bar: Candle, index: int, mid_d: Decimal, width_d: Decimal) -> None:
        nonlocal cap_rejects, cost_skips, peak
        if pause_until is not None and bar.open_ts < pause_until:
            return
        if equity <= 0:
            return
        level = rung_level(mid_d, width_d, side, k)
        if not cost_guard_ok(
            level, mid_d, cost_multiple=params.cost_multiple, fee_maker=params.fee_maker
        ):
            cost_skips += 1
            return
        entry = level
        sl_dist = Decimal(str(params.sl_widths)) * width_d
        stop = q_px(entry - sl_dist if side == "buy" else entry + sl_dist)
        dist = abs(entry - stop)
        if dist <= 0:
            return
        risk_cash = q_cash(equity * Decimal(str(params.risk_fraction)))
        if risk_cash <= 0:
            return
        qty = q_qty(risk_cash / dist)
        if qty <= 0:
            return
        notional = qty * entry
        open_notional = sum((p.qty * p.entry for p in open_positions), Decimal("0"))
        cap = equity * Decimal(str(params.max_leverage))
        if open_notional + notional > cap:
            cap_rejects += 1
            return
        leverage_used = float(notional / equity)
        pos = _Position(
            side=side,
            rung=rung_label(side, k),
            rung_key=(side, k),
            entry=entry,
            qty=qty,
            stop=stop,
            target_at_entry=mid_d,
            risk_cash=risk_cash,
            leverage_used=leverage_used,
            entry_index=index,
            entry_ts=bar.open_ts,
        )
        open_positions.append(pos)
        occupied.add((side, k))
        peak = max(peak, len(open_positions))

    for index, bar in enumerate(candles):
        point = grid[index]
        if point is None:
            continue
        grid_bars += 1
        if point.in_range:
            range_bars += 1
        mid_d = _px(point.mid)
        width_d = _px(point.width)
        guard = guards.get(bar.open_ts.astimezone(UTC).date(), NEUTRAL_GUARD)

        # 开盘跳空：已有仓（bar 开盘前就存在）先于路径处理。SL 优先，按开盘价；穿 mid 按 mid。
        for pos in list(open_positions):
            gap = _gap_exit(pos, _px(bar.open), mid_d)
            if gap is not None:
                reason, raw, maker = gap
                close_at(pos, bar, index, reason, raw, maker)

        can_enter_bar = (
            point.in_range
            and point.width > 0
            and (trade_start is None or bar.open_ts >= trade_start)
            and (pause_until is None or bar.open_ts >= pause_until)
            and equity > 0
            and index + 1 < len(candles)
        )
        for p0, p1 in segments(bar.open, bar.high, bar.low, bar.close):
            if p0 == p1:
                continue
            p0d, p1d = _px(p0), _px(p1)
            downward = p1d < p0d
            # 分段起点快照：出场用已有仓，入场用武装档位。本段新开的仓不在出场快照里
            # （开仓段不自平）；本段平仓重新武装的档位不在入场快照里（需新的路径穿越）。
            evts: list[tuple[Decimal, int, tuple]] = []
            for pos in open_positions:
                ex = _segment_exit(pos, p0d, p1d, mid_d)
                if ex is not None:
                    reason, trigger = ex
                    evts.append((trigger, 0, ("exit", pos, reason)))
            if can_enter_bar:
                for side in ("buy", "sell"):
                    blocked = guard.long_blocked if side == "buy" else guard.short_blocked
                    for k in range(1, params.rung_count + 1):
                        if (side, k) in occupied:
                            continue
                        level = rung_level(mid_d, width_d, side, k)
                        if entry_crosses(p0d, p1d, level, side):
                            if blocked:
                                guard_blocks += 1  # 护栏只拦新挂单，已有仓不受影响
                                continue
                            evts.append((level, 1, ("entry", side, k)))
            evts.sort(key=lambda e: (e[0] if not downward else -e[0], e[1]))
            for _price, typ, payload in evts:
                if typ == 0:
                    _, pos, reason = payload
                    maker = reason == "target"
                    raw = mid_d if maker else pos.stop
                    close_at(pos, bar, index, reason, raw, maker)
                else:
                    _, side, k = payload
                    try_open(side, k, bar, index, mid_d, width_d)

    # 样本末未平：最后收盘 taker，reason=end。不触发 pause。
    last = len(candles) - 1
    last_bar = candles[last]
    for pos in sorted(open_positions, key=lambda p: (p.entry_index, p.rung_key)):
        close_at(pos, last_bar, last, "end", _px(last_bar.close), False)

    return SoxGridResult(
        trades=tuple(trades),
        bars=len(candles),
        first_open=candles[0].open_ts,
        last_open=candles[-1].open_ts,
        first_close=candles[0].close,
        last_close=candles[-1].close,
        initial_equity=params.equity,
        final_equity=equity,
        equity_curve=tuple(curve),
        peak_concurrent=peak,
        range_bars=range_bars,
        grid_bars=grid_bars,
        cap_rejects=cap_rejects,
        cost_skips=cost_skips,
        guard_blocks=guard_blocks,
    )


def run_stored_sox_grid(
    *,
    symbol: str = "SOXLUSDT-PERP",
    start: datetime,
    end: datetime,
    params: SoxGridParams | None = None,
    settings: Settings | None = None,
) -> SoxGridResult:
    """从 ClickHouse 读 10m、mark_bars 和 funding_rates。K 线多取 60 天，交易仍从 start 起。"""
    from dataprice.market.repo import market_session

    params = params or evaluated_params()
    ensure_aware(start)
    ensure_aware(end)
    price_start = start - timedelta(days=WARMUP_DAYS)
    with market_session(settings) as repo:
        frame = repo.query_bars([symbol], GRID_FREQ, price_start, end)
        mark_frame = repo.query_mark_bars(symbol, price_start, end)
        funding_frame = repo.query_funding_rates(symbol, price_start, end)
    candles = tuple(candles_from_frame(frame))
    if not candles:
        raise RuntimeError(
            f"ClickHouse 里没有 {symbol} {GRID_FREQ}。先执行: "
            f"uv run dataprice perp-backfill --symbol {symbol.removesuffix('-PERP')} --start <上市日>"
        )
    events = _funding_events(candles, mark_frame, funding_frame)
    return run_sox_grid(candles, params, funding=events, trade_start=start)


def _gap_exit(
    pos: _Position, open_d: Decimal, mid_d: Decimal
) -> tuple[ExitReason, Decimal, bool] | None:
    """开盘跳空穿 SL → 开盘价 taker；穿 mid → mid maker。同根 SL 优先。"""
    if pos.side == "buy":
        if open_d <= pos.stop:
            return "stop", open_d, False
        if open_d >= mid_d:
            return "target", mid_d, True
    else:
        if open_d >= pos.stop:
            return "stop", open_d, False
        if open_d <= mid_d:
            return "target", mid_d, True
    return None


def _segment_exit(
    pos: _Position, p0: Decimal, p1: Decimal, mid_d: Decimal
) -> tuple[ExitReason, Decimal] | None:
    """分段内首次触发：多单上穿 mid → TP，下穿 stop → SL；空单对称。"""
    if pos.side == "buy":
        if p0 < mid_d <= p1:
            return "target", mid_d
        if p1 <= pos.stop < p0:
            return "stop", pos.stop
    else:
        if p1 <= mid_d < p0:
            return "target", mid_d
        if p0 < pos.stop <= p1:
            return "stop", pos.stop
    return None


def _close_trade(
    pos: _Position,
    bar: Candle,
    index: int,
    reason: ExitReason,
    params: SoxGridParams,
    events: Sequence[FundingEvent],
    *,
    raw: Decimal,
    maker: bool,
) -> SoxGridTrade:
    exit_side: Side = "sell" if pos.side == "buy" else "buy"
    if maker:
        exit_px = q_px(raw)
        exit_fee_rate = params.fee_maker
    else:
        exit_px = _slip(raw, exit_side, params.slippage_bps)
        exit_fee_rate = params.fee_taker
    entry_fee = _fee(pos.qty, pos.entry, params.fee_maker)  # 网格入场是 maker
    exit_fee = _fee(pos.qty, exit_px, exit_fee_rate)
    funding_paid = _funding_cost(pos, bar.open_ts, events)
    if pos.side == "buy":
        gross = pos.qty * (exit_px - pos.entry)
    else:
        gross = pos.qty * (pos.entry - exit_px)
    pnl = q_cash(gross - entry_fee - exit_fee - funding_paid)
    r_multiple = float(pnl / pos.risk_cash) if pos.risk_cash > 0 else 0.0
    return SoxGridTrade(
        side=pos.side,
        rung=pos.rung,
        entry_index=pos.entry_index,
        exit_index=index,
        entry_ts=pos.entry_ts,
        exit_ts=bar.open_ts,
        entry=pos.entry,
        exit=exit_px,
        qty=pos.qty,
        stop=pos.stop,
        target_at_entry=pos.target_at_entry,
        reason=reason,
        pnl=pnl,
        r_multiple=r_multiple,
        leverage_used=pos.leverage_used,
        funding_paid=funding_paid,
    )


def _funding_cost(pos: _Position, exit_ts: datetime, events: Sequence[FundingEvent]) -> Decimal:
    """(entry_ts, exit_ts] 内每个时点：多头 cost = rate×qty×mark（正扣减），空头符号相反。"""
    sign = Decimal("1") if pos.side == "buy" else Decimal("-1")
    total = Decimal("0")
    for ev in events:
        if ev.ts <= pos.entry_ts:
            continue
        if ev.ts > exit_ts:
            break
        total += sign * ev.rate * pos.qty * ev.mark
    return q_cash(total)


__all__ = [
    "FundingEvent",
    "SoxGridResult",
    "SoxGridTrade",
    "parse_time",
    "run_sox_grid",
    "run_stored_sox_grid",
]
