# pragma pylint: disable=missing-docstring, invalid-name, pointless-string-statement
# flake8: noqa: F401
# isort: skip_file
# --- Do not remove these imports ---
import numpy as np
import pandas as pd
from datetime import datetime, timedelta, timezone
from pandas import DataFrame
from typing import Optional, Union

import asyncio
import inspect
import logging
from pathlib import Path

from freqtrade.data.history import load_pair_history
from freqtrade.enums import CandleType, ExitCheckTuple, ExitType, RunMode
from freqtrade.ft_types import AnnotationType
from freqtrade.persistence import LocalTrade
from freqtrade.strategy import (
    IStrategy,
    Trade,
    Order,
    PairLocks,
    informative,  # @informative decorator
    # Hyperopt Parameters
    BooleanParameter,
    CategoricalParameter,
    DecimalParameter,
    IntParameter,
    RealParameter,
    # timeframe helpers
    timeframe_to_minutes,
    timeframe_to_next_date,
    timeframe_to_prev_date,
    # Strategy helper functions
    merge_informative_pair,
    stoploss_from_absolute,
    stoploss_from_open,
)

# --------------------------------
# Add your lib to import here


logger = logging.getLogger(__name__)

LENGTH = 20
BINANCE_HISTORY_PAIR = "BTC/USDT:USDT"
BANDS = 5
MAKER_FEE = 0.0002
TAKER_FEE = 0.0005
COST_MULTIPLE = 2.0
MAX_SIDE_EXPOSURE = 10.0
TAKE_PROFIT_WIDTHS = 2.0
RANGE_STOP_WIDTHS = 5.0
PAUSE_HOURS = 48
RUNG_COUNT = 2
STOP_REASONS = {"stop_loss", "stoploss_on_exchange", "trailing_stop_loss", "liquidation"}
# End-of-sample closes are taker in the research book. They do not start the pause.
TAKER_EXIT_REASONS = STOP_REASONS | {"force_exit", "force_sell"}


def _segments(open_: float, high: float, low: float, close: float) -> list[tuple[float, float]]:
    points = (open_, low, high, close) if close >= open_ else (open_, high, low, close)
    return list(zip(points, points[1:]))


def _hit_level(p0: float, p1: float, level: float, upward: bool) -> float | None:
    if upward:
        if p1 < p0:
            return None
        if p0 >= level:
            return float(p0)
        if p1 >= level:
            return float(level)
        return None
    if p1 > p0:
        return None
    if p0 <= level:
        return float(p0)
    if p1 <= level:
        return float(level)
    return None


def _as_utc(stamp: datetime) -> datetime:
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _view_stamp(value) -> datetime | None:
    if value is None:
        return None
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    return stamp.to_pydatetime()


def _open_gap(
    side: str, open_: float, take_profit: float, stop: float
) -> tuple[str, float] | None:
    """Fill at the open when the candle gaps through a stop or a target."""
    if side == "long":
        if open_ <= stop:
            return "stop_loss", float(open_)
        if open_ >= take_profit:
            return "take_profit", float(take_profit)
    else:
        if open_ >= stop:
            return "stop_loss", float(open_)
        if open_ <= take_profit:
            return "take_profit", float(take_profit)
    return None


def _num(row, column: str) -> float | None:
    if row is None or column not in getattr(row, "index", ()):
        return None
    try:
        number = float(row[column])
    except (TypeError, ValueError):
        return None
    if not np.isfinite(number):
        return None
    return number


def _path_exit(
    side: str,
    entry: float,
    take_profit: float,
    stop: float,
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    entry_candle: bool,
) -> tuple[str, float] | None:
    """First fill on this candle, using the research book's order.

    A later candle checks the open before the path: a gap through the stop
    fills at the open, a gap through the target fills at the target.
    The entry candle ignores the open. The segment that opens the lot does not
    also close it: the lot is created while that segment's exits are already
    collected. Later segments of the same candle can still close it.
    """
    prices = (entry, take_profit, stop, open_, high, low, close)
    if not all(np.isfinite(price) for price in prices):
        return None
    if not entry_candle:
        gap = _open_gap(side, open_, take_profit, stop)
        if gap is not None:
            return gap
    seen = not entry_candle
    for p0, p1 in _segments(open_, high, low, close):
        if entry_candle and not seen:
            if side == "long" and p1 > p0 and p0 <= entry < p1:
                seen = True
            elif side == "short" and p1 < p0 and p1 < entry <= p0:
                seen = True
            continue
        if p0 == p1:
            continue
        if side == "long":
            if p0 < take_profit <= p1:
                return "take_profit", float(take_profit)
            if p1 <= stop < p0:
                return "stop_loss", float(stop)
        else:
            if p1 <= take_profit < p0:
                return "take_profit", float(take_profit)
            if p0 < stop <= p1:
                return "stop_loss", float(stop)
    return None


def _edge_levels(center: float, width: float, min_gap: float, side: int) -> list[tuple[int, float]]:
    """Bands 5 and 4, dropped when the neighbor toward the midline is too close."""
    levels: list[tuple[int, float]] = []
    for band in (5, 4):
        level = center - side * band * width
        neighbor = level + side * width
        if abs(neighbor - level) >= min_gap:
            levels.append((band, float(level)))
    return levels


def _backtest_caller():
    frame = inspect.currentframe()
    while frame is not None:
        owner = frame.f_locals.get("self")
        row = frame.f_locals.get("row")
        if (
            owner is not None
            and row is not None
            and hasattr(owner, "_enter_trade")
            and hasattr(owner, "_check_trade_exit")
        ):
            return owner, row
        frame = frame.f_back
    return None, None


def _backtest_book():
    """Backtester and its candle rows, while bot_loop_start is on the stack."""
    frame = inspect.currentframe()
    while frame is not None:
        owner = frame.f_locals.get("self")
        data = frame.f_locals.get("data")
        if (
            owner is not None
            and isinstance(data, dict)
            and hasattr(owner, "_get_exit_for_signal")
            and hasattr(owner, "_process_exit_order")
        ):
            return owner, data
        frame = frame.f_back
    return None, None


def _paint_chart_orders(frame: DataFrame) -> None:
    """Draw each rung from its own fill. Exit columns stay 0.

    The backtest treats exit_long and exit_short as an entry veto. Chart
    marks live in the chart_* columns and do not close or block trades.
    """
    n = len(frame)
    long_entry = np.full(n, np.nan)
    short_entry = np.full(n, np.nan)
    long_add = np.full(n, np.nan)
    short_add = np.full(n, np.nan)
    long_exit = np.full(n, np.nan)
    short_exit = np.full(n, np.nan)
    line_start_ms = np.full(n, np.nan)
    line_y0 = np.full(n, np.nan)
    line_y1 = np.full(n, np.nan)
    line_side = np.zeros(n, dtype=int)
    exit_tag = np.array([""] * n, dtype=object)
    needed = (
        "enter_long_signal",
        "enter_short_signal",
        "long_px",
        "short_px",
        "add_long_px",
        "add_short_px",
        "width",
        "open",
        "high",
        "low",
        "close",
        "date",
    )

    def _assign() -> None:
        frame["chart_long_entry"] = long_entry
        frame["chart_short_entry"] = short_entry
        frame["chart_long_add"] = long_add
        frame["chart_short_add"] = short_add
        frame["chart_long_exit"] = long_exit
        frame["chart_short_exit"] = short_exit
        frame["chart_line_start_ms"] = line_start_ms
        frame["chart_line_y0"] = line_y0
        frame["chart_line_y1"] = line_y1
        frame["chart_line_side"] = line_side
        frame["exit_long"] = np.zeros(n, dtype=int)
        frame["exit_short"] = np.zeros(n, dtype=int)
        frame["exit_tag"] = exit_tag

    if n == 0 or any(column not in frame.columns for column in needed):
        _assign()
        return

    enter_long = frame["enter_long_signal"].to_numpy()
    enter_short = frame["enter_short_signal"].to_numpy()
    long_px = frame["long_px"].to_numpy(dtype=float)
    short_px = frame["short_px"].to_numpy(dtype=float)
    add_long_px = frame["add_long_px"].to_numpy(dtype=float)
    add_short_px = frame["add_short_px"].to_numpy(dtype=float)
    widths = frame["width"].to_numpy(dtype=float)
    opens = frame["open"].to_numpy(dtype=float)
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    closes = frame["close"].to_numpy(dtype=float)
    dates = pd.to_datetime(frame["date"], utc=True)
    lots: list[dict] = []
    pause_until = 0

    def _mark_exit(lot: dict, index: int, price: float, stopped: bool) -> None:
        if not np.isfinite(line_y0[index]):
            line_start_ms[index] = float(dates.iloc[lot["i"]].timestamp() * 1000)
            line_y0[index] = lot["entry"]
            line_y1[index] = price
            line_side[index] = 1 if lot["side"] == "long" else -1
        if lot["side"] == "long":
            long_exit[index] = price
            exit_tag[index] = "平多止损" if stopped else "平多"
        else:
            short_exit[index] = price
            exit_tag[index] = "平空止损" if stopped else "平空"

    def _open_lot(index: int, side: str, entry: float, width: float, first: bool) -> None:
        nonlocal pause_until
        if side == "long":
            if first:
                long_entry[index] = entry
            else:
                long_add[index] = entry
            take_profit = entry + TAKE_PROFIT_WIDTHS * width
            stop = entry - RANGE_STOP_WIDTHS * width
        else:
            if first:
                short_entry[index] = entry
            else:
                short_add[index] = entry
            take_profit = entry - TAKE_PROFIT_WIDTHS * width
            stop = entry + RANGE_STOP_WIDTHS * width
        lot = {
            "side": side,
            "entry": entry,
            "tp": take_profit,
            "stop": stop,
            "i": index,
        }
        found = _path_exit(
            side,
            entry,
            take_profit,
            stop,
            float(opens[index]),
            float(highs[index]),
            float(lows[index]),
            float(closes[index]),
            entry_candle=True,
        )
        if found is None:
            lots.append(lot)
            return
        reason, price = found
        _mark_exit(lot, index, price, reason == "stop_loss")
        if reason == "stop_loss":
            pause_until = index + int(PAUSE_HOURS)

    for i in range(n):
        open_i = float(opens[i])
        high_i = float(highs[i])
        low_i = float(lows[i])
        close_i = float(closes[i])
        alive: list[dict] = []
        for lot in lots:
            found = _path_exit(
                lot["side"],
                lot["entry"],
                lot["tp"],
                lot["stop"],
                open_i,
                high_i,
                low_i,
                close_i,
                entry_candle=False,
            )
            if found is None:
                alive.append(lot)
                continue
            reason, price = found
            _mark_exit(lot, i, price, reason == "stop_loss")
            if reason == "stop_loss":
                pause_until = i + int(PAUSE_HOURS)
        lots = alive
        width = float(widths[i]) if np.isfinite(widths[i]) else 0.0
        if i < pause_until or width <= 0:
            continue
        if enter_long[i] == 1 and np.isfinite(long_px[i]):
            prices = [float(long_px[i])]
            if np.isfinite(add_long_px[i]):
                prices.append(float(add_long_px[i]))
            for offset, price in enumerate(prices):
                if sum(1 for lot in lots if lot["side"] == "long") >= RUNG_COUNT:
                    break
                _open_lot(i, "long", price, width, offset == 0)
                if i < pause_until:
                    break
        if i < pause_until:
            continue
        if enter_short[i] == 1 and np.isfinite(short_px[i]):
            prices = [float(short_px[i])]
            if np.isfinite(add_short_px[i]):
                prices.append(float(add_short_px[i]))
            for offset, price in enumerate(prices):
                if sum(1 for lot in lots if lot["side"] == "short") >= RUNG_COUNT:
                    break
                _open_lot(i, "short", price, width, offset == 0)
                if i < pause_until:
                    break
    _assign()


def _reclaim_signals(frame: DataFrame) -> DataFrame:
    """Mark candles where price pierces band 4 or 5 and crosses back inside."""
    hl2 = (frame["high"] + frame["low"]) / 2.0
    high_ma = frame["high"].rolling(LENGTH).mean()
    low_ma = frame["low"].rolling(LENGTH).mean()
    mid = hl2.rolling(LENGTH).mean().shift(1)
    width = (high_ma - low_ma).shift(1)
    out = frame.copy()
    out["mid"] = mid
    out["width"] = width
    for band in range(1, BANDS + 1):
        out[f"up_{band}"] = mid + width * band
        out[f"down_{band}"] = mid - width * band

    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    mid_px = mid.to_numpy(dtype=float)
    width_px = width.to_numpy(dtype=float)
    n = len(frame)
    enter_long = np.zeros(n, dtype=int)
    enter_short = np.zeros(n, dtype=int)
    long_px = np.full(n, np.nan)
    short_px = np.full(n, np.nan)
    add_long = np.full(n, np.nan)
    add_short = np.full(n, np.nan)
    long_tag = np.array([""] * n, dtype=object)
    short_tag = np.array([""] * n, dtype=object)
    add_long_tag = np.array([""] * n, dtype=object)
    add_short_tag = np.array([""] * n, dtype=object)
    slot_count = np.zeros(n, dtype=int)
    regime_code = np.zeros(n, dtype=int)
    regime_state = "range"
    armed: set[tuple[int, int]] = set()

    for i in range(n):
        if i < LENGTH * 2 or not np.isfinite(mid_px[i]) or width_px[i] <= 0:
            continue
        prior = mid_px[i - LENGTH]
        if not np.isfinite(prior):
            continue
        drift = mid_px[i] - prior
        channel_width = width_px[i]
        if drift > channel_width:
            regime_state = "up"
        elif drift < -channel_width:
            regime_state = "down"
        elif regime_state == "up" and drift <= 0:
            regime_state = "range"
        elif regime_state == "down" and drift >= 0:
            regime_state = "range"
        if regime_state != "up":
            armed = {key for key in armed if key[0] < 0}
        if regime_state != "down":
            armed = {key for key in armed if key[0] > 0}
        regime_code[i] = {"up": 1, "down": -1}.get(regime_state, 0)
        min_gap = COST_MULTIPLE * 2.0 * MAKER_FEE * mid_px[i]
        if channel_width < min_gap:
            continue
        center = mid_px[i]
        long_levels = _edge_levels(center, channel_width, min_gap, 1)
        short_levels = _edge_levels(center, channel_width, min_gap, -1)
        if regime_state == "up":
            slot_count[i] = len(long_levels)
            for band, level in long_levels:
                if open_[i] <= level:
                    armed.add((1, band))
        elif regime_state == "down":
            slot_count[i] = len(short_levels)
            for band, level in short_levels:
                if open_[i] >= level:
                    armed.add((-1, band))
        long_hits: list[tuple[float, int]] = []
        short_hits: list[tuple[float, int]] = []
        for p0, p1 in _segments(open_[i], high[i], low[i], close[i]):
            if p0 == p1:
                continue
            upward = p1 > p0
            segment_long: list[tuple[float, int]] = []
            segment_short: list[tuple[float, int]] = []
            if regime_state == "up":
                for band, level in long_levels:
                    key = (1, band)
                    if not upward and p1 <= level:
                        armed.add(key)
                    elif upward and key in armed and p0 <= level < p1:
                        neighbor = level + channel_width
                        if abs(neighbor - level) >= min_gap:
                            segment_long.append((level, band))
                        armed.discard(key)
            elif regime_state == "down":
                for band, level in short_levels:
                    key = (-1, band)
                    if upward and p1 >= level:
                        armed.add(key)
                    elif key in armed and p1 < level <= p0:
                        neighbor = level - channel_width
                        if abs(neighbor - level) >= min_gap:
                            segment_short.append((level, band))
                        armed.discard(key)
            # Same segment: lower long bands and higher short bands are reached first.
            segment_long.sort(key=lambda item: item[0])
            segment_short.sort(key=lambda item: -item[0])
            long_hits.extend(segment_long)
            short_hits.extend(segment_short)
        if long_hits:
            enter_long[i] = 1
            long_px[i] = long_hits[0][0]
            long_tag[i] = f"down_{long_hits[0][1]}"
            if len(long_hits) > 1:
                add_long[i] = long_hits[1][0]
                add_long_tag[i] = f"down_{long_hits[1][1]}"
        if short_hits:
            enter_short[i] = 1
            short_px[i] = short_hits[0][0]
            short_tag[i] = f"up_{short_hits[0][1]}"
            if len(short_hits) > 1:
                add_short[i] = short_hits[1][0]
                add_short_tag[i] = f"up_{short_hits[1][1]}"

    out["enter_long_signal"] = enter_long
    out["enter_short_signal"] = enter_short
    out["long_px"] = long_px
    out["short_px"] = short_px
    out["add_long_px"] = add_long
    out["add_short_px"] = add_short
    out["long_tag"] = long_tag
    out["short_tag"] = short_tag
    out["add_long_tag"] = add_long_tag
    out["add_short_tag"] = add_short_tag
    out["slot_count"] = slot_count
    out["regime"] = regime_code
    return out


def _charge_stop_as_taker(trade, *args, **kwargs):
    if kwargs.get("is_closing") and getattr(trade, "exit_reason", None) in TAKER_EXIT_REASONS:
        trade.fee_close = TAKER_FEE
    return _charge_stop_as_taker.original(trade, *args, **kwargs)


def _install_stop_fee() -> None:
    # order_filled receives a copy of the trade, so fee changes there are discarded.
    # Settlement reads fee_close on the real trade inside recalc_trade_from_orders.
    current = LocalTrade.recalc_trade_from_orders
    if getattr(current, "_sma_stop_fee", False):
        return
    _charge_stop_as_taker.original = current
    _charge_stop_as_taker._sma_stop_fee = True
    LocalTrade.recalc_trade_from_orders = _charge_stop_as_taker


def _install_limit_fill() -> None:
    """Keep a resting target at its price when the candle gaps through it.

    The backtest otherwise lifts a long target to the low, or a short target
    to the high. The research book still fills that limit at the target.
    """
    from freqtrade.optimize.backtesting import HIGH_IDX, LOW_IDX, Backtesting

    current = Backtesting._try_close_open_order
    if getattr(current, "_sma_limit_fill", False):
        return

    def _restore_exit_price(self, order, trade, current_date, row):
        reason = getattr(trade, "exit_reason", None)
        stash = getattr(self.strategy, "_exit_fill", None)
        price = None if stash is None else stash.get(getattr(trade, "id", None))
        if (
            order is not None
            and price is not None
            and reason in ("take_profit", "stop_loss")
            and order.ft_is_open
            and order.ft_order_side == trade.exit_side
        ):
            price = float(price)
            if abs(float(order.ft_price) - price) > max(1e-6, abs(price) * 1e-8):
                order.ft_price = price
                order.price = price
                order.average = price
                amount = float(order.amount or 0.0)
                if amount:
                    order.cost = amount * price * (1 + self.fee)
                row = list(row)
                if price < row[LOW_IDX]:
                    row[LOW_IDX] = price
                if price > row[HIGH_IDX]:
                    row[HIGH_IDX] = price
        return _restore_exit_price.original(self, order, trade, current_date, row)

    _restore_exit_price.original = current
    _restore_exit_price._sma_limit_fill = True
    Backtesting._try_close_open_order = _restore_exit_price


class sma_channel_strategy_v1_1(IStrategy):
    """
    上涨时，价格先穿过下沿第 4 或第 5 档再穿回来才买。
    下跌时，价格先穿过上沿再穿回来才卖。还在往带外走的穿过不开。
    两档各是一笔独立仓位，止盈 2 个宽度、止损 5 个宽度都按自己的成交价算。
    同一轮的后一档沿用第一档的名义。止损之后 48 小时不再开新仓。

    出场先看开盘是否跳空穿过止损或止盈，再沿 K 线路径走。
    绿柱是开盘、最低、最高、收盘，红柱是开盘、最高、最低、收盘。
    开仓和止盈按 0.02%，止损和样本结束按 0.05%。
    跳空穿过止盈时仍按止盈价成交。
    回测引擎先开仓再平仓。同一根 K 线上，路径更早碰到的止盈和止损会在开新档之前先平掉。

    回测引擎会把开仓列再往后推一根，回调也看不到正在处理的这根 K 线，所以回测里信号和成交价提前一根写好。
    模拟盘和实盘丢掉没有收盘的 K 线，读到的最后一根就是刚收盘的那根。信号和成交价留在这根上，机器人当轮就向交易所发开仓或平仓单。
    图上用文字标出开多、开空、平多、平空。平仓列保持 0，避免被当成禁止开仓。
    """

    INTERFACE_VERSION = 3

    can_short: bool = True

    # Path exits are decided in custom_exit. The built-in stop and ROI stay out of the way,
    # because those fire from the candle high and low and always take the stop first.
    # Stoploss is divided by leverage, so -0.99 at 6x is only a 16% price move.
    minimal_roi = {"0": 100.0}

    stoploss = -10.0

    trailing_stop = False

    timeframe = "1h"

    process_only_new_candles = True

    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False

    use_custom_stoploss = False
    use_custom_roi = False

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
            "down_4": {"color": "#38bdf8"},
            "down_5": {"color": "#22d3ee"},
        }
    }

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._entry_widths: dict[int, float] = {}
        self._entry_view: dict[int, datetime] = {}
        self._exit_fill: dict[int, float] = {}
        self._signal_dates: dict[tuple, pd.Series] = {}
        self._spawning = False
        self._clock_warned = False
        if config.get("runmode") in (RunMode.BACKTEST, RunMode.HYPEROPT):
            # A second rung on a later candle has to be its own trade.
            config["position_stacking"] = True
            _install_limit_fill()
        _install_stop_fee()

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        if self.config.get("runmode") not in (RunMode.BACKTEST, RunMode.HYPEROPT):
            return
        if not Trade.get_trades_proxy(is_open=True):
            return
        try:
            self._close_exits_before_entries(current_time)
        except Exception:
            logger.exception("Could not close exits that the path reaches before the next entry")

    def bot_start(self, **kwargs) -> None:
        if self.config.get("runmode") not in (RunMode.DRY_RUN, RunMode.LIVE):
            return
        try:
            self._route_candles_to_binance()
        except Exception:
            logger.exception("Could not attach Binance candles")
        self._keep_seeded_history()
        self._seed_binance_btc_history()

    def _route_candles_to_binance(self) -> None:
        exchange = self.dp._exchange
        socket = getattr(exchange, "_exchange_ws", None)
        if socket is None or getattr(exchange, "_sma_binance_candles", False):
            return
        import ccxt.pro as ccxtpro
        from ccxt.async_support.base.ws.cache import ArrayCacheByTimestamp

        client = ccxtpro.binance(
            {"enableRateLimit": True, "options": {"defaultType": "swap"}}
        )

        async def _prepare() -> int:
            await client.load_markets()
            symbol = client.market(BINANCE_HISTORY_PAIR)["symbol"]
            rows = await client.fetch_ohlcv(symbol, self.timeframe, limit=300)
            stored = client.ohlcvs.get(symbol, {}).get(self.timeframe)
            if stored is None:
                cache_limit = client.safe_integer(client.options, "OHLCVLimit", 1000)
                stored = ArrayCacheByTimestamp(cache_limit)
                client.ohlcvs.setdefault(symbol, {})[self.timeframe] = stored
            for row in rows:
                stored.append(row)
            return len(rows)

        primed = asyncio.run_coroutine_threadsafe(_prepare(), socket._loop).result(timeout=60)
        socket._ccxt_object = client

        async def fetch_ohlcv(symbol, timeframe="1h", since=None, limit=None, params=None):
            # The websocket client is bound to the watch loop. REST has to use a
            # client created on this loop, or aiohttp rejects the timeout.
            rest = getattr(exchange, "_sma_binance_rest", None)
            if rest is None:
                rest = ccxtpro.binance(
                    {"enableRateLimit": True, "options": {"defaultType": "swap"}}
                )
                await rest.load_markets()
                exchange._sma_binance_rest = rest
            return await rest.fetch_ohlcv(symbol, timeframe, since, limit, params or {})

        exchange._api_async.fetch_ohlcv = fetch_ohlcv
        exchange._sma_binance_candles = True
        logger.info(
            "Candle websocket and REST use Binance (%s recent candles primed). Orders stay on %s.",
            primed,
            exchange.name,
        )

    def _keep_seeded_history(self) -> None:
        exchange = self.dp._exchange
        if getattr(exchange._process_ohlcv_df, "_sma_keep_history", False):
            return
        original = exchange._process_ohlcv_df

        def _process(pair, timeframe, candle_type, ticks, cache, drop_incomplete, *args, **kwargs):
            key = (pair, timeframe, candle_type)
            before = exchange._klines.get(key) if cache else None
            frame = original(
                pair, timeframe, candle_type, ticks, cache, drop_incomplete, *args, **kwargs
            )
            if before is None or not cache or len(before) <= len(frame):
                return frame
            merged = pd.concat([before, frame], ignore_index=True)
            merged = merged.drop_duplicates(subset=["date"], keep="last")
            merged = merged.sort_values("date").reset_index(drop=True)
            exchange._klines[key] = merged
            return merged

        _process._sma_keep_history = True
        exchange._process_ohlcv_df = _process

    def _seed_binance_btc_history(self) -> None:
        exchange = self.dp._exchange
        datadir = Path(self.config["user_data_dir"]) / "data" / "binance"
        candle_type = self.config.get("candle_type_def", CandleType.FUTURES)
        history = load_pair_history(
            pair=BINANCE_HISTORY_PAIR,
            timeframe=self.timeframe,
            datadir=datadir,
            data_format="feather",
            candle_type=candle_type,
            drop_incomplete=True,
        )
        if history is None or history.empty:
            logger.warning("Binance BTC history was not found in %s", datadir)
            return
        history = history.copy()
        history["date"] = pd.to_datetime(history["date"], utc=True)
        key = (BINANCE_HISTORY_PAIR, self.timeframe, candle_type)
        exchange._klines[key] = history.reset_index(drop=True)
        exchange._pairs_last_refresh_time[key] = int(history["date"].iloc[-1].timestamp() * 1000)
        logger.info(
            "Seeded %s %s candles from Binance history, %s to %s",
            len(history),
            BINANCE_HISTORY_PAIR,
            history["date"].iloc[0],
            history["date"].iloc[-1],
        )

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return _reclaim_signals(dataframe)

    def _entry_shift(self) -> int:
        # The backtest engine shifts entry columns forward one candle after this
        # method, and callbacks cannot see the candle being filled. Shift back
        # here so the two moves cancel and the order stays on the reclaim candle.
        # Dry-run and live drop the unfinished candle. The last row is already
        # the closed reclaim, and that is the only row the bot reads. A forward
        # shift pushes the order off the frame, so the exchange never receives it.
        mode = self.config.get("runmode")
        if mode in (RunMode.BACKTEST, RunMode.HYPEROPT):
            return -1
        return 0

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        shift = self._entry_shift()
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None
        next_long = dataframe["enter_long_signal"].shift(shift).fillna(0).astype(int)
        next_short = dataframe["enter_short_signal"].shift(shift).fillna(0).astype(int)
        dataframe.loc[next_long == 1, "enter_long"] = 1
        dataframe.loc[next_long == 1, "enter_tag"] = dataframe["long_tag"].shift(shift)
        dataframe.loc[next_short == 1, "enter_short"] = 1
        dataframe.loc[next_short == 1, "enter_tag"] = dataframe["short_tag"].shift(shift)
        dataframe["fill_long_px"] = dataframe["long_px"].shift(shift)
        dataframe["fill_short_px"] = dataframe["short_px"].shift(shift)
        dataframe["fill_add_long_px"] = dataframe["add_long_px"].shift(shift)
        dataframe["fill_add_short_px"] = dataframe["add_short_px"].shift(shift)
        dataframe["fill_add_long_tag"] = dataframe["add_long_tag"].shift(shift)
        dataframe["fill_add_short_tag"] = dataframe["add_short_tag"].shift(shift)
        dataframe["fill_width"] = dataframe["width"].shift(shift)
        dataframe["fill_mid"] = dataframe["mid"].shift(shift)
        dataframe["fill_slots"] = dataframe["slot_count"].shift(shift)
        dataframe["fill_open"] = dataframe["open"].shift(shift)
        dataframe["fill_low"] = dataframe["low"].shift(shift)
        dataframe["fill_high"] = dataframe["high"].shift(shift)
        dataframe["fill_close"] = dataframe["close"].shift(shift)
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        _paint_chart_orders(dataframe)
        return dataframe

    def plot_annotations(
        self, pair: str, start_date: datetime, end_date: datetime, dataframe: DataFrame, **kwargs
    ) -> list[AnnotationType]:
        if dataframe is None or dataframe.empty or "chart_long_entry" not in dataframe.columns:
            return []
        dates = pd.to_datetime(dataframe["date"], utc=True)
        notes: list[AnnotationType] = []

        def _point(
            idx: int, price: float, label: str, color: str, shape: str, rotate: int, size: int
        ) -> None:
            notes.append(
                {
                    "type": "point",
                    "x": dates.iloc[idx].to_pydatetime(),
                    "y": float(price),
                    "label": label,
                    "color": color,
                    "shape": shape,
                    "rotate": rotate,
                    "size": size,
                    "z_level": 8,
                }
            )

        specs = (
            ("chart_long_entry", "开多", "#00C853", "triangle", 0, 18),
            ("chart_long_add", "开多", "#00C853", "triangle", 0, 14),
            ("chart_short_entry", "开空", "#FF1744", "triangle", 180, 18),
            ("chart_short_add", "开空", "#FF1744", "triangle", 180, 14),
        )
        for column, label, color, shape, rotate, size in specs:
            values = dataframe[column].to_numpy(dtype=float)
            for idx in np.flatnonzero(np.isfinite(values)):
                _point(int(idx), float(values[idx]), label, color, shape, rotate, size)

        long_exit = dataframe["chart_long_exit"].to_numpy(dtype=float)
        short_exit = dataframe["chart_short_exit"].to_numpy(dtype=float)
        tags = dataframe["exit_tag"].astype(str).to_numpy()
        for idx in np.flatnonzero(np.isfinite(long_exit)):
            label = tags[idx] if tags[idx] else "平多"
            color = "#FF6D00" if "止损" in label else "#2979FF"
            _point(int(idx), float(long_exit[idx]), label, color, "arrow", 180, 16)
        for idx in np.flatnonzero(np.isfinite(short_exit)):
            label = tags[idx] if tags[idx] else "平空"
            color = "#FF6D00" if "止损" in label else "#00B8D4"
            _point(int(idx), float(short_exit[idx]), label, color, "arrow", 0, 16)

        start_ms = dataframe["chart_line_start_ms"].to_numpy(dtype=float)
        y0 = dataframe["chart_line_y0"].to_numpy(dtype=float)
        y1 = dataframe["chart_line_y1"].to_numpy(dtype=float)
        side = dataframe["chart_line_side"].to_numpy()
        for idx in np.flatnonzero(np.isfinite(start_ms) & np.isfinite(y0) & np.isfinite(y1)):
            notes.append(
                {
                    "type": "line",
                    "start": datetime.fromtimestamp(float(start_ms[idx]) / 1000.0, tz=timezone.utc),
                    "end": dates.iloc[int(idx)].to_pydatetime(),
                    "y_start": float(y0[idx]),
                    "y_end": float(y1[idx]),
                    "color": "#00C853" if side[idx] > 0 else "#FF1744",
                    "width": 1,
                    "line_style": "dashed",
                    "z_level": 3,
                }
            )
        return notes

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
        return float(min(MAX_SIDE_EXPOSURE, max_leverage))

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
        open_lots = self._same_side(pair, side)
        if open_lots:
            return self._campaign_stake(open_lots, leverage)
        equity = proposed_stake
        if self.wallets is not None:
            equity = float(self.wallets.get_total(self.config["stake_currency"]))
        stake = equity * MAX_SIDE_EXPOSURE / self._slots(pair, current_time) / float(leverage or 1.0)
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
        if trade is not None:
            return proposed_rate
        for price, _tag in self._candidates(pair, current_time, side):
            if not self._occupied(pair, side, price, current_time):
                return price
        return proposed_rate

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
        if self._paused(current_time):
            return False
        if not self._near_band(pair, current_time, side, rate):
            return False
        if self._occupied(pair, side, rate, current_time):
            return False
        if len(self._same_side(pair, side)) >= self._slots(pair, current_time):
            return False
        if self._stop_before_entry(pair, side, rate, current_time):
            return False
        low = self._row_value(pair, current_time, "fill_low")
        high = self._row_value(pair, current_time, "fill_high")
        if low is None or high is None:
            return False
        return low <= rate <= high

    def order_filled(
        self, pair: str, trade: Trade, order: Order, current_time: datetime, **kwargs
    ) -> None:
        if order.ft_order_side != trade.entry_side:
            return
        self._remember(trade, current_time)
        if self._spawning:
            return
        if self.config.get("runmode") not in (RunMode.BACKTEST, RunMode.HYPEROPT):
            return
        side = "short" if trade.is_short else "long"
        if self._paused(current_time):
            return
        if len(self._same_side(pair, side)) >= self._slots(pair, current_time):
            return
        pending: tuple[float, str] | None = None
        for price, tag in self._candidates(pair, current_time, side):
            if self._occupied(pair, side, price, current_time):
                continue
            if self._stop_before_entry(pair, side, price, current_time):
                continue
            pending = (price, tag)
            break
        if pending is None:
            return
        owner, row = _backtest_caller()
        if owner is None or row is None:
            return
        price, tag = pending
        self._spawning = True
        try:
            sibling = owner._enter_trade(
                pair,
                row,
                side,
                requested_rate=price,
                requested_stake=self._campaign_stake([trade], trade.leverage or 1.0),
                entry_tag1=tag or None,
            )
            if sibling is not None and sibling.is_open and sibling.amount > 0:
                owner._check_trade_exit(sibling, row, current_time)
        except Exception:
            logger.exception("Could not open the second rung")
        finally:
            self._spawning = False

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> str | bool | None:
        found = self._exit_for(trade, current_time)
        if found is None:
            self._exit_fill.pop(trade.id, None)
            return None
        reason, price = found
        self._exit_fill[trade.id] = price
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
        width = self._width(trade.pair, trade, current_time)
        ohlc = self._ohlc(trade.pair, current_time)
        if width is None or ohlc is None or trade.open_rate <= 0:
            return None
        open_, high, low, close = ohlc
        side = "short" if trade.is_short else "long"
        sign = -1.0 if trade.is_short else 1.0
        entry = float(trade.open_rate)
        take_profit = entry + sign * TAKE_PROFIT_WIDTHS * width
        stop = entry - sign * RANGE_STOP_WIDTHS * width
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

    def _campaign_stake(self, lots: list, leverage: float) -> float:
        first = min(lots, key=self._open_key)
        amount = float(first.amount or 0.0)
        rate = float(first.open_rate or 0.0)
        used = float(leverage or first.leverage or 1.0)
        if amount > 0 and rate > 0 and used > 0:
            return amount * rate / used
        return float(first.stake_amount)

    def _slots(self, pair: str, current_time: datetime) -> int:
        value = self._row_value(pair, current_time, "fill_slots")
        if value is None or value < 1:
            return RUNG_COUNT
        return max(1, int(value))

    def _candidates(self, pair: str, current_time: datetime, side: str) -> list[tuple[float, str]]:
        if side == "short":
            columns = (
                ("fill_short_px", "enter_tag"),
                ("fill_add_short_px", "fill_add_short_tag"),
            )
        else:
            columns = (
                ("fill_long_px", "enter_tag"),
                ("fill_add_long_px", "fill_add_long_tag"),
            )
        found: list[tuple[float, str]] = []
        for price_column, tag_column in columns:
            price = self._row_value(pair, current_time, price_column)
            if price is None:
                continue
            found.append((price, self._row_text(pair, current_time, tag_column)))
        return found

    def _near_band(self, pair: str, current_time: datetime, side: str, rate: float) -> bool:
        for price, _tag in self._candidates(pair, current_time, side):
            if abs(price - rate) <= max(1.0, abs(price) * 1e-4):
                return True
        return False

    def _occupied(self, pair: str, side: str, rate: float, current_time: datetime) -> bool:
        gap = self._min_gap(pair, current_time, rate)
        return any(abs(float(trade.open_rate) - rate) < gap for trade in self._same_side(pair, side))

    def _min_gap(self, pair: str, current_time: datetime, rate: float) -> float:
        mid = self._row_value(pair, current_time, "fill_mid") or rate
        return COST_MULTIPLE * 2.0 * MAKER_FEE * float(mid)

    def _same_side(self, pair: str, side: str) -> list:
        want_short = side == "short"
        trades = Trade.get_trades_proxy(pair=pair, is_open=True)
        return [trade for trade in trades if bool(trade.is_short) == want_short]

    def _stop_before_entry(self, pair: str, side: str, rate: float, current_time: datetime) -> bool:
        """True when an older lot hits its stop on this path before this rung would open."""
        ohlc = self._ohlc(pair, current_time)
        if ohlc is None:
            return False
        open_, high, low, close = ohlc
        alive: list[tuple[Trade, float, float]] = []
        stopped = False
        for trade in Trade.get_trades_proxy(pair=pair, is_open=True):
            if self._is_entry_candle(trade, current_time):
                continue
            levels = self._lot_levels(trade)
            if levels is None:
                continue
            take_profit, stop = levels
            if trade.is_short:
                if open_ >= stop:
                    stopped = True
                    continue
                if open_ <= take_profit:
                    continue
            else:
                if open_ <= stop:
                    stopped = True
                    continue
                if open_ >= take_profit:
                    continue
            alive.append((trade, take_profit, stop))
        if stopped:
            return True
        for p0, p1 in _segments(open_, high, low, close):
            if p0 == p1:
                continue
            upward = p1 > p0
            events: list[tuple[float, int, str, int]] = []
            for trade, take_profit, stop in alive:
                if trade.is_short:
                    if p1 <= take_profit < p0:
                        events.append((take_profit, 0, "tp", trade.id))
                    if p0 < stop <= p1:
                        events.append((stop, 0, "stop", trade.id))
                else:
                    if p0 < take_profit <= p1:
                        events.append((take_profit, 0, "tp", trade.id))
                    if p1 <= stop < p0:
                        events.append((stop, 0, "stop", trade.id))
            if side == "long" and upward and p0 <= rate < p1:
                events.append((rate, 1, "entry", 0))
            elif side == "short" and not upward and p1 < rate <= p0:
                events.append((rate, 1, "entry", 0))
            if upward:
                events.sort(key=lambda item: (item[0], item[1]))
            else:
                events.sort(key=lambda item: (-item[0], item[1]))
            closed: set[int] = set()
            for _price, _order, kind, ident in events:
                if kind == "entry":
                    return stopped
                if ident in closed:
                    continue
                closed.add(ident)
                if kind == "stop":
                    stopped = True
                alive = [item for item in alive if item[0].id != ident]
        return stopped

    def _close_exits_before_entries(self, current_time: datetime) -> None:
        """Close fills the path reaches before the next rung.

        The backtest opens new trades before it exits old ones. A target hit
        on the way to the new band would already be closed in the research
        book, and its margin would be free. Close those fills first.
        """
        owner, data = _backtest_book()
        if owner is None or not data:
            return
        pairs = {trade.pair for trade in Trade.get_trades_proxy(is_open=True)}
        for pair in pairs:
            candle = self._backtest_row(data.get(pair), current_time)
            signal = self._signal_row(pair, current_time)
            if candle is None or signal is None or not self._same_candle(signal, candle):
                continue
            for trade, reason, price in self._exits_before_entry(pair, signal, current_time):
                if not trade.is_open:
                    continue
                self._exit_fill[trade.id] = price
                exit_ = ExitCheckTuple(ExitType.CUSTOM_EXIT, reason)
                closed = owner._get_exit_for_signal(trade, candle, exit_, current_time)
                if closed is None:
                    self._exit_fill.pop(trade.id, None)
                    continue
                order = closed.select_order(closed.exit_side, is_open=True)
                if order is None:
                    continue
                owner._process_exit_order(order, closed, current_time, candle, pair)
                if closed.is_open:
                    self._abandon_exit(closed)

    def _abandon_exit(self, trade: Trade) -> None:
        order = trade.select_order(trade.exit_side, is_open=True)
        if order is not None and order in trade.orders:
            trade.orders.remove(order)
        trade.exit_reason = None
        trade.close_date = None
        self._exit_fill.pop(trade.id, None)

    def _exits_before_entry(
        self, pair: str, signal, current_time: datetime
    ) -> list[tuple[Trade, str, float]]:
        if self._paused(current_time):
            return []
        open_ = _num(signal, "fill_open")
        high = _num(signal, "fill_high")
        low = _num(signal, "fill_low")
        close = _num(signal, "fill_close")
        if None in (open_, high, low, close):
            return []
        side = self._entry_side(signal)
        rates = self._entry_rates(signal, side) if side is not None else []
        slots = self._signal_slots(signal)
        early: list[tuple[Trade, str, float]] = []
        alive: list[tuple[Trade, float, float, str]] = []
        gap_stop = False
        for trade in list(Trade.get_trades_proxy(pair=pair, is_open=True)):
            levels = self._lot_levels(trade)
            if levels is None:
                continue
            take_profit, stop = levels
            lot_side = "short" if trade.is_short else "long"
            gap = _open_gap(lot_side, open_, take_profit, stop)
            if gap is not None:
                reason, price = gap
                early.append((trade, reason, price))
                gap_stop = gap_stop or reason == "stop_loss"
                continue
            alive.append((trade, take_profit, stop, lot_side))
        if side is None or not rates or gap_stop:
            return early
        gap_count = len(early)
        for p0, p1 in _segments(open_, high, low, close):
            if p0 == p1:
                continue
            upward = p1 > p0
            events: list[tuple[float, int, str, Trade | None]] = []
            for trade, take_profit, stop, lot_side in alive:
                if lot_side == "long":
                    if p0 < take_profit <= p1:
                        events.append((take_profit, 0, "take_profit", trade))
                    if p1 <= stop < p0:
                        events.append((stop, 0, "stop_loss", trade))
                else:
                    if p1 <= take_profit < p0:
                        events.append((take_profit, 0, "take_profit", trade))
                    if p0 < stop <= p1:
                        events.append((stop, 0, "stop_loss", trade))
            for rate in rates:
                if side == "long" and upward and p0 <= rate < p1:
                    events.append((rate, 1, "entry", None))
                elif side == "short" and not upward and p1 < rate <= p0:
                    events.append((rate, 1, "entry", None))
            if upward:
                events.sort(key=lambda item: (item[0], item[1]))
            else:
                events.sort(key=lambda item: (-item[0], item[1]))
            closed: set[int] = set()
            for price, _order, kind, trade in events:
                if kind == "entry":
                    if self._entry_open(alive, side, price, slots, signal):
                        return early
                    continue
                if trade is None or trade.id in closed:
                    continue
                closed.add(trade.id)
                early.append((trade, kind, price))
                alive = [item for item in alive if item[0].id != trade.id]
                if kind == "stop_loss":
                    return early
        return early[:gap_count]

    def _entry_side(self, signal) -> str | None:
        long_on = _num(signal, "enter_long") == 1
        short_on = _num(signal, "enter_short") == 1
        if long_on == short_on:
            return None
        return "long" if long_on else "short"

    def _entry_rates(self, signal, side: str) -> list[float]:
        columns = (
            ("fill_short_px", "fill_add_short_px")
            if side == "short"
            else ("fill_long_px", "fill_add_long_px")
        )
        return [price for column in columns if (price := _num(signal, column)) is not None]

    def _signal_slots(self, signal) -> int:
        value = _num(signal, "fill_slots")
        if value is None or value < 1:
            return RUNG_COUNT
        return max(1, int(value))

    def _entry_open(self, alive, side: str, rate: float, slots: int, signal) -> bool:
        same = [item for item in alive if item[3] == side]
        if len(same) >= slots:
            return False
        mid = _num(signal, "fill_mid") or rate
        gap = COST_MULTIPLE * 2.0 * MAKER_FEE * float(mid)
        return all(abs(float(item[0].open_rate) - rate) >= gap for item in same)

    def _signal_row(self, pair: str, current_time: datetime):
        frame = self._cached_frame(pair)
        if frame is None or frame.empty or "date" not in frame.columns:
            return None
        key = (pair, id(frame))
        dates = self._signal_dates.get(key)
        if dates is None:
            self._signal_dates.clear()
            dates = pd.to_datetime(frame["date"], utc=True)
            self._signal_dates[key] = dates
        stamp = pd.Timestamp(_as_utc(current_time))
        pos = int(dates.searchsorted(stamp, side="left"))
        if pos <= 0:
            return None
        return frame.iloc[pos - 1]

    def _cached_frame(self, pair: str):
        cached = getattr(self.dp, "_DataProvider__cached_pairs", None)
        if not cached:
            return None
        candle_type = self.config.get("candle_type_def")
        if candle_type is not None:
            item = cached.get((pair, self.timeframe, candle_type))
            if item is not None:
                return item[0]
        for (cached_pair, timeframe, _kind), item in cached.items():
            if cached_pair == pair and timeframe == self.timeframe:
                return item[0]
        return None

    def _backtest_row(self, rows, current_time: datetime):
        if not rows:
            return None
        target = pd.Timestamp(_as_utc(current_time))
        lo = 0
        hi = len(rows) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            stamp = pd.Timestamp(rows[mid][0])
            if stamp.tzinfo is None:
                stamp = stamp.tz_localize("UTC")
            else:
                stamp = stamp.tz_convert("UTC")
            if stamp == target:
                return rows[mid]
            if stamp < target:
                lo = mid + 1
            else:
                hi = mid - 1
        return None

    def _same_candle(self, signal, candle) -> bool:
        pairs = (
            ("fill_open", 1),
            ("fill_high", 2),
            ("fill_low", 3),
            ("fill_close", 4),
        )
        for column, index in pairs:
            left = _num(signal, column)
            try:
                right = float(candle[index])
            except (TypeError, ValueError, IndexError):
                right = float("nan")
            if left is None or not np.isfinite(right) or abs(left - right) > max(1e-6, abs(left) * 1e-8):
                if not self._clock_warned:
                    self._clock_warned = True
                    logger.warning("Skipped early exits because the signal row is not this candle")
                return False
        return True

    def _lot_levels(self, trade: Trade) -> tuple[float, float] | None:
        width = self._entry_widths.get(trade.id)
        if width is None or not trade.open_rate:
            return None
        sign = -1.0 if trade.is_short else 1.0
        entry = float(trade.open_rate)
        return (
            entry + sign * TAKE_PROFIT_WIDTHS * width,
            entry - sign * RANGE_STOP_WIDTHS * width,
        )

    def _ohlc(self, pair: str, current_time: datetime) -> tuple[float, float, float, float] | None:
        values = [
            self._row_value(pair, current_time, name)
            for name in ("fill_open", "fill_high", "fill_low", "fill_close")
        ]
        if any(value is None for value in values):
            return None
        open_, high, low, close = values
        return open_, high, low, close

    def _remember(self, trade: Trade, current_time: datetime) -> None:
        if trade.id not in self._entry_widths:
            width = self._row_value(trade.pair, current_time, "fill_width")
            if width is not None and width > 0:
                self._entry_widths[trade.id] = width
        if trade.id not in self._entry_view:
            key = self._view_key(trade.pair, current_time)
            if key is not None:
                self._entry_view[trade.id] = key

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
        return _view_stamp(candle.get("date"))

    def _paused(self, current_time: datetime) -> bool:
        closed = Trade.get_trades_proxy(is_open=False)
        stops = [
            trade
            for trade in closed
            if trade.exit_reason in STOP_REASONS and trade.close_date is not None
        ]
        if not stops:
            return False
        last = max(stops, key=lambda trade: _as_utc(trade.close_date))
        return _as_utc(current_time) < _as_utc(last.close_date) + timedelta(hours=PAUSE_HOURS)

    def _open_key(self, trade: Trade) -> datetime:
        if trade.open_date is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        return _as_utc(trade.open_date)

    def _width(self, pair: str, trade: Trade, current_time: datetime) -> float | None:
        stored = self._entry_widths.get(trade.id)
        if stored is not None:
            return stored
        value = self._row_value(pair, current_time, "fill_width")
        if value is None:
            return None
        self._entry_widths[trade.id] = value
        return value

    def _row_value(self, pair: str, current_time: datetime, column: str) -> float | None:
        candle = self._candle(pair, current_time)
        if candle is None or column not in candle.index:
            return None
        value = float(candle[column])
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

    def _row_text(self, pair: str, current_time: datetime, column: str) -> str:
        candle = self._candle(pair, current_time)
        if candle is None or column not in candle.index:
            return ""
        value = candle[column]
        if value is None or (isinstance(value, float) and not np.isfinite(value)):
            return ""
        text = str(value)
        if text in {"", "nan", "None", "NaN"}:
            return ""
        return text
