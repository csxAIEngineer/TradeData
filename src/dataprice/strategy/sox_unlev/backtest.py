"""sox_unlev v0.1 回测（纯函数不连库 + 真实/篮子读数据）。契约 doc/sox_unlev_v0.md。

无杠杆多头日频择时持有 SMH/SOXL 或合成篮子。**全部无杠杆、多头、空仓部分现金
0 收益、无借券（无空头）**。信号 t 日收盘判定、t+1 日生效（无前视）。

口径（v0.1 锁死）：
- 输入 ``returns`` 是标的**简单日收益** r_t = c_t/c_{t-1} − 1（等长交易日历）。
  φ 用**对数收益** log1p(r) 估（复用 sox_regime.regime.rolling_ar1）；SMA 用由收益
  复利重建的价格序列（close>SMA 判定与价格基无关，尺度不变）。
- 仓位 pos_t ∈ [0,1]（无杠杆多头）。V0 首日即满仓（买入持有，无信号）；
  V1–V4 生效仓位 = 前一日收盘信号 signal_{t-1}，首日无前日 → 0（空仓）。
  暖机（φ/SMA/realized_vol 未就绪，NaN）→ 信号 0（空仓）。
- 换手成本：生效日 |Δpos|×(fee_taker + slippage_bps/1e4)×前收盘权益，先扣成本再
  计当日收益。**最后一日收盘不再平衡**（signal[n-1] 不产生成本，无下一日可持仓）。
- 当日权益 = (前权益 − 成本)×(1 + pos_t×r_t)；空仓（pos=0）部分现金 0 收益。
- 权益曲线长度 days+1：curve[0]=初始权益，curve[t+1]=第 t 日收盘标记。
  日净收益 daily_returns[t] = curve[t+1]/curve[t] − 1（含成本），长度 days。
- 指标复用 sox_martin.evaluate + report.performance_metrics 扩展（365 天年化）。
- realized_vol_n = 最近 n 个简单收益 std(ddof=1)×√days_per_year（年化口径可配，
  默认 365 与 evaluate 一致；真实 ETF 裁决可用 252）；V3 pos = min(1, target_vol/realized_vol_n)；
  vol=0 → 满仓 1（公式极限），暖机 NaN → 0。
"""

from __future__ import annotations

import csv
import logging
import math
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Sequence

import numpy as np

from dataprice.contracts import q_cash
from dataprice.strategy.sox_martin import evaluate
from dataprice.strategy.sox_regime.regime import rolling_ar1, sma_series
from dataprice.strategy.sox_unlev.params import VARIANTS, SoxUnlevParams, evaluated_params
from dataprice.strategy.sox_unlev.report import performance_metrics
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

REAL_DIR = Path("var/sox-index/real")
_REAL_SYMBOLS = {"smh": "SMH", "soxl": "SOXL"}
BASKET_MIN_DAYS = 30


@dataclass(frozen=True)
class SoxUnlevResult:
    """run_unlev 产物。曲线/仓位/信号/指标全序列。"""

    variant: str
    days: int  # 输入收益天数
    initial_equity: Decimal
    final_equity: Decimal
    equity_curve: tuple[Decimal, ...]  # 长度 days+1，[0]=初始权益
    daily_returns: tuple[float, ...]  # 长度 days，净收益（含成本）
    positions: tuple[float, ...]  # 长度 days，每日**生效**仓位 ∈[0,1]
    signals: tuple[float, ...]  # 长度 days，每日收盘信号（t+1 生效）
    phi: tuple[float, ...]  # 滚动 AR(1) φ（NaN=未就绪）
    sma: tuple[float, ...]  # SMA_n（NaN=未就绪）
    realized_vol: tuple[float, ...]  # 年化 realized_vol（NaN=未就绪）
    underlying_returns: tuple[float, ...]  # 输入标的简单日收益（买入持有对照）
    turnover_notional: Decimal  # Σ|Δpos|×再平衡时权益
    turnover: float | None  # evaluate.turnover(名义, 平均权益)
    rebalances: int  # 仓位变动次数（含首日建仓）
    cost_total: Decimal  # 换手成本（fee+slip）合计
    gross_profit: float  # 毛利（逐日成本前 pnl>0 之和），成本占比分母
    flat_days: int  # 空仓天数
    flat_ratio: float
    long_days: int  # 持仓（pos>0）天数
    metrics: dict[str, float | None]  # 契约评价指标全集
    asset: str = ""  # smh|soxl|basket_eq|basket_cap（纯函数为空）
    first_day: date | None = None
    last_day: date | None = None


def _diagnostics(
    r: Sequence[float], params: SoxUnlevParams
) -> tuple[list[float], tuple[float, ...], tuple[float, ...], list[float]]:
    """重建价格 / φ / SMA / realized_vol（全部只用 ≤t 数据，无前视）。"""
    n = len(r)
    prices: list[float] = []
    p = 1.0
    for v in r:
        p *= 1.0 + v
        prices.append(p)
    lr = [math.log1p(v) for v in r]
    phi = rolling_ar1(lr, params.ar_window)
    sma = sma_series(prices, params.sma_n)
    vol: list[float] = [float("nan")] * n
    w = params.vol_window
    sqrt_year = math.sqrt(params.days_per_year)
    for t in range(w - 1, n):
        window = np.asarray(r[t - w + 1 : t + 1], dtype=float)
        vol[t] = float(window.std(ddof=1)) * sqrt_year
    return prices, phi, sma, vol


def _signal(
    variant: str,
    t: int,
    prices: Sequence[float],
    phi: Sequence[float],
    sma: Sequence[float],
    vol: Sequence[float],
    params: SoxUnlevParams,
) -> float:
    """单点收盘信号 ∈[0,1]（t 日收盘判定，t+1 生效）。NaN 暖机 → 0。"""
    if variant == "v0":
        return 1.0
    if variant == "v1":
        return 1.0 if (not math.isnan(phi[t]) and phi[t] > params.phi_thresh) else 0.0
    if variant == "v2":
        return 1.0 if (not math.isnan(sma[t]) and prices[t] > sma[t]) else 0.0
    if variant == "v3":
        if math.isnan(vol[t]):
            return 0.0
        if vol[t] == 0.0:
            return 1.0  # 零波动 → 公式极限 min(1, ∞)=1
        return min(1.0, params.target_vol / vol[t])
    # v4 双动量：φ>thresh 且 close>SMA_n
    ok_phi = not math.isnan(phi[t]) and phi[t] > params.phi_thresh
    ok_sma = not math.isnan(sma[t]) and prices[t] > sma[t]
    return 1.0 if (ok_phi and ok_sma) else 0.0


def run_unlev(
    returns: Sequence[float],
    variant: str,
    params: SoxUnlevParams | None = None,
) -> SoxUnlevResult:
    """纯函数回测。``returns`` 标的简单日收益（等长交易日历，首点已是真实收益）。

    ``variant`` ∈ v0..v4。无杠杆多头 pos∈[0,1]，空仓现金 0 收益，无借券。
    信号 t 收盘、t+1 生效（V0 首日即满仓）；换手成本 |Δpos|×(fee+滑点)。
    """
    params = params or evaluated_params()
    key = variant.strip().lower()
    if key not in VARIANTS:
        raise ValueError(f"variant 必须是 {VARIANTS} 之一，收到 {variant!r}")
    r = [float(v) for v in returns]
    n = len(r)
    if n == 0:
        raise ValueError("没有收益序列，不能跑 sox_unlev")
    if any(v <= -1.0 for v in r):
        raise ValueError("日收益必须 > −1（多头无杠杆标的价格不能归零/穿零）")

    prices, phi, sma, vol = _diagnostics(r, params)
    signals = [_signal(key, t, prices, phi, sma, vol, params) for t in range(n)]
    cost_rate = params.fee_taker + params.slippage_bps / 1e4

    equity = params.equity
    curve: list[Decimal] = [equity]
    positions: list[float] = []
    turnover_notional = Decimal("0")
    cost_total = Decimal("0")
    gross_profit = 0.0
    rebalances = 0
    flat_days = 0
    long_days = 0
    prev_pos = 0.0

    for t in range(n):
        # 生效仓位：V0 恒满仓；V1–V4 = 前一日收盘信号（首日无前日 → 0）。
        pos = 1.0 if key == "v0" else (float(signals[t - 1]) if t >= 1 else 0.0)
        pos = max(0.0, min(1.0, pos))  # 无杠杆多头硬约束
        delta = abs(pos - prev_pos)
        eq_before = equity
        if delta > 0.0 and equity > 0:
            notional = q_cash(equity * Decimal(str(delta)))
            cost = q_cash(notional * Decimal(str(cost_rate)))
            equity = q_cash(equity - cost)
            turnover_notional = q_cash(turnover_notional + notional)
            cost_total = q_cash(cost_total + cost)
            rebalances += 1
        # 毛利（成本前，按前收盘权益）：成本占比分母
        gross_pnl = float(eq_before) * pos * r[t]
        if gross_pnl > 0.0:
            gross_profit += gross_pnl
        # 当日收益：空仓部分现金 0 收益（pos=0 → 权益不变，仅成本已扣）
        if pos != 0.0 and equity > 0:
            equity = q_cash(equity * (Decimal("1") + Decimal(str(pos * r[t]))))
        positions.append(pos)
        if pos == 0.0:
            flat_days += 1
        else:
            long_days += 1
        curve.append(equity)
        prev_pos = pos

    daily_returns = tuple(
        float(curve[t + 1] / curve[t]) - 1.0 if curve[t] > 0 else 0.0 for t in range(n)
    )
    mean_equity = sum(float(v) for v in curve[1:]) / n if n else 0.0
    turnover = evaluate.turnover(float(turnover_notional), mean_equity)
    total_return = float(equity / params.equity) - 1.0
    metrics = performance_metrics(
        daily_returns,
        [float(v) for v in curve],
        days_per_year=params.days_per_year,
        turnover=turnover,
        cost_total=float(cost_total),
        gross_profit=gross_profit,
        total_return=total_return,
    )
    return SoxUnlevResult(
        variant=key,
        days=n,
        initial_equity=params.equity,
        final_equity=equity,
        equity_curve=tuple(curve),
        daily_returns=daily_returns,
        positions=tuple(positions),
        signals=tuple(signals),
        phi=phi,
        sma=sma,
        realized_vol=tuple(vol),
        underlying_returns=tuple(r),
        turnover_notional=turnover_notional,
        turnover=turnover,
        rebalances=rebalances,
        cost_total=cost_total,
        gross_profit=gross_profit,
        flat_days=flat_days,
        flat_ratio=flat_days / n if n else 0.0,
        long_days=long_days,
        metrics=metrics,
    )


def load_real_returns(
    asset: str,
    *,
    start: date | None = None,
    end: date | None = None,
    root: Path | None = None,
) -> tuple[list[date], list[float]]:
    """读 var/sox-index/real/{SMH,SOXL}.csv 的 adjclose 日收益（Yahoo 真实 ETF）。

    先在全序列上算收益（首行无前收盘剔除），再按日期 [start, end) 过滤——
    保留区间首日收益（用区间外前收盘，诚实无前视）。返回 (日期, 简单日收益)。
    """
    key = asset.strip().lower()
    if key not in _REAL_SYMBOLS:
        raise ValueError(f"真实资产只支持 smh|soxl，收到 {asset!r}")
    base = root if root is not None else REAL_DIR
    path = base / f"{_REAL_SYMBOLS[key]}.csv"
    with path.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if len(rows) < 2:
        raise RuntimeError(f"{path} 数据不足 2 行")
    dates = [date.fromisoformat(row["date"]) for row in rows]
    adj = [float(row["adjclose"]) for row in rows]
    out_dates: list[date] = []
    out_rets: list[float] = []
    for i in range(1, len(adj)):
        d = dates[i]
        if start is not None and d < start:
            continue
        if end is not None and d >= end:
            continue
        if adj[i - 1] <= 0:
            continue
        out_dates.append(d)
        out_rets.append(adj[i] / adj[i - 1] - 1.0)
    if not out_rets:
        raise RuntimeError(f"{path} 在 [{start}, {end}) 内没有收益")
    return out_dates, out_rets


def load_basket_returns(
    weighting: str,
    *,
    start: datetime,
    end: datetime,
    settings: object | None = None,
) -> tuple[list[date], list[float]]:
    """OKX market.bars 10 成分股日线 → 共同交易日历 → constant-mix 篮子日收益。

    weighting: eq（等权）| cap（市值权）。复用 sox_index.basket.basket_returns
    （每日再平衡 constant-mix）。共同日历不足 BASKET_MIN_DAYS 天报错。
    """
    from dataprice.market.repo import market_session
    from dataprice.strategy.sox_index.basket import (
        CAP_WEIGHTS,
        basket_returns,
        equal_weights,
    )

    start = ensure_aware(start)
    end = ensure_aware(end)
    core = list(CAP_WEIGHTS)
    with market_session(settings) as repo:  # type: ignore[arg-type]
        data: dict[str, dict[date, float]] = {}
        for s in core:
            frame = repo.query_bars([s], "1d", start, end).sort_values("exchange_ts")
            data[s] = {
                r.exchange_ts.date(): float(r.close) for r in frame.itertuples(index=False)
            }
    common = sorted(set.intersection(*[set(data[s]) for s in core]))
    if len(common) < BASKET_MIN_DAYS:
        raise RuntimeError(
            f"篮子共同交易日历仅 {len(common)} 天，不足 {BASKET_MIN_DAYS} 天，无法回测"
        )
    by_symbol: dict[str, list[float]] = {}
    for s in core:
        c = [data[s][d] for d in common]
        by_symbol[s] = [c[i] / c[i - 1] - 1.0 for i in range(1, len(c))]
    weights = equal_weights(core) if weighting == "eq" else CAP_WEIGHTS
    bw = basket_returns(by_symbol, weights)
    return common[1:], bw


def run_sox_unlev(
    asset: str,
    variant: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    params: SoxUnlevParams | None = None,
    settings: object | None = None,
) -> SoxUnlevResult:
    """读数据 → run_unlev。asset: smh|soxl（真实 CSV）|basket_eq|basket_cap（OKX）。

    暖机在窗口内空仓（诚实口径，不预取 start 前数据）。真实资产 start/end 按日期
    [start, end) 过滤；篮子按 UTC 时刻 query_bars。
    """
    params = params or evaluated_params()
    key = asset.strip().lower()
    if key in _REAL_SYMBOLS:
        s_date = start.astimezone(UTC).date() if start is not None else None
        e_date = end.astimezone(UTC).date() if end is not None else None
        dates, rets = load_real_returns(key, start=s_date, end=e_date)
    elif key in ("basket_eq", "basket_cap"):
        s = ensure_aware(start) if start is not None else datetime(2026, 7, 1, tzinfo=UTC)
        e = ensure_aware(end) if end is not None else datetime.now(UTC)
        weighting = "eq" if key == "basket_eq" else "cap"
        dates, rets = load_basket_returns(weighting, start=s, end=e, settings=settings)
    else:
        raise ValueError(f"asset 必须是 smh|soxl|basket_eq|basket_cap，收到 {asset!r}")
    result = run_unlev(rets, variant, params)
    return replace(
        result,
        asset=key,
        first_day=dates[0] if dates else None,
        last_day=dates[-1] if dates else None,
    )


__all__ = [
    "BASKET_MIN_DAYS",
    "REAL_DIR",
    "SoxUnlevResult",
    "load_basket_returns",
    "load_real_returns",
    "run_sox_unlev",
    "run_unlev",
]
