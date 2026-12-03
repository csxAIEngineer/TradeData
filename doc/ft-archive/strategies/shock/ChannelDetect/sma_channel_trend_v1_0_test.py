"""SMA Channel Trend V1.0 research book.

4h SMA-channel regime gates direction. 1h outer-band reclaim times the fill.
Default exits flip v1.1's fade structure: stop 2 widths, target 4 widths (RR≈2).
Hard gate is profit factor on BTC; ETH/SOL/XAU are out-of-sample.

Frozen pack: primary_2w_4w, no ER filter, **band 5 only**.

BTC 2023-01-01→2026-09-24: opened=98, winrate=46.4%, pnl_ratio=1.96, PF=1.71,
  trades/week=0.50, sharpe=1.09, maxDD=5.8%.
ETH: PF=1.14. SOL: PF=1.66. XAU: PF=2.19.
Band 4+5 memory: BTC PF=1.76 / 170 trades; dropped band 4 after tag ablation.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from _gen_price_channel import load_ohlcv, price_channel


NAME = "Sma Channel Trend V1.0"

LENGTH = 20
BANDS = 5
MAKER_FEE = 0.0002
TAKER_FEE = 0.0005
COST_MULTIPLE = 2.0
PAUSE_BARS = 48
START_EQUITY = 1000.0
RISK_FRACTION = 0.01
MAX_LEVERAGE = 3.0
ATR_PERIOD = 14
# Frozen after Freqtrade ablation: band 4 alone underperformed; keep outer band 5 only.
EDGE_BANDS = (5,)

EXIT_PACKS = {
    "baseline_5w_2w": {"kind": "widths", "stop_w": 5.0, "tp_w": 2.0},
    "primary_2w_4w": {"kind": "widths", "stop_w": 2.0, "tp_w": 4.0},
    "atr_2atr_3r": {"kind": "atr", "stop_atr": 2.0, "target_r": 3.0},
}


@dataclass
class Lot:
    side: int
    qty: float
    entry: float
    tp: float
    stop: float
    opened_at: int
    ident: int
    tag: str
    width: float


def _segments(open_: float, high: float, low: float, close: float) -> list[tuple[float, float]]:
    points = (open_, low, high, close) if close >= open_ else (open_, high, low, close)
    return list(zip(points, points[1:]))


def _edge_levels(mid: float, width: float, min_gap: float, side: int) -> list[tuple[int, float]]:
    levels: list[tuple[int, float]] = []
    for band in EDGE_BANDS:
        level = mid - side * width * band
        neighbor = mid - side * width * (band - 1)
        if abs(neighbor - level) < min_gap:
            continue
        levels.append((band, float(level)))
    return levels


def _regime_series(mid: np.ndarray, width: np.ndarray, length: int = LENGTH) -> np.ndarray:
    """Return +1 up / -1 down / 0 range; sticky until drift crosses back through 0."""
    n = len(mid)
    out = np.zeros(n, dtype=int)
    state = 0
    for i in range(n):
        if i < length or not np.isfinite(mid[i]) or not np.isfinite(width[i]) or width[i] <= 0:
            out[i] = state
            continue
        prior = mid[i - length]
        if not np.isfinite(prior):
            out[i] = state
            continue
        drift = mid[i] - prior
        if drift > width[i]:
            state = 1
        elif drift < -width[i]:
            state = -1
        elif state == 1 and drift <= 0:
            state = 0
        elif state == -1 and drift >= 0:
            state = 0
        out[i] = state
    return out


def _atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, length: int = ATR_PERIOD) -> np.ndarray:
    prev = np.roll(close, 1)
    prev[0] = close[0]
    true_range = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    out = np.full(len(close), np.nan)
    if len(close) < length:
        return out
    out[length - 1] = np.mean(true_range[:length])
    alpha = 1.0 / length
    for i in range(length, len(close)):
        out[i] = out[i - 1] + alpha * (true_range[i] - out[i - 1])
    return out


def _efficiency(close: np.ndarray, length: int = LENGTH) -> np.ndarray:
    out = np.full(len(close), np.nan)
    steps = np.abs(np.diff(close, prepend=close[0]))
    cumulative = np.cumsum(steps)
    for i in range(length, len(close)):
        path = cumulative[i] - cumulative[i - length]
        if path > 0:
            out[i] = abs(close[i] - close[i - length]) / path
    return out


def _resample_4h(frame: pd.DataFrame) -> pd.DataFrame:
    indexed = frame.set_index(pd.to_datetime(frame["date"], utc=True))
    ohlc = indexed.resample("4h", label="left", closed="left").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    return ohlc.dropna(subset=["open", "high", "low", "close"]).reset_index()


def _align_4h_regime(frame_1h: pd.DataFrame, *, er_min: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Closed 4h regime (and optional ER) forward-filled onto 1h bars."""
    h4 = _resample_4h(frame_1h)
    channel = price_channel(h4, length=LENGTH, multiplier=1.0, ma="SMA", bands=BANDS).shift(1)
    mid = channel["mid"].to_numpy(dtype=float)
    width = channel["width"].to_numpy(dtype=float)
    regime = _regime_series(mid, width)
    close = h4["close"].to_numpy(dtype=float)
    er = _efficiency(close)
    h4_dates = pd.to_datetime(h4["date"], utc=True)
    # Only use a 4h bar after it has closed (next 4h open = +4h).
    valid_from = h4_dates + pd.Timedelta(hours=4)
    regime_s = pd.Series(regime, index=valid_from)
    er_s = pd.Series(er, index=valid_from)
    dates_1h = pd.to_datetime(frame_1h["date"], utc=True)
    regime_1h = regime_s.reindex(dates_1h, method="ffill").to_numpy(dtype=float)
    er_1h = er_s.reindex(dates_1h, method="ffill").to_numpy(dtype=float)
    regime_1h = np.nan_to_num(regime_1h, nan=0.0).astype(int)
    if er_min is not None:
        weak = ~(np.isfinite(er_1h) & (er_1h >= er_min))
        regime_1h = np.where(weak, 0, regime_1h)
    return regime_1h, er_1h


def simulate(
    frame: pd.DataFrame,
    *,
    exit_pack: dict,
    er_min: float | None = None,
    maker_fee: float = MAKER_FEE,
    taker_fee: float = TAKER_FEE,
    start_equity: float = START_EQUITY,
    risk_fraction: float = RISK_FRACTION,
    funding: pd.Series | None = None,
) -> dict:
    """Single-lot event backtest: 4h regime gate + 1h reclaim + path exits."""
    channel = price_channel(frame, length=LENGTH, multiplier=1.0, ma="SMA", bands=BANDS).shift(1)
    dates = pd.to_datetime(frame["date"], utc=True)
    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    mid = channel["mid"].to_numpy(dtype=float)
    width = channel["width"].to_numpy(dtype=float)
    atr = _atr(high, low, close)
    regime_4h, _er_4h = _align_4h_regime(frame, er_min=er_min)

    funding_rate = np.zeros(len(frame))
    if funding is not None and len(funding):
        aligned = funding.reindex(dates)
        funding_rate = np.nan_to_num(aligned.to_numpy(dtype=float), nan=0.0)

    n = len(frame)
    cash = start_equity
    lot: Lot | None = None
    next_ident = 1
    pause_until = 0
    armed: set[tuple[int, int]] = set()

    opened = 0
    take_profits = 0
    stops = 0
    tp_pnl = 0.0
    stop_pnl = 0.0
    end_pnl = 0.0
    long_pnl = 0.0
    short_pnl = 0.0
    trade_fees = 0.0
    funding_paid = 0.0
    hold_bars: list[int] = []
    tp_widths: list[float] = []
    stop_widths: list[float] = []
    fills: list[dict] = []
    equity = np.full(n, np.nan)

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
        nonlocal lot, pause_until, take_profits, stops, tp_pnl, stop_pnl, end_pnl, long_pnl, short_pnl
        assert lot is not None
        book_fill(-lot.side, lot.qty, price, fee_rate)
        pnl = lot.side * lot.qty * (price - lot.entry)
        if lot.side > 0:
            long_pnl += pnl
        else:
            short_pnl += pnl
        moved = abs(price - lot.entry) / lot.width if lot.width > 0 else float("nan")
        if bucket == "tp":
            take_profits += 1
            tp_pnl += pnl
            tp_widths.append(moved)
        elif bucket == "stop":
            stops += 1
            stop_pnl += pnl
            stop_widths.append(moved)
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
                "tag": lot.tag,
                "pnl": pnl,
            }
        )
        lot = None

    def exit_levels(entry: float, side: int, entry_width: float, entry_atr: float) -> tuple[float, float]:
        if exit_pack["kind"] == "atr":
            stop_dist = exit_pack["stop_atr"] * entry_atr
            tp_dist = exit_pack["target_r"] * stop_dist
        else:
            stop_dist = exit_pack["stop_w"] * entry_width
            tp_dist = exit_pack["tp_w"] * entry_width
        tp = entry + side * tp_dist
        stop = entry - side * stop_dist
        return tp, stop

    def try_open(side: int, level: float, band: int, i: int) -> None:
        nonlocal lot, next_ident, opened, cash
        if lot is not None or i < pause_until:
            return
        entry_width = float(width[i])
        entry_atr = float(atr[i]) if np.isfinite(atr[i]) else float("nan")
        if entry_width <= 0:
            return
        if exit_pack["kind"] == "atr" and (not np.isfinite(entry_atr) or entry_atr <= 0):
            return
        tp, stop = exit_levels(level, side, entry_width, entry_atr)
        stop_dist = abs(level - stop)
        if stop_dist <= 0 or level <= 0:
            return
        equity_now = max(mark(level), 0.0)
        risk_cash = equity_now * risk_fraction
        qty = risk_cash / stop_dist
        notional = qty * level
        # Cap leverage so margin stays within MAX_LEVERAGE of equity.
        max_notional = equity_now * MAX_LEVERAGE
        if notional > max_notional:
            qty = max_notional / level
            notional = qty * level
        if qty <= 0:
            return
        book_fill(side, qty, level, maker_fee)
        tag = f"{'down' if side > 0 else 'up'}_{band}"
        lot = Lot(side, qty, level, tp, stop, i, next_ident, tag, entry_width)
        next_ident += 1
        opened += 1

    def manage_exits(i: int) -> None:
        nonlocal lot
        if lot is None:
            return
        if lot.side > 0:
            if open_[i] <= lot.stop:
                close_lot(open_[i], taker_fee, "stop", i)
                return
            if open_[i] >= lot.tp:
                close_lot(lot.tp, maker_fee, "tp", i)
                return
        else:
            if open_[i] >= lot.stop:
                close_lot(open_[i], taker_fee, "stop", i)
                return
            if open_[i] <= lot.tp:
                close_lot(lot.tp, maker_fee, "tp", i)
                return
        for p0, p1 in _segments(open_[i], high[i], low[i], close[i]):
            if lot is None or p0 == p1:
                continue
            upward = p1 > p0
            events: list[tuple[float, int, str]] = []
            if lot.side > 0:
                if p0 < lot.tp <= p1:
                    events.append((lot.tp, 0, "tp"))
                if p1 <= lot.stop < p0:
                    events.append((lot.stop, 0, "stop"))
            else:
                if p1 <= lot.tp < p0:
                    events.append((lot.tp, 0, "tp"))
                if p0 < lot.stop <= p1:
                    events.append((lot.stop, 0, "stop"))
            if upward:
                events.sort(key=lambda item: (item[0], item[1]))
            else:
                events.sort(key=lambda item: (-item[0], item[1]))
            for price, _order, kind in events:
                if kind == "tp":
                    close_lot(price, maker_fee, "tp", i)
                else:
                    close_lot(price, taker_fee, "stop", i)
                return

    for i in range(n):
        if lot is not None and funding_rate[i] != 0.0:
            payment = lot.side * lot.qty * open_[i] * funding_rate[i]
            cash -= payment
            funding_paid += payment

        # Exits first; a lot opened later on this bar cannot also close here.
        opened_at_start = lot.opened_at if lot is not None else -1
        if lot is not None and opened_at_start < i:
            manage_exits(i)

        can_signal = (
            lot is None
            and i >= pause_until
            and i >= LENGTH * 2
            and np.isfinite(mid[i])
            and width[i] > 0
            and regime_4h[i] != 0
        )
        if can_signal:
            min_gap = COST_MULTIPLE * 2.0 * maker_fee * mid[i]
            trend = int(regime_4h[i])
            if trend > 0:
                armed = {key for key in armed if key[0] > 0}
            else:
                armed = {key for key in armed if key[0] < 0}
            levels = _edge_levels(float(mid[i]), float(width[i]), min_gap, trend)
            if trend > 0:
                for band, level in levels:
                    if open_[i] <= level:
                        armed.add((1, band))
            else:
                for band, level in levels:
                    if open_[i] >= level:
                        armed.add((-1, band))

            for p0, p1 in _segments(open_[i], high[i], low[i], close[i]):
                if lot is not None or p0 == p1:
                    continue
                upward = p1 > p0
                hits: list[tuple[float, int]] = []
                for band, level in levels:
                    key = (trend, band)
                    if trend > 0:
                        if not upward and p1 <= level:
                            armed.add(key)
                        elif upward and key in armed and p0 <= level < p1:
                            hits.append((level, band))
                            armed.discard(key)
                    else:
                        if upward and p1 >= level:
                            armed.add(key)
                        elif key in armed and p1 < level <= p0:
                            hits.append((level, band))
                            armed.discard(key)
                if not hits:
                    continue
                hits.sort(key=lambda item: item[0] if trend > 0 else -item[0])
                level, band = hits[0]
                try_open(trend, level, band, i)
                break
        elif regime_4h[i] == 0:
            armed.clear()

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
    closed = take_profits + stops
    winrate = take_profits / closed if closed else float("nan")
    avg_win = tp_pnl / take_profits if take_profits else float("nan")
    avg_loss = abs(stop_pnl / stops) if stops else float("nan")
    pnl_ratio = avg_win / avg_loss if avg_win == avg_win and avg_loss and avg_loss == avg_loss else float("nan")
    gross_profit = tp_pnl if tp_pnl > 0 else 0.0
    # Include profitable stops/end in gross; use absolute losing mass for PF.
    wins = [f["pnl"] for f in fills if f["pnl"] > 0]
    losses = [f["pnl"] for f in fills if f["pnl"] < 0]
    gross_win = float(sum(wins)) if wins else 0.0
    gross_loss = float(-sum(losses)) if losses else 0.0
    profit_factor = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else float("nan"))
    days = max((dates.iloc[-1] - dates.iloc[0]).total_seconds() / 86400.0, 1.0)
    trades_per_week = opened / (days / 7.0)

    return {
        "start": str(dates.iloc[0]),
        "end": str(dates.iloc[-1]),
        "bars": int(n),
        "start_equity": start_equity,
        "end_equity": float(curve["equity"].iloc[-1]),
        "return": float(curve["equity"].iloc[-1]) / start_equity - 1.0,
        "sharpe": sharpe,
        "max_drawdown": float(drawdown.min()) if len(drawdown) else float("nan"),
        "opened": opened,
        "take_profits": take_profits,
        "stops": stops,
        "winrate": winrate,
        "pnl_ratio": pnl_ratio,
        "profit_factor": profit_factor,
        "trades_per_week": trades_per_week,
        "tp_pnl": tp_pnl,
        "stop_pnl": stop_pnl,
        "end_pnl": end_pnl,
        "long_pnl": long_pnl,
        "short_pnl": short_pnl,
        "fees": trade_fees,
        "funding_paid": funding_paid,
        "median_hold_bars": float(np.median(hold_bars)) if hold_bars else float("nan"),
        "median_tp_widths": float(np.nanmedian(tp_widths)) if tp_widths else float("nan"),
        "median_stop_widths": float(np.nanmedian(stop_widths)) if stop_widths else float("nan"),
        "fills": fills,
        "daily_returns": returns,
        "equity": curve,
        "exit_pack": exit_pack,
        "er_min": er_min,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "gross_profit_unused": gross_profit,
    }


def _print_report(title: str, result: dict) -> None:
    print(title)
    print(f"  {result['start']} -> {result['end']}  bars={result['bars']}")
    print(
        f"  equity {result['start_equity']:.2f} -> {result['end_equity']:.2f}"
        f"  return={result['return']:.4f}  sharpe={result['sharpe']:.3f}"
        f"  maxDD={result['max_drawdown']:.3f}"
    )
    print(
        f"  opened={result['opened']} tp={result['take_profits']} stops={result['stops']}"
        f"  winrate={result['winrate']:.3f} pnl_ratio={result['pnl_ratio']:.3f}"
        f"  PF={result['profit_factor']:.3f} trades/week={result['trades_per_week']:.3f}"
    )
    print(
        f"  tp_pnl={result['tp_pnl']:.2f} stop_pnl={result['stop_pnl']:.2f} end_pnl={result['end_pnl']:.2f}"
        f"  long={result['long_pnl']:.2f} short={result['short_pnl']:.2f}"
        f"  fees={result['fees']:.2f} funding={result['funding_paid']:.2f}"
    )
    print(
        f"  median_hold={result['median_hold_bars']:.1f}"
        f"  median_tp_w={result['median_tp_widths']:.3f}"
        f"  median_stop_w={result['median_stop_widths']:.3f}"
        f"  er_min={result['er_min']}"
    )


def _funding_series(root: Path, timeframe: str, pair: str) -> pd.Series:
    path = root / "user_data" / "data" / "binance" / "futures" / f"{pair}_USDT_USDT-{timeframe}-funding_rate.feather"
    if not path.is_file():
        return pd.Series(dtype=float)
    frame = pd.read_feather(path)
    frame["date"] = pd.to_datetime(frame["date"], utc=True)
    return frame.set_index("date")["funding_rate"].astype(float)


def _slice(frame: pd.DataFrame, start: str | None = None, end: str | None = None) -> pd.DataFrame:
    out = frame
    if start is not None:
        out = out[out["date"] >= pd.Timestamp(start, tz="UTC")]
    if end is not None:
        out = out[out["date"] <= pd.Timestamp(end, tz="UTC")]
    return out.reset_index(drop=True)


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[3]
    data_dir = root / "user_data" / "data" / "binance" / "futures"
    pairs = {
        "BTC": ("2023-01-01", "2026-09-24"),
        "ETH": ("2023-11-01", "2026-09-23"),
        "SOL": (None, None),
        "XAU": ("2025-12-11", "2026-09-25"),
    }
    configs = [
        ("primary_2w_4w", None),
        ("baseline_5w_2w", None),
        ("atr_2atr_3r", None),
        ("primary_2w_4w", 0.30),
    ]
    for pair, (start, end) in pairs.items():
        try:
            raw = load_ohlcv(pair, "1h", data_dir)
        except FileNotFoundError as exc:
            print(f"skip {pair}: {exc}")
            continue
        raw["date"] = pd.to_datetime(raw["date"], utc=True)
        window = _slice(raw, start, end)
        funding = _funding_series(root, "1h", pair)
        print(f"\n===== {pair} =====")
        for pack_name, er_min in configs:
            report = simulate(
                window,
                exit_pack=EXIT_PACKS[pack_name],
                er_min=er_min,
                funding=funding,
            )
            label = f"{pair} {pack_name}" + (f" er>={er_min}" if er_min else "")
            _print_report(label, report)
