"""sox_unlev v0.1 报告与扩展指标（纯函数）。

指标复用 sox_martin.evaluate（365 天年化口径）+ 契约扩展：
Ulcer / VaR95 / CVaR95 / 偏度 / 峰度 / Omega / 尾比 / 恢复因子 / 成本占比。
偏度/峰度沿用 var/sox-index/real/run_5x.py 口径（std ddof=1，峰度为超额 −3）。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Sequence

import numpy as np

from dataprice.strategy.sox_martin import evaluate

if TYPE_CHECKING:  # 仅注解用，避免与 backtest 循环导入
    from dataprice.strategy.sox_unlev.backtest import SoxUnlevResult
    from dataprice.strategy.sox_unlev.params import SoxUnlevParams

_VARIANT_NAMES = {
    "v0": "V0 买入持有",
    "v1": "V1 φ 体制择时",
    "v2": "V2 SMA 趋势",
    "v3": "V3 波动率目标",
    "v4": "V4 双动量",
}


def performance_metrics(
    returns: Sequence[float],
    curve: Sequence[float],
    *,
    days_per_year: float = 365.0,
    turnover: float | None = None,
    cost_total: float = 0.0,
    gross_profit: float = 0.0,
    total_return: float | None = None,
) -> dict[str, float | None]:
    """契约评价指标全集。``returns`` 日净收益，``curve`` 权益（含基线首点）。

    - Sharpe/Sortino/年化/年化波动/最大DD/Calmar/盈亏比/胜率 复用 evaluate（365 口径），
      再按 ``days_per_year`` 精确换算：Sharpe/Sortino/vol ×√(dpy/365)，
      年化收益 (1+ann_365)^(dpy/365)−1。dpy=365 时与 evaluate 逐值相同。
    - Ulcer = sqrt(mean(回撤²))，回撤=(权益−滚动峰值)/峰值（与口径无关）。
    - VaR95=5% 分位；CVaR95=≤VaR95 尾部均值。
    - 偏度/峰度（超额）用 std(ddof=1) 归一（run_5x 口径）。
    - Omega(阈值0)=Σ正收益/|Σ非正收益|；尾比=|P95|/|P5|。
    - 恢复因子=总收益/最大DD；成本占比=成本/毛利（evaluate.cost_ratio）。
    """
    r = np.asarray([float(v) for v in returns], dtype=float)
    eq = np.asarray([float(v) for v in curve], dtype=float)
    base = evaluate.DAYS_PER_YEAR
    scale = math.sqrt(days_per_year / base)
    annual_365 = evaluate.annualized_return(r)
    annual = (
        float("nan")
        if math.isnan(annual_365)
        else (1.0 + annual_365) ** (days_per_year / base) - 1.0
    )
    dd = evaluate.max_drawdown(eq)
    if total_return is None:
        total_return = float(eq[-1] / eq[0]) - 1.0 if eq.size and eq[0] > 0 else float("nan")

    # Ulcer index（滚动峰值回撤的均方根）
    if eq.size:
        peak = np.maximum.accumulate(eq)
        safe_peak = np.where(peak > 0, peak, 1.0)
        dd_series = np.where(peak > 0, (eq - peak) / safe_peak, 0.0)
        ulcer = float(np.sqrt(np.mean(dd_series**2)))
    else:
        ulcer = float("nan")

    # VaR95 / CVaR95
    if r.size:
        var95 = float(np.percentile(r, 5))
        tail = r[r <= var95]
        cvar95 = float(tail.mean()) if tail.size else var95
    else:
        var95 = cvar95 = float("nan")

    # 偏度 / 超额峰度（std ddof=1 归一，run_5x 口径）
    if r.size >= 2 and float(r.std(ddof=1)) > 0:
        std = float(r.std(ddof=1))
        mu = float(r.mean())
        skew = float(np.mean((r - mu) ** 3) / std**3)
        kurt = float(np.mean((r - mu) ** 4) / std**4 - 3.0)
    else:
        skew = kurt = 0.0

    # Omega（阈值 0）
    gains = float(r[r > 0].sum())
    losses = float(-r[r <= 0].sum())
    if losses > 0:
        omega = gains / losses
    else:
        omega = float("inf") if gains > 0 else float("nan")

    # 尾比 |P95|/|P5|
    if r.size:
        p95 = float(np.percentile(r, 95))
        p5 = float(np.percentile(r, 5))
        tail_ratio = abs(p95) / abs(p5) if p5 < 0 else float("inf")
    else:
        tail_ratio = float("nan")

    recovery = (
        total_return / dd
        if dd > 0 and not math.isnan(total_return)
        else float("nan")
    )
    return {
        "total_return": total_return,
        "annual": annual,
        "ann_vol": evaluate.annualized_vol(r) * scale,
        "sharpe": evaluate.sharpe(r) * scale,
        "sortino": evaluate.sortino(r) * scale,
        "max_dd": dd,
        "calmar": evaluate.calmar(annual, dd),
        "ulcer": ulcer,
        "var95": var95,
        "cvar95": cvar95,
        "skew": skew,
        "kurt": kurt,
        "profit_factor": evaluate.profit_factor(r),
        "omega": omega,
        "tail_ratio": tail_ratio,
        "win_rate": evaluate.win_rate(r),
        "recovery": recovery,
        "turnover": turnover,
        "cost_ratio": evaluate.cost_ratio(cost_total, gross_profit),
    }


def buy_hold_curve(returns: Sequence[float]) -> list[float]:
    """同窗口买入持有权益曲线（初始 1，无成本），用于公平对照。"""
    curve = [1.0]
    for r in returns:
        curve.append(curve[-1] * (1.0 + float(r)))
    return curve


def _fmt(value: float | None, spec: str = ".3f", dash: str = "—") -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return dash
    if isinstance(value, float) and math.isinf(value):
        return "+inf" if value > 0 else "-inf"
    return format(value, spec)


def format_sox_unlev_report(result: SoxUnlevResult, params: SoxUnlevParams) -> str:
    """文本报告：策略指标 + 买入持有对照 + 口径说明。"""
    m = result.metrics
    bh_curve = buy_hold_curve(result.underlying_returns)
    bh = performance_metrics(
        result.underlying_returns, bh_curve, days_per_year=params.days_per_year
    )
    name = _VARIANT_NAMES.get(result.variant, result.variant)
    span = (
        f"{result.first_day:%Y-%m-%d} → {result.last_day:%Y-%m-%d}"
        if result.first_day and result.last_day
        else "（纯收益序列，无日期）"
    )
    asset = result.asset or "—"
    lines = [
        f"sox_unlev {params.version}：无杠杆多头日频择时（{name}）。契约 doc/sox_unlev_v0.md。",
        f"资产 {asset}｜样本 {span}（{result.days} 天）。",
        f"参数：ar_window={params.ar_window} phi_thresh={params.phi_thresh} "
        f"sma_n={params.sma_n} target_vol={params.target_vol} vol_window={params.vol_window} "
        f"fee={params.fee_taker} slip={params.slippage_bps}bps 年化={params.days_per_year:g}天。",
        f"持仓：多 {result.long_days} / 空仓 {result.flat_days}（空仓占比 {result.flat_ratio:.1%}）；"
        f"再平衡 {result.rebalances} 次。",
        f"权益 {result.initial_equity} → {result.final_equity}（{_fmt(m['total_return'], '+.2%')}）。",
        f"年化 {_fmt(m['annual'], '+.2%')} / Sharpe {_fmt(m['sharpe'])} / "
        f"Sortino {_fmt(m['sortino'])} / 年化波动 {_fmt(m['ann_vol'], '.2%')} / "
        f"最大DD {_fmt(m['max_dd'], '.2%')} / Calmar {_fmt(m['calmar'])} / Ulcer {_fmt(m['ulcer'], '.2%')}。",
        f"VaR95 {_fmt(m['var95'], '.2%')} / CVaR95 {_fmt(m['cvar95'], '.2%')} / "
        f"偏度 {_fmt(m['skew'])} / 峰度 {_fmt(m['kurt'])} / 盈亏比 {_fmt(m['profit_factor'])} / "
        f"Omega {_fmt(m['omega'])} / 尾比 {_fmt(m['tail_ratio'])} / 胜率 {_fmt(m['win_rate'], '.1%')} / "
        f"恢复因子 {_fmt(m['recovery'])}。",
        f"换手 {_fmt(result.turnover, '.2f')}（名义 {result.turnover_notional}）；"
        f"换手成本 {result.cost_total}，成本占比 {_fmt(m['cost_ratio'], '.2%')}。",
        f"买入持有对照：年化 {_fmt(bh['annual'], '+.2%')} / Sharpe {_fmt(bh['sharpe'])} / "
        f"最大DD {_fmt(bh['max_dd'], '.2%')} / Calmar {_fmt(bh['calmar'])} / Ulcer {_fmt(bh['ulcer'], '.2%')}。",
        "口径：无杠杆多头 pos∈[0,1]，空仓部分现金 0 收益，无借券无空头；信号 t 收盘、t+1 生效"
        "（V0 首日即满仓）；换手成本 |Δpos|×(fee+滑点) 生效日计；末日收盘不再平衡；"
        f"暖机（φ/SMA/vol 未就绪）空仓；年化 {params.days_per_year:g} 天口径（可配）。",
    ]
    return "\n".join(lines)


__all__ = [
    "buy_hold_curve",
    "format_sox_unlev_report",
    "performance_metrics",
]
