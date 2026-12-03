"""Sma Channel Strategy V1.1.

Directional grid inside a Price Channel. V1.0 is frozen. Changes live here.

The channel is JayRogers High-Low Difference Channels: SMA of hl2, width equal
to SMA(high) - SMA(low), multiplier 1, outer bands 1 through 5. Length stays
20 bars. On 1-hour candles that is 20 hours. Those three numbers are fixed.

Over the last ``length`` bars, a drift of more than one width starts an
uptrend or a downtrend. The trend stays in force until that drift crosses
back through zero. An uptrend buys the lower edge, bands 4 and 5, and only
after price has already traded through that band and crossed back up through
it. A downtrend sells the upper edge the same way: the band has to be pierced
first, and the fill is the cross back down toward the midline. A cross that
is still running out through the band does not open. The fade that would
fight the drift stays closed, and a range opens nothing. V1.0 did the
opposite: it faded the edge only while the book was a range, and a trend
opened nothing. Lots already open keep the take-profit and stop fixed at
their fill.

The exit is fixed at the fill, in that bar's channel width. Take profit is
two widths. The stop is five widths, the same distance V1.0 used on an edge
fade. A resting limit takes the profit. A stop that gaps through fills at
the open.

One campaign holds at most as many rungs as that entry zone has. The full
campaign notional is six times equity, set when its first fill arrives.
A rung closer than two maker round trips from its exit is not posted.
After a stop fills, the book opens nothing for the next 48 bars. On the
1-hour candles that is 48 hours. A lot already open keeps the take-profit
and stop fixed at its fill. The 20-hour drift is not an exit. A 7-day
option risk reversal is not an entry filter.

Bitcoin from 2023-01-01 through 2026-09-24 is the in-sample, at six times
equity. This book goes from 1000 to 232161 USDT, and the minimum stays 1000.
All 244 entries are with-trend edge fades taken on the cross back through
the band. Of the 243 that exit at a target or a stop, 214 are targets, so
the win rate is 88.1%. Average target pnl over average stop pnl is 0.357.
Targets make 401798 and stops lose 152703. Fees are 17298. Funding costs 57.
Median target distance is 2 widths, median stop is 5 widths, median hold 5
hours. Longs make 124217, shorts make 124300. Sharpe is 3.02 and the maximum
drawdown is 32.0%, from 105959 to 72015 inside 2025-07-31 through 2026-07-28.
A 2000-path block bootstrap has median return about +22298%. The share of
paths with Sharpe at least 2 is 98.2%.

Gold XAU/USDT perpetual from 2025-12-11 through 2026-09-25 is the
out-of-sample, same book, with its own funding. It goes from 1000 to 1626
on 59 entries, win rate 86.4%, pnl ratio 0.434, Sharpe 2.44, maximum
drawdown 14.2%. Bitcoin over that same calendar goes from 1000 to 2494,
win rate 88.2%, pnl ratio 0.373, Sharpe 2.94, drawdown 26.7%.

ETH/USDT perpetual from 2023-11-01 through 2026-09-23 uses the same book.
It goes from 1000 to 7519 on 161 entries, win rate 77.6%, pnl ratio 0.388,
Sharpe 1.20, maximum drawdown 73.8%.

Perpetual funding is charged on the net coin inventory at the exchange
timestamps. Nothing here is searched to raise Sharpe.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from ChannelDetect._gen_price_channel import load_ohlcv, price_channel

NAME = "Sma Channel Strategy V1.1"

LENGTH = 20
MULTIPLIER = 1.0
BANDS = 5
MAKER_FEE = 0.0002
TAKER_FEE = 0.0005
COST_MULTIPLE = 2.0
# Full inventory on one side, divided by equity at the first fill of a flat book.
MAX_SIDE_EXPOSURE = 6.0
# Bars with no new opens after a stop. 48 one-hour bars are two days.
PAUSE_BARS = 48
START_EQUITY = 1000.0
# Half the band-4-to-midline distance. Frozen at the fill.
TAKE_PROFIT_WIDTHS = 2.0
# Trend entries stop one full edge out. Edge fades get one extra width.
STOP_WIDTHS = 4.0
RANGE_STOP_WIDTHS = 5.0


@dataclass
class Lot:
    side: int
    qty: float
    entry: float
    tp: float
    stop: float
    opened_at: int
    ident: int
    style: str


def _keep_levels(raw: list[float], mid: float, low: float, high: float, min_gap: float) -> list[float]:
    kept = [low, mid, high]
    others = sorted(
        (level for level in raw if min(abs(level - low), abs(level - mid), abs(level - high)) > 0),
        key=lambda level: -abs(level - mid),
    )
    for level in others:
        if all(abs(level - prev) >= min_gap for prev in kept):
            kept.append(level)
    kept.sort()
    return kept


def _segments(open_: float, high: float, low: float, close: float) -> list[tuple[float, float]]:
    points = (open_, low, high, close) if close >= open_ else (open_, high, low, close)
    return list(zip(points, points[1:]))


def _ladder(
    i: int,
    *,
    length: int,
    mid: np.ndarray,
    width: np.ndarray,
    down5: np.ndarray,
    up5: np.ndarray,
    center_low: np.ndarray,
    center_up: np.ndarray,
    down_bands: list[np.ndarray],
    up_bands: list[np.ndarray],
    open_: np.ndarray,
    maker_fee: float,
    cost_multiple: float,
) -> tuple[list[float], int, float] | None:
    if i < length * 2 or not np.isfinite(mid[i]) or width[i] <= 0:
        return None
    if not (np.isfinite(down5[i]) and np.isfinite(up5[i])):
        return None
    raw = [float(down5[i]), float(up5[i]), float(mid[i]), float(center_low[i]), float(center_up[i])]
    raw.extend(float(series[i]) for series in down_bands)
    raw.extend(float(series[i]) for series in up_bands)
    min_gap = cost_multiple * 2.0 * maker_fee * float(mid[i])
    levels = _keep_levels(raw, float(mid[i]), float(down5[i]), float(up5[i]), min_gap)
    mid_index = min(range(len(levels)), key=lambda idx: abs(levels[idx] - mid[i]))
    if mid_index in (0, len(levels) - 1):
        return None
    return levels, mid_index, min_gap


def _book_levels(
    levels: list[float],
    mid_index: int,
    exit_up: float,
    exit_down: float,
    width: float,
) -> dict[str, list[int]]:
    """Split rungs into range-edge entries, near-mean trend entries, and exits."""
    mid = levels[mid_index]
    near = width / 2.0
    books: dict[str, list[int]] = {
        "range_long": [],
        "range_short": [],
        "trend_long": [],
        "trend_short": [],
        "range_long_exit": [],
        "range_short_exit": [],
        "trend_long_exit": [],
        "trend_short_exit": [],
    }
    for idx, level in enumerate(levels):
        if level >= exit_up * (1.0 - 1e-8):
            books["range_short"].append(idx)
            books["trend_long_exit"].append(idx)
        elif level <= exit_down * (1.0 + 1e-8):
            books["range_long"].append(idx)
            books["trend_short_exit"].append(idx)
        elif level > mid:
            if level - mid <= near * (1.0 + 1e-8):
                books["trend_long"].append(idx)
        elif level < mid:
            if mid - level <= near * (1.0 + 1e-8):
                books["trend_short"].append(idx)
        else:
            books["range_long_exit"].append(idx)
            books["range_short_exit"].append(idx)
    return books


def _band_key(side: int, level: float, mid_px: float, width_px: float) -> tuple[int, int]:
    return side, int(round(abs(level - mid_px) / width_px))


def _reclaim_hits(
    side: int,
    *,
    upward: bool,
    regime: str,
    books: dict[str, list[int]],
    levels: list[float],
    p0: float,
    p1: float,
    min_gap: float,
    mid_px: float,
    width_px: float,
    armed: set[tuple[int, int]],
) -> list[tuple[float, int]]:
    """Open only after price crosses back through a band it has already pierced."""
    if width_px <= 0:
        return []
    if side > 0:
        if regime != "up":
            return []
        indexes = books["pull_long"]
    else:
        if regime != "down":
            return []
        indexes = books["pull_short"]
    hits: list[tuple[float, int]] = []
    for idx in indexes:
        level = levels[idx]
        key = _band_key(side, level, mid_px, width_px)
        if side > 0:
            if not upward and p1 <= level:
                armed.add(key)
            elif upward and key in armed and p0 <= level < p1:
                if idx + 1 < len(levels) and abs(levels[idx + 1] - level) >= min_gap:
                    hits.append((level, idx))
                armed.discard(key)
        elif upward and p1 >= level:
            armed.add(key)
        elif key in armed and p1 < level <= p0:
            if idx > 0 and abs(levels[idx - 1] - level) >= min_gap:
                hits.append((level, idx))
            armed.discard(key)
    hits.sort(key=lambda item: -side * item[0])
    return hits


def simulate(
    frame: pd.DataFrame,
    *,
    length: int = LENGTH,
    multiplier: float = MULTIPLIER,
    bands: int = BANDS,
    maker_fee: float = MAKER_FEE,
    taker_fee: float = TAKER_FEE,
    cost_multiple: float = COST_MULTIPLE,
    max_side: float = MAX_SIDE_EXPOSURE,
    start_equity: float = START_EQUITY,
    funding: pd.Series | None = None,
    trace: bool = False,
) -> dict:
    """Event backtest. ``frame`` needs date, open, high, low, close.

    ``funding`` is a series of perpetual funding rates indexed by timestamp.
    Positive rates are paid by net longs.
    """
    channel = price_channel(frame, length=length, multiplier=multiplier, ma="SMA", bands=bands).shift(1)
    dates = pd.to_datetime(frame["date"], utc=True)
    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    mid = channel["mid"].to_numpy(dtype=float)
    width = channel["width"].to_numpy(dtype=float)
    down5 = channel[f"down_{bands}"].to_numpy(dtype=float)
    up5 = channel[f"up_{bands}"].to_numpy(dtype=float)
    center_low = channel["center_lower"].to_numpy(dtype=float)
    center_up = channel["center_upper"].to_numpy(dtype=float)
    down_bands = [channel[f"down_{band}"].to_numpy(dtype=float) for band in range(1, bands)]
    up_bands = [channel[f"up_{band}"].to_numpy(dtype=float) for band in range(1, bands)]
    funding_rate = np.zeros(len(frame))
    if funding is not None and len(funding):
        aligned = funding.reindex(dates)
        funding_rate = aligned.to_numpy(dtype=float)
        funding_rate = np.nan_to_num(funding_rate, nan=0.0)

    n = len(frame)
    equity = np.full(n, np.nan)
    cash = start_equity
    lots: list[Lot] = []
    unit_notional = 0.0
    next_ident = 1

    gross = 0.0
    trade_fees = 0.0
    funding_paid = 0.0
    opened = 0
    range_opened = 0
    pull_opened = 0
    trend_opened = 0
    take_profits = 0
    tp_pnl = 0.0
    reductions = 0
    reduce_pnl = 0.0
    end_pnl = 0.0
    long_pnl = 0.0
    short_pnl = 0.0
    hold_bars: list[int] = []
    tp_gaps: list[float] = []
    tp_widths: list[float] = []
    reduce_widths: list[float] = []
    both_sides = 0
    long_only = 0
    short_only = 0
    max_gross_frac = 0.0
    liquidated = False
    fills: list[dict] = []
    quoting: list[int] = []
    quotes: list[tuple[int, int, float]] = []
    regime_state = "range"
    pause_until = 0
    armed: set[tuple[int, int]] = set()

    def net_qty() -> float:
        return sum(lot.side * lot.qty for lot in lots)

    def mark(price: float) -> float:
        return cash + net_qty() * price

    def book_fill(side: int, qty: float, price: float, fee_rate: float) -> None:
        nonlocal cash, trade_fees
        notion = qty * price
        fee = notion * fee_rate
        cash -= side * notion
        cash -= fee
        trade_fees += fee

    def realize(lot: Lot, price: float, bucket: str) -> None:
        nonlocal gross, tp_pnl, reduce_pnl, reductions, end_pnl, long_pnl, short_pnl, take_profits
        pnl = lot.side * lot.qty * (price - lot.entry)
        gross += pnl
        if lot.side > 0:
            long_pnl += pnl
        else:
            short_pnl += pnl
        opened_width = float(width[lot.opened_at])
        moved_widths = abs(price - lot.entry) / opened_width if opened_width > 0 else float("nan")
        if bucket == "tp":
            tp_pnl += pnl
            take_profits += 1
            tp_gaps.append(lot.side * (price - lot.entry) / lot.entry)
            tp_widths.append(moved_widths)
        elif bucket == "reduce":
            reduce_pnl += pnl
            reductions += 1
            reduce_widths.append(moved_widths)
        else:
            end_pnl += pnl
        hold_bars.append(i - lot.opened_at)

    def close_lot(lot: Lot, price: float, fee_rate: float, bucket: str) -> None:
        nonlocal pause_until
        book_fill(-lot.side, lot.qty, price, fee_rate)
        realize(lot, price, bucket)
        if bucket == "reduce":
            pause_until = i + PAUSE_BARS
        if trace:
            for row in fills:
                if row["ident"] == lot.ident and row["exit_i"] < 0:
                    row["exit_i"] = i
                    row["exit"] = price
                    row["bucket"] = bucket
                    row["pnl"] = lot.side * lot.qty * (price - lot.entry)
                    break
        lots.remove(lot)

    def occupied(side: int, level: float, min_gap: float) -> bool:
        return any(lot.side == side and abs(lot.entry - level) < min_gap for lot in lots)

    def side_count(side: int) -> int:
        return sum(1 for lot in lots if lot.side == side)

    def ensure_unit(price: float, slots: int) -> None:
        nonlocal unit_notional
        if unit_notional <= 0:
            unit_notional = max(mark(price), 0.0) * max_side / max(slots, 1)

    def style_count(side: int, style: str) -> int:
        return sum(1 for lot in lots if lot.side == side and lot.style == style)

    def close_ident(ident: int, price: float, fee_rate: float, bucket: str) -> None:
        for lot in lots:
            if lot.ident == ident:
                close_lot(lot, price, fee_rate, bucket)
                return

    def campaign_notional(price: float, slots: int, side: int, style: str) -> float:
        existing = [lot for lot in lots if lot.side == side and lot.style == style]
        if existing:
            return existing[0].qty * existing[0].entry
        return max(mark(price), 0.0) * max_side / max(slots, 1)

    for i in range(n):
        if lots and funding_rate[i] != 0.0:
            payment = net_qty() * open_[i] * funding_rate[i]
            cash -= payment
            funding_paid += payment

        posted = _ladder(
            i,
            length=length,
            mid=mid,
            width=width,
            down5=down5,
            up5=up5,
            center_low=center_low,
            center_up=center_up,
            down_bands=down_bands,
            up_bands=up_bands,
            open_=open_,
            maker_fee=maker_fee,
            cost_multiple=cost_multiple,
        )
        quoted = False
        if not liquidated and np.isfinite(mid[i]) and width[i] > 0 and bands >= 2 and i >= length:
            exit_up = float(up_bands[bands - 2][i])
            exit_down = float(down_bands[bands - 2][i])
            prior = float(mid[i - length])
            regime = ""
            drift = float("nan")
            if np.isfinite(exit_up) and np.isfinite(exit_down) and np.isfinite(prior):
                drift = float(mid[i] - prior)
                if drift > width[i]:
                    regime_state = "up"
                elif drift < -width[i]:
                    regime_state = "down"
                elif regime_state == "up" and drift <= 0:
                    regime_state = "range"
                elif regime_state == "down" and drift >= 0:
                    regime_state = "range"
                regime = regime_state
            for lot in list(lots):
                if lot.side > 0:
                    if open_[i] <= lot.stop:
                        close_lot(lot, open_[i], taker_fee, "reduce")
                    elif open_[i] >= lot.tp:
                        close_lot(lot, lot.tp, maker_fee, "tp")
                elif open_[i] >= lot.stop:
                    close_lot(lot, open_[i], taker_fee, "reduce")
                elif open_[i] <= lot.tp:
                    close_lot(lot, lot.tp, maker_fee, "tp")

            books: dict[str, list[int]] = {name: [] for name in (
                "range_long", "range_short", "trend_long", "trend_short",
                "range_long_exit", "range_short_exit", "trend_long_exit", "trend_short_exit",
            )}
            levels: list[float] = []
            min_gap = 0.0
            if posted is not None and regime:
                levels, mid_index, min_gap = posted
                books = _book_levels(levels, mid_index, exit_up, exit_down, float(width[i]))
                books["pull_long"] = books["range_long"]
                books["pull_short"] = books["range_short"]
                if regime != "up":
                    armed.difference_update([key for key in armed if key[0] > 0])
                if regime != "down":
                    armed.difference_update([key for key in armed if key[0] < 0])
                if regime == "up":
                    for idx in books["pull_long"]:
                        level = levels[idx]
                        if open_[i] <= level:
                            armed.add(_band_key(1, level, float(mid[i]), float(width[i])))
                elif regime == "down":
                    for idx in books["pull_short"]:
                        level = levels[idx]
                        if open_[i] >= level:
                            armed.add(_band_key(-1, level, float(mid[i]), float(width[i])))
                if trace and regime in ("up", "down") and i >= pause_until:
                    key, side = ("pull_long", 1) if regime == "up" else ("pull_short", -1)
                    if books[key] and style_count(side, "pull") < len(books[key]):
                        for idx in books[key]:
                            level = levels[idx]
                            if occupied(side, level, min_gap):
                                continue
                            if _band_key(side, level, float(mid[i]), float(width[i])) not in armed:
                                continue
                            quotes.append((i, side, level))
                            quoted = True

            def try_open(side: int, style: str, level_index: int) -> None:
                nonlocal next_ident, opened, range_opened, pull_opened, trend_opened
                if i < pause_until:
                    return
                key = f"{style}_{'long' if side > 0 else 'short'}"
                entry_indexes = books[key]
                if style_count(side, style) >= len(entry_indexes):
                    return
                level = levels[level_index]
                entry_width = float(width[i])
                stop_widths = RANGE_STOP_WIDTHS if style in ("range", "pull") else STOP_WIDTHS
                tp = level + side * TAKE_PROFIT_WIDTHS * entry_width
                stop = level - side * stop_widths * entry_width
                if occupied(side, level, min_gap) or abs(tp - level) < min_gap:
                    return
                notional = campaign_notional(level, len(entry_indexes), side, style)
                qty = notional / level
                book_fill(side, qty, level, maker_fee)
                lots.append(Lot(side, qty, level, tp, stop, i, next_ident, style))
                if trace:
                    fills.append(
                        {
                            "i": i,
                            "side": side,
                            "entry": level,
                            "tp": tp,
                            "stop": stop,
                            "ident": next_ident,
                            "exit_i": -1,
                            "exit": float("nan"),
                            "bucket": "",
                            "style": style,
                            "width": entry_width,
                        }
                    )
                next_ident += 1
                opened += 1
                if style == "range":
                    range_opened += 1
                elif style == "pull":
                    pull_opened += 1
                else:
                    trend_opened += 1

            for p0, p1 in _segments(open_[i], high[i], low[i], close[i]):
                events: list[tuple[float, int, str, int]] = []
                upward = p1 > p0
                if p1 != p0:
                    for lot in lots:
                        if lot.side > 0:
                            if p0 < lot.tp <= p1:
                                events.append((lot.tp, 0, "tp", lot.ident))
                            if p1 <= lot.stop < p0:
                                events.append((lot.stop, 0, "stop", lot.ident))
                        else:
                            if p1 <= lot.tp < p0:
                                events.append((lot.tp, 0, "tp", lot.ident))
                            if p0 < lot.stop <= p1:
                                events.append((lot.stop, 0, "stop", lot.ident))
                    if levels and width[i] > 0:
                        for side in (1, -1):
                            hits = _reclaim_hits(
                                side,
                                upward=upward,
                                regime=regime,
                                books=books,
                                levels=levels,
                                p0=p0,
                                p1=p1,
                                min_gap=min_gap,
                                mid_px=float(mid[i]),
                                width_px=float(width[i]),
                                armed=armed,
                            )
                            kind = "pull_long" if side > 0 else "pull_short"
                            for level, idx in hits:
                                events.append((level, 1, kind, idx))
                if upward:
                    events.sort(key=lambda item: (item[0], item[1]))
                else:
                    events.sort(key=lambda item: (-item[0], item[1]))
                for level_price, _order, kind, payload in events:
                    if kind == "tp":
                        close_ident(int(payload), level_price, maker_fee, "tp")
                        continue
                    if kind == "stop":
                        close_ident(int(payload), level_price, taker_fee, "reduce")
                        continue
                    style, side_name = kind.split("_")
                    try_open(1 if side_name == "long" else -1, style, int(payload))
                if not lots:
                    unit_notional = 0.0
        if trace:
            quoting.append(1 if quoted else 0)

        equity[i] = mark(close[i])
        if equity[i] <= 0 and lots and not liquidated:
            for lot in list(lots):
                close_lot(lot, close[i], taker_fee, "end")
            unit_notional = 0.0
            equity[i] = mark(close[i])
            liquidated = True
        longs = sum(1 for lot in lots if lot.side > 0)
        shorts = sum(1 for lot in lots if lot.side < 0)
        if longs and shorts:
            both_sides += 1
        elif longs:
            long_only += 1
        elif shorts:
            short_only += 1
        if equity[i] > 0:
            gross_notional = sum(lot.qty for lot in lots) * close[i]
            max_gross_frac = max(max_gross_frac, gross_notional / equity[i])

    if lots and not liquidated:
        i = n - 1
        for lot in list(lots):
            close_lot(lot, close[i], taker_fee, "end")
        equity[i] = mark(close[i])

    curve = pd.DataFrame({"date": dates, "equity": equity}).dropna()
    daily = curve.set_index("date")["equity"].resample("1D").last().dropna()
    returns = daily.pct_change().dropna()
    sharpe = (
        float(returns.mean() / returns.std() * np.sqrt(365))
        if len(returns) > 2 and float(returns.std()) > 0
        else float("nan")
    )
    peak = np.maximum.accumulate(curve["equity"].to_numpy())
    drawdown = curve["equity"].to_numpy() / peak - 1.0
    end_equity = float(curve["equity"].iloc[-1])
    finite_width = width[np.isfinite(width) & np.isfinite(mid) & (mid != 0)]
    finite_mid = mid[np.isfinite(width) & np.isfinite(mid) & (mid != 0)]
    return {
        "start": str(dates.iloc[0]),
        "end": str(dates.iloc[-1]),
        "bars": int(n),
        "start_equity": start_equity,
        "end_equity": end_equity,
        "return": end_equity / start_equity - 1.0,
        "sharpe": sharpe,
        "max_drawdown": float(drawdown.min()) if len(drawdown) else float("nan"),
        "opened": opened,
        "range_opened": range_opened,
        "pull_opened": pull_opened,
        "trend_opened": trend_opened,
        "take_profits": take_profits,
        "tp_pnl": tp_pnl,
        "trend_exits": reductions,
        "trend_pnl": reduce_pnl,
        "end_closes": opened - take_profits - reductions,
        "end_pnl": end_pnl,
        "long_pnl": long_pnl,
        "short_pnl": short_pnl,
        "gross": gross,
        "fees": trade_fees,
        "funding_paid": funding_paid,
        "open_lots": len(lots),
        "liquidated": liquidated,
        "min_equity": float(np.nanmin(equity)),
        "residual": end_equity - (start_equity + gross - trade_fees - funding_paid),
        "median_tp_gap": float(np.median(tp_gaps)) if tp_gaps else float("nan"),
        "median_tp_widths": float(np.nanmedian(tp_widths)) if tp_widths else float("nan"),
        "median_reduce_widths": float(np.nanmedian(reduce_widths)) if reduce_widths else float("nan"),
        "median_hold_bars": float(np.median(hold_bars)) if hold_bars else float("nan"),
        "both_sides_bars": both_sides,
        "long_only_bars": long_only,
        "short_only_bars": short_only,
        "max_gross_frac": max_gross_frac,
        "median_width_over_price": float(np.median(finite_width / finite_mid)) if len(finite_width) else float("nan"),
        "fee_hurdle": cost_multiple * 2.0 * maker_fee,
        "daily_returns": returns,
        "equity": curve,
        "fills": fills,
        "quoting": quoting,
        "quotes": quotes,
    }


def block_bootstrap(returns: pd.Series, *, block: int = 5, paths: int = 2000, seed: int = 7) -> pd.DataFrame:
    """Resample daily returns in blocks so a trend day stays attached to its neighbors."""
    values = returns.to_numpy(dtype=float)
    if len(values) < block * 2:
        raise ValueError("not enough daily returns for a block bootstrap")
    rng = np.random.default_rng(seed)
    n = len(values)
    starts = np.arange(0, n - block + 1)
    rows = []
    for _ in range(paths):
        taken = 0
        pieces = []
        while taken < n:
            start = int(rng.choice(starts))
            piece = values[start : start + block]
            need = n - taken
            pieces.append(piece[:need])
            taken += min(block, need)
        sample = np.concatenate(pieces)
        total = float(np.prod(1.0 + sample) - 1.0)
        std = float(sample.std(ddof=1))
        sharpe = float(sample.mean() / std * np.sqrt(365)) if std > 0 else float("nan")
        rows.append((total, sharpe))
    return pd.DataFrame(rows, columns=["return", "sharpe"])


def summarize_monte_carlo(paths: pd.DataFrame) -> dict:
    return {
        "paths": int(len(paths)),
        "median_return": float(paths["return"].median()),
        "p05_return": float(paths["return"].quantile(0.05)),
        "p95_return": float(paths["return"].quantile(0.95)),
        "positive_return_share": float((paths["return"] > 0).mean()),
        "median_sharpe": float(paths["sharpe"].median()),
        "p05_sharpe": float(paths["sharpe"].quantile(0.05)),
        "p95_sharpe": float(paths["sharpe"].quantile(0.95)),
        "sharpe_at_least_2_share": float((paths["sharpe"] >= 2.0).mean()),
    }


def _print_report(title: str, result: dict, monte: dict | None = None) -> None:
    print(title)
    print(f"  {result['start']} -> {result['end']}  bars={result['bars']}")
    print(
        f"  equity {result['start_equity']:.2f} -> {result['end_equity']:.2f}"
        f"  min={result['min_equity']:.2f}"
        f"  return={result['return']:.4f}  sharpe={result['sharpe']:.3f}"
        f"  maxDD={result['max_drawdown']:.3f}"
    )
    print(
        f"  opened={result['opened']} range={result['range_opened']}"
        f" pull={result['pull_opened']} trend={result['trend_opened']}"
        f" take_profits={result['take_profits']}"
        f"  stops={result['trend_exits']} end_closes={result['end_closes']}"
        f"  liquidated={result['liquidated']}"
    )
    print(
        f"  tp_pnl={result['tp_pnl']:.2f} stop_pnl={result['trend_pnl']:.2f} end_pnl={result['end_pnl']:.2f}"
        f"  long={result['long_pnl']:.2f} short={result['short_pnl']:.2f}"
        f"  fees={result['fees']:.2f} funding_paid={result['funding_paid']:.2f}"
        f"  residual={result['residual']:.4f}"
    )
    print(
        f"  hold_bars both={result['both_sides_bars']}"
        f"  long_only={result['long_only_bars']} short_only={result['short_only_bars']}"
        f"  max_gross={result['max_gross_frac']:.3f}"
        f"  median_hold={result['median_hold_bars']:.1f}"
        f"  median_tp_gap={result['median_tp_gap']:.6f}"
        f"  median_tp_widths={result['median_tp_widths']:.3f}"
        f"  median_reduce_widths={result['median_reduce_widths']:.3f}"
        f"  width/price={result['median_width_over_price']:.6f}"
    )
    if monte is not None:
        print(
            f"  MC n={monte['paths']} median_return={monte['median_return']:.4f}"
            f"  p05_return={monte['p05_return']:.4f} positive={monte['positive_return_share']:.3f}"
        )
        print(
            f"  MC median_sharpe={monte['median_sharpe']:.3f}"
            f"  p05={monte['p05_sharpe']:.3f} p95={monte['p95_sharpe']:.3f}"
            f"  share_sharpe>=2={monte['sharpe_at_least_2_share']:.3f}"
        )


def _funding_series(root, timeframe: str, pair: str = "BTC") -> pd.Series:
    path = root / "user_data" / "data" / "binance" / "futures" / f"{pair}_USDT_USDT-{timeframe}-funding_rate.feather"
    frame = pd.read_feather(path)
    frame["date"] = pd.to_datetime(frame["date"], utc=True)
    return frame.set_index("date")["funding_rate"].astype(float)


if __name__ == "__main__":
    import sys
    from pathlib import Path

    timeframe = sys.argv[1] if len(sys.argv) > 1 else "1h"
    root = Path(__file__).resolve().parents[3]
    data_dir = root / "user_data" / "data" / "binance" / "futures"
    btc = load_ohlcv("BTC", timeframe, data_dir)
    btc["date"] = pd.to_datetime(btc["date"], utc=True)
    eth = load_ohlcv("ETH", timeframe, data_dir)
    eth["date"] = pd.to_datetime(eth["date"], utc=True)
    btc_funding = _funding_series(root, timeframe, "BTC")
    eth_funding = _funding_series(root, timeframe, "ETH")
    btc_start = pd.Timestamp("2023-01-01", tz="UTC")
    windows = (
        ("BTC in-sample 2023-01-01", btc[btc["date"] >= btc_start], btc_funding),
        ("ETH out-of-sample", eth, eth_funding),
    )
    for title, window, funding in windows:
        report = simulate(window.reset_index(drop=True), funding=funding)
        monte = summarize_monte_carlo(block_bootstrap(report["daily_returns"]))
        _print_report(title, report, monte)
