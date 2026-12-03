"""Position-rights scheme B research: overlap → observe → grant Trend.

On same-bar band-5 reclaim where 1h and 4h regimes agree:
  1. Open a v1.1-style fade lot (TP 2w / SL 5w) immediately.
  2. Observe the next ``observe_bars`` 1h candles (entry bar excluded).
  3. Grant Trend (replace with TP 4w / SL 2w from original entry) only if:
       - price held the reclaim level (long: low >= entry - eps; short: high <= entry + eps)
       - and the fade lot did not hit TP or SL during the window.
     If fade hits TP first → Trend aborted (mean-reversion harvest only).
     If fade hits SL first → pause, no Trend.

Non-overlap:
  - v1.1 alone (1h regime, band 4 or 5): fade book as usual.
  - Trend alone (4h regime, band 5, no same-bar v1.1): Trend book as usual.

Single lot at a time for this combined book. Risk 1% of equity to the active stop.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from _gen_price_channel import load_ohlcv, price_channel
from sma_channel_trend_v1_0_test import (
    LENGTH,
    MAKER_FEE,
    TAKER_FEE,
    COST_MULTIPLE,
    PAUSE_BARS,
    START_EQUITY,
    RISK_FRACTION,
    MAX_LEVERAGE,
    _segments,
    _align_4h_regime,
    _regime_series,
    _funding_series,
    _slice,
)

EDGE_BANDS_V11 = (5, 4)
EDGE_BANDS_TREND = (5,)


@dataclass
class Lot:
    side: int
    qty: float
    entry: float
    tp: float
    stop: float
    opened_at: int
    style: str  # "fade" | "trend"
    reclaim: float
    width: float
    observe_until: int  # inclusive last bar of observation; -1 if N/A
    pending_trend: bool


def _reclaim_hits_on_bar(
    i: int,
    *,
    side: int,
    bands: tuple[int, ...],
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    mid: np.ndarray,
    width: np.ndarray,
    armed: set[tuple[int, int]],
) -> list[tuple[float, int]]:
    if not np.isfinite(mid[i]) or width[i] <= 0:
        return []
    min_gap = COST_MULTIPLE * 2.0 * MAKER_FEE * mid[i]
    if width[i] < min_gap:
        return []
    levels = [(b, float(mid[i] - side * width[i] * b)) for b in bands]
    if side > 0:
        for b, lv in levels:
            if open_[i] <= lv:
                armed.add((1, b))
    else:
        for b, lv in levels:
            if open_[i] >= lv:
                armed.add((-1, b))
    hits: list[tuple[float, int]] = []
    for p0, p1 in _segments(open_[i], high[i], low[i], close[i]):
        if p0 == p1:
            continue
        upward = p1 > p0
        for b, lv in levels:
            key = (side, b)
            if side > 0:
                if not upward and p1 <= lv:
                    armed.add(key)
                elif upward and key in armed and p0 <= lv < p1:
                    hits.append((lv, b))
                    armed.discard(key)
            else:
                if upward and p1 >= lv:
                    armed.add(key)
                elif key in armed and p1 < lv <= p0:
                    hits.append((lv, b))
                    armed.discard(key)
    hits.sort(key=lambda item: item[0] if side > 0 else -item[0])
    return hits


def _path_hit(
    side: int,
    tp: float,
    stop: float,
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    check_open_gap: bool,
) -> tuple[str, float] | None:
    if check_open_gap:
        if side > 0:
            if open_ <= stop:
                return "stop", float(open_)
            if open_ >= tp:
                return "tp", float(tp)
        else:
            if open_ >= stop:
                return "stop", float(open_)
            if open_ <= tp:
                return "tp", float(tp)
    for p0, p1 in _segments(open_, high, low, close):
        if p0 == p1:
            continue
        if side > 0:
            if p0 < tp <= p1:
                return "tp", float(tp)
            if p1 <= stop < p0:
                return "stop", float(stop)
        else:
            if p1 <= tp < p0:
                return "tp", float(tp)
            if p0 < stop <= p1:
                return "stop", float(stop)
    return None


def simulate_scheme_b(
    frame: pd.DataFrame,
    *,
    observe_bars: int = 4,
    hold_mode: str = "wick",  # wick | close | none
    maker_fee: float = MAKER_FEE,
    taker_fee: float = TAKER_FEE,
    start_equity: float = START_EQUITY,
    risk_fraction: float = RISK_FRACTION,
    funding: pd.Series | None = None,
) -> dict:
    channel = price_channel(frame, length=LENGTH, multiplier=1.0, ma="SMA", bands=5).shift(1)
    dates = pd.to_datetime(frame["date"], utc=True)
    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    mid = channel["mid"].to_numpy(dtype=float)
    width = channel["width"].to_numpy(dtype=float)
    regime_1h = _regime_series(mid, width)
    regime_4h, _ = _align_4h_regime(frame, er_min=None)

    funding_rate = np.zeros(len(frame))
    if funding is not None and len(funding):
        funding_rate = np.nan_to_num(funding.reindex(dates).to_numpy(dtype=float), nan=0.0)

    n = len(frame)
    cash = start_equity
    lot: Lot | None = None
    pause_until = 0
    armed_1h: set[tuple[int, int]] = set()
    armed_4h: set[tuple[int, int]] = set()
    equity = np.full(n, np.nan)

    opened_fade = 0
    opened_trend = 0
    granted_trend = 0
    aborted_on_fade_tp = 0
    aborted_on_breach = 0
    aborted_on_fade_sl = 0
    tp_pnl = 0.0
    stop_pnl = 0.0
    end_pnl = 0.0
    trade_fees = 0.0
    funding_paid = 0.0
    take_profits = 0
    stops = 0
    fills: list[dict] = []
    hold_bars: list[int] = []

    def mark(price: float) -> float:
        if lot is None:
            return cash
        return cash + lot.side * lot.qty * price

    def book_fill(side: int, qty: float, price: float, fee_rate: float) -> None:
        nonlocal cash, trade_fees
        notion = qty * price
        fee = notion * fee_rate
        cash -= side * notion
        cash -= fee
        trade_fees += fee

    def close_lot(price: float, fee_rate: float, bucket: str, i: int) -> None:
        nonlocal lot, pause_until, take_profits, stops, tp_pnl, stop_pnl, end_pnl
        assert lot is not None
        book_fill(-lot.side, lot.qty, price, fee_rate)
        pnl = lot.side * lot.qty * (price - lot.entry)
        if bucket == "tp":
            take_profits += 1
            tp_pnl += pnl
        elif bucket == "stop":
            stops += 1
            stop_pnl += pnl
            pause_until = i + PAUSE_BARS
        else:
            end_pnl += pnl
        hold_bars.append(i - lot.opened_at)
        fills.append(
            {
                "i": lot.opened_at,
                "exit_i": i,
                "side": lot.side,
                "entry": lot.entry,
                "exit": price,
                "bucket": bucket,
                "style": lot.style,
                "pnl": pnl,
            }
        )
        lot = None

    def open_lot(
        side: int,
        level: float,
        entry_width: float,
        i: int,
        *,
        style: str,
        observe_until: int,
        pending_trend: bool,
    ) -> None:
        nonlocal lot, opened_fade, opened_trend, cash
        if style == "fade":
            tp = level + side * 2.0 * entry_width
            stop = level - side * 5.0 * entry_width
            opened_fade += 1
        else:
            tp = level + side * 4.0 * entry_width
            stop = level - side * 2.0 * entry_width
            opened_trend += 1
        stop_dist = abs(level - stop)
        if stop_dist <= 0 or level <= 0:
            return
        equity_now = max(mark(level), 0.0)
        qty = equity_now * risk_fraction / stop_dist
        max_notional = equity_now * MAX_LEVERAGE
        if qty * level > max_notional:
            qty = max_notional / level
        if qty <= 0:
            return
        book_fill(side, qty, level, maker_fee)
        lot = Lot(
            side=side,
            qty=qty,
            entry=level,
            tp=tp,
            stop=stop,
            opened_at=i,
            style=style,
            reclaim=level,
            width=entry_width,
            observe_until=observe_until,
            pending_trend=pending_trend,
        )

    def upgrade_to_trend(i: int) -> None:
        nonlocal lot, granted_trend
        assert lot is not None and lot.pending_trend
        side = lot.side
        entry = lot.entry
        width = lot.width
        qty = lot.qty
        # Flatten fee-neutral restyle: keep same qty, retarget exit levels.
        lot.tp = entry + side * 4.0 * width
        lot.stop = entry - side * 2.0 * width
        lot.style = "trend"
        lot.pending_trend = False
        lot.observe_until = -1
        granted_trend += 1
        fills.append(
            {
                "i": i,
                "exit_i": i,
                "side": side,
                "entry": entry,
                "exit": entry,
                "bucket": "grant_trend",
                "style": "upgrade",
                "pnl": 0.0,
            }
        )

    def held_reclaim(lot_: Lot, i: int) -> bool:
        # Over the observation bars after entry, price must not pierce back through reclaim.
        if hold_mode == "none":
            return True
        start = lot_.opened_at + 1
        end = min(i, lot_.observe_until) + 1
        if start >= end:
            return True
        if hold_mode == "close":
            series = close[start:end]
            if lot_.side > 0:
                return bool(np.min(series) >= lot_.reclaim - 1e-12)
            return bool(np.max(series) <= lot_.reclaim + 1e-12)
        if lot_.side > 0:
            return bool(np.min(low[start:end]) >= lot_.reclaim - 1e-12)
        return bool(np.max(high[start:end]) <= lot_.reclaim + 1e-12)

    for i in range(n):
        if lot is not None and funding_rate[i] != 0.0:
            payment = lot.side * lot.qty * open_[i] * funding_rate[i]
            cash -= payment
            funding_paid += payment

        # Manage open lot.
        if lot is not None and lot.opened_at < i:
            hit = _path_hit(
                lot.side,
                lot.tp,
                lot.stop,
                open_[i],
                high[i],
                low[i],
                close[i],
                check_open_gap=True,
            )
            if hit is not None:
                kind, price = hit
                if lot.pending_trend:
                    if kind == "tp":
                        aborted_on_fade_tp += 1
                    else:
                        aborted_on_fade_sl += 1
                close_lot(price, maker_fee if kind == "tp" else taker_fee, kind, i)

            # End of observation window: decide Trend grant.
            if lot is not None and lot.pending_trend and i >= lot.observe_until:
                if held_reclaim(lot, i):
                    upgrade_to_trend(i)
                else:
                    aborted_on_breach += 1
                    lot.pending_trend = False
                    lot.observe_until = -1
                    # Keep fade targets; no upgrade.

        # New entries only when flat.
        if lot is None and i >= pause_until and i >= LENGTH * 2 and np.isfinite(mid[i]) and width[i] > 0:
            r1 = int(regime_1h[i])
            r4 = int(regime_4h[i])
            if r1 == 0:
                armed_1h.clear()
            if r4 == 0:
                armed_4h.clear()

            hits_1h: list[tuple[float, int]] = []
            hits_4h: list[tuple[float, int]] = []
            if r1 != 0:
                hits_1h = _reclaim_hits_on_bar(
                    i,
                    side=r1,
                    bands=EDGE_BANDS_V11,
                    open_=open_,
                    high=high,
                    low=low,
                    close=close,
                    mid=mid,
                    width=width,
                    armed=armed_1h,
                )
            if r4 != 0:
                hits_4h = _reclaim_hits_on_bar(
                    i,
                    side=r4,
                    bands=EDGE_BANDS_TREND,
                    open_=open_,
                    high=high,
                    low=low,
                    close=close,
                    mid=mid,
                    width=width,
                    armed=armed_4h,
                )

            overlap = (
                hits_1h
                and hits_4h
                and r1 == r4
                and r1 != 0
                and hits_1h[0][1] == 5
                and hits_4h[0][1] == 5
            )
            if overlap:
                level = hits_1h[0][0]
                if observe_bars <= 0:
                    # Scheme-A-like: grant Trend immediately on overlap.
                    open_lot(
                        r1,
                        level,
                        float(width[i]),
                        i,
                        style="trend",
                        observe_until=-1,
                        pending_trend=False,
                    )
                    granted_trend += 1
                else:
                    open_lot(
                        r1,
                        level,
                        float(width[i]),
                        i,
                        style="fade",
                        observe_until=i + observe_bars,
                        pending_trend=True,
                    )
            elif hits_4h and r4 != 0 and not hits_1h:
                # Trend-only (no same-bar v1.1 hit).
                level, _band = hits_4h[0]
                open_lot(
                    r4,
                    level,
                    float(width[i]),
                    i,
                    style="trend",
                    observe_until=-1,
                    pending_trend=False,
                )
            elif hits_1h and r1 != 0:
                # v1.1 alone, or v1.1 band4 while trend silent / disagreed.
                level, _band = hits_1h[0]
                open_lot(
                    r1,
                    level,
                    float(width[i]),
                    i,
                    style="fade",
                    observe_until=-1,
                    pending_trend=False,
                )

        equity[i] = mark(close[i])

    if lot is not None:
        close_lot(close[n - 1], taker_fee, "end", n - 1)
        equity[n - 1] = mark(close[n - 1])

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
    wins = [f["pnl"] for f in fills if f["bucket"] in {"tp", "stop", "end"} and f["pnl"] > 0]
    losses = [f["pnl"] for f in fills if f["bucket"] in {"tp", "stop", "end"} and f["pnl"] < 0]
    gross_win = float(sum(wins)) if wins else 0.0
    gross_loss = float(-sum(losses)) if losses else 0.0
    pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else float("nan"))
    closed = take_profits + stops
    winrate = take_profits / closed if closed else float("nan")
    days = max((dates.iloc[-1] - dates.iloc[0]).total_seconds() / 86400.0, 1.0)
    opened = opened_fade + opened_trend
    return {
        "observe_bars": observe_bars,
        "start": str(dates.iloc[0]),
        "end": str(dates.iloc[-1]),
        "end_equity": float(curve["equity"].iloc[-1]),
        "return": float(curve["equity"].iloc[-1]) / start_equity - 1.0,
        "sharpe": sharpe,
        "max_drawdown": float(drawdown.min()) if len(drawdown) else float("nan"),
        "opened": opened,
        "opened_fade": opened_fade,
        "opened_trend_direct": opened_trend,
        "granted_trend": granted_trend,
        "aborted_on_fade_tp": aborted_on_fade_tp,
        "aborted_on_fade_sl": aborted_on_fade_sl,
        "aborted_on_breach": aborted_on_breach,
        "take_profits": take_profits,
        "stops": stops,
        "winrate": winrate,
        "profit_factor": pf,
        "trades_per_week": opened / (days / 7.0),
        "tp_pnl": tp_pnl,
        "stop_pnl": stop_pnl,
        "fees": trade_fees,
        "funding_paid": funding_paid,
        "median_hold_bars": float(np.median(hold_bars)) if hold_bars else float("nan"),
        "grant_rate": (
            granted_trend / (granted_trend + aborted_on_fade_tp + aborted_on_fade_sl + aborted_on_breach)
            if (granted_trend + aborted_on_fade_tp + aborted_on_fade_sl + aborted_on_breach)
            else float("nan")
        ),
    }


def _print(title: str, r: dict) -> None:
    print(title)
    print(
        f"  equity→{r['end_equity']:.2f} ret={r['return']:.4f} sharpe={r['sharpe']:.3f}"
        f" maxDD={r['max_drawdown']:.3f} PF={r['profit_factor']:.3f} winrate={r['winrate']:.3f}"
    )
    print(
        f"  opened={r['opened']} fade={r['opened_fade']} trend_direct={r['opened_trend_direct']}"
        f" granted={r['granted_trend']} grant_rate={r['grant_rate']:.3f}"
        f" abort_tp={r['aborted_on_fade_tp']} abort_sl={r['aborted_on_fade_sl']}"
        f" abort_breach={r['aborted_on_breach']}"
    )
    print(
        f"  tp={r['take_profits']} stops={r['stops']} trades/week={r['trades_per_week']:.3f}"
        f" median_hold={r['median_hold_bars']:.1f} fees={r['fees']:.2f}"
    )


if __name__ == "__main__":
    # Allow running as script from ChannelDetect/ or strategies/.
    import sys

    here = Path(__file__).resolve().parent
    strategies = here.parent if here.name == "ChannelDetect" else here
    if str(strategies) not in sys.path:
        sys.path.insert(0, str(strategies))

    root = Path(__file__).resolve().parents[3]
    data_dir = root / "user_data" / "data" / "binance" / "futures"
    pairs = {
        "BTC": ("2023-11-01", "2026-09-24"),
        "ETH": ("2023-11-01", "2026-09-23"),
        "SOL": ("2023-11-01", "2026-09-23"),
    }
    for pair, (start, end) in pairs.items():
        raw = load_ohlcv(pair, "1h", data_dir)
        raw["date"] = pd.to_datetime(raw["date"], utc=True)
        window = _slice(raw, start, end)
        funding = _funding_series(root, "1h", pair)
        print(f"\n===== {pair} =====")
        for obs in (0, 2, 4, 6):
            for hold in ("wick", "close"):
                if obs == 0 and hold == "close":
                    continue
                report = simulate_scheme_b(
                    window, observe_bars=obs, hold_mode=hold, funding=funding
                )
                tag = f"{pair} observe={obs}h" + ("" if obs == 0 else f" hold={hold}")
                _print(tag, report)
