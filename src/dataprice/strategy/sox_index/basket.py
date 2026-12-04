"""篮子合成。日收益对齐由调用方保证（共同交易日历）。"""

from __future__ import annotations

from typing import Mapping, Sequence

# 近似 ICE 半导体指数静态权重（10 只核心 cohort，归一化）。
# 真实指数权重随时间漂移，这里是研究用静态近似，注明于 doc。
CAP_WEIGHTS: dict[str, float] = {
    "XNVDA-USDT": 0.20,
    "XAVGO-USDT": 0.15,
    "XTSM-USDT": 0.12,
    "XAMD-USDT": 0.08,
    "XASML-USDT": 0.08,
    "XAMAT-USDT": 0.07,
    "XINTC-USDT": 0.05,
    "XMU-USDT": 0.05,
    "XMRVL-USDT": 0.05,
    "XTER-USDT": 0.05,
}


def equal_weights(symbols: Sequence[str]) -> dict[str, float]:
    if not symbols:
        raise ValueError("至少要一个标的")
    w = 1.0 / len(symbols)
    return {s: w for s in symbols}


def _normalize(weights: Mapping[str, float]) -> dict[str, float]:
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("权重和必须为正")
    return {s: w / total for s, w in weights.items()}


def basket_returns(
    returns_by_symbol: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
) -> list[float]:
    """constant-mix（每日再平衡）篮子日收益 = Σ w_i·r_i。权重归一化。

    各序列必须已对齐同一交易日历（等长）。这就是每日重置的等权/市值权组合。
    """
    weights = _normalize(weights)
    symbols = list(weights)
    n = len(returns_by_symbol[symbols[0]])
    if any(len(returns_by_symbol[s]) != n for s in symbols):
        raise ValueError("各标的收益序列必须等长（先对齐交易日历）")
    out: list[float] = []
    for t in range(n):
        out.append(sum(weights[s] * returns_by_symbol[s][t] for s in symbols))
    return out


def basket_buy_hold_returns(
    returns_by_symbol: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
) -> list[float]:
    """买入持有篮子日收益：初始权重 w_i，之后权重随价格漂移，不再平衡。"""
    weights = _normalize(weights)
    symbols = list(weights)
    n = len(returns_by_symbol[symbols[0]])
    if any(len(returns_by_symbol[s]) != n for s in symbols):
        raise ValueError("各标的收益序列必须等长（先对齐交易日历）")
    value = {s: weights[s] for s in symbols}  # 初始投入 1
    out: list[float] = []
    for t in range(n):
        prev_total = sum(value.values())
        for s in symbols:
            value[s] *= 1.0 + returns_by_symbol[s][t]
        total = sum(value.values())
        out.append(total / prev_total - 1.0 if prev_total > 0 else 0.0)
    return out


def rebalancing_premium(
    returns_by_symbol: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
) -> list[float]:
    """再平衡溢价日序列 = constant-mix − 买入持有。均值回归/分散化市为正。"""
    cm = basket_returns(returns_by_symbol, weights)
    bh = basket_buy_hold_returns(returns_by_symbol, weights)
    return [a - b for a, b in zip(cm, bh)]


def compounding_effect(
    letf_returns: Sequence[float],
    underlying_returns: Sequence[float],
    beta: float,
) -> list[float]:
    """累积复利效应序列 CE_t = R_LETF(t) − β·R_underlying(t)（2504 定义）。

    多 1 单位 LETF + 空 β 单位标的（买入持有对冲）的组合权益 = 1 + CE_t。
    """
    if len(letf_returns) != len(underlying_returns):
        raise ValueError("收益序列必须等长")
    cum_l = 1.0
    cum_u = 1.0
    out: list[float] = []
    for rl, ru in zip(letf_returns, underlying_returns):
        cum_l *= 1.0 + rl
        cum_u *= 1.0 + ru
        out.append((cum_l - 1.0) - beta * (cum_u - 1.0))
    return out
