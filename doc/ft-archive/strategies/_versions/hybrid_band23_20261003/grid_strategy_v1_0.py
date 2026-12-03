# pragma pylint: disable=missing-docstring, invalid-name, pointless-string-statement
# flake8: noqa: F401
# isort: skip_file
"""High-frequency inner-band grid. Standalone; Hybrid uses it to fill SMA idle time.

Places maker limit lots on channel bands 2–3 (up/down_2 / up/down_3). SMA v1.1
trades the reclaim of bands 4–5; inner bands fill idle time between SMA campaigns.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from pandas import DataFrame

from freqtrade.enums import RunMode
from freqtrade.persistence import LocalTrade
from freqtrade.strategy import IStrategy, Trade, Order

from sma_channel_strategy_v1_1 import (
    LENGTH,
    COST_MULTIPLE,
    _reclaim_signals,
    _path_exit,
    _as_utc,
)

logger = logging.getLogger(__name__)

TAG_PREFIX = "grid_v1"
# Maker fee is 0 on this account; keep only a tiny structural gap.
MAKER_FEE = 0.0
TAKER_FEE = 0.00025
# Bands 2–3 (grid_v1:up/down_2|3); leave 4/5 for SMA reclaim.
GRID_BANDS = (2, 3)
# 1:1 reward/risk (was TP=1w / SL=3w). With maker fee ~0, high winrate grids
# prefer symmetric stops so one-way markets cut losers sooner.
TAKE_PROFIT_WIDTHS = 1.0
STOP_WIDTHS = 1.0
# Up to one long + one short per grid band (2 bands → 4 lots).
MAX_GRID_LOTS = 2 * len(GRID_BANDS)
# Live: skip limits farther than this from spot (stale band after the touch).
MAX_ENTRY_DISTANCE_PCT = 0.003
TAKER_EXIT_REASONS = {"grid_stop_loss", "stop_loss", "stoploss_on_exchange", "liquidation"}


def _install_grid_taker_fee() -> None:
    current = LocalTrade.recalc_trade_from_orders
    # Any prior maker/taker patch (grid, hybrid, or SMA) already owns this hook.
    if getattr(current, "_grid_taker_fee", False) or getattr(current, "_hybrid_taker_fee", False):
        return

    def _charge(trade, *args, **kwargs):
        if kwargs.get("is_closing") and getattr(trade, "exit_reason", None) in TAKER_EXIT_REASONS:
            trade.fee_close = TAKER_FEE
        return _charge.original(trade, *args, **kwargs)

    _charge.original = current
    _charge._grid_taker_fee = True
    LocalTrade.recalc_trade_from_orders = _charge


def is_grid_tag(tag: str | None) -> bool:
    return bool(tag) and str(tag).startswith(TAG_PREFIX)


def grid_tag(side: str, band: int) -> str:
    # long buys down_N, short sells up_N
    edge = f"down_{band}" if side == "long" else f"up_{band}"
    return f"{TAG_PREFIX}:{edge}"


def _grid_signals(frame: DataFrame) -> DataFrame:
    """Touch entries on bands 2–3. Needs mid/width/regime from _reclaim_signals."""
    out = frame
    n = len(out)
    enter_long = np.zeros(n, dtype=int)
    enter_short = np.zeros(n, dtype=int)
    long_px = np.full(n, np.nan)
    short_px = np.full(n, np.nan)
    long_tag = np.array([""] * n, dtype=object)
    short_tag = np.array([""] * n, dtype=object)
    needed = ("mid", "width", "regime", "open", "high", "low", "close")
    if n == 0 or any(column not in out.columns for column in needed):
        out["grid_enter_long"] = enter_long
        out["grid_enter_short"] = enter_short
        out["grid_long_px"] = long_px
        out["grid_short_px"] = short_px
        out["grid_long_tag"] = long_tag
        out["grid_short_tag"] = short_tag
        return out

    mid = out["mid"].to_numpy(dtype=float)
    width = out["width"].to_numpy(dtype=float)
    regime = out["regime"].to_numpy()
    open_ = out["open"].to_numpy(dtype=float)
    high = out["high"].to_numpy(dtype=float)
    low = out["low"].to_numpy(dtype=float)

    for i in range(n):
        if i < LENGTH * 2 or not np.isfinite(mid[i]) or width[i] <= 0:
            continue
        # Maker fee 0 → only enforce a tiny structural gap.
        min_gap = max(COST_MULTIPLE * 2.0 * MAKER_FEE * mid[i], mid[i] * 1e-5)
        if width[i] < min_gap:
            continue
        center = mid[i]
        step = width[i]
        # regime: 1 up, -1 down, 0 range. Grid fades the inner band.
        allow_long = regime[i] >= 0
        allow_short = regime[i] <= 0
        best_long: tuple[float, int] | None = None
        best_short: tuple[float, int] | None = None
        for band in GRID_BANDS:
            long_level = center - band * step
            short_level = center + band * step
            if allow_long and low[i] <= long_level <= high[i]:
                # Prefer the deeper touch when several bands are swept.
                if best_long is None or long_level < best_long[0]:
                    best_long = (float(long_level), band)
            if allow_short and low[i] <= short_level <= high[i]:
                if best_short is None or short_level > best_short[0]:
                    best_short = (float(short_level), band)
        if best_long is not None:
            enter_long[i] = 1
            long_px[i] = best_long[0]
            long_tag[i] = grid_tag("long", best_long[1])
        if best_short is not None:
            enter_short[i] = 1
            short_px[i] = best_short[0]
            short_tag[i] = grid_tag("short", best_short[1])

    out["grid_enter_long"] = enter_long
    out["grid_enter_short"] = enter_short
    out["grid_long_px"] = long_px
    out["grid_short_px"] = short_px
    out["grid_long_tag"] = long_tag
    out["grid_short_tag"] = short_tag
    return out


class grid_strategy_v1_0(IStrategy):
    """
    在价格通道 band 2–3（up/down_2、up/down_3）做网格，挂单进出。
    同一根 K 线扫过多档时取更外侧触价；跨 K 线可同时持有 2 与 3。
    上涨趋势只做多侧回踩，下跌趋势只做空侧反弹，震荡双边。
    止盈/止损均为 1 个宽度（1:1），按各自开仓价计算。
    enter_tag 以 grid_v1: 开头，供 Hybrid 识别并在 SMA 要下单时让位。
    """

    INTERFACE_VERSION = 3
    can_short: bool = True
    minimal_roi = {"0": 100.0}
    stoploss = -10.0
    trailing_stop = False
    timeframe = "1h"
    process_only_new_candles = True
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False
    use_custom_stoploss = False
    position_adjustment_enable = False
    max_entry_position_adjustment = 0
    startup_candle_count: int = LENGTH * 2 + 5

    order_types = {
        "entry": "limit",
        "exit": "limit",
        "stoploss": "market",
        "stoploss_on_exchange": False,
    }
    order_time_in_force = {"entry": "GTC", "exit": "GTC"}

    plot_config = {
        "main_plot": {
            "mid": {"color": "white"},
            "up_3": {"color": "#fde68a"},
            "up_2": {"color": "#fcd34d"},
            "up_1": {"color": "#fbbf24"},
            "down_1": {"color": "#67e8f9"},
            "down_2": {"color": "#22d3ee"},
            "down_3": {"color": "#06b6d4"},
        }
    }

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._entry_widths: dict[int, float] = {}
        self._entry_view: dict[int, datetime] = {}
        self._exit_fill: dict[int, float] = {}
        # Live/dry-run: one grid placement attempt per (pair, tag, signal candle).
        # Stops the 10-minute unfilledtimeout → same-price rehang loop.
        self._entry_attempted: set[tuple[str, str, datetime]] = set()
        if config.get("runmode") in (RunMode.BACKTEST, RunMode.HYPEROPT):
            config["position_stacking"] = True
        _install_grid_taker_fee()

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        # Reuse channel geometry; ignore SMA reclaim entry columns for decisions.
        if "mid" not in dataframe.columns or "width" not in dataframe.columns:
            dataframe = _reclaim_signals(dataframe)
        return _grid_signals(dataframe)

    def _entry_shift(self) -> int:
        mode = self.config.get("runmode")
        if mode in (RunMode.BACKTEST, RunMode.HYPEROPT):
            return -1
        return 0

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        shift = self._entry_shift()
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None
        next_long = dataframe["grid_enter_long"].shift(shift).fillna(0).astype(int)
        next_short = dataframe["grid_enter_short"].shift(shift).fillna(0).astype(int)
        dataframe.loc[next_long == 1, "enter_long"] = 1
        dataframe.loc[next_long == 1, "enter_tag"] = dataframe["grid_long_tag"].shift(shift)
        dataframe.loc[next_short == 1, "enter_short"] = 1
        dataframe.loc[next_short == 1, "enter_tag"] = dataframe["grid_short_tag"].shift(shift)
        dataframe["grid_fill_long_px"] = dataframe["grid_long_px"].shift(shift)
        dataframe["grid_fill_short_px"] = dataframe["grid_short_px"].shift(shift)
        dataframe["grid_fill_width"] = dataframe["width"].shift(shift)
        dataframe["grid_fill_mid"] = dataframe["mid"].shift(shift)
        dataframe["grid_fill_open"] = dataframe["open"].shift(shift)
        dataframe["grid_fill_low"] = dataframe["low"].shift(shift)
        dataframe["grid_fill_high"] = dataframe["high"].shift(shift)
        dataframe["grid_fill_close"] = dataframe["close"].shift(shift)
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def leverage(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_leverage: float,
        max_leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        # Standalone grid default; Hybrid overrides via its own leverage().
        return float(min(5.0, max_leverage))

    def custom_stake_amount(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_stake: float,
        min_stake: float | None,
        max_stake: float,
        leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        equity = proposed_stake
        if self.wallets is not None:
            equity = float(self.wallets.get_total(self.config["stake_currency"]))
        # Cap concurrent grid notionals so SMA can reclaim margin when it wakes up.
        stake = equity * 0.25 / MAX_GRID_LOTS / float(leverage or 1.0)
        if min_stake is not None:
            stake = max(stake, min_stake)
        return float(min(stake, max_stake))

    def custom_entry_price(
        self,
        pair: str,
        trade: Trade | None,
        current_time: datetime,
        proposed_rate: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        column = "grid_fill_short_px" if side == "short" else "grid_fill_long_px"
        price = self._row_value(pair, current_time, column)
        if price is None:
            return proposed_rate
        return price

    def confirm_trade_entry(
        self,
        pair: str,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        current_time: datetime,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> bool:
        if not is_grid_tag(entry_tag):
            return False
        if len(self._grid_trades(pair)) >= MAX_GRID_LOTS:
            return False
        if self._occupied(pair, side, rate, current_time):
            return False
        low = self._row_value(pair, current_time, "grid_fill_low")
        high = self._row_value(pair, current_time, "grid_fill_high")
        if low is None or high is None:
            return False
        if not (low <= rate <= high):
            return False

        live = self.config.get("runmode") not in (RunMode.BACKTEST, RunMode.HYPEROPT)
        if not live:
            return True

        candle_key = self._view_key(pair, current_time)
        attempt_key = (
            pair,
            str(entry_tag),
            candle_key or _as_utc(current_time).replace(minute=0, second=0, microsecond=0),
        )
        if attempt_key in self._entry_attempted:
            return False

        spot = self._spot_rate(pair)
        if spot is None or spot <= 0:
            return False
        dist_pct = abs(float(rate) - spot) / spot
        would_take = (side == "long" and float(rate) >= spot) or (
            side == "short" and float(rate) <= spot
        )
        # Maker-only: a buy at/above spot or sell at/below spot takes liquidity and
        # pays the 0.025% taker fee (seen on yesterday's XAU/BTC fills).
        if would_take:
            return False
        if dist_pct > MAX_ENTRY_DISTANCE_PCT:
            return False

        self._entry_attempted.add(attempt_key)
        return True

    def _spot_rate(self, pair: str) -> float | None:
        if self.dp is None:
            return None
        try:
            ticker = self.dp.ticker(pair)
        except Exception:
            return None
        if not ticker:
            return None
        for key in ("last", "close", "bid", "ask"):
            value = ticker.get(key)
            if value is None:
                continue
            try:
                rate = float(value)
            except (TypeError, ValueError):
                continue
            if np.isfinite(rate) and rate > 0:
                return rate
        return None

    def order_filled(
        self, pair: str, trade: Trade, order: Order, current_time: datetime, **kwargs
    ) -> None:
        if order.ft_order_side != trade.entry_side:
            return
        if not is_grid_tag(trade.enter_tag):
            return
        if trade.id not in self._entry_widths:
            width = self._row_value(pair, current_time, "grid_fill_width")
            if width is not None and width > 0:
                self._entry_widths[trade.id] = width
        if trade.id not in self._entry_view:
            key = self._view_key(pair, current_time)
            if key is not None:
                self._entry_view[trade.id] = key

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> str | bool | None:
        if not is_grid_tag(trade.enter_tag):
            return None
        found = self._exit_for(trade, current_time)
        if found is None:
            self._exit_fill.pop(trade.id, None)
            return None
        reason, price = found
        self._exit_fill[trade.id] = price
        # Distinct from SMA stop_loss so Hybrid/SMA pause logic ignores grid stops.
        if reason == "stop_loss":
            return "grid_stop_loss"
        if reason == "take_profit":
            return "grid_take_profit"
        return reason

    def custom_exit_price(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        proposed_rate: float,
        current_profit: float,
        exit_tag: str | None,
        **kwargs,
    ) -> float:
        price = self._exit_fill.get(trade.id)
        if price is None:
            return proposed_rate
        return price

    def _exit_for(self, trade: Trade, current_time: datetime) -> tuple[str, float] | None:
        width = self._entry_widths.get(trade.id)
        if width is None:
            width = self._row_value(trade.pair, current_time, "grid_fill_width")
        ohlc = self._ohlc(trade.pair, current_time)
        if width is None or width <= 0 or ohlc is None or trade.open_rate <= 0:
            return None
        open_, high, low, close = ohlc
        side = "short" if trade.is_short else "long"
        sign = -1.0 if trade.is_short else 1.0
        entry = float(trade.open_rate)
        take_profit = entry + sign * TAKE_PROFIT_WIDTHS * width
        stop = entry - sign * STOP_WIDTHS * width
        return _path_exit(
            side,
            entry,
            take_profit,
            stop,
            open_,
            high,
            low,
            close,
            entry_candle=self._is_entry_candle(trade, current_time),
        )

    def _grid_trades(self, pair: str) -> list:
        return [
            trade
            for trade in Trade.get_trades_proxy(pair=pair, is_open=True)
            if is_grid_tag(trade.enter_tag)
        ]

    def _occupied(self, pair: str, side: str, rate: float, current_time: datetime) -> bool:
        mid = self._row_value(pair, current_time, "grid_fill_mid") or rate
        gap = max(COST_MULTIPLE * 2.0 * MAKER_FEE * float(mid), float(mid) * 1e-5)
        want_short = side == "short"
        for trade in self._grid_trades(pair):
            if bool(trade.is_short) != want_short:
                continue
            if abs(float(trade.open_rate) - rate) < gap:
                return True
        return False

    def _ohlc(self, pair: str, current_time: datetime) -> tuple[float, float, float, float] | None:
        values = [
            self._row_value(pair, current_time, name)
            for name in (
                "grid_fill_open",
                "grid_fill_high",
                "grid_fill_low",
                "grid_fill_close",
            )
        ]
        if any(value is None for value in values):
            return None
        return values[0], values[1], values[2], values[3]

    def _is_entry_candle(self, trade: Trade, current_time: datetime) -> bool:
        stored = self._entry_view.get(trade.id)
        current = self._view_key(trade.pair, current_time)
        if stored is not None and current is not None and stored == current:
            return True
        if (
            self.config.get("runmode") in (RunMode.BACKTEST, RunMode.HYPEROPT)
            and trade.open_date is not None
        ):
            return abs((_as_utc(current_time) - _as_utc(trade.open_date)).total_seconds()) < 1
        return False

    def _view_key(self, pair: str, current_time: datetime) -> datetime | None:
        candle = self._candle(pair, current_time)
        if candle is None:
            return None
        stamp = pd.Timestamp(candle.get("date"))
        if pd.isna(stamp):
            return None
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        return stamp.to_pydatetime()

    def _row_value(self, pair: str, current_time: datetime, column: str) -> float | None:
        candle = self._candle(pair, current_time)
        if candle is None or column not in candle.index:
            return None
        try:
            value = float(candle[column])
        except (TypeError, ValueError):
            return None
        if not np.isfinite(value):
            return None
        return value

    def _candle(self, pair: str, current_time: datetime) -> pd.Series | None:
        if self.dp is None:
            return None
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is None or dataframe.empty:
            return None
        stamp = current_time
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        dates = pd.to_datetime(dataframe["date"], utc=True)
        rows = dataframe.loc[dates <= stamp]
        if rows.empty:
            return None
        return rows.iloc[-1]
