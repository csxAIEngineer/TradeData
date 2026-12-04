"""sox_regime v0.1 报告（纯函数）。指标复用 sox_martin.evaluate（365 天年化口径）。"""

from __future__ import annotations

import math
from typing import Sequence

from dataprice.strategy.sox_martin import evaluate
from dataprice.strategy.sox_regime.backtest import SoxRegimeResult
from dataprice.strategy.sox_regime.params import SoxRegimeParams


def performance_metrics(returns: Sequence[float], curve: Sequence[float]) -> dict[str, float | None]:
    """evaluate.py 口径：年化/Sharpe/Sortino/最大DD/Calmar。"""
    annual = evaluate.annualized_return(returns)
    dd = evaluate.max_drawdown(curve)
    return {
        "annual": annual,
        "sharpe": evaluate.sharpe(returns),
        "sortino": evaluate.sortino(returns),
        "max_dd": dd,
        "calmar": evaluate.calmar(annual, dd),
    }


def buy_hold_returns(result: SoxRegimeResult) -> tuple[float, ...]:
    """同窗口买入持有日收益（标的简单日收益的交易段，剔除首点 NaN）。"""
    i0 = result.trade_start_index
    return tuple(v for v in result.underlying_returns[i0:] if not math.isnan(v))


def format_sox_regime_report(result: SoxRegimeResult, params: SoxRegimeParams) -> str:
    m = performance_metrics(result.strategy_returns, [float(v) for v in result.equity_curve])
    bh = buy_hold_returns(result)
    bh_curve = [1.0]
    for r in bh:
        bh_curve.append(bh_curve[-1] * (1.0 + r))
    bm = performance_metrics(bh, bh_curve)
    total_return = float(result.final_equity / result.initial_equity) - 1.0
    calmar_text = "—" if m["calmar"] is None else f"{m['calmar']:.3f}"
    bh_calmar_text = "—" if bm["calmar"] is None else f"{bm['calmar']:.3f}"
    turnover_text = "—" if result.turnover is None else f"{result.turnover:.2f}"
    lines = [
        f"sox_regime {params.version}：AR(1) 体制择时趋势跟随（文献 2504.20116）。",
        f"参数：ar_window={params.ar_window} phi_thresh={params.phi_thresh} "
        f"trend_sma={params.trend_sma} lev={params.leverage} "
        f"fee_taker={params.fee_taker} slip={params.slippage_bps}bps。",
        f"日线 {result.days} 根（{result.first_day:%Y-%m-%d} → {result.last_day:%Y-%m-%d}），"
        f"交易日 {result.trade_days}，暖机 {result.days - result.trade_days} 天。",
        f"体制：动量信号 {result.momentum_days} 天（φ>{params.phi_thresh}）；"
        f"持仓多 {result.long_days} / 空 {result.short_days} / 空仓 {result.flat_days}"
        f"（空仓占比 {result.flat_ratio:.1%}）。",
        f"权益 {result.initial_equity} → {result.final_equity}（{total_return:+.2%}）。"
        + ("【穿仓终止】" if result.wiped_out else ""),
        f"年化 {m['annual']:+.2%} / Sharpe {m['sharpe']:.3f} / Sortino {m['sortino']:.3f} / "
        f"最大DD {m['max_dd']:.2%} / Calmar {calmar_text}。",
        f"换手 {turnover_text}（名义 {result.turnover_notional}，再平衡 {result.rebalances} 次）；"
        f"换手成本 {result.cost_total}，资金费净额 {result.funding_total}（正=净付）。",
        f"买入持有对照：年化 {bm['annual']:+.2%} / Sharpe {bm['sharpe']:.3f} / "
        f"Sortino {bm['sortino']:.3f} / 最大DD {bm['max_dd']:.2%} / Calmar {bh_calmar_text}。",
        "口径：日频 MTM（已实现=标记）；信号 t 收盘、t+1 生效；换手成本生效日开盘计；"
        "资金费按日聚合计当日持仓；末日收盘不再平衡。",
    ]
    return "\n".join(lines)


__all__ = ["buy_hold_returns", "format_sox_regime_report", "performance_metrics"]
