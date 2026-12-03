"""海龟仓位版时序动量 v1.0（信号、过滤、初始单位都沿用 tsmom_vol_v1_3）。

跟 v1.3 的差别在杠杆和加仓：
- 第一单位的名义敞口 = v1.3。不加仓时，价格风险与 v1.3 相同。
- 顺势加仓，间距 0.5N（N = 入场时冻结的日频 ATR）。最多再加 2 档，一共 3 个等额单位。
- 每加一档，名义敞口再加一份 v1.3，有效杠杆按 1、2、3 上去。
- 交易所杠杆在开仓时定为满仓单位数（默认 3）。freqtrade 不能在持仓后改杠杆，
  所以开仓就锁住满仓金字塔所需的杠杆；三档加满的保证金约等于 v1.3 的一笔保证金。
- 杠杆不超过清算安全值：满仓打到「最近成交外侧 2N」时，止损仍在清算价前面。
- 止损挂在最近一次成交价外侧 2N，整仓一起上移，只收紧。
- 钱包买不起整笔计划仓位就跳过。回撤把 v1.3 的仓位系数打到 1 以下时，不再开新单位。

加仓要等一根已经走完的 4h 收盘站上（或跌破）下一档，K 线顺着持仓收，
分数仍达到入场门槛且 90d/180d 同向，价格没离开 EMA200 过远也没跌回均线另一侧，
波动率没膨胀到入场的 1.6 倍以上，下一根开盘还在这一档附近。
跳空离开这一档就放弃，等更远的下一档，不追。

RESULTS（$500，费率 0.00025，2022-01-01→2026-10-04，与同日重跑的 v1.3 对比）：
- 全样本：57 笔，胜率 35.1%，PF 3.44，+91.1%（456 USDT），DD 8.06%，Sharpe 0.14
  杠杆 3.0 的 55 笔、1.5 的 2 笔（回撤减半时开的仓）。v1.3：54 笔，+47.2%，PF 3.87，DD 4.44%
- 25 笔加过仓（19 笔加到第 3 单位）。加仓单 +451 USDT，未加仓 +5 USDT。
  单笔收益率按保证金计，所以同样的价格波动大约显示成 3 倍；账户收益看钱包。
- IS 2022–2024：37 笔，+75.1%，PF 3.93，DD 6.83%（v1.3 +33.1%，PF 3.51，DD 4.44%）
- OOS 2025→：22 笔，+6.9%，PF 1.52，DD 6.90%（v1.3 +9.1%，PF 2.91，DD 3.35%）
- 2023：18 笔，−4.9%，PF 0.64，DD 8.28%（v1.3 −0.7%，PF 0.93，DD 6.70%）
- 2024：15 笔，+20.6%，PF 2.95，DD 7.64%（v1.3 +13.8%，PF 3.50，DD 3.53%）
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from freqtrade.persistence import Trade
from freqtrade.strategy import stoploss_from_absolute

from tsmom_vol_v1_3 import (
    BAR_HOURS,
    MAX_EXTEND,
    STOP_ATR,
    tsmom_vol_v1_3,
)


ADD_STEP_ATR = 0.5
MAX_ADDS = 2
TURTLE_LEVERAGE = 3.0  # one turn per unit; locked at entry
CHASE_ATR = 0.40
DIP_ATR = 0.15
SIGMA_ADD_MAX = 1.60
MEAN_BREAK_ATR = 0.25
MAINT_MARGIN = 0.01
LIQ_CUSHION_ATR = 0.50
RECLAIM_WICK = 0.55
PLAN_KEY = "turtle_plan"


def stop_distances(
    n_units: int,
    step: float = ADD_STEP_ATR,
    stop: float = STOP_ATR,
) -> list[float]:
    """ATR distance from each unit's entry to the stop anchored on the latest unit."""
    last = n_units - 1
    return [stop - (last - i) * step for i in range(n_units)]


def book_risk(
    notionals: list[float],
    exposure: float,
    step: float = ADD_STEP_ATR,
    stop: float = STOP_ATR,
) -> float:
    """Worst-case loss at the tightened stop, in multiples of the first unit's 2N risk."""
    if exposure <= 0 or not notionals:
        return 0.0
    dists = stop_distances(len(notionals), step, stop)
    return sum((n / exposure) * d / stop for n, d in zip(notionals, dists))


def unit_notionals(exposure: float, max_adds: int = MAX_ADDS) -> list[float]:
    """Equal units. Each add is another full v1.3 notional, so exposure levers up."""
    if exposure <= 0 or max_adds < 0:
        return []
    return [float(exposure)] * (max_adds + 1)


def liquidation_distance(leverage: float, mmr: float = MAINT_MARGIN) -> float:
    """Isolated liquidation distance as a fraction of price. mmr is conservative."""
    lev = max(float(leverage), 1.0)
    return (1.0 / lev - mmr) / (1.0 - mmr)


def max_safe_leverage(
    price: float,
    atr: float,
    n_units: int = MAX_ADDS + 1,
    mmr: float = MAINT_MARGIN,
) -> float:
    """Highest leverage whose liquidation still sits beyond the full-pyramid stop."""
    if price <= 0 or atr <= 0 or n_units <= 0:
        return 1.0
    last = (n_units - 1) * ADD_STEP_ATR
    average = last / 2.0
    room = (average - (last - STOP_ATR) + LIQ_CUSHION_ATR) * atr / price
    if room <= 0:
        return TURTLE_LEVERAGE
    denom = mmr + room * (1.0 - mmr)
    if denom <= 0:
        return TURTLE_LEVERAGE
    if denom >= 1.0:
        return 1.0
    return 1.0 / denom


def _check_units() -> None:
    units = unit_notionals(1000.0, 2)
    assert units == [1000.0, 1000.0, 1000.0]
    assert abs(book_risk(units, 1000.0) - 2.25) < 1e-9
    # 3% daily ATR: 3x is inside the liquidation cap.
    assert max_safe_leverage(100.0, 3.0) > TURTLE_LEVERAGE
    # 20% daily ATR: the stop is wide, so leverage has to come down.
    assert 1.0 < max_safe_leverage(100.0, 20.0) < TURTLE_LEVERAGE


_check_units()


def _as_utc(stamp: datetime) -> datetime:
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _parse_time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return _as_utc(stamp)


def _finite(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not np.isfinite(number):
        return None
    return number


def _level(last_entry: float, atr: float, step: int, is_short: bool) -> float:
    delta = step * ADD_STEP_ATR * atr
    if is_short:
        return last_entry - delta
    return last_entry + delta


class tsmom_vol_turtle_v1_0(tsmom_vol_v1_3):
    position_adjustment_enable = True
    max_entry_position_adjustment = MAX_ADDS

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.turtle_leverage = float(config.get("turtle_leverage", TURTLE_LEVERAGE))
        self._armed: dict[str, dict] = {}
        self._plans: dict[int, dict] = {}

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
        atr = self._row_value(pair, current_time, "atr_1d") or 0.0
        safe = max_safe_leverage(float(current_rate), float(atr))
        lev = min(float(max_leverage), self.turtle_leverage, safe)
        if self._lev_scale < 1.0:
            lev *= self._lev_scale
        # Stay inside the liquidation cap; round() can step over it.
        lev = int(max(lev, 1.0) * 100) / 100.0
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
        parent_lev = super().leverage(
            pair,
            current_time,
            current_rate,
            1.0,
            max(self.turtle_leverage, 1.0),
            entry_tag,
            side,
        )
        core = super().custom_stake_amount(
            pair,
            current_time,
            current_rate,
            proposed_stake,
            min_stake,
            max_stake,
            parent_lev,
            entry_tag,
            side,
            **kwargs,
        )
        self._armed.pop(pair, None)
        if core <= 0 or leverage <= 0:
            return 0.0
        parent_lev = max(float(parent_lev), 1.0)
        lev = max(float(leverage), 1.0)
        exposure = float(core) * parent_lev
        stake = exposure / lev
        if stake > float(max_stake):
            stake = float(max_stake)
            exposure = stake * lev
        units = unit_notionals(exposure, MAX_ADDS)
        atr = self._row_value(pair, current_time, "atr_1d") or 0.0
        sigma = self._row_value(pair, current_time, "sigma_ann") or 0.0
        self._armed[pair] = {
            "notionals": units,
            "stakes": [n / lev for n in units],
            "leverage": lev,
            "atr": float(atr),
            "sigma": float(sigma),
        }
        return float(stake)

    def order_filled(self, pair: str, trade: Trade, order, current_time: datetime, **kwargs) -> None:
        if order.ft_order_side != trade.entry_side:
            return
        if trade.nr_of_successful_entries <= 1:
            self._snapshot(trade, order, current_time)
            return
        self._note_add(trade, order, current_time)

    def adjust_trade_position(
        self,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        min_stake: float | None,
        max_stake: float,
        current_entry_rate: float,
        current_exit_rate: float,
        current_entry_profit: float,
        current_exit_profit: float,
        **kwargs,
    ) -> float | tuple[float | None, str | None] | None:
        if trade.has_open_orders or self._halted or self._lev_scale < 1.0:
            return None
        plan = self._trade_plan(trade)
        if not plan:
            return None
        layer = int(trade.nr_of_successful_entries)
        stakes = plan.get("stakes") or []
        if layer <= 0 or layer >= len(stakes):
            return None
        if not self._add_ok(trade, plan, current_time, float(current_rate)):
            return None
        stake = float(stakes[layer])
        if stake <= 0 or stake > float(max_stake):
            return None
        return stake, f"turtle_add{layer}"

    def adjust_order_price(
        self,
        trade: Trade,
        order,
        pair: str,
        current_time: datetime,
        proposed_rate: float,
        current_order_rate: float,
        entry_tag: str | None,
        side: str,
        is_entry: bool,
        **kwargs,
    ) -> float | None:
        if is_entry and (entry_tag or "").startswith("turtle_"):
            return None
        return current_order_rate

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
        plan = self._trade_plan(trade)
        atr = float(plan["atr"]) if plan else 0.0
        last = float(plan["last_entry"]) if plan else 0.0
        if plan is None or atr <= 0 or last <= 0 or current_rate <= 0:
            return super().custom_stoploss(
                pair,
                trade,
                current_time,
                current_rate,
                current_profit,
                after_fill,
                **kwargs,
            )
        if trade.is_short:
            stop_rate = last + STOP_ATR * atr
        else:
            stop_rate = last - STOP_ATR * atr
        return stoploss_from_absolute(
            stop_rate,
            current_rate,
            is_short=trade.is_short,
            leverage=trade.leverage or 1.0,
        )

    def _snapshot(self, trade: Trade, order, current_time: datetime) -> None:
        armed = self._armed.pop(trade.pair, None)
        price = float(order.safe_price or trade.open_rate)
        lev = max(float(trade.leverage or 1.0), 1.0)
        if not armed:
            exposure = float(trade.stake_amount) * lev
            units = unit_notionals(exposure, MAX_ADDS)
            armed = {
                "notionals": units,
                "stakes": [n / lev for n in units],
                "leverage": lev,
                "atr": 0.0,
                "sigma": 0.0,
            }
        actual = float(trade.stake_amount)
        planned = float(armed["stakes"][0]) if armed["stakes"] else 0.0
        if planned > 0 and 0 < actual < planned * 0.98:
            scale = actual / planned
            armed["stakes"] = [s * scale for s in armed["stakes"]]
            armed["notionals"] = [n * scale for n in armed["notionals"]]
        atr = self._row_value(trade.pair, current_time, "atr_1d")
        sigma = self._row_value(trade.pair, current_time, "sigma_ann")
        if atr:
            armed["atr"] = float(atr)
        if sigma:
            armed["sigma"] = float(sigma)
        armed["leverage"] = lev
        armed["initial_rate"] = price
        armed["last_entry"] = price
        armed["fills"] = [price]
        armed["steps_due"] = 1
        armed["latched"] = None
        armed["last_entry_time"] = _as_utc(trade.open_date or current_time).isoformat()
        self._save_plan(trade, armed)

    def _note_add(self, trade: Trade, order, current_time: datetime) -> None:
        plan = self._trade_plan(trade)
        if not plan:
            return
        price = float(order.safe_price or trade.open_rate)
        plan["last_entry"] = price
        fills = list(plan.get("fills") or [])
        fills.append(price)
        plan["fills"] = fills
        plan["steps_due"] = 1
        plan["latched"] = None
        plan["last_entry_time"] = _as_utc(current_time).isoformat()
        self._save_plan(trade, plan)

    def _add_ok(
        self,
        trade: Trade,
        plan: dict,
        current_time: datetime,
        rate: float,
    ) -> bool:
        atr = float(plan.get("atr") or 0.0)
        last = float(plan.get("last_entry") or 0.0)
        if atr <= 0 or last <= 0 or rate <= 0:
            return False
        row = self._closed_row(trade.pair, current_time)
        if row is None or not plan.get("last_entry_time"):
            return False
        if not _after_entry(row, _parse_time(plan["last_entry_time"])):
            return False
        close = _finite(row.get("close"))
        if close is None:
            return False
        if not self._thesis(row, trade.is_short):
            return False
        if not _location_ok(row, atr, trade.is_short):
            return False
        if not _sigma_ok(row, float(plan.get("sigma") or 0.0)):
            return False
        if not _bar_holds(row, trade.is_short):
            return False
        candle_key = str(row.get("date"))
        allow_advance = plan.get("latched") != candle_key
        advanced = False
        for _ in range(MAX_ADDS):
            step = int(plan.get("steps_due") or 1)
            if step > MAX_ADDS:
                break
            level = _level(last, atr, step, trade.is_short)
            if not _close_beyond(close, level, trade.is_short):
                break
            if _price_near(rate, level, last, atr, trade.is_short):
                if not _liquidation_ok(plan, rate, trade.is_short):
                    if advanced:
                        plan["latched"] = candle_key
                        self._save_plan(trade, plan)
                    return False
                if advanced:
                    plan["latched"] = candle_key
                    self._save_plan(trade, plan)
                return True
            if not allow_advance:
                break
            plan["steps_due"] = step + 1
            advanced = True
        if advanced:
            plan["latched"] = candle_key
            self._save_plan(trade, plan)
        return False

    def _thesis(self, row, is_short: bool) -> bool:
        score = _finite(row.get("score_1d"))
        sign_90 = _finite(row.get("sign_90_1d"))
        sign_180 = _finite(row.get("sign_180_1d"))
        if score is None or sign_90 is None or sign_180 is None:
            return False
        if is_short:
            return score <= -self.entry_score and sign_90 < 0 and sign_180 < 0
        return score >= self.entry_score and sign_90 > 0 and sign_180 > 0

    def _closed_row(self, pair: str, current_time: datetime):
        if self.dp is None:
            return None
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is None or dataframe.empty:
            return None
        stamp = _as_utc(current_time)
        dates = pd.to_datetime(dataframe["date"], utc=True)
        closed = dataframe.loc[dates + pd.Timedelta(hours=BAR_HOURS) <= stamp]
        if closed.empty:
            return None
        return closed.iloc[-1]

    def _trade_plan(self, trade: Trade) -> dict | None:
        if trade.id is not None and trade.id in self._plans:
            return self._plans[trade.id]
        if trade.id is None:
            return None
        stored = trade.get_custom_data(PLAN_KEY)
        if isinstance(stored, dict):
            self._plans[trade.id] = stored
            return stored
        return None

    def _save_plan(self, trade: Trade, plan: dict) -> None:
        if trade.id is None:
            return
        self._plans[trade.id] = plan
        trade.set_custom_data(PLAN_KEY, _jsonable(plan))


def _after_entry(row, entry_time: datetime) -> bool:
    opened = pd.Timestamp(row.get("date"))
    if opened.tzinfo is None:
        opened = opened.tz_localize("UTC")
    else:
        opened = opened.tz_convert("UTC")
    closed_at = opened + pd.Timedelta(hours=BAR_HOURS)
    return closed_at.to_pydatetime() > _as_utc(entry_time)


def _location_ok(row, atr: float, is_short: bool) -> bool:
    close = _finite(row.get("close"))
    ema = _finite(row.get("ema200"))
    if close is None or ema is None or atr <= 0:
        return False
    extend = (close - ema) / atr
    if is_short:
        return -MAX_EXTEND <= extend <= MEAN_BREAK_ATR
    return -MEAN_BREAK_ATR <= extend <= MAX_EXTEND


def _sigma_ok(row, entry_sigma: float) -> bool:
    sigma = _finite(row.get("sigma_ann"))
    if sigma is None or entry_sigma <= 0:
        return False
    return sigma <= entry_sigma * SIGMA_ADD_MAX


def _bar_holds(row, is_short: bool) -> bool:
    open_ = _finite(row.get("open"))
    close = _finite(row.get("close"))
    high = _finite(row.get("high"))
    low = _finite(row.get("low"))
    if None in (open_, close, high, low):
        return False
    span = high - low
    if is_short:
        if close <= open_:
            return True
        return span > 0 and (high - close) >= RECLAIM_WICK * span
    if close >= open_:
        return True
    return span > 0 and (close - low) >= RECLAIM_WICK * span


def _close_beyond(close: float, level: float, is_short: bool) -> bool:
    if is_short:
        return close <= level
    return close >= level


def _price_near(
    rate: float,
    level: float,
    last_entry: float,
    atr: float,
    is_short: bool,
) -> bool:
    band = CHASE_ATR * atr
    dip = DIP_ATR * atr
    if is_short:
        return (level - band) <= rate <= (level + dip) and rate < last_entry
    return (level - dip) <= rate <= (level + band) and rate > last_entry


def _liquidation_ok(plan: dict, rate: float, is_short: bool) -> bool:
    fills = list(plan.get("fills") or [])
    notionals = list(plan.get("notionals") or [])
    layer = len(fills)
    atr = float(plan.get("atr") or 0.0)
    if layer <= 0 or layer >= len(notionals) or atr <= 0 or rate <= 0:
        return False
    prices = fills + [rate]
    weights = notionals[:layer] + [notionals[layer]]
    if len(weights) != len(prices):
        return False
    total = sum(weights)
    if total <= 0:
        return False
    average = sum(w * p for w, p in zip(weights, prices)) / total
    if is_short:
        stop = rate + STOP_ATR * atr
        room = (stop - average) / rate
    else:
        stop = rate - STOP_ATR * atr
        room = (average - stop) / rate
    cushion = LIQ_CUSHION_ATR * atr / rate
    return room > 0 and room + cushion <= liquidation_distance(float(plan.get("leverage") or 1.0))


def _jsonable(plan: dict) -> dict:
    out: dict = {}
    for key, value in plan.items():
        if isinstance(value, list):
            out[key] = [float(item) for item in value]
        elif isinstance(value, (int, float)):
            out[key] = float(value) if not isinstance(value, bool) else value
        else:
            out[key] = value
    out["steps_due"] = int(plan.get("steps_due") or 1)
    return out
