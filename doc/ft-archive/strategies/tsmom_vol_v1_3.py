"""多周期时序动量：4 小时进场和止损，日线止盈。

震荡段不下单。4 小时效率比（16 根净变动 / 路径长度）低于 0.25 视为来回震荡。
4 小时与日线分数（各看 2/4/8/16 根）必须同号，而且绝对值都不低于 0.5。
这两条要连续成立 3 根 4 小时 K 线（12 小时）才进场，单根来回晃不算。

- 进场用这根 4 小时收盘之后的下一根开盘价；
- 止损在成交价外侧 2×4 小时 ATR(14)；
- 止盈在成交价外侧 1.5×日线 ATR(14)；
- 分数或效率比不再满足时离场。

只做 BTC、ETH。仓位仍按 EWMA 波动率目标。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, informative, stoploss_from_absolute


LOOKBACKS = (2, 4, 8, 16)
EMA_TREND = 32  # 4h × 32 ≈ 5d
ATR_PERIOD = 14
BAND_K = 1.5  # take-profit distance, in daily ATR
STOP_ATR = 2.0  # stop distance from the fill, in 4h ATR
SCORE_MIN = 0.5  # at least three of the four lookbacks must agree
ER_PERIOD = 16
ER_MIN = 0.25  # below this, the 4h path is oscillation
CONFIRM_BARS = 3  # 4h bars the filter must hold before entry
LOSS_STREAK = 3
LOSS_PAUSE_DAYS = 14
EWMA_LAMBDA = 0.94
SIGMA_TARGET = 0.12
LEVERAGE_CAP = 2.0
SIGMA_FLOOR = 0.02
DD_HALF = 0.08
DD_HALT = 0.15
DD_RESUME = 0.04
BAR_MINUTES = 240
BARS_PER_YEAR = 365.0 * 6.0  # 4h bars
MANAGED_PAIRS = (
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
)


def _ema(close: np.ndarray, length: int) -> np.ndarray:
    out = np.full(len(close), np.nan)
    if len(close) < length:
        return out
    alpha = 2.0 / (length + 1.0)
    out[length - 1] = np.mean(close[:length])
    for i in range(length, len(close)):
        out[i] = alpha * close[i] + (1.0 - alpha) * out[i - 1]
    return out


def _atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, length: int) -> np.ndarray:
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


def _tsmom_signs(close: np.ndarray, lookbacks: tuple[int, ...] = LOOKBACKS) -> list[np.ndarray]:
    n = len(close)
    signs = []
    for lb in lookbacks:
        s = np.full(n, np.nan)
        if n > lb:
            past = close[:-lb]
            now = close[lb:]
            with np.errstate(divide="ignore", invalid="ignore"):
                ret = now / np.maximum(past, 1e-12) - 1.0
            s[lb:] = np.sign(ret)
            s[lb:][ret == 0.0] = 0.0
        signs.append(s)
    return signs


def _tsmom_score(close: np.ndarray, lookbacks: tuple[int, ...] = LOOKBACKS) -> np.ndarray:
    signs = _tsmom_signs(close, lookbacks)
    stacked = np.vstack(signs)
    if not np.isfinite(stacked).any():
        return np.full(stacked.shape[1], np.nan)
    with np.errstate(all="ignore"):
        return np.nanmean(stacked, axis=0)


def _ewma_vol_ann(close: np.ndarray, bars_per_year: float, lam: float = EWMA_LAMBDA) -> np.ndarray:
    n = len(close)
    out = np.full(n, np.nan)
    if n < 2:
        return out
    rets = np.empty(n)
    rets[0] = 0.0
    rets[1:] = np.diff(close) / np.maximum(close[:-1], 1e-12)
    var = rets[1] * rets[1]
    out[1] = np.sqrt(max(var, 0.0) * bars_per_year)
    alpha = 1.0 - lam
    for i in range(2, n):
        r2 = rets[i] * rets[i]
        var = lam * var + alpha * r2
        out[i] = np.sqrt(max(var, 0.0) * bars_per_year)
    return out


def _efficiency(close: np.ndarray, length: int) -> np.ndarray:
    """Kaufman efficiency: net move over the path length. Near 0 is a range."""
    out = np.full(len(close), np.nan)
    if len(close) <= length:
        return out
    diff = np.abs(np.diff(close, prepend=close[0]))
    csum = np.cumsum(diff)
    path = csum[length:] - csum[:-length]
    net = np.abs(close[length:] - close[:-length])
    with np.errstate(divide="ignore", invalid="ignore"):
        out[length:] = net / np.maximum(path, 1e-12)
    return out


def _exit_prices(rate: float, atr: float, daily_atr: float, is_short: bool) -> tuple[float, float]:
    """Stop from the fill in 4h ATR, target from the fill in daily ATR."""
    if is_short:
        return rate + STOP_ATR * atr, rate - BAND_K * daily_atr
    return rate - STOP_ATR * atr, rate + BAND_K * daily_atr


class tsmom_vol_v1_3(IStrategy):
    INTERFACE_VERSION = 3

    can_short: bool = True
    timeframe = "4h"
    startup_candle_count: int = 30 * 6  # 30d of 4h, so daily ATR(14) and ER(16) are warmed up

    minimal_roi = {"0": 100.0}
    stoploss = -0.99
    trailing_stop = False
    use_custom_stoploss = True
    use_custom_roi = True
    use_exit_signal = True
    process_only_new_candles = True
    position_adjustment_enable = False

    order_types = {
        "entry": "market",
        "exit": "limit",
        "stoploss": "market",
        "stoploss_on_exchange": False,
    }

    plot_config = {
        "main_plot": {
            "ema_trend": {"color": "white"},
        },
        "subplots": {
            "score": {
                "score": {"color": "green"},
                "score_1d": {"color": "white"},
                "er": {"color": "yellow"},
            },
        },
    }

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._entry_band: dict = {}
        self._peak_equity: float | None = None
        self._lev_scale: float = 1.0
        self._halted: bool = False
        self.sigma_target = float(config.get("tsmom_sigma_target", SIGMA_TARGET))

    def _tf_score(self, dataframe: DataFrame) -> DataFrame:
        close = dataframe["close"].to_numpy(dtype=float)
        dataframe["score"] = _tsmom_score(close, LOOKBACKS)
        return dataframe

    @informative("1d")
    def populate_indicators_1d(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe = self._tf_score(dataframe)
        close = dataframe["close"].to_numpy(dtype=float)
        high = dataframe["high"].to_numpy(dtype=float)
        low = dataframe["low"].to_numpy(dtype=float)
        dataframe["atr"] = _atr(high, low, close, ATR_PERIOD)
        return dataframe

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        if self.wallets is None:
            return
        equity = float(self.wallets.get_total(self.config["stake_currency"]))
        if equity <= 0:
            return
        if self._peak_equity is None or equity > self._peak_equity:
            self._peak_equity = equity
        dd = 1.0 - equity / self._peak_equity if self._peak_equity > 0 else 0.0

        if dd >= DD_HALT:
            self._halted = True
            self._lev_scale = 0.0
            until = current_time + timedelta(hours=24)
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            for pair in self._whitelist():
                self.lock_pair(pair, until, reason="dd_halt")
        elif dd >= DD_HALF:
            self._lev_scale = 0.5
        elif dd <= DD_RESUME:
            self._lev_scale = 1.0
            if self._halted:
                self._halted = False
                self.unlock_reason("dd_halt")

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        close = dataframe["close"].to_numpy(dtype=float)
        high = dataframe["high"].to_numpy(dtype=float)
        low = dataframe["low"].to_numpy(dtype=float)
        dataframe["score"] = _tsmom_score(close, LOOKBACKS)
        dataframe["er"] = _efficiency(close, ER_PERIOD)
        dataframe["atr"] = _atr(high, low, close, ATR_PERIOD)
        dataframe["ema_trend"] = _ema(close, EMA_TREND)
        dataframe["sigma_ann"] = _ewma_vol_ann(close, BARS_PER_YEAR, EWMA_LAMBDA)
        dataframe["inv_vol"] = 1.0 / np.maximum(
            dataframe["sigma_ann"].to_numpy(dtype=float), SIGMA_FLOOR
        )
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        priced = dataframe["atr"].gt(0) & dataframe["ema_trend"].notna() & dataframe["sigma_ann"].gt(0)
        daily_ok = dataframe["atr_1d"].gt(0)
        trending = dataframe["er"].ge(ER_MIN)
        trend_up = priced & daily_ok & trending & dataframe["score"].ge(SCORE_MIN) & dataframe["score_1d"].ge(SCORE_MIN)
        trend_dn = priced & daily_ok & trending & dataframe["score"].le(-SCORE_MIN) & dataframe["score_1d"].le(-SCORE_MIN)
        # One entry when the filter first completes CONFIRM_BARS, so a single chop bar does not trade.
        held_up = trend_up
        held_dn = trend_dn
        for _ in range(1, CONFIRM_BARS):
            held_up = held_up & trend_up.shift(_)
            held_dn = held_dn & trend_dn.shift(_)
        long_sig = held_up & ~trend_up.shift(CONFIRM_BARS).fillna(False)
        short_sig = held_dn & ~trend_dn.shift(CONFIRM_BARS).fillna(False)
        dataframe.loc[long_sig, "enter_long"] = 1
        dataframe.loc[short_sig, "enter_short"] = 1
        dataframe.loc[long_sig, "enter_tag"] = "trend_long"
        dataframe.loc[short_sig, "enter_tag"] = "trend_short"
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        known = dataframe["score"].notna() & dataframe["score_1d"].notna() & dataframe["er"].notna()
        trending = dataframe["er"].ge(ER_MIN)
        trend_up = trending & dataframe["score"].ge(SCORE_MIN) & dataframe["score_1d"].ge(SCORE_MIN)
        trend_dn = trending & dataframe["score"].le(-SCORE_MIN) & dataframe["score_1d"].le(-SCORE_MIN)
        dataframe.loc[known & ~trend_up, "exit_long"] = 1
        dataframe.loc[known & ~trend_dn, "exit_short"] = 1
        dataframe.loc[known & ~trend_up, "exit_tag"] = "trend_flip"
        dataframe.loc[known & ~trend_dn, "exit_tag"] = "trend_flip"
        return dataframe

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
        return proposed_rate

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
        if self._halted or self._lev_scale <= 0:
            return 1.0
        sigma = self._row_value(pair, current_time, "sigma_ann")
        if sigma is None or sigma <= 0:
            return 1.0
        raw = self.sigma_target / max(sigma, SIGMA_FLOOR)
        lev = min(raw, LEVERAGE_CAP) * self._lev_scale
        lev = max(1.0, min(lev, float(max_leverage), LEVERAGE_CAP))
        return float(lev)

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
        if self._halted or self._lev_scale <= 0:
            return 0.0
        sigma = self._row_value(pair, current_time, "sigma_ann")
        if sigma is None or sigma <= 0 or leverage <= 0:
            return 0.0

        equity = proposed_stake
        if self.wallets is not None:
            equity = float(self.wallets.get_total(self.config["stake_currency"]))

        inv = 1.0 / max(sigma, SIGMA_FLOOR)
        inv_sum = self._inv_vol_sum(current_time, pair, inv)
        weight = inv / inv_sum if inv_sum > 0 else 1.0 / max(len(self._whitelist()), 1)

        notional_mult = (
            min(self.sigma_target / max(sigma, SIGMA_FLOOR), LEVERAGE_CAP) * self._lev_scale
        )
        notional = equity * weight * notional_mult
        stake = notional / max(float(leverage), 1.0)

        if min_stake is not None and stake < float(min_stake):
            return 0.0
        return float(min(max(stake, 0.0), max_stake))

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
        if self._halted:
            return False
        if self._loss_streak_blocked(pair, current_time):
            return False
        atr = self._row_value(pair, current_time, "atr")
        ema = self._row_value(pair, current_time, "ema_trend")
        daily_atr = self._row_value(pair, current_time, "atr_1d")
        score = self._row_value(pair, current_time, "score")
        score_1d = self._row_value(pair, current_time, "score_1d")
        er = self._row_value(pair, current_time, "er")
        if (
            atr is None
            or ema is None
            or daily_atr is None
            or atr <= 0
            or daily_atr <= 0
            or score is None
            or score_1d is None
            or er is None
            or er < ER_MIN
        ):
            return False
        _stop, tp = _exit_prices(rate, atr, daily_atr, side == "short")
        if side == "long":
            if score < SCORE_MIN or score_1d < SCORE_MIN or tp <= rate:
                return False
        else:
            if score > -SCORE_MIN or score_1d > -SCORE_MIN or tp >= rate:
                return False
        return True

    def custom_stoploss(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        after_fill: bool,
        **kwargs,
    ) -> float | None:
        band = self._stored_band(trade, pair, current_time)
        if band is None or trade.open_rate <= 0:
            return self.stoploss
        atr, daily_atr = band
        stop_rate, _tp = _exit_prices(trade.open_rate, atr, daily_atr, trade.is_short)
        return stoploss_from_absolute(
            stop_rate,
            current_rate,
            is_short=trade.is_short,
            leverage=trade.leverage or 1.0,
        )

    def custom_roi(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        trade_duration: int,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float | None:
        band = self._stored_band(trade, pair, current_time)
        if band is None or trade.open_rate <= 0 or not trade.amount:
            return None
        atr, daily_atr = band
        _stop, tp = _exit_prices(trade.open_rate, atr, daily_atr, trade.is_short)
        try:
            roi = float(trade.calc_profit_ratio(tp))
        except Exception:
            return None
        if not np.isfinite(roi) or roi <= 0:
            return None
        return roi

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> str | bool | None:
        if self._halted:
            return "dd_halt"
        return None

    def _loss_streak_blocked(self, pair: str, current_time: datetime) -> bool:
        """Block new entries if the last LOSS_STREAK closed trades on this pair lost."""
        try:
            closed = Trade.get_trades_proxy(pair=pair, is_open=False)
        except Exception:
            return False
        if not closed or len(closed) < LOSS_STREAK:
            return False
        recent = sorted(
            closed,
            key=lambda t: t.close_date or t.open_date or current_time,
        )[-LOSS_STREAK:]
        if not all(float(t.close_profit or 0.0) <= 0.0 for t in recent):
            return False
        last_close = recent[-1].close_date
        if last_close is None:
            return True
        if last_close.tzinfo is None:
            last_close = last_close.replace(tzinfo=timezone.utc)
        now = current_time if current_time.tzinfo else current_time.replace(tzinfo=timezone.utc)
        return (now - last_close) < timedelta(days=LOSS_PAUSE_DAYS)

    def _whitelist(self) -> list[str]:
        wl = self.config.get("exchange", {}).get("pair_whitelist") or list(MANAGED_PAIRS)
        return list(wl)

    def _inv_vol_sum(self, current_time: datetime, pair: str, pair_inv: float) -> float:
        total = 0.0
        for p in self._whitelist():
            if p == pair:
                total += pair_inv
                continue
            inv = self._row_value(p, current_time, "inv_vol")
            if inv is not None and inv > 0:
                total += inv
        return total if total > 0 else pair_inv

    def _stored_band(self, trade: Trade, pair: str, current_time: datetime) -> tuple[float, float] | None:
        key = trade.id if trade.id is not None else (pair, trade.open_date)
        stored = self._entry_band.get(key)
        if stored is not None:
            return stored
        atr = self._row_value(pair, current_time, "atr")
        daily_atr = self._row_value(pair, current_time, "atr_1d")
        if atr is None or daily_atr is None or atr <= 0 or daily_atr <= 0:
            return None
        self._entry_band[key] = (atr, daily_atr)
        return atr, daily_atr

    def _row_value(self, pair: str, current_time: datetime, column: str) -> float | None:
        if self.dp is None:
            return None
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is None or dataframe.empty or column not in dataframe.columns:
            return None
        stamp = current_time
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        dates = pd.to_datetime(dataframe["date"], utc=True)
        closed = dataframe.loc[dates + pd.Timedelta(minutes=BAR_MINUTES) <= stamp]
        if closed.empty:
            return None
        value = float(closed.iloc[-1][column])
        if not np.isfinite(value):
            return None
        return value
