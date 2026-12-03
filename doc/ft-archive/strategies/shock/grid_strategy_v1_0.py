# pragma pylint: disable=missing-docstring, invalid-name, pointless-string-statement
# flake8: noqa: F401
# isort: skip_file
"""Inner-band grid on the 1h SMA channel.

Each 1h candle places, cancels, and reprices maker limits. Logical bands are
2 and 3; the resting price is one band further out (current 3 and 4), which is
where those levels sit after the mid drifts by one width. SMA v1.1 keeps bands
4–5 for reclaim.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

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

# #region agent log
_DEBUG_LOG_PATH = "/Users/shaneson/Github/trade/freqtrade/.cursor/debug-4b1a57.log"


def _debug_log(location: str, message: str, data: dict, hypothesis_id: str) -> None:
    import json
    import time

    payload = {
        "sessionId": "4b1a57",
        "hypothesisId": hypothesis_id,
        "location": location,
        "message": message,
        "data": data,
        "timestamp": int(time.time() * 1000),
    }
    with open(_DEBUG_LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, default=str) + "\n")


# #endregion

TAG_PREFIX = "grid_v1"
# Maker fee is 0 on this account; keep only a tiny structural gap.
MAKER_FEE = 0.0
TAKER_FEE = 0.00025
# Logical bands 2–3 (grid_v1:up/down_2|3). Resting price is band+1 (3 and 4).
GRID_BANDS = (2, 3)
PLACE_OFFSET = 1
# One 1h candle, one slot, so four lots rotate without putting both sides on one row.
# Freqtrade drops the signal when enter_long and enter_short are both set.
_SLOTS = (("long", 2), ("long", 3), ("short", 2), ("short", 3))
# 1:1 reward/risk (was TP=1w / SL=3w). With maker fee ~0, high winrate grids
# prefer symmetric stops so one-way markets cut losers sooner.
TAKE_PROFIT_WIDTHS = 1.0
STOP_WIDTHS = 1.0
# Up to one long + one short per grid band (2 bands → 4 lots).
MAX_GRID_LOTS = 2 * len(GRID_BANDS)
# Rest across hourly channel updates. adjust_entry_price moves the limit;
# the config's 10-minute entry timeout would cancel it first.
GRID_ENTRY_TIMEOUT = timedelta(hours=4)
# Default clamp is 2% from the quote, which pulls a resting band back to spot.
MIN_CUSTOM_PRICE_DISTANCE = 0.5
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


def resting_price(mid: float, width: float, side: str, band: int) -> float:
    """Price a logical band one channel step further out (2→3, 3→4)."""
    level = band + PLACE_OFFSET
    sign = -1.0 if side == "long" else 1.0
    return float(mid + sign * level * width)


def parse_grid_tag(tag: str | None) -> tuple[str, int] | None:
    if not is_grid_tag(tag):
        return None
    edge = str(tag).split(":", 1)[1]
    name, _, number = edge.partition("_")
    if name == "down":
        side = "long"
    elif name == "up":
        side = "short"
    else:
        return None
    try:
        band = int(number)
    except ValueError:
        return None
    if band not in GRID_BANDS:
        return None
    return side, band


def _would_take(side: str, rate: float, spot: float) -> bool:
    if side == "long":
        return rate >= spot
    return rate <= spot


def entry_replacement(
    *,
    side: str,
    band: int,
    mid: float | None,
    width: float | None,
    regime: float | None,
    spot: float | None,
    current_order_rate: float,
) -> float | None:
    """Next resting price. None cancels. The current price keeps the order."""
    if regime is not None:
        if side == "long" and regime < 0:
            return None
        if side == "short" and regime > 0:
            return None
    if (
        mid is None
        or width is None
        or width <= 0
        or not np.isfinite(current_order_rate)
        or current_order_rate <= 0
    ):
        return current_order_rate
    desired = resting_price(mid, width, side, band)
    if spot is not None and spot > 0 and _would_take(side, desired, spot):
        if _would_take(side, current_order_rate, spot):
            return None
        return current_order_rate
    # Exchange rounds to a tick, so 59592.9 and 59592.875 are the same order.
    # Real channel updates are larger than 0.1 bp.
    if abs(desired - current_order_rate) <= abs(current_order_rate) * 1e-5:
        return current_order_rate
    return desired


def _candle_step_seconds(dates: pd.Series) -> float:
    if len(dates) < 2:
        return 300.0
    diffs = dates.diff().dt.total_seconds().dropna()
    diffs = diffs[diffs > 0]
    if diffs.empty:
        return 300.0
    return float(diffs.median())


def _attach_channel(frame: DataFrame) -> DataFrame:
    """Use a channel already on the frame, else the merged 1h columns."""
    if "mid" in frame.columns and "width" in frame.columns and "regime" in frame.columns:
        return frame
    if "mid_1h" not in frame.columns or "width_1h" not in frame.columns:
        return _reclaim_signals(frame)
    out = frame.copy()
    names = ["mid", "width", "regime"]
    names.extend(f"up_{band}" for band in range(1, 6))
    names.extend(f"down_{band}" for band in range(1, 6))
    for name in names:
        source = f"{name}_1h"
        if source in out.columns:
            out[name] = out[source]
    return out


def _grid_signals(frame: DataFrame) -> DataFrame:
    """Rest one maker slot per candle. Needs mid/width/regime from the 1h channel."""
    out = frame
    n = len(out)
    enter_long = np.zeros(n, dtype=int)
    enter_short = np.zeros(n, dtype=int)
    long_px = np.full(n, np.nan)
    short_px = np.full(n, np.nan)
    long_tag = np.array([""] * n, dtype=object)
    short_tag = np.array([""] * n, dtype=object)
    needed = ("mid", "width", "regime", "date")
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
    regime = out["regime"].to_numpy(dtype=float)
    dates = pd.to_datetime(out["date"], utc=True)
    step = _candle_step_seconds(dates)

    for i in range(n):
        if not np.isfinite(mid[i]) or width[i] <= 0 or pd.isna(dates.iloc[i]):
            continue
        # Maker fee 0 → only enforce a tiny structural gap.
        min_gap = max(COST_MULTIPLE * 2.0 * MAKER_FEE * mid[i], mid[i] * 1e-5)
        if width[i] < min_gap:
            continue
        # regime: 1 up, -1 down, 0 range.
        allow_long = regime[i] >= 0
        allow_short = regime[i] <= 0
        side, band = _SLOTS[int(dates.iloc[i].timestamp() // step) % len(_SLOTS)]
        if side == "long" and not allow_long:
            continue
        if side == "short" and not allow_short:
            continue
        price = resting_price(float(mid[i]), float(width[i]), side, band)
        if side == "long":
            enter_long[i] = 1
            long_px[i] = price
            long_tag[i] = grid_tag("long", band)
        else:
            enter_short[i] = 1
            short_px[i] = price
            short_tag[i] = grid_tag("short", band)

    out["grid_enter_long"] = enter_long
    out["grid_enter_short"] = enter_short
    out["grid_long_px"] = long_px
    out["grid_short_px"] = short_px
    out["grid_long_tag"] = long_tag
    out["grid_short_tag"] = short_tag
    return out


def grid_entry_timed_out(trade, order, current_time: datetime) -> bool | None:
    """4h timeout for a resting grid entry. None means this order is not one."""
    if order is None or order.ft_order_side != trade.entry_side:
        return None
    if not is_grid_tag(getattr(trade, "enter_tag", None)):
        return None
    order_date = getattr(order, "order_date_utc", None)
    if order_date is None or order.status != "open":
        return False
    return _as_utc(order_date) <= _as_utc(current_time) - GRID_ENTRY_TIMEOUT


class grid_strategy_v1_0(IStrategy):
    """
    策略周期 1 小时。每根小时 K 挂单、撤单、改价，通道用这根 K 的 mid / width。
    逻辑档是 2 和 3。挂单价用当前的 3 和 4 档：中轴再挪一个宽度后，
    现在的 3、4 就是那时的 2、3。通道变了，未成交的单跟着改。
    价格已经穿过该档就撤，避免吃单。
    上涨只挂买，下跌只挂卖，震荡按每根 K 轮流挂四个槽位。
    止盈/止损仍是 1 个宽度（1:1），按各自成交价计算。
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
            "up_5": {"color": "#fb923c"},
            "up_4": {"color": "#facc15"},
            "up_3": {"color": "#fde68a"},
            "up_2": {"color": "#fcd34d"},
            "up_1": {"color": "#fbbf24"},
            "down_1": {"color": "#67e8f9"},
            "down_2": {"color": "#22d3ee"},
            "down_3": {"color": "#06b6d4"},
            "down_4": {"color": "#38bdf8"},
            "down_5": {"color": "#2563eb"},
        }
    }

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._entry_widths: dict[int, float] = {}
        self._entry_view: dict[int, datetime] = {}
        self._exit_fill: dict[int, float] = {}
        # One placement attempt per (pair, tag, signal candle).
        self._entry_attempted: set[tuple[str, str, datetime]] = set()
        ratio = float(config.get("custom_price_max_distance_ratio", 0.02) or 0.02)
        if ratio < MIN_CUSTOM_PRICE_DISTANCE:
            config["custom_price_max_distance_ratio"] = MIN_CUSTOM_PRICE_DISTANCE
        if config.get("runmode") in (RunMode.BACKTEST, RunMode.HYPEROPT):
            config["position_stacking"] = True
        _install_grid_taker_fee()

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        # Hybrid already has mid / width on this 1h frame. Standalone computes them here.
        return _grid_signals(_attach_channel(dataframe))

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
        parsed = parse_grid_tag(entry_tag)
        if parsed is None or parsed[0] != side:
            return False
        if len(self._grid_trades(pair)) >= MAX_GRID_LOTS:
            return False
        if self._occupied(pair, side, rate, current_time):
            return False

        live = self.config.get("runmode") not in (RunMode.BACKTEST, RunMode.HYPEROPT)
        if not live:
            return True

        candle_key = self._view_key(pair, current_time)
        attempt_key = (pair, str(entry_tag), candle_key or _as_utc(current_time))
        if attempt_key in self._entry_attempted:
            return False

        spot = self._spot_rate(pair)
        if spot is None or spot <= 0:
            return False
        # Maker only. A limit already through the spread pays the taker fee.
        if _would_take(side, float(rate), spot):
            return False

        self._entry_attempted.add(attempt_key)
        return True

    def adjust_entry_price(
        self,
        trade: Trade,
        order: Order | None,
        pair: str,
        current_time: datetime,
        proposed_rate: float,
        current_order_rate: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float | None:
        parsed = parse_grid_tag(entry_tag or getattr(trade, "enter_tag", None))
        if parsed is None:
            return current_order_rate
        tag_side, band = parsed
        side = tag_side or side
        mid = self._row_value(pair, current_time, "mid")
        width = self._row_value(pair, current_time, "width")
        regime = self._row_value(pair, current_time, "regime")
        # Backtest must use that candle's open. dp.ticker() is today's quote and
        # cancels historical limits that are still maker on the candle.
        spot = self._decision_spot(pair, current_time)
        updated = entry_replacement(
            side=side,
            band=band,
            mid=mid,
            width=width,
            regime=regime,
            spot=spot,
            current_order_rate=float(current_order_rate),
        )
        if updated is None:
            logger.info("grid cancel %s %s at %s", pair, entry_tag, current_order_rate)
        elif updated != current_order_rate:
            logger.info(
                "grid move %s %s %s -> %s", pair, entry_tag, current_order_rate, updated
            )
        # #region agent log
        try:
            _debug_log(
                "grid_strategy_v1_0.py:adjust_entry_price",
                "entry replacement",
                {
                    "pair": pair,
                    "tag": entry_tag,
                    "side": side,
                    "band": band,
                    "mid": mid,
                    "width": width,
                    "regime": regime,
                    "spot": spot,
                    "current": float(current_order_rate),
                    "updated": updated,
                    "action": "cancel" if updated is None else (
                        "keep" if updated == current_order_rate else "move"
                    ),
                },
                "H1",
            )
        except Exception:
            pass
        # #endregion
        return updated

    def _decision_spot(self, pair: str, current_time: datetime) -> float | None:
        mode = self.config.get("runmode")
        if mode in (RunMode.BACKTEST, RunMode.HYPEROPT):
            return self._row_value(pair, current_time, "open")
        spot = self._spot_rate(pair)
        if spot is None:
            return self._row_value(pair, current_time, "open")
        return spot

    def ft_check_timed_out(self, trade: Trade, order: Order, current_time: datetime) -> bool:
        hit = grid_entry_timed_out(trade, order, current_time)
        if hit is not None:
            return hit
        return super().ft_check_timed_out(trade, order, current_time)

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

    def _data_timeframe(self) -> str:
        # Hybrid and standalone both analyze this strategy on the 1h frame.
        configured = self.config.get("timeframe") if self.config else None
        return str(configured or self.timeframe)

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
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self._data_timeframe())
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
