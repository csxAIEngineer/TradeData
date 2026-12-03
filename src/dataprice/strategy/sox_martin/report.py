"""SOX 做多马丁网格 v0.1 的文字结果与 tp_widths×杠杆扫描表。

马丁专用口径：**必须同时报已实现曲线和标记曲线**。已实现只平盈利单，永远漂亮；
标记含浮亏，是真实风险。两条曲线的差就是马丁的幻觉来源。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Sequence

from dataprice.contracts import q_cash
from dataprice.strategy.sox_martin.backtest import SoxMartinResult
from dataprice.strategy.sox_martin.params import SoxMartinParams, evaluated_params


def format_sox_martin_report(
    result: SoxMartinResult, params: SoxMartinParams | None = None, *, freq: str = "10m"
) -> str:
    params = params or evaluated_params()
    trades = result.trades
    tp_trades = [t for t in trades if t.reason == "target"]
    liq_trades = [t for t in trades if t.reason == "liquidation"]
    count = len(trades)
    wins = sum(1 for t in trades if t.pnl > 0)
    tp_pnl = q_cash(sum((t.pnl for t in tp_trades), Decimal("0")))
    avg_win = tp_pnl / len(tp_trades) if tp_trades else Decimal("0")
    realized_ret = float(
        (result.final_equity - result.initial_equity) / result.initial_equity
    )
    mark_ret = float(
        (result.final_mark_equity - result.initial_equity) / result.initial_equity
    )
    realized_dd = _max_drawdown(result.realized_curve)
    mark_dd = _max_drawdown(result.mark_curve)

    if result.liquidation is not None:
        liq = result.liquidation
        liq_text = (
            f"强平：{liq.ts:%Y-%m-%d %H:%M} UTC（bar #{liq.bar_index}），"
            f"触发标记权益 {liq.mark_equity:.4f} ≤ mmr×名义 {liq.total_notional:.4f}，"
            f"平 {liq.positions_closed} 笔，残值 {liq.residual_equity:.4f}，回测终止。"
        )
    else:
        liq_text = "强平：无。"
    if result.open_inventory is not None:
        inv = result.open_inventory
        inv_text = (
            f"样本末库存：{inv.count} 笔（{', '.join(inv.rungs)}），名义 {inv.notional:.4f}，"
            f"按最后收盘 {inv.last_close:.6f} 标记浮动盈亏 {_signed(inv.floating_pnl)}（不强平）。"
        )
    else:
        inv_text = "样本末库存：无未平仓。"

    lines = [
        f"SOX 做多马丁网格 {params.version}：只做多、永不止损、每单独立 TP、全仓强平建模。",
        (
            f"通道 mid/width = SMA{params.length} 前移一根（无前视）；买档 down_1..down_{params.rung_count}，"
            f"路径下穿 maker 买入，每档一笔，TP 后重新武装需新下穿（做T循环）。"
            f"无斜率门、无日线护栏、无 pause。"
        ),
        (
            f"TP = entry + {params.tp_widths:g}×width_at_entry（冻结，maker）；开盘跳空穿 TP 按 TP 价。"
            f"成本护栏：TP 距离 ≥ {params.cost_multiple:g}×(maker+maker)×entry。"
        ),
        (
            f"尺寸：每档名义 = 权益 × {params.max_total_leverage:g} / {params.rung_count} × 归一化马丁权重"
            f"（m={params.martin_mult:g}{'，等权' if params.martin_mult == 1 else '，深档加倍'}）；"
            f"总名义帽 = 权益 × {params.max_total_leverage:g}（超限拒新档）；权益复利。"
        ),
        (
            f"强平边界：每根 bar 收盘标记权益 ≤ mmr({params.mmr:g})×总名义 → 全部按收盘 taker+滑点强平，回测终止。"
            f"费用：进场/TP maker {params.fee_maker:g}，强平 taker {params.fee_taker:g} + {params.slippage_bps:g} bps。"
            f"资金费逐时点计入已实现权益（多头付正费率），单笔 pnl 不含资金费。"
        ),
        (
            f"{freq} {result.bars} 根（处理 {result.processed_bars}），"
            f"{result.first_open:%Y-%m-%d %H:%M} → {result.last_open:%Y-%m-%d %H:%M}。"
            f"平仓 {count}（TP {len(tp_trades)} / 强平 {len(liq_trades)}），"
            f"帽拒 {result.cap_rejects}，成本护栏跳过 {result.cost_skips}。"
        ),
        "",
        "| 笔数 | 胜率 | TP净盈亏 | 平均盈利/单 | 已实现收益 | 标记收益 | 已实现最大回撤 | 标记最大回撤 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        (
            f"| {count} | {(wins / count) if count else 0.0:.1%} | {_signed(tp_pnl)} | "
            f"{_signed(q_cash(avg_win))} | {realized_ret:+.2%} | {mark_ret:+.2%} | "
            f"{realized_dd:.2%} | {mark_dd:.2%} |"
        ),
        "",
        (
            f"已实现权益 {result.final_equity:.4f} / 标记权益 {result.final_mark_equity:.4f}"
            f"（初始 {result.initial_equity:.4f}）。两条曲线的差 = 未平浮亏，马丁的幻觉来源。"
        ),
        f"最大浮亏（逐 bar 已实现−标记）：{result.max_float_loss:.4f}",
        f"并发持仓峰值：{result.peak_concurrent}；总名义峰值：{result.peak_notional:.4f}",
        f"资金费合计：{_signed(result.funding_total)}",
        liq_text,
        inv_text,
    ]
    return "\n".join(lines)


def format_martin_scan(rows: Sequence[dict]) -> str:
    """tp_widths×max_total_leverage 扫描表。

    rows 每项：window/tp_widths/leverage/realized_ret/mark_ret/max_float_loss/
    liquidated(bool)/inventory_float(Decimal|None)。
    """
    lines = [
        "| 窗口 | tp_widths | 杠杆 | 已实现收益 | 标记收益 | 最大浮亏 | 强平 | 末库存浮亏 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | :---: | ---: |",
    ]
    for r in rows:
        inv = r.get("inventory_float")
        inv_text = _signed(q_cash(Decimal(str(inv)))) if inv is not None else "—"
        lines.append(
            f"| {r['window']} | {r['tp_widths']:g} | {r['leverage']:g} | "
            f"{r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
            f"{Decimal(str(r['max_float_loss'])):.2f} | "
            f"{'有' if r['liquidated'] else '无'} | {inv_text} |"
        )
    return "\n".join(lines)


def _max_drawdown(curve: Sequence[Decimal]) -> float:
    """权益曲线峰谷最大回撤，占峰值的比例。已实现/标记两条曲线各自计算。"""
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


__all__ = ["format_martin_scan", "format_sox_martin_report"]