"""SOX 通道震荡 v0.1 的文字结果。"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Sequence

from dataprice.contracts import q_cash
from dataprice.strategy.sox_channel.backtest import SoxResult
from dataprice.strategy.sox_channel.params import SoxChannelParams, evaluated_params


def format_sox_channel_report(
    result: SoxResult, params: SoxChannelParams | None = None, *, freq: str = "60m"
) -> str:
    params = params or evaluated_params()
    trades = result.trades
    count = len(trades)
    wins = sum(1 for trade in trades if trade.pnl > 0)
    pnl = q_cash(sum((trade.pnl for trade in trades), Decimal("0")))
    avg_r = sum(trade.r_multiple for trade in trades) / count if count else 0.0
    reasons = Counter(trade.reason for trade in trades)
    sides = Counter(trade.side for trade in trades)
    regimes = Counter(trade.regime_at_entry for trade in trades)
    funding_total = q_cash(sum((trade.funding_paid for trade in trades), Decimal("0")))
    max_dd = _max_drawdown(result.equity_curve)
    leverages = [trade.leverage_used for trade in trades]
    lev_min = min(leverages) if leverages else 0.0
    lev_avg = sum(leverages) / len(leverages) if leverages else 0.0
    lev_max = max(leverages) if leverages else 0.0
    ret = float((result.final_equity - result.initial_equity) / result.initial_equity)

    reason_text = "，".join(f"{name} {count_}" for name, count_ in sorted(reasons.items())) or "没有成交"
    side_text = "，".join(f"{name} {count_}" for name, count_ in sorted(sides.items())) or "没有成交"
    regime_text = "，".join(f"{name} {count_}" for name, count_ in sorted(regimes.items())) or "没有成交"

    lines = [
        "SOX 通道震荡 v0.1：range 震荡回归中轨，trend 只做顺势，日线护栏反接飞刀。",
        (
            f"通道 mid/width = SMA{params.length} 前移一根；regime 漂移 = mid[t] − mid[t−{params.length}]，滞回。"
            f"日线护栏 SMA{params.guard_sma} + {params.guard_drift_days} 日漂移，只用已收完日线（day < D）。"
        ),
        (
            f"range：刺穿 down_{params.range_band}/up_{params.range_band} 收回 → TP = mid（冻结），SL = {params.range_sl_widths:g}×width。"
            f"trend：刺穿 down_{params.trend_band}/up_{params.trend_band} 收回 → TP = {params.trend_tp_widths:g}×width，SL = {params.trend_sl_widths:g}×width。"
            f"同根多空都成立放弃；成本护栏止盈距离 ≥ {params.cost_multiple:g}×(maker+taker)×entry。"
        ),
        (
            f"风险：每笔风险现金 = 权益 × {params.risk_fraction:g}（复利），名义帽 = 权益 × {params.max_leverage:g}。"
            f"止损后 {params.pause_hours}h 不开新仓。资金费持仓期间按 rate×qty×mark 计。"
        ),
        (
            f"费用：进场 taker {params.fee_taker:g}，止盈 maker {params.fee_maker:g}，止损/end taker；"
            f"滑点 {params.slippage_bps:g} bps（止盈 maker 无滑点）。"
        ),
        (
            f"{freq} {result.bars} 根，{result.first_open:%Y-%m-%d %H:%M} → {result.last_open:%Y-%m-%d %H:%M}。"
            f"平仓 {count}，成本护栏/无效目标跳过 {result.skipped}。出场：{reason_text}。"
        ),
        "",
        "| 笔数 | 胜率 | 净盈亏 | 平均R | 期末权益 | 收益率 | 最大回撤 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        (
            f"| {count} | {(wins / count) if count else 0.0:.1%} | {_signed(pnl)} | "
            f"{avg_r:+.3f} | {result.final_equity:.4f} | {ret:+.2%} | {max_dd:.2%} |"
        ),
        "",
        f"出场分布：{reason_text}",
        f"多空分布：{side_text}",
        f"regime 分布：{regime_text}",
        f"杠杆分布：min {lev_min:.3f} / avg {lev_avg:.3f} / max {lev_max:.3f}",
        f"资金费合计：{_signed(funding_total)}",
    ]
    return "\n".join(lines)


def _max_drawdown(curve: Sequence[Decimal]) -> float:
    """已实现权益曲线（每笔平仓后）的峰谷最大回撤，占峰值的比例。"""
    if not curve:
        return 0.0
    peak = curve[0]
    max_dd = 0.0
    for value in curve:
        if value > peak:
            peak = value
        if peak > 0:
            dd = float((peak - value) / peak)
            if dd > max_dd:
                max_dd = dd
    return max_dd


def _signed(value: Decimal) -> str:
    text = f"{value:.4f}"
    if value > 0:
        return "+" + text
    return text
