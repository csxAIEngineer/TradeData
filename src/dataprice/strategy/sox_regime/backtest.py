"""sox_regime v0.1 回测（纯函数不连库 + stored 读库）。契约 doc/sox_regime_v0.md。

日频 Mark-to-market 趋势跟随：signal[t]（t 日收盘判定）→ t+1 日持仓，
position[t]×return[t+1] − 换手成本 − 资金费，权益复利。

口径（v0.1 锁死）：
- 日收益：10m UTC 日收盘聚合（sniper.resample.to_daily，bar_minutes=10；
  缺根日不合成 → 日线序列可能有缺口，滚动窗按**可用日线**计数，诚实注明）。
  φ 用**对数收益**估（rolling_ar1），损益用**简单收益** r_t = c_t/c_{t-1} − 1。
- 换手成本：仓位生效日开盘（≈前日收盘）执行再平衡，成本 = |Δposition| ×
  (fee_taker + slippage_bps/1e4) × 前收盘权益。首日建仓同口径。
  **最后一日收盘不再平衡**（没有下一日可持仓，signal[n-1] 不产生成本）。
- 资金费：funding_rates 按 UTC 日聚合（当日费率之和），计给**当日持仓**
  （00:00 时点视为当日新仓已生效）；多头付正费率、空头收正费率。
  成本 = position × 当日费率和 × 换手后权益。缺数据日按 0（BTC funding
  止于 2026-10-04，之后缺口如实注明）。
- 双曲线：日频再平衡逐日标记 → **已实现=标记**（realized_curve 与
  equity_curve 逐点相同，无马丁式浮亏幻觉）。
- 权益 ≤0（穿仓）→ 终止交易：后续仓位强制 0，曲线平走残值（可为负），
  记 wiped_out。不强平建模（日频标记即真实风险边界）。
- 暖机：trade_start 之前的日线只算 φ/SMA/信号，不动权益；首个交易日的
  仓位来自前一交易日（可为暖机日）收盘信号。φ/SMA 未就绪 → 信号 0（空仓）。
- 指标复用 sox_martin.evaluate（Sharpe/Sortino/Calmar/max_dd/daily_returns，
  年化 365 天口径）。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Mapping, Sequence

from dataprice.config import Settings
from dataprice.contracts import q_cash
from dataprice.strategy.candles import Candle, assert_sorted, candles_from_frame
from dataprice.strategy.sniper.resample import to_daily
from dataprice.strategy.sox_martin import evaluate
from dataprice.strategy.sox_regime.params import SoxRegimeParams, evaluated_params
from dataprice.strategy.sox_regime.regime import (
    log_returns_from_closes,
    regime_signals,
)
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

REGIME_FREQ = "10m"
BAR_MINUTES = 10
# stored 暖机：φ 需 ar_window+1 个收盘、SMA 需 trend_sma 个，另加 10 天缓冲
# （数据缺口日不合成日线，多取日历日保证可用日线尽量够）。
WARMUP_BUFFER_DAYS = 10


@dataclass(frozen=True)
class SoxRegimeResult:
    days: int  # 输入日线总数（含暖机）
    trade_days: int  # 交易窗口日线数
    trade_start_index: int  # 首个交易日在日线序列中的下标
    first_day: datetime  # 首根日线 open_ts
    last_day: datetime  # 末根日线 open_ts
    initial_equity: Decimal
    final_equity: Decimal
    equity_curve: tuple[Decimal, ...]  # 基线（首日建仓前）+ 每个交易日收盘标记
    curve_ts: tuple[datetime, ...]  # 对应收盘时刻（日 D 收盘 = D+1 00:00 UTC）
    realized_curve: tuple[Decimal, ...]  # 日频 MTM：与 equity_curve 逐点相同
    positions: tuple[float, ...]  # 每个交易日**生效**仓位（= 前一日 signal）
    signals: tuple[float, ...]  # 全序列逐日收盘信号（含暖机）
    phi: tuple[float, ...]  # 全序列滚动 AR(1) φ（NaN=未就绪）
    sma: tuple[float, ...]  # 全序列 SMA_trend
    underlying_returns: tuple[float, ...]  # 全序列标的简单日收益（首点 NaN）
    strategy_returns: tuple[float, ...]  # 交易日净收益（evaluate.daily_returns 口径）
    turnover_notional: Decimal  # Σ|Δpos|×再平衡时权益
    turnover: float | None  # evaluate.turnover(名义, 平均权益)
    rebalances: int  # 仓位变动次数（含首日建仓）
    cost_total: Decimal  # 换手成本（fee+slip）合计
    funding_total: Decimal  # 资金费净额（正=净付出）
    flat_days: int  # 交易日空仓天数
    flat_ratio: float
    long_days: int
    short_days: int
    momentum_days: int  # 全序列 φ>thresh 有效天数
    wiped_out: bool
    wipeout_day: datetime | None


def run_sox_regime(
    daily: Sequence[Candle],
    params: SoxRegimeParams | None = None,
    *,
    funding_daily: Mapping[date, Decimal | float] | None = None,
    trade_start: datetime | None = None,
) -> SoxRegimeResult:
    """纯函数回测。``daily`` 是 UTC 日线（to_daily 产物）；``funding_daily``
    是 UTC 日 → 当日 funding 费率之和；``trade_start`` 之前只算信号不动权益。
    """
    params = params or evaluated_params()
    if not daily:
        raise ValueError("没有日线，不能跑 sox_regime")
    assert_sorted(daily)
    if trade_start is not None:
        ensure_aware(trade_start)
    funding = dict(funding_daily or {})
    closes = [float(bar.close) for bar in daily]
    days = [bar.open_ts.astimezone(UTC).date() for bar in daily]
    n = len(daily)
    if len(set(days)) != n:
        raise ValueError("日线必须每日至多一根（to_daily 口径）")

    if trade_start is None:
        i0 = 0
    else:
        start_day = trade_start.astimezone(UTC).date()
        i0 = next((t for t in range(n) if days[t] >= start_day), n)
    if i0 >= n:
        raise ValueError("trade_start 之后没有日线")

    lr = log_returns_from_closes(closes)
    sig = regime_signals(
        closes,
        ar_window=params.ar_window,
        phi_thresh=params.phi_thresh,
        trend_sma=params.trend_sma,
        leverage=params.leverage,
        log_returns=lr,
    )
    simple = [float("nan")] + [
        closes[t] / closes[t - 1] - 1.0 if closes[t - 1] > 0 else float("nan")
        for t in range(1, n)
    ]
    cost_rate = params.fee_taker + params.slippage_bps / 1e4

    equity = params.equity
    # 基线：首个交易日建仓前权益（i0>0 记在 i0-1 日收盘；i0==0 记在首日开盘）。
    curve: list[Decimal] = [equity]
    curve_ts: list[datetime] = [
        daily[i0 - 1].open_ts + timedelta(days=1) if i0 > 0 else daily[0].open_ts
    ]
    positions: list[float] = []
    turnover_notional = Decimal("0")
    cost_total = Decimal("0")
    funding_total = Decimal("0")
    rebalances = 0
    flat_days = 0
    long_days = 0
    short_days = 0
    wiped = False
    wipeout_day: datetime | None = None

    for t in range(i0, n):
        # 生效仓位 = 前一日收盘信号（首日无前日 → 0；穿仓后强制 0）。
        pos = float(sig.signal[t - 1]) if t >= 1 and not wiped else 0.0
        prev = positions[-1] if positions else 0.0
        delta = abs(pos - prev)
        if delta > 0.0 and equity > 0:
            notional = q_cash(equity * Decimal(str(delta)))
            cost = q_cash(notional * Decimal(str(cost_rate)))
            equity = q_cash(equity - cost)
            turnover_notional = q_cash(turnover_notional + notional)
            cost_total = q_cash(cost_total + cost)
            rebalances += 1
        if pos != 0.0 and equity > 0:
            r_t = simple[t]
            if math.isnan(r_t):
                r_t = 0.0
            f_t = float(funding.get(days[t], 0.0))
            funding_ccy = q_cash(equity * Decimal(str(pos * f_t)))
            funding_total = q_cash(funding_total + funding_ccy)
            pnl_frac = pos * (r_t - f_t)
            equity = q_cash(equity * (Decimal("1") + Decimal(str(pnl_frac))))
        positions.append(pos)
        if pos == 0.0:
            flat_days += 1
        elif pos > 0:
            long_days += 1
        else:
            short_days += 1
        curve.append(equity)
        curve_ts.append(daily[t].open_ts + timedelta(days=1))
        if equity <= 0 and not wiped:
            wiped = True
            wipeout_day = daily[t].open_ts

    trade_days = n - i0
    rets = evaluate.daily_returns(curve, curve_ts)
    strategy_returns = tuple(float(v) for v in rets.to_numpy())
    mean_equity = (
        sum(float(v) for v in curve[1:]) / len(curve[1:]) if len(curve) > 1 else 0.0
    )
    return SoxRegimeResult(
        days=n,
        trade_days=trade_days,
        trade_start_index=i0,
        first_day=daily[0].open_ts,
        last_day=daily[-1].open_ts,
        initial_equity=params.equity,
        final_equity=equity,
        equity_curve=tuple(curve),
        curve_ts=tuple(curve_ts),
        realized_curve=tuple(curve),  # 日频 MTM：已实现=标记
        positions=tuple(positions),
        signals=sig.signal,
        phi=sig.phi,
        sma=sig.sma,
        underlying_returns=tuple(simple),
        strategy_returns=strategy_returns,
        turnover_notional=turnover_notional,
        turnover=evaluate.turnover(float(turnover_notional), mean_equity),
        rebalances=rebalances,
        cost_total=cost_total,
        funding_total=funding_total,
        flat_days=flat_days,
        flat_ratio=flat_days / trade_days if trade_days else 0.0,
        long_days=long_days,
        short_days=short_days,
        momentum_days=sig.momentum_days,
        wiped_out=wiped,
        wipeout_day=wipeout_day,
    )


def run_stored_sox_regime(
    *,
    symbol: str = "SOXLUSDT-PERP",
    start: datetime,
    end: datetime,
    params: SoxRegimeParams | None = None,
    settings: Settings | None = None,
) -> SoxRegimeResult:
    """从 ClickHouse 读 10m + funding_rates，合成 UTC 日线后回测。

    K 线多取 max(ar_window+1, trend_sma)+10 天暖机（数据起点不足时按可用日线，
    φ/SMA 未就绪段空仓，诚实口径）。交易仍从 start 起。
    """
    from dataprice.market.repo import market_session

    params = params or evaluated_params()
    ensure_aware(start)
    ensure_aware(end)
    warmup = max(params.ar_window + 1, params.trend_sma) + WARMUP_BUFFER_DAYS
    price_start = start - timedelta(days=warmup)
    with market_session(settings) as repo:
        frame = repo.query_bars([symbol], REGIME_FREQ, price_start, end)
        funding_frame = repo.query_funding_rates(symbol, price_start, end)
    candles = tuple(candles_from_frame(frame))
    if not candles:
        raise RuntimeError(
            f"ClickHouse 里没有 {symbol} {REGIME_FREQ}。先执行: "
            f"uv run dataprice perp-backfill --symbol {symbol.removesuffix('-PERP')} --start <上市日>"
        )
    daily = to_daily(candles, bar_minutes=BAR_MINUTES)
    if not daily:
        raise RuntimeError(f"{symbol} 10m 合成不出完整 UTC 日线（缺根日不合成）")
    funding_daily: dict[date, Decimal] = {}
    if not funding_frame.empty:
        for row in funding_frame.itertuples(index=False):
            ts = row.exchange_ts
            if hasattr(ts, "to_pydatetime"):
                ts = ts.to_pydatetime()
            day = ts.astimezone(UTC).date()
            rate = Decimal(format(float(row.funding_rate), ".10f"))
            funding_daily[day] = funding_daily.get(day, Decimal("0")) + rate
    return run_sox_regime(daily, params, funding_daily=funding_daily, trade_start=start)


__all__ = [
    "BAR_MINUTES",
    "REGIME_FREQ",
    "SoxRegimeResult",
    "run_sox_regime",
    "run_stored_sox_regime",
]
