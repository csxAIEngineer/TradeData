"""sox_martin 过拟合检验与绩效评估指标（纯函数，不连库）。

协议见 doc/sox_martin_evaluation.md。口径约定：

- 权益一律用**标记曲线**（含浮亏）；日收益按 UTC 日重采样取每日最后一点，
  再 pct_change。首日自身的盘中变动不计入（策略与买入持有同口径，公平对比）。
- 年化按 365 天（加密永续全年交易）：Sharpe/Sortino/vol 乘 √365，
  对数增长乘 365，年化收益按日复利几何年化 (Π(1+r))^(365/n)−1。
- Sharpe 用样本标准差（ddof=1）；std=0 时约定返回 0.0（无波动不定义风险调整收益）。
- Sortino 下行偏差 = sqrt(mean(min(r,0)²))（目标 0，全样本分母）；
  无下行波动时 mean>0 → +inf，mean≤0 → 0.0。
- deflated_sharpe 的 ``sharpe`` 是**每观测期**（日频、未年化）Sharpe；
  ``kurt`` 是 Pearson 峰度（正态=3，非超额）。Bailey/López de Prado (2014)：
    V[SR] = (1 − γ3·SR + (γ4−1)/4·SR²) / (T−1)
    SR*  = √V[SR] × ((1−γ)·Φ⁻¹(1−1/N) + γ·Φ⁻¹(1−1/(N·e)))，γ≈0.5772（Euler）
    DSR  = Φ((SR − SR*)·√(T−1) / √(1 − γ3·SR + (γ4−1)/4·SR²))
  正态 CDF/逆 CDF 用 statistics.NormalDist（无 scipy 依赖）。
  N=1 时 SR* 约定为 0（公式退化）。
- block_bootstrap_sharpe 用**循环块自助**（circular block bootstrap）：
  块长 block，起点均匀随机，环绕取块拼到原长度，重算年化 Sharpe；
  返回 2.5%/97.5% 分位的 95% CI。同 seed 完全可复现。
- 交易层指标从平仓单 pnl（毛利−双边费用，不含资金费）计算；
  cost_ratio = (费用+滑点+资金费) / 毛盈利（逐单毛利>0 之和）。
  滑点成本只对 derisk/liquidation 单重建（exit 已含滑点：close=exit/(1−bps/1e4)）。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from decimal import Decimal
from statistics import NormalDist
from typing import Any, Sequence

import numpy as np
import pandas as pd

DAYS_PER_YEAR = 365.0
SQRT_YEAR = math.sqrt(DAYS_PER_YEAR)
EULER_GAMMA = 0.5772156649015329

__all__ = [
    "DAYS_PER_YEAR",
    "annualized_return",
    "annualized_vol",
    "avg_log_growth",
    "block_bootstrap_sharpe",
    "budget_switches",
    "calmar",
    "cost_ratio",
    "daily_returns",
    "deflated_sharpe",
    "expectancy",
    "max_drawdown",
    "profit_factor",
    "sharpe",
    "sortino",
    "trade_metrics",
    "turnover",
    "win_rate",
]


def _as_float_array(values: Sequence[Any]) -> np.ndarray:
    return np.asarray([float(v) for v in values], dtype=float)


def daily_returns(
    mark_curve: Sequence[Decimal | float], timestamps: Sequence[datetime]
) -> pd.Series:
    """标记权益曲线 → UTC 日收益序列（每日最后一点，pct_change，去首 NaN）。

    ``timestamps`` 与 ``mark_curve`` 等长（每根 bar 收盘时刻）；带时区则换算 UTC，
    无时区按 UTC 处理。索引为 UTC 日期（DatetimeIndex，日频）。
    """
    if len(mark_curve) != len(timestamps):
        raise ValueError("mark_curve 与 timestamps 必须等长")
    if len(mark_curve) == 0:
        return pd.Series(dtype=float)
    idx = pd.DatetimeIndex([pd.Timestamp(ts) for ts in timestamps])
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    else:
        idx = idx.tz_convert("UTC")
    s = pd.Series(_as_float_array(mark_curve), index=idx)
    daily = s.resample("1D").last().dropna()
    return daily.pct_change().dropna()


def sharpe(returns: Sequence[float] | pd.Series) -> float:
    """年化 Sharpe = mean/std(ddof=1)×√365。空序列 → nan；std=0 → 0.0。"""
    r = _as_float_array(returns)
    if r.size < 2:
        return float("nan")
    std = float(r.std(ddof=1))
    if std == 0.0:
        return 0.0
    return float(r.mean() / std * SQRT_YEAR)


def sortino(returns: Sequence[float] | pd.Series) -> float:
    """年化 Sortino = mean/下行偏差×√365；下行偏差 = sqrt(mean(min(r,0)²))。

    空序列 → nan；无下行波动：mean>0 → +inf，mean≤0 → 0.0。
    """
    r = _as_float_array(returns)
    if r.size < 2:
        return float("nan")
    downside = float(np.sqrt(np.mean(np.minimum(r, 0.0) ** 2)))
    mean = float(r.mean())
    if downside == 0.0:
        return float("inf") if mean > 0 else 0.0
    return mean / downside * SQRT_YEAR


def annualized_return(returns: Sequence[float] | pd.Series) -> float:
    """几何年化收益 (Π(1+r))^(365/n)−1。总权益≤0 → nan（不可年化）。"""
    r = _as_float_array(returns)
    if r.size == 0:
        return float("nan")
    total = float(np.prod(1.0 + r))
    if total <= 0.0:
        return float("nan")
    return total ** (DAYS_PER_YEAR / r.size) - 1.0


def annualized_vol(returns: Sequence[float] | pd.Series) -> float:
    """年化波动 = std(ddof=1)×√365。空序列 → nan。"""
    r = _as_float_array(returns)
    if r.size < 2:
        return float("nan")
    return float(r.std(ddof=1) * SQRT_YEAR)


def max_drawdown(curve: Sequence[Decimal | float]) -> float:
    """峰谷最大回撤（占峰值比例，正数）。空曲线 → 0.0。"""
    if len(curve) == 0:
        return 0.0
    peak = float(curve[0])
    dd = 0.0
    for value in curve:
        v = float(value)
        if v > peak:
            peak = v
        if peak > 0:
            dd = max(dd, (peak - v) / peak)
    return dd


def calmar(annual_return: float | None, max_dd: float) -> float | None:
    """Calmar = 年化收益/最大回撤。回撤≤0 或年化不可用 → None。"""
    if annual_return is None or max_dd <= 0:
        return None
    if isinstance(annual_return, float) and math.isnan(annual_return):
        return None
    return annual_return / max_dd


def avg_log_growth(returns: Sequence[float] | pd.Series) -> float:
    """平均对数增长 mean(log(E_t/E_{t-1}))×365 = mean(log1p(r))×365。

    任一 r≤−1（权益归零/穿零）→ −inf。空序列 → nan。
    """
    r = _as_float_array(returns)
    if r.size == 0:
        return float("nan")
    if np.any(r <= -1.0):
        return float("-inf")
    return float(np.mean(np.log1p(r)) * DAYS_PER_YEAR)


def profit_factor(pnls: Sequence[Decimal | float]) -> float:
    """盈亏比 = 盈利单 pnl 之和 / |亏损单 pnl 之和|。

    无亏损且有盈利 → +inf；无盈利且有亏损 → 0.0；无交易 → nan。
    """
    p = _as_float_array(pnls)
    if p.size == 0:
        return float("nan")
    gains = float(p[p > 0].sum())
    losses = float(-p[p < 0].sum())
    if losses == 0.0:
        return float("inf") if gains > 0 else float("nan")
    return gains / losses


def expectancy(pnls: Sequence[Decimal | float]) -> float:
    """期望 = 均笔 pnl。无交易 → nan。"""
    p = _as_float_array(pnls)
    if p.size == 0:
        return float("nan")
    return float(p.mean())


def win_rate(pnls: Sequence[Decimal | float]) -> float:
    """胜率 = pnl>0 占比。无交易 → nan。"""
    p = _as_float_array(pnls)
    if p.size == 0:
        return float("nan")
    return float((p > 0).mean())


def turnover(total_notional: float, mean_equity: float) -> float | None:
    """换手 = 总名义（双边进出之和）/ 平均权益。权益≤0 → None。"""
    if mean_equity <= 0:
        return None
    return total_notional / mean_equity


def cost_ratio(total_cost: float, gross_profit: float) -> float | None:
    """成本占毛利比 = (费用+滑点+资金费) / 毛盈利（逐单毛利>0 之和）。

    毛盈利≤0 → None（无毛利可言）。
    """
    if gross_profit <= 0:
        return None
    return total_cost / gross_profit


def trade_metrics(
    trades: Sequence[Any],
    *,
    funding_total: Decimal | float = 0.0,
    slippage_bps: float = 0.0,
    mean_equity: float | None = None,
) -> dict[str, float | None]:
    """从平仓单（duck-typed：pnl/qty/entry/exit/reason）汇总交易/成本层指标。

    - pnl 是毛利−双边费用（引擎口径，不含资金费）；毛利 = qty×(exit−entry)。
    - 费用 = Σ(毛利−pnl)；滑点只对 derisk/liquidation 单重建：
      exit = close×(1−bps/1e4) → 滑点成本 = qty×(close−exit)。
    - cost_ratio = (费用+滑点+资金费)/毛盈利；turnover = Σ(qty×entry+qty×exit)/平均权益。
    """
    pnls: list[float] = []
    gross_list: list[float] = []
    fees = 0.0
    slip = 0.0
    notional = 0.0
    slip_factor = 1.0 - slippage_bps / 1e4
    for t in trades:
        pnl = float(t.pnl)
        qty = float(t.qty)
        entry = float(t.entry)
        exit_ = float(t.exit)
        gross = qty * (exit_ - entry)
        pnls.append(pnl)
        gross_list.append(gross)
        fees += gross - pnl
        notional += qty * entry + qty * exit_
        if getattr(t, "reason", "target") in ("derisk", "liquidation") and slip_factor > 0:
            close = exit_ / slip_factor
            slip += qty * (close - exit_)
    gross_arr = np.asarray(gross_list, dtype=float)
    gross_profit = float(gross_arr[gross_arr > 0].sum()) if gross_arr.size else 0.0
    total_cost = fees + slip + float(funding_total)
    return {
        "n_trades": float(len(pnls)),
        "win_rate": win_rate(pnls),
        "profit_factor": profit_factor(pnls),
        "expectancy": expectancy(pnls),
        "gross_profit": gross_profit,
        "fees": fees,
        "slippage_cost": slip,
        "funding": float(funding_total),
        "total_cost": total_cost,
        "cost_ratio": cost_ratio(total_cost, gross_profit),
        "turnover": turnover(notional, mean_equity) if mean_equity is not None else None,
    }


def budget_switches(budgets: Sequence[Decimal | float]) -> int:
    """预算切换次数：相邻采样点预算值变化（精确比较）的次数。"""
    count = 0
    prev: float | None = None
    for b in budgets:
        v = float(b)
        if prev is not None and v != prev:
            count += 1
        prev = v
    return count


def block_bootstrap_sharpe(
    returns: Sequence[float] | pd.Series,
    block: int = 20,
    n: int = 1000,
    seed: int = 0,
) -> tuple[float, float]:
    """循环块自助 → 年化 Sharpe 的 95% CI (lo, hi)。

    块长 ``block``（日），重采样 ``n`` 条与原序列等长的路径（环绕取块），
    每条重算 mean/std×√365，取 2.5%/97.5% 分位。同 seed 完全可复现。
    观测数 <2 或 block<1 → (nan, nan)。
    """
    r = _as_float_array(returns)
    T = r.size
    if T < 2 or block < 1 or n < 1:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = math.ceil(T / block)
    starts = rng.integers(0, T, size=(n, n_blocks))
    offsets = np.arange(block)
    idx = (starts[:, :, None] + offsets[None, None, :]) % T
    paths = r[idx.reshape(n, n_blocks * block)[:, :T]]
    means = paths.mean(axis=1)
    stds = paths.std(axis=1, ddof=1)
    sharpes = np.where(stds > 0, means / np.where(stds > 0, stds, 1.0) * SQRT_YEAR, 0.0)
    lo, hi = np.percentile(sharpes, [2.5, 97.5])
    return (float(lo), float(hi))


def deflated_sharpe(
    sharpe: float,
    n_trials: int,
    n_obs: int,
    skew: float,
    kurt: float,
) -> tuple[float, float]:
    """Deflated Sharpe Ratio（Bailey/López de Prado 2014）→ (DSR, p值=1−DSR)。

    ``sharpe``：**每观测期**（日频、未年化）Sharpe。
    ``n_trials``：独立试验数（多重检验校正，N≈版本数×变体数）。
    ``n_obs``：收益观测数（日数）。``skew``：偏度 γ3。``kurt``：Pearson 峰度 γ4（正态=3）。
    正态 CDF 用 statistics.NormalDist。n_obs<2 → (nan, nan)；n_trials≤1 → SR*=0。
    """
    if n_obs < 2 or math.isnan(sharpe):
        return (float("nan"), float("nan"))
    T = float(n_obs)
    sr = float(sharpe)
    skew = float(skew)
    kurt = float(kurt)
    # 非正态修正的 Sharpe 估计方差（Lo 2002 / B-LdP 2014）。
    core = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if core <= 0.0:
        # 极端偏度/峰度使方差估计非正：退化为正态假设 core=1+SR²/2。
        core = 1.0 + sr * sr / 2.0
    var_sr = core / (T - 1.0)
    nd = NormalDist()
    N = max(1, int(n_trials))
    if N <= 1:
        sr_star = 0.0
    else:
        z1 = nd.inv_cdf(1.0 - 1.0 / N)
        z2 = nd.inv_cdf(1.0 - 1.0 / (N * math.e))
        sr_star = math.sqrt(var_sr) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    dsr = nd.cdf((sr - sr_star) * math.sqrt(T - 1.0) / math.sqrt(core))
    return (float(dsr), float(1.0 - dsr))