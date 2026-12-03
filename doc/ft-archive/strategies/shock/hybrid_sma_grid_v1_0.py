# pragma pylint: disable=missing-docstring, invalid-name, pointless-string-statement
# flake8: noqa: F401
# isort: skip_file
"""Hybrid scheduler: sma_channel_strategy_v1_1 primary, grid_strategy_v1_0 filler.

Does not modify SMA v1.1. Owns two child strategy instances and routes callbacks
by enter_tag. When SMA has a reclaim signal (or an open SMA lot), every open
grid lot is exited with yield_to_sma before SMA is allowed to enter.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from pandas import DataFrame

from freqtrade.enums import RunMode
from freqtrade.ft_types import AnnotationType
from freqtrade.persistence import LocalTrade
from freqtrade.strategy import IStrategy, Trade, Order

from grid_strategy_v1_0 import grid_entry_timed_out, is_grid_tag, grid_strategy_v1_0
from sma_channel_strategy_v1_1 import LENGTH, sma_channel_strategy_v1_1

logger = logging.getLogger(__name__)

# Intent Bus lives under user_data/follow (sibling of strategies/).
_USER_DATA_DIR = Path(__file__).resolve().parents[1]
if str(_USER_DATA_DIR) not in sys.path:
    sys.path.insert(0, str(_USER_DATA_DIR))
try:
    from follow.intent_publisher import (
        IntentPublisher,
        compute_stake_frac,
        get_publisher_from_config,
    )
except Exception:  # pragma: no cover - follow package optional in backtests
    IntentPublisher = None  # type: ignore[misc, assignment]
    compute_stake_frac = None  # type: ignore[misc, assignment]
    get_publisher_from_config = None  # type: ignore[misc, assignment]

YIELD_REASON = "yield_to_sma"
# Maker 0.02% (config fee) / taker 0.05% (forced on stop / yield exits).
MAKER_FEE = 0.0002
TAKER_FEE = 0.0005
TAKER_EXIT_REASONS = {
    "stop_loss",
    "stoploss_on_exchange",
    "trailing_stop_loss",
    "liquidation",
    "force_exit",
    "force_sell",
    "grid_stop_loss",
    YIELD_REASON,
}

# 1000U book split evenly across the three Hybrid assets.
MANAGED_PAIRS = (
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "XAU/USDT:USDT",
)
# First SMA reclaim lot may use this fraction of the pair budget; grid shares the rest.
# Kept below 0.5 after trend-window stress: SMA + high leverage blew Hybrid DD on ETH rallies.
SMA_PAIR_BUDGET_FRAC = 0.30
# Grid lot size as a fraction of pair budget (stake_frac); hard-capped at GRID_MAX_STAKE.
GRID_PAIR_BUDGET_FRAC = 0.25
# Leverage split: grid stays more active; SMA is sparse but directional — cut its gearing.
SMA_LEVERAGE = 3.0
GRID_LEVERAGE = 5.0
# Hard cap on margin per grid lot (USDT). SMA intentionally uncapped — sleeve / equity only.
GRID_MAX_STAKE = 1000.0


def _install_taker_exit_fee() -> None:
    """Charge taker fee on stop/yield exits. Maker fills use config fee (MAKER_FEE)."""
    current = LocalTrade.recalc_trade_from_orders
    if getattr(current, "_hybrid_taker_fee", False):
        return
    # Skip child strategy fee wrappers; apply TAKER_FEE immediately before settlement.
    original = current
    while hasattr(original, "original"):
        original = original.original

    def _charge(trade, *args, **kwargs):
        if kwargs.get("is_closing") and getattr(trade, "exit_reason", None) in TAKER_EXIT_REASONS:
            trade.fee_close = TAKER_FEE
        return original(trade, *args, **kwargs)

    _charge.original = original
    _charge._hybrid_taker_fee = True
    # Prevent child strategies from wrapping again on subsequent Backtesting runs.
    _charge._grid_taker_fee = True
    _charge._sma_stop_fee = True
    LocalTrade.recalc_trade_from_orders = _charge


class hybrid_sma_grid_v1_0(IStrategy):
    """
    调度器：sma_channel_strategy_v1_1 为主，grid_strategy_v1_0 填空档。

    - SMA 无信号、无持仓时，允许网格挂单。
    - SMA 出现 reclaim 信号或已有 SMA 仓时，先平掉全部网格（yield_to_sma），再允许 SMA 开仓。
    - 不改动 sma_channel_strategy_v1_1 源码；通过组合调用其方法。
    - 仓位：总权益在白名单币种均分；全局最多 12 单，每币种均分槽位。
    - 网格逻辑档仍是 up/down_2 与 up/down_3（4/5 留给 SMA reclaim），挂单价用当前的 3、4 档，通道变了就改价。单笔 stake_frac=0.25、上限 1000U。SMA 袖套 sizing，不设硬顶。
    - 挂撤改价跟着这根 1 小时 K：通道变了就改价，价格穿过该档就撤。网格单独运行也是 1 小时。
    - 杠杆：SMA 3x（降杠杆控趋势回撤），网格 5x；不改动 sma_channel_strategy_v1_1 源码。
    - 费率：挂单 0.02%（config fee 0.0002），吃单 0.05%（止损 / yield 强制 TAKER_FEE）。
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
            # SMA high-low difference channel: bands 1–5 + mid, with full-channel shade.
            "mid": {"color": "#e5e7eb"},
            "up_1": {"color": "#fef3c7"},
            "up_2": {"color": "#fde68a"},
            "up_3": {"color": "#facc15"},
            "up_4": {"color": "#fb923c"},
            "up_5": {
                "color": "#f97316",
                "fill_to": "down_5",
                "fill_label": "SMA通道",
                "fill_color": "rgba(148, 163, 184, 0.18)",
            },
            "down_1": {"color": "#cffafe"},
            "down_2": {"color": "#67e8f9"},
            "down_3": {"color": "#22d3ee"},
            "down_4": {"color": "#38bdf8"},
            "down_5": {"color": "#0ea5e9"},
            # Grid sleeve shade between band-3 edges (inner grid zone).
            "grid_band_high": {
                "color": "rgba(125, 211, 252, 0)",
                "fill_to": "grid_band_low",
                "fill_label": "网格区间",
                "fill_color": "rgba(56, 189, 248, 0.22)",
            },
            "grid_band_low": {"color": "rgba(56, 189, 248, 0)"},
        }
    }

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._sma = sma_channel_strategy_v1_1(config)
        self._grid = grid_strategy_v1_0(config)
        if config.get("runmode") in (RunMode.BACKTEST, RunMode.HYPEROPT):
            config["position_stacking"] = True
        _install_taker_exit_fee()
        # Intent Bus (multi-account follow). Disabled unless config.intent_bus.enabled.
        self._intent: IntentPublisher | None = None
        self._intent_by_trade: dict[int, str] = {}
        self._watched_entry_orders: dict[str, dict] = {}
        self._yield_batch_id: str | None = None
        self._yield_batch_ts: datetime | None = None

    def _sync(self) -> None:
        for child in (self._sma, self._grid):
            child.dp = self.dp
            child.wallets = self.wallets
            child.config = self.config

    def bot_start(self, **kwargs) -> None:
        self._sync()
        self._sma.bot_start(**kwargs)
        # Grid has no bot_start side effects today; call for forward compatibility.
        if hasattr(self._grid, "bot_start"):
            self._grid.bot_start(**kwargs)
        if get_publisher_from_config is not None:
            try:
                self._intent = get_publisher_from_config(self.config)
            except Exception:
                logger.exception("IntentPublisher init failed; follow bus disabled")
                self._intent = None

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        self._sync()
        # SMA path exits that must settle before a new reclaim rung.
        self._sma.bot_loop_start(current_time, **kwargs)
        # Publish resting entry orders (with leader_trade_id) + detect cancels.
        self._publish_open_entry_intents(current_time)
        self._publish_cancelled_entries(current_time)

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        self._sync()
        dataframe = self._sma.populate_indicators(dataframe, metadata)
        dataframe = self._grid.populate_indicators(dataframe, metadata)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        self._sync()
        sma_frame = self._sma.populate_entry_trend(dataframe.copy(), metadata)
        grid_frame = self._grid.populate_entry_trend(dataframe.copy(), metadata)

        # Preserve both books' fill columns for their callbacks.
        for column in sma_frame.columns:
            if column.startswith("fill_") or column in {
                "enter_long",
                "enter_short",
                "enter_tag",
            }:
                dataframe[column] = sma_frame[column]
        for column in grid_frame.columns:
            if column.startswith("grid_"):
                dataframe[column] = grid_frame[column]

        dataframe["sma_enter_long"] = sma_frame["enter_long"].astype(int)
        dataframe["sma_enter_short"] = sma_frame["enter_short"].astype(int)
        dataframe["sma_enter_tag"] = sma_frame["enter_tag"]
        dataframe["grid_enter_long_sig"] = grid_frame["enter_long"].astype(int)
        dataframe["grid_enter_short_sig"] = grid_frame["enter_short"].astype(int)
        dataframe["grid_enter_tag_sig"] = grid_frame["enter_tag"]

        sma_long = dataframe["sma_enter_long"] == 1
        sma_short = dataframe["sma_enter_short"] == 1
        if self.config.get("hybrid_grid_only"):
            sma_long = sma_long & False
            sma_short = sma_short & False
        sma_busy = sma_long | sma_short

        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None

        # SMA always wins the candle when it has a reclaim signal.
        dataframe.loc[sma_long, "enter_long"] = 1
        dataframe.loc[sma_long, "enter_tag"] = dataframe.loc[sma_long, "sma_enter_tag"]
        dataframe.loc[sma_short, "enter_short"] = 1
        dataframe.loc[sma_short, "enter_tag"] = dataframe.loc[sma_short, "sma_enter_tag"]

        # Grid only on idle candles (no SMA signal on that row); disabled in sma-only ablation.
        if not self.config.get("hybrid_sma_only"):
            grid_long = (~sma_busy) & (dataframe["grid_enter_long_sig"] == 1)
            grid_short = (~sma_busy) & (dataframe["grid_enter_short_sig"] == 1)
            dataframe.loc[grid_long, "enter_long"] = 1
            dataframe.loc[grid_long, "enter_tag"] = dataframe.loc[grid_long, "grid_enter_tag_sig"]
            dataframe.loc[grid_short, "enter_short"] = 1
            dataframe.loc[grid_short, "enter_tag"] = dataframe.loc[grid_short, "grid_enter_tag_sig"]

        # Chart paint: shade bands 1–3 only while the grid sleeve is eligible.
        self._paint_grid_zone(dataframe, sma_busy=sma_busy)
        return dataframe

    def _paint_grid_zone(self, dataframe: DataFrame, *, sma_busy: pd.Series) -> None:
        """Mark inner-band grid range; NaN when SMA reclaim owns the candle."""
        if self.config.get("hybrid_sma_only"):
            dataframe["grid_band_high"] = np.nan
            dataframe["grid_band_low"] = np.nan
            dataframe["grid_zone_active"] = 0
            return
        has_band = (
            "up_3" in dataframe.columns
            and "down_3" in dataframe.columns
            and "width" in dataframe.columns
        )
        if not has_band:
            dataframe["grid_band_high"] = np.nan
            dataframe["grid_band_low"] = np.nan
            dataframe["grid_zone_active"] = 0
            return
        eligible = (~sma_busy.astype(bool)) & dataframe["width"].gt(0) & dataframe["up_3"].notna()
        if self.config.get("hybrid_grid_only"):
            eligible = dataframe["width"].gt(0) & dataframe["up_3"].notna()
        dataframe["grid_zone_active"] = eligible.astype(int)
        dataframe["grid_band_high"] = np.where(eligible, dataframe["up_3"], np.nan)
        dataframe["grid_band_low"] = np.where(eligible, dataframe["down_3"], np.nan)

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        self._sync()
        # Keep SMA chart paint; do not let exit columns veto entries.
        return self._sma.populate_exit_trend(dataframe, metadata)

    def plot_annotations(
        self, pair: str, start_date: datetime, end_date: datetime, dataframe: DataFrame, **kwargs
    ) -> list[AnnotationType]:
        """SMA markers (throttled) + channel/grid area shades. No grid entry/exit glyphs."""
        self._sync()
        sma_notes = list(
            self._sma.plot_annotations(pair, start_date, end_date, dataframe, **kwargs)
        )
        # Full seeded history can emit thousands of reclaim markers and hide the channel.
        notes = self._throttle_sma_chart_notes(sma_notes, max_points=80, max_lines=40)
        # FreqUI does not reliably render plot_config fill_to clouds — use area annotations.
        notes.extend(self._band_area_annotations(dataframe, high_col="up_5", low_col="down_5",
                                                   label="SMA通道", color="rgba(148, 163, 184, 0.22)",
                                                   chunk=36, max_boxes=80))
        notes.extend(self._grid_zone_area_annotations(pair, dataframe))
        return notes

    @staticmethod
    def _throttle_sma_chart_notes(
        notes: list[AnnotationType], *, max_points: int, max_lines: int
    ) -> list[AnnotationType]:
        points = [n for n in notes if n.get("type") == "point"]
        lines = [n for n in notes if n.get("type") == "line"]
        other = [n for n in notes if n.get("type") not in {"point", "line"}]

        def _x_key(note: dict):
            return note.get("x") or note.get("end") or note.get("start") or datetime.min

        points = sorted(points, key=_x_key)[-max_points:]
        lines = sorted(lines, key=_x_key)[-max_lines:]
        return other + lines + points

    def _band_area_annotations(
        self,
        dataframe: DataFrame,
        *,
        high_col: str,
        low_col: str,
        label: str,
        color: str,
        chunk: int = 48,
        max_boxes: int = 100,
        mask: np.ndarray | None = None,
    ) -> list[AnnotationType]:
        """Paint a price-band cloud as FreqUI area boxes (works where fill_to does not)."""
        if dataframe is None or dataframe.empty:
            return []
        if high_col not in dataframe.columns or low_col not in dataframe.columns:
            return []
        dates = pd.to_datetime(dataframe["date"], utc=True)
        high = dataframe[high_col].to_numpy(dtype=float)
        low = dataframe[low_col].to_numpy(dtype=float)
        valid = np.isfinite(high) & np.isfinite(low)
        if mask is not None:
            valid = valid & mask.astype(bool)
        notes: list[AnnotationType] = []
        n = len(dataframe)
        i = 0
        while i < n and len(notes) < max_boxes:
            if not valid[i]:
                i += 1
                continue
            j = i + 1
            # Keep chunks short so the shade tracks a moving channel.
            limit = min(n, i + max(1, chunk))
            y_hi = float(high[i])
            y_lo = float(low[i])
            while j < limit and valid[j]:
                y_hi = max(y_hi, float(high[j]))
                y_lo = min(y_lo, float(low[j]))
                j += 1
            start = dates.iloc[i].to_pydatetime()
            end = dates.iloc[j - 1].to_pydatetime()
            if end <= start:
                # Single candle: stretch one timeframe so FreqUI draws a box.
                end = start + pd.Timedelta(hours=1)
            notes.append(
                {
                    "type": "area",
                    "start": start,
                    "end": end,
                    "y_start": y_lo,
                    "y_end": y_hi,
                    "color": color,
                    "label": label,
                    "z_level": 1,
                }
            )
            i = j
        return notes

    def _grid_zone_area_annotations(
        self, pair: str, dataframe: DataFrame
    ) -> list[AnnotationType]:
        """Collapse contiguous grid-active bars into area boxes (FreqUI shade)."""
        if dataframe is None or dataframe.empty:
            return []
        if "up_3" not in dataframe.columns or "down_3" not in dataframe.columns:
            return []
        if "grid_zone_active" not in dataframe.columns:
            active = np.ones(len(dataframe), dtype=bool)
        else:
            active = dataframe["grid_zone_active"].fillna(0).to_numpy(dtype=int) == 1

        # Live: while an SMA lot is open, suppress grid shade from that open onward.
        sma_open_from: datetime | None = None
        try:
            for trade in Trade.get_trades_proxy(pair=pair, is_open=True):
                if not is_grid_tag(trade.enter_tag):
                    opened = trade.open_date_utc or trade.open_date
                    if opened is not None:
                        opened = opened if opened.tzinfo else opened.replace(tzinfo=timezone.utc)
                        if sma_open_from is None or opened < sma_open_from:
                            sma_open_from = opened
        except Exception:
            sma_open_from = None

        dates = pd.to_datetime(dataframe["date"], utc=True)
        if sma_open_from is not None:
            active = active & (dates < sma_open_from).to_numpy()

        return self._band_area_annotations(
            dataframe,
            high_col="up_3",
            low_col="down_3",
            label="网格区间",
            color="rgba(56, 189, 248, 0.30)",
            chunk=48,
            max_boxes=80,
            mask=active,
        )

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
        self._sync()
        # Override child 10x defaults: stress tests showed SMA+high gearing
        # dominates Hybrid drawdowns on one-way markets (e.g. ETH +50% window).
        cap = GRID_LEVERAGE if is_grid_tag(entry_tag) else SMA_LEVERAGE
        return float(min(cap, max_leverage))

    def _active_pairs(self) -> tuple[str, ...]:
        """Managed pairs present in the current whitelist (fallback: full book)."""
        whitelist = self.config.get("exchange", {}).get("pair_whitelist") or []
        active = tuple(p for p in MANAGED_PAIRS if p in whitelist)
        return active if active else MANAGED_PAIRS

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
        """Split equity across active pairs; grid = frac*pair_budget capped at GRID_MAX_STAKE."""
        self._sync()
        active = self._active_pairs()
        if pair not in active:
            return 0.0

        equity = float(proposed_stake)
        if self.wallets is not None:
            equity = float(self.wallets.get_total(self.config["stake_currency"]))
        if equity <= 0:
            return 0.0

        pair_budget = equity / len(active)
        open_on_pair = list(Trade.get_trades_proxy(pair=pair, is_open=True))
        used = sum(float(trade.stake_amount or 0.0) for trade in open_on_pair)
        remaining = max(0.0, pair_budget - used)
        if remaining <= 0:
            return 0.0

        if is_grid_tag(entry_tag):
            stake = min(pair_budget * GRID_PAIR_BUDGET_FRAC, GRID_MAX_STAKE)
        else:
            sma_open = [trade for trade in open_on_pair if not is_grid_tag(trade.enter_tag)]
            if sma_open:
                # Keep SMA campaign rungs on the same notional as the first lot.
                first = min(sma_open, key=lambda trade: trade.open_date or current_time)
                stake = float(first.stake_amount or 0.0)
            else:
                # No hard USDT cap — sleeve fraction only.
                stake = min(remaining, pair_budget * SMA_PAIR_BUDGET_FRAC)

        if min_stake is not None and stake > 0:
            stake = max(stake, float(min_stake))
        stake = float(min(stake, remaining, max_stake))
        return stake if stake > 0 else 0.0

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
        self._sync()
        child = self._grid if is_grid_tag(entry_tag) else self._sma
        return child.custom_entry_price(
            pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs
        )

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
        self._sync()
        if is_grid_tag(entry_tag or getattr(trade, "enter_tag", None)):
            return self._grid.adjust_entry_price(
                trade,
                order,
                pair,
                current_time,
                proposed_rate,
                current_order_rate,
                entry_tag,
                side,
                **kwargs,
            )
        return current_order_rate

    def ft_check_timed_out(self, trade: Trade, order: Order, current_time: datetime) -> bool:
        hit = grid_entry_timed_out(trade, order, current_time)
        if hit is not None:
            return hit
        return super().ft_check_timed_out(trade, order, current_time)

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
        self._sync()
        if pair not in self._active_pairs():
            return False
        if not self._pair_has_capacity(pair):
            return False
        if is_grid_tag(entry_tag):
            if self.config.get("hybrid_sma_only"):
                return False
            # Never open grid while SMA is live or about to enter.
            if self._sma_open(pair) or self._sma_signal(pair, current_time):
                return False
            ok = self._grid.confirm_trade_entry(
                pair,
                order_type,
                amount,
                rate,
                time_in_force,
                current_time,
                entry_tag,
                side,
                **kwargs,
            )
        else:
            # SMA entry waits until the grid has fully yielded.
            if self._grid_open(pair):
                logger.debug("SMA entry deferred until grid yields on %s", pair)
                return False
            ok = self._sma.confirm_trade_entry(
                pair,
                order_type,
                amount,
                rate,
                time_in_force,
                current_time,
                entry_tag,
                side,
                **kwargs,
            )
        return ok

    def confirm_trade_exit(
        self,
        pair: str,
        trade: Trade,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        exit_reason: str,
        current_time: datetime,
        **kwargs,
    ) -> bool:
        self._sync()
        ok = True
        child = self._grid if is_grid_tag(trade.enter_tag) else self._sma
        if hasattr(child, "confirm_trade_exit"):
            ok = bool(
                child.confirm_trade_exit(
                    pair,
                    trade,
                    order_type,
                    amount,
                    rate,
                    time_in_force,
                    exit_reason,
                    current_time,
                    **kwargs,
                )
            )
        if ok:
            self._publish_exit_intent(
                trade=trade,
                rate=rate,
                exit_reason=exit_reason,
                current_time=current_time,
            )
        return ok

    def order_filled(
        self, pair: str, trade: Trade, order: Order, current_time: datetime, **kwargs
    ) -> None:
        self._sync()
        if order.ft_order_side == trade.entry_side:
            self._publish_enter_for_trade(trade, order, current_time)
        if is_grid_tag(trade.enter_tag):
            self._grid.order_filled(pair, trade, order, current_time, **kwargs)
            return
        self._sma.order_filled(pair, trade, order, current_time, **kwargs)

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> str | bool | None:
        self._sync()
        if is_grid_tag(trade.enter_tag):
            if self._sma_signal(pair, current_time) or self._sma_open(pair):
                # Aggressive yield: fill at the candle path price the engine proposes.
                self._grid._exit_fill[trade.id] = float(current_rate)
                if self._intent is not None:
                    self._yield_batch_id = self._intent.yield_batch_id(pair, current_time)
                return YIELD_REASON
            return self._grid.custom_exit(
                pair, trade, current_time, current_rate, current_profit, **kwargs
            )
        return self._sma.custom_exit(
            pair, trade, current_time, current_rate, current_profit, **kwargs
        )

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
        self._sync()
        if exit_tag == YIELD_REASON:
            return proposed_rate
        if is_grid_tag(trade.enter_tag):
            return self._grid.custom_exit_price(
                pair,
                trade,
                current_time,
                proposed_rate,
                current_profit,
                exit_tag,
                **kwargs,
            )
        return self._sma.custom_exit_price(
            pair,
            trade,
            current_time,
            proposed_rate,
            current_profit,
            exit_tag,
            **kwargs,
        )

    def _slots_per_pair(self) -> int:
        max_open = int(self.config.get("max_open_trades") or 12)
        if max_open <= 0:
            max_open = 12
        n = max(1, len(self._active_pairs()))
        return max(1, max_open // n)

    def _pair_has_capacity(self, pair: str) -> bool:
        active = self._active_pairs()
        if pair not in active:
            return False
        open_on_pair = list(Trade.get_trades_proxy(pair=pair, is_open=True))
        if len(open_on_pair) >= self._slots_per_pair():
            return False
        equity = 0.0
        if self.wallets is not None:
            equity = float(self.wallets.get_total(self.config["stake_currency"]))
        if equity <= 0:
            return True
        pair_budget = equity / len(active)
        used = sum(float(trade.stake_amount or 0.0) for trade in open_on_pair)
        return used < pair_budget * 0.98

    def _pending_key(self, pair: str, entry_tag: str | None, side: str, rate: float) -> str:
        return f"{pair}|{entry_tag or ''}|{side}|{rate:.8f}"

    def _leader_equity(self) -> float:
        if self.wallets is not None:
            try:
                return float(self.wallets.get_total(self.config["stake_currency"]))
            except Exception:
                return 0.0
        return 0.0

    def _stake_from_amount(self, amount: float, rate: float, leverage: float) -> float:
        lev = max(float(leverage or 1.0), 1.0)
        return float(amount) * float(rate) / lev

    def _publish_enter_for_trade(
        self, trade: Trade, order: Order | None, current_time: datetime
    ) -> None:
        """Publish enter once per leader entry order (resting limit or fill)."""
        if self._intent is None or trade.id is None:
            return
        trade_id = int(trade.id)
        order_id = str(order.order_id) if order is not None and order.order_id else None
        # Prefer order_id identity: trade ids can be reused after unfilled deletes.
        if order_id and any(
            str(m.get("leader_order_id") or "") == order_id
            for m in self._watched_entry_orders.values()
        ):
            return
        if not order_id and trade_id in self._intent_by_trade:
            return
        side = "short" if trade.is_short else "long"
        rate = float(
            (order.safe_price if order is not None else 0.0)
            or trade.open_rate
            or 0.0
        )
        if rate <= 0:
            return
        amount = float(
            (order.safe_amount if order is not None else 0.0)
            or trade.amount
            or trade.amount_requested
            or 0.0
        )
        leverage = float(trade.leverage or 0.0) or (
            GRID_LEVERAGE if is_grid_tag(trade.enter_tag) else SMA_LEVERAGE
        )
        stake = float(trade.stake_amount or 0.0)
        if stake <= 0 and amount > 0:
            stake = self._stake_from_amount(amount, rate, leverage)
        equity = self._leader_equity()
        n_pairs = max(1, len(self._active_pairs()))
        frac = (
            compute_stake_frac(stake, equity=equity, n_pairs=n_pairs)
            if compute_stake_frac is not None
            else None
        )
        intent_id = self._intent.publish_enter(
            pair=trade.pair,
            side=side,
            tag=trade.enter_tag,
            leverage=float(leverage),
            price=float(rate),
            stake_usdt=stake,
            stake_frac=frac,
            leader_trade_id=trade_id,
            leader_order_id=order_id,
            current_time=current_time,
            meta={"amount": amount, "source": "leader_entry"},
        )
        if intent_id:
            self._intent_by_trade[trade_id] = intent_id
            key = self._pending_key(trade.pair, trade.enter_tag, side, float(rate))
            self._watched_entry_orders[key] = {
                "intent_id": intent_id,
                "pair": trade.pair,
                "side": side,
                "tag": trade.enter_tag,
                "rate": float(rate),
                "seen_open": True,
                "leader_trade_id": trade_id,
                "leader_order_id": order_id,
            }

    def _publish_open_entry_intents(self, current_time: datetime) -> None:
        if self._intent is None:
            return
        try:
            open_trades = list(Trade.get_trades_proxy(is_open=True))
        except Exception:
            return
        for trade in open_trades:
            open_entry = None
            for order in getattr(trade, "orders", []) or []:
                if getattr(order, "ft_is_open", False) and order.ft_order_side == trade.entry_side:
                    open_entry = order
                    break
            # Publish resting entry, or already-filled open trades not yet mirrored.
            self._publish_enter_for_trade(trade, open_entry, current_time)

    def _publish_exit_intent(
        self,
        *,
        trade: Trade,
        rate: float,
        exit_reason: str,
        current_time: datetime,
    ) -> None:
        if self._intent is None:
            return
        side = "short" if trade.is_short else "long"
        batch_id = None
        if exit_reason == YIELD_REASON:
            batch_id = self._yield_batch_id or self._intent.yield_batch_id(
                trade.pair, current_time
            )
        self._intent.publish_exit(
            pair=trade.pair,
            side=side,
            tag=trade.enter_tag,
            leader_trade_id=int(trade.id) if trade.id is not None else None,
            price=float(rate) if rate else None,
            exit_reason=exit_reason,
            batch_id=batch_id,
            leverage=float(trade.leverage or 0.0) or None,
            stake_usdt=float(trade.stake_amount or 0.0) or None,
            current_time=current_time,
            meta={"source": "confirm_trade_exit"},
        )

    def _trade_entry_filled(self, trade_id: int | None) -> bool:
        """True if leader trade already has a filled entry (not just a cancelled retry)."""
        if trade_id is None:
            return False
        tid = int(trade_id)
        try:
            trades = [
                t
                for t in list(Trade.get_trades_proxy(is_open=True))
                + list(Trade.get_trades_proxy(is_open=False))
                if t.id is not None and int(t.id) == tid
            ]
        except Exception:
            return False
        for trade in trades:
            if float(getattr(trade, "amount", 0) or 0) > 0:
                return True
            for order in getattr(trade, "orders", []) or []:
                if order.ft_order_side != trade.entry_side:
                    continue
                filled = float(
                    getattr(order, "filled", None)
                    or getattr(order, "safe_filled", None)
                    or 0.0
                )
                if filled > 0:
                    return True
        return False

    def _publish_cancelled_entries(self, current_time: datetime) -> None:
        """Detect entry orders cancelled before fill and emit cancel intents.

        Important: after entry_cancel, freqtrade often keeps the Trade open and
        retries a new entry. The watched order key disappears while trade_id is
        still open — that must publish cancel, not be treated as a fill.
        """
        if self._intent is None or not self._watched_entry_orders:
            return
        open_keys: set[str] = set()
        try:
            open_trades = list(Trade.get_trades_proxy(is_open=True))
        except Exception:
            return
        for trade in open_trades:
            side = "short" if trade.is_short else "long"
            for order in getattr(trade, "orders", []) or []:
                if not getattr(order, "ft_is_open", False):
                    continue
                if order.ft_order_side != trade.entry_side:
                    continue
                rate = float(order.safe_price or order.ft_price or 0.0)
                key = self._pending_key(trade.pair, trade.enter_tag, side, rate)
                open_keys.add(key)
                if key in self._watched_entry_orders:
                    self._watched_entry_orders[key]["seen_open"] = True
                    self._watched_entry_orders[key]["leader_trade_id"] = trade.id
                    self._watched_entry_orders[key]["leader_order_id"] = order.order_id

        gone = []
        for key, meta in list(self._watched_entry_orders.items()):
            if not (meta.get("seen_open") and key not in open_keys):
                continue
            tid = meta.get("leader_trade_id")
            if self._trade_entry_filled(tid if tid is None else int(tid)):
                # Real fill — stop watching; no cancel intent.
                self._watched_entry_orders.pop(key, None)
                continue
            gone.append(key)
        for key in gone:
            meta = self._watched_entry_orders.pop(key, None)
            if not meta:
                continue
            tid = meta.get("leader_trade_id")
            if tid is not None:
                # Allow a later retry on the same trade_id to publish a new enter.
                self._intent_by_trade.pop(int(tid), None)
            self._intent.publish_cancel(
                pair=meta["pair"],
                side=meta["side"],
                tag=meta.get("tag"),
                leader_trade_id=meta.get("leader_trade_id"),
                leader_order_id=str(meta.get("leader_order_id") or "") or None,
                reason="unfilled_cancel",
                current_time=current_time,
                meta={"source": "unfilled_cancel", "pending_key": key},
            )

    def _sma_open(self, pair: str) -> bool:
        return any(
            not is_grid_tag(trade.enter_tag)
            for trade in Trade.get_trades_proxy(pair=pair, is_open=True)
        )

    def _grid_open(self, pair: str) -> bool:
        return any(
            is_grid_tag(trade.enter_tag)
            for trade in Trade.get_trades_proxy(pair=pair, is_open=True)
        )

    def _sma_signal(self, pair: str, current_time: datetime) -> bool:
        candle = self._candle(pair, current_time)
        if candle is None:
            return False
        long_on = self._flag(candle, "sma_enter_long")
        short_on = self._flag(candle, "sma_enter_short")
        return long_on or short_on

    @staticmethod
    def _flag(candle: pd.Series, column: str) -> bool:
        if column not in candle.index:
            return False
        try:
            return int(candle[column]) == 1
        except (TypeError, ValueError):
            return False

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
