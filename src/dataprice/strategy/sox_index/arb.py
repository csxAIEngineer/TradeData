"""对冲套利回测（日频，研究口径 float）。成本：手续费+滑点+借券。

做空约束：XSOXL/XSOXS 不可空；成分股篮子与 XSMH 可保证金做空。
所有结构都是"多可多腿 + 空可空腿"。借券成本按空头名义年化计。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Sequence

from dataprice.strategy.sox_index.basket import (
    basket_buy_hold_returns,
    basket_returns,
)

TRADING_DAYS = 365  # 代币化股票 24/7 报价，与 evaluate 口径一致


@dataclass(frozen=True)
class ArbResult:
    name: str
    days: int
    equity_curve: tuple[float, ...]
    daily_returns: tuple[float, ...]
    total_return: float
    annualized: float
    sharpe: float
    max_drawdown: float
    cost_total: float
    borrow_total: float
    active_days: int


def _metrics(name: str, curve: list[float], rets: list[float], cost: float, borrow: float, active: int) -> ArbResult:
    from dataprice.strategy.sox_martin.evaluate import max_drawdown, sharpe

    total = curve[-1] / curve[0] - 1.0 if curve[0] > 0 else 0.0
    n = len(rets)
    ann = (curve[-1] / curve[0]) ** (TRADING_DAYS / n) - 1.0 if n > 0 and curve[0] > 0 and curve[-1] > 0 else -1.0
    peak = curve[0]
    dd = 0.0
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            dd = max(dd, (peak - v) / peak)
    return ArbResult(
        name=name, days=n, equity_curve=tuple(curve), daily_returns=tuple(rets),
        total_return=total, annualized=ann, sharpe=sharpe(rets), max_drawdown=dd,
        cost_total=cost, borrow_total=borrow, active_days=active,
    )


def backtest_ce_arb(
    letf_returns: Sequence[float],
    underlying_returns: Sequence[float],
    *,
    beta: float = 3.0,
    mode: str = "hold",
    borrow_annual: float = 0.08,
    fee: float = 0.001,
    slip: float = 0.0002,
    phi: Sequence[float] | None = None,
    phi_thresh: float = 0.0,
    leverage: float = 1.0,
    name: str = "CE套利",
) -> ArbResult:
    """多 lev LETF + 空 lev×β 标的（lev=1 为基准）。

    hold：买入持有对冲，权益 = 1 + lev×累积CE（捕获复利效应，2504 §342）。
      lev>1 时多头超出权益部分融资（debt），按 borrow_annual 计息；空头借券同利率。
    daily：每日再平衡 lev:−lev×β，日收益 = lev×(r_L − β·r_B)（捕获每日跟踪偏差，非复利）。
    phi 给定时只在 φ>thresh 持仓（体制择时），空仓日权益冻结。
    """
    if len(letf_returns) != len(underlying_returns):
        raise ValueError("收益序列必须等长")
    if mode not in ("hold", "daily"):
        raise ValueError("mode 只能是 hold 或 daily")
    if leverage < 1.0:
        raise ValueError("leverage 至少 1.0")
    n = len(letf_returns)
    cost_rate = fee + slip
    borrow_daily = borrow_annual / TRADING_DAYS
    equity = 1.0
    curve = [equity]
    rets: list[float] = []
    cost_total = 0.0
    borrow_total = 0.0
    active = 0
    # hold 模式的腿值
    long_v = 0.0
    short_v = 0.0
    cash = 0.0
    debt = 0.0
    in_pos = False

    def _enter(eq: float) -> None:
        nonlocal long_v, short_v, cash, debt, in_pos, cost_total
        long_v = eq * leverage
        short_v = eq * leverage * beta
        debt = eq * (leverage - 1.0)        # 多头超出权益的融资
        c = (long_v + short_v) * cost_rate
        cost_total += c
        cash = short_v - c                  # 空头 proceeds 作 collateral，扣进场费
        in_pos = True

    def _exit() -> None:
        nonlocal long_v, short_v, cash, debt, in_pos, cost_total, equity
        c = (long_v + short_v) * cost_rate
        cost_total += c
        equity = long_v + cash - short_v - debt - c
        long_v = short_v = cash = debt = 0.0
        in_pos = False

    for t in range(n):
        want = True
        if phi is not None:
            p = phi[t]
            want = not (p is None or (isinstance(p, float) and math.isnan(p))) and p > phi_thresh
        prev_eq = equity
        if mode == "hold":
            if want and not in_pos:
                _enter(equity)
            elif not want and in_pos:
                _exit()
            if in_pos:
                long_v *= 1.0 + letf_returns[t]
                short_v *= 1.0 + underlying_returns[t]
                b_short = short_v * borrow_daily
                b_debt = debt * borrow_daily
                debt += b_debt
                borrow_total += b_short + b_debt
                cash -= b_short
                equity = long_v + cash - short_v - debt
                active += 1
        else:  # daily
            if want:
                gross = equity * leverage * (letf_returns[t] - beta * underlying_returns[t])
                turnover = equity * leverage * (abs(letf_returns[t]) + beta * abs(underlying_returns[t]))
                c = turnover * cost_rate + equity * leverage * (1.0 + beta) * cost_rate / TRADING_DAYS
                b = equity * leverage * beta * borrow_daily + equity * (leverage - 1.0) * borrow_daily
                cost_total += c
                borrow_total += b
                equity = equity + gross - c - b
                active += 1
        rets.append(equity / prev_eq - 1.0 if prev_eq > 0 else 0.0)
        curve.append(equity)
        if equity <= 0:
            break
    return _metrics(name, curve, rets, cost_total, borrow_total, active)


def backtest_basis_arb(
    long_returns: Sequence[float],
    short_returns: Sequence[float],
    *,
    borrow_annual: float = 0.08,
    fee: float = 0.001,
    slip: float = 0.0002,
    name: str = "基差套利",
) -> ArbResult:
    """日频再平衡 多1 long + 空1 short。日收益 = r_long − r_short − 成本。"""
    if len(long_returns) != len(short_returns):
        raise ValueError("收益序列必须等长")
    cost_rate = fee + slip
    borrow_daily = borrow_annual / TRADING_DAYS
    equity = 1.0
    curve = [equity]
    rets: list[float] = []
    cost_total = borrow_total = 0.0
    for rl, rs in zip(long_returns, short_returns):
        prev = equity
        gross = equity * (rl - rs)
        c = equity * (abs(rl) + abs(rs)) * cost_rate + equity * 2 * cost_rate / TRADING_DAYS
        b = equity * borrow_daily
        cost_total += c
        borrow_total += b
        equity += gross - c - b
        rets.append(equity / prev - 1.0 if prev > 0 else 0.0)
        curve.append(equity)
        if equity <= 0:
            break
    return _metrics(name, curve, rets, cost_total, borrow_total, len(rets))


def backtest_rebalance_premium(
    returns_by_symbol: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
    *,
    borrow_annual: float = 0.08,
    fee: float = 0.001,
    slip: float = 0.0002,
    name: str = "再平衡溢价",
) -> ArbResult:
    """多 constant-mix 篮子 + 空买入持有篮子（合成）。日收益 = cm − bh − 成本。"""
    cm = basket_returns(returns_by_symbol, weights)
    bh = basket_buy_hold_returns(returns_by_symbol, weights)
    return backtest_basis_arb(cm, bh, borrow_annual=borrow_annual, fee=fee, slip=slip, name=name)
