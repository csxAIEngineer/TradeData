"""SOX 中枢网格（v0.1/v0.2）的文字结果与 slope_max 扫描表。"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Sequence

from dataprice.contracts import q_cash
from dataprice.strategy.sox_grid.backtest import SoxGridResult
from dataprice.strategy.sox_grid.params import SoxGridParams, evaluated_params


def format_sox_grid_report(
    result: SoxGridResult, params: SoxGridParams | None = None, *, freq: str = "10m"
) -> str:
    params = params or evaluated_params()
    trades = result.trades
    count = len(trades)
    wins = sum(1 for trade in trades if trade.pnl > 0)
    pnl = q_cash(sum((trade.pnl for trade in trades), Decimal("0")))
    avg_r = sum(trade.r_multiple for trade in trades) / count if count else 0.0
    reasons = Counter(trade.reason for trade in trades)
    sides = Counter(trade.side for trade in trades)
    rungs = Counter(trade.rung for trade in trades)
    funding_total = q_cash(sum((trade.funding_paid for trade in trades), Decimal("0")))
    max_dd = _max_drawdown(result.equity_curve)
    leverages = [trade.leverage_used for trade in trades]
    lev_min = min(leverages) if leverages else 0.0
    lev_avg = sum(leverages) / len(leverages) if leverages else 0.0
    lev_max = max(leverages) if leverages else 0.0
    ret = float((result.final_equity - result.initial_equity) / result.initial_equity)

    reason_text = "，".join(f"{name} {n}" for name, n in sorted(reasons.items())) or "没有成交"
    side_text = "，".join(f"{name} {n}" for name, n in sorted(sides.items())) or "没有成交"
    rung_text = "，".join(f"{name} {n}" for name, n in sorted(rungs.items())) or "没有成交"

    if params.guard_enabled:
        guard_text = (
            f"日线护栏 SMA{params.guard_sma} + {params.guard_drift_days} 日漂移（10m 合成日线，只用已收完日线 day<D，"
            f"不足 {params.guard_sma} 根中性）：close<SMA 且漂移<0 锁买档，对称锁卖档；只拦新挂单，已有仓按原 TP/SL 走完。"
        )
    else:
        guard_text = "日线护栏：关闭（v0.1 语义）。"
    lines = [
        f"SOX 中枢网格 {params.version}：震荡确认后市价网格，回到动态中枢平，趋势保护（斜率门+pause+名义帽"
        + ("+日线护栏）。" if params.guard_enabled else "）。"),
        (
            f"中枢 mid/width = SMA{params.length} 前移一根；斜率门 |drift| ≤ {params.slope_max:g}×width"
            f"（drift = mid[t] − mid[t−{params.length}]）。出界只停新挂单，已有仓按原 TP/SL 走完。"
        ),
        (
            f"档位：买 down_1..down_{params.rung_count}、卖 up_1..up_{params.rung_count}，每档每侧一笔，"
            f"平仓后重新武装。TP = 当根动态 mid（maker），SL = entry ∓ {params.sl_widths:g}×width_at_entry（冻结，taker+滑点）。"
            f"成本护栏：档位到 mid 距离 ≥ {params.cost_multiple:g}×(maker+maker)×entry。"
        ),
        guard_text,
        (
            f"风险：每档风险现金 = 权益 × {params.risk_fraction:g}（复利），总名义帽 = 权益 × {params.max_leverage:g}（超限拒新档）。"
            f"止损后 {params.pause_hours}h 不开新档。资金费持仓期间按 rate×qty×mark 计。"
        ),
        (
            f"费用：入场/TP maker {params.fee_maker:g}，SL/end taker {params.fee_taker:g}；"
            f"滑点 {params.slippage_bps:g} bps（maker 无滑点）。"
        ),
        (
            f"{freq} {result.bars} 根，{result.first_open:%Y-%m-%d %H:%M} → {result.last_open:%Y-%m-%d %H:%M}。"
            f"平仓 {count}，总名义帽拒绝 {result.cap_rejects}，成本护栏跳过 {result.cost_skips}，"
            f"日线护栏拦截 {result.guard_blocks}。出场：{reason_text}。"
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
        f"档位分布：{rung_text}",
        f"并发持仓峰值：{result.peak_concurrent}",
        f"震荡区间 bar 占比：{result.range_ratio:.1%}（{result.range_bars}/{result.grid_bars}）",
        f"杠杆分布：min {lev_min:.3f} / avg {lev_avg:.3f} / max {lev_max:.3f}",
        f"资金费合计：{_signed(funding_total)}",
    ]
    return "\n".join(lines)


def format_slope_scan(rows: Sequence[dict]) -> str:
    """slope_max 扫描表。rows 每项：window/slope_max/count/win_rate/pnl/ret/max_dd/range_ratio。"""
    lines = [
        "| 窗口 | slope_max | 笔数 | 胜率 | 净盈亏 | 收益率 | 最大回撤 | 震荡占比 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        lines.append(
            f"| {r['window']} | {r['slope_max']:g} | {r['count']} | {r['win_rate']:.1%} | "
            f"{_signed(q_cash(Decimal(str(r['pnl']))))} | {r['ret']:+.2%} | {r['max_dd']:.2%} | "
            f"{r['range_ratio']:.1%} |"
        )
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
