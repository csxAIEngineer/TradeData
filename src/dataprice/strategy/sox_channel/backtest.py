"""SOX 通道震荡 v0.1 的回测。判断本身不读库。

顺序单仓。进场在信号那根 1h 的收盘（± 滑点）；从下一根才看出场。
开盘跳空穿止损 → 按开盘价（taker + 不利滑点）；跳空穿目标 → 按目标价（maker，无滑点）；
同根先碰止损按止损（taker + 滑点），否则碰目标按目标（maker）。
数据走到头还没平，按最后一根收盘记 ``end``（taker + 滑点），这是回测收尾，不是规则出场。

资金费：持仓期间 (entry_ts, exit_ts] 内每个 funding 时点按 rate×qty×mark 计，
多头付正费率（扣减 pnl），空头符号相反。mark 取 open_ts == funding 时点的 mark bar close，
缺失回退当根 trade bar close。

权益复利：每笔平仓后权益 += pnl；下一笔风险现金 = 当前权益 × risk_fraction。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal, Sequence

import pandas as pd

from dataprice.config import Settings
from dataprice.contracts import Side, q_cash, q_px, q_qty
from dataprice.strategy.candles import Candle, assert_sorted, candles_from_frame
from dataprice.strategy.sox_channel.channel import (
    NEUTRAL_GUARD,
    ChannelPoint,
    DailyGuard,
    Regime,
    channel_series,
    daily_guard_map,
    entry_signal,
    regime_series,
)
from dataprice.strategy.sox_channel.params import SoxChannelParams, evaluated_params
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

ExitReason = Literal["stop", "target", "end"]

# stored 回测在 start 之前多取 60 天：给通道（40 根）和日线护栏（10 天）暖机，交易仍从 start 起。
WARMUP_DAYS = 60

# freq -> 每根分钟数。日线护栏 to_daily 按此换算（1440 必须整除）。
# length 等参数按 bar 计数，不随 freq 缩放：10m 下通道跨度 = 20×10 = 200 分钟。
SOX_FREQ_MINUTES = {"5m": 5, "10m": 10, "30m": 30, "60m": 60}


@dataclass(frozen=True)
class FundingEvent:
    """一个 funding 时点。``mark`` 已解析（mark bar close，缺失回退 trade bar close）。"""

    ts: datetime
    rate: Decimal
    mark: Decimal


@dataclass(frozen=True)
class SoxTrade:
    side: Side
    entry_index: int
    exit_index: int
    entry_ts: datetime
    exit_ts: datetime
    entry: Decimal
    exit: Decimal
    qty: Decimal
    stop: Decimal
    target: Decimal
    reason: ExitReason
    pnl: Decimal
    r_multiple: float
    regime_at_entry: Regime
    leverage_used: float
    funding_paid: Decimal


@dataclass(frozen=True)
class SoxResult:
    trades: tuple[SoxTrade, ...]
    bars: int
    skipped: int
    first_open: datetime
    last_open: datetime
    first_close: float
    last_close: float
    initial_equity: Decimal
    final_equity: Decimal
    equity_curve: tuple[Decimal, ...]


@dataclass
class _Position:
    side: Side
    entry: Decimal
    qty: Decimal
    stop: Decimal
    target: Decimal
    risk_cash: Decimal
    leverage_used: float
    entry_index: int
    entry_ts: datetime
    regime: Regime


def run_sox_channel(
    candles: Sequence[Candle],
    params: SoxChannelParams | None = None,
    *,
    funding: Sequence[FundingEvent] = (),
    trade_start: datetime | None = None,
    bar_minutes: int = 60,
) -> SoxResult:
    """纯函数回测。``candles`` 是 ``bar_minutes`` 周期 K 线（默认 60m）；
    ``funding`` 是已解析 mark 的时点序列。

    ``trade_start`` 之前的 bar 只算指标，不记成交。最后一根不开新仓（sniper 口径）。
    日线护栏按 ``bar_minutes`` 合成日线；其余参数按 bar 计数，不随周期缩放。
    """
    params = params or evaluated_params()
    if not candles:
        raise ValueError("没有 1h K 线，不能跑 SOX 通道震荡")
    if bar_minutes not in SOX_FREQ_MINUTES.values():
        raise ValueError(f"bar_minutes 只支持 {sorted(SOX_FREQ_MINUTES.values())}，收到 {bar_minutes}")
    assert_sorted(candles)
    if trade_start is not None:
        ensure_aware(trade_start)
    points = channel_series(candles, length=params.length)
    regimes = regime_series(points, length=params.length)
    guards = daily_guard_map(
        candles, bar_minutes=bar_minutes, sma=params.guard_sma, drift_days=params.guard_drift_days
    )
    events = tuple(sorted(funding, key=lambda ev: ev.ts))
    for ev in events:
        ensure_aware(ev.ts)

    equity = params.equity
    curve: list[Decimal] = [equity]
    trades: list[SoxTrade] = []
    position: _Position | None = None
    skipped = 0
    pause_until: datetime | None = None

    for index, bar in enumerate(candles):
        if position is not None:
            closed = _advance(position, bar, index, params, events)
            if closed is not None:
                trades.append(closed)
                equity = q_cash(equity + closed.pnl)
                curve.append(equity)
                if closed.reason == "stop":
                    pause_until = bar.open_ts + timedelta(hours=params.pause_hours)
                position = None
        elif trade_start is not None and bar.open_ts < trade_start:
            pass
        elif pause_until is not None and bar.open_ts < pause_until:
            pass
        elif equity <= 0:
            pass
        else:
            opened, skipped_one = _try_open(candles, index, points, regimes, guards, equity, params)
            skipped += skipped_one
            position = opened

    if position is not None:
        last = len(candles) - 1
        closed = _close_at(position, candles[last], last, "end", params, events)
        trades.append(closed)
        equity = q_cash(equity + closed.pnl)
        curve.append(equity)

    return SoxResult(
        trades=tuple(trades),
        bars=len(candles),
        skipped=skipped,
        first_open=candles[0].open_ts,
        last_open=candles[-1].open_ts,
        first_close=candles[0].close,
        last_close=candles[-1].close,
        initial_equity=params.equity,
        final_equity=equity,
        equity_curve=tuple(curve),
    )


def run_stored_sox_channel(
    *,
    symbol: str = "SOXLUSDT-PERP",
    start: datetime,
    end: datetime,
    freq: str = "60m",
    params: SoxChannelParams | None = None,
    settings: Settings | None = None,
) -> SoxResult:
    """从 ClickHouse 读 ``freq``（默认 60m）、mark_bars 和 funding_rates。

    K 线多取 60 天，交易仍从 ``start`` 起。资金费/mark 逻辑与 freq 无关：
    funding 8h 时点，1h mark 覆盖，缺失回退 trade bar close（10m 下同样成立）。
    """
    from dataprice.market.repo import market_session

    if freq not in SOX_FREQ_MINUTES:
        raise ValueError(f"只支持 {', '.join(SOX_FREQ_MINUTES)}，收到 {freq}")
    params = params or evaluated_params()
    ensure_aware(start)
    ensure_aware(end)
    price_start = start - timedelta(days=WARMUP_DAYS)
    with market_session(settings) as repo:
        frame = repo.query_bars([symbol], freq, price_start, end)
        mark_frame = repo.query_mark_bars(symbol, price_start, end)
        funding_frame = repo.query_funding_rates(symbol, price_start, end)
    candles = tuple(candles_from_frame(frame))
    if not candles:
        raise RuntimeError(
            f"ClickHouse 里没有 {symbol} {freq}。先执行: "
            f"uv run dataprice perp-backfill --symbol {symbol.removesuffix('-PERP')} --start <上市日>"
        )
    events = _funding_events(candles, mark_frame, funding_frame)
    return run_sox_channel(
        candles, params, funding=events, trade_start=start, bar_minutes=SOX_FREQ_MINUTES[freq]
    )


def parse_time(value: str) -> datetime:
    """解析 CLI 的日期或时间。没有时区就当作 UTC。"""
    text = value.strip()
    if not text:
        raise ValueError("时间不能为空")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if len(text) == 10:
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"无法解析日期 {value}") from exc
        return datetime(day.year, day.month, day.day, tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无法解析时间 {value}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _funding_events(
    candles: Sequence[Candle],
    mark_frame: pd.DataFrame,
    funding_frame: pd.DataFrame,
) -> tuple[FundingEvent, ...]:
    mark_close: dict[datetime, Decimal] = {}
    if not mark_frame.empty:
        for row in mark_frame.itertuples(index=False):
            ts = _ts(row.exchange_ts)
            mark_close[ts] = _px(float(row.close))
    trade_close = {bar.open_ts: bar.close for bar in candles}
    events: list[FundingEvent] = []
    if funding_frame.empty:
        return ()
    for row in funding_frame.itertuples(index=False):
        ts = _ts(row.exchange_ts)
        rate = Decimal(format(float(row.funding_rate), ".10f"))
        mark = mark_close.get(ts)
        if mark is None:
            fallback = trade_close.get(ts)
            if fallback is None:
                continue
            mark = _px(fallback)
        events.append(FundingEvent(ts=ts, rate=rate, mark=mark))
    return tuple(sorted(events, key=lambda ev: ev.ts))


def _ts(value: object) -> datetime:
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, datetime):
        return value
    raise TypeError(f"无法识别的时间戳: {value!r}")


def _try_open(
    candles: Sequence[Candle],
    index: int,
    points: Sequence[ChannelPoint | None],
    regimes: Sequence[Regime | None],
    guards: dict[date, DailyGuard],
    equity: Decimal,
    params: SoxChannelParams,
) -> tuple[_Position | None, int]:
    if index + 1 >= len(candles):
        return None, 0
    bar = candles[index]
    point = points[index]
    regime = regimes[index]
    if point is None or regime is None or point.width <= 0:
        return None, 0
    session = bar.open_ts.astimezone(UTC).date()
    guard = guards.get(session, NEUTRAL_GUARD)
    side = entry_signal(
        bar, point, regime, guard, range_band=params.range_band, trend_band=params.trend_band
    )
    if side is None:
        return None, 0
    entry = _slip(_px(bar.close), side, params.slippage_bps)
    width = _px(point.width)
    if regime == "range":
        target = _px(point.mid)
        sl_widths = Decimal(str(params.range_sl_widths))
        stop = entry - width * sl_widths if side == "buy" else entry + width * sl_widths
    else:
        tp_widths = Decimal(str(params.trend_tp_widths))
        sl_widths = Decimal(str(params.trend_sl_widths))
        target = entry + width * tp_widths if side == "buy" else entry - width * tp_widths
        stop = entry - width * sl_widths if side == "buy" else entry + width * sl_widths
    stop = q_px(stop)
    target = q_px(target)
    # 止损必须在亏损一侧、止盈必须在盈利一侧，否则这一笔没有意义。
    if side == "buy" and not stop < entry < target:
        return None, 1
    if side == "sell" and not target < entry < stop:
        return None, 1
    # 成本护栏：止盈距离 ≥ cost_multiple × (maker + taker) × entry。
    reward_dist = abs(target - entry)
    min_dist = (
        Decimal(str(params.cost_multiple))
        * Decimal(str(params.fee_maker + params.fee_taker))
        * entry
    )
    if reward_dist < min_dist:
        return None, 1
    risk_cash = q_cash(equity * Decimal(str(params.risk_fraction)))
    if risk_cash <= 0:
        return None, 0
    dist = abs(entry - stop)
    qty = q_qty(risk_cash / dist)
    cap = q_qty(equity * Decimal(str(params.max_leverage)) / entry)
    if qty > cap:
        qty = cap
    if qty <= 0:
        return None, 1
    leverage_used = float(qty * entry / equity)
    return (
        _Position(
            side=side,
            entry=entry,
            qty=qty,
            stop=stop,
            target=target,
            risk_cash=risk_cash,
            leverage_used=leverage_used,
            entry_index=index,
            entry_ts=bar.open_ts,
            regime=regime,
        ),
        0,
    )


def _advance(
    position: _Position,
    bar: Candle,
    index: int,
    params: SoxChannelParams,
    events: Sequence[FundingEvent],
) -> SoxTrade | None:
    if index <= position.entry_index:
        return None
    stop = float(position.stop)
    target = float(position.target)
    if position.side == "buy":
        if bar.open <= stop:
            return _close_at(position, bar, index, "stop", params, events, raw=bar.open)
        if bar.open >= target:
            return _close_at(position, bar, index, "target", params, events, raw=target, maker=True)
        if bar.low <= stop:
            return _close_at(position, bar, index, "stop", params, events, raw=stop)
        if bar.high >= target:
            return _close_at(position, bar, index, "target", params, events, raw=target, maker=True)
    else:
        if bar.open >= stop:
            return _close_at(position, bar, index, "stop", params, events, raw=bar.open)
        if bar.open <= target:
            return _close_at(position, bar, index, "target", params, events, raw=target, maker=True)
        if bar.high >= stop:
            return _close_at(position, bar, index, "stop", params, events, raw=stop)
        if bar.low <= target:
            return _close_at(position, bar, index, "target", params, events, raw=target, maker=True)
    return None


def _close_at(
    position: _Position,
    bar: Candle,
    index: int,
    reason: ExitReason,
    params: SoxChannelParams,
    events: Sequence[FundingEvent],
    raw: float | None = None,
    maker: bool = False,
) -> SoxTrade:
    exit_side: Side = "sell" if position.side == "buy" else "buy"
    price = bar.close if raw is None else raw
    if maker:
        exit_px = _px(price)
        exit_fee_rate = params.fee_maker
    else:
        exit_px = _slip(_px(price), exit_side, params.slippage_bps)
        exit_fee_rate = params.fee_taker
    entry_fee = _fee(position.qty, position.entry, params.fee_taker)
    exit_fee = _fee(position.qty, exit_px, exit_fee_rate)
    funding_paid = _funding_cost(position, bar.open_ts, events)
    if position.side == "buy":
        gross = position.qty * (exit_px - position.entry)
    else:
        gross = position.qty * (position.entry - exit_px)
    pnl = q_cash(gross - entry_fee - exit_fee - funding_paid)
    r_multiple = float(pnl / position.risk_cash) if position.risk_cash > 0 else 0.0
    return SoxTrade(
        side=position.side,
        entry_index=position.entry_index,
        exit_index=index,
        entry_ts=position.entry_ts,
        exit_ts=bar.open_ts,
        entry=position.entry,
        exit=exit_px,
        qty=position.qty,
        stop=position.stop,
        target=position.target,
        reason=reason,
        pnl=pnl,
        r_multiple=r_multiple,
        regime_at_entry=position.regime,
        leverage_used=position.leverage_used,
        funding_paid=funding_paid,
    )


def _funding_cost(position: _Position, exit_ts: datetime, events: Sequence[FundingEvent]) -> Decimal:
    """(entry_ts, exit_ts] 内每个时点：多头 cost = rate×qty×mark（正扣减），空头符号相反。"""
    sign = Decimal("1") if position.side == "buy" else Decimal("-1")
    total = Decimal("0")
    for ev in events:
        if ev.ts <= position.entry_ts:
            continue
        if ev.ts > exit_ts:
            break
        total += sign * ev.rate * position.qty * ev.mark
    return q_cash(total)


def _fee(qty: Decimal, price: Decimal, rate: float) -> Decimal:
    if rate <= 0:
        return Decimal("0")
    return q_cash(qty * price * Decimal(str(rate)))


def _slip(price: Decimal, side: Side, slippage_bps: float) -> Decimal:
    if slippage_bps <= 0:
        return price
    slip = Decimal(str(slippage_bps)) / Decimal("10000")
    if side == "buy":
        return q_px(price * (Decimal("1") + slip))
    return q_px(price * (Decimal("1") - slip))


def _px(value: float) -> Decimal:
    return q_px(Decimal(format(value, ".10f")))
