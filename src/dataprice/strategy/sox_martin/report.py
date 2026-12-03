"""SOX 做多马丁网格的文字结果与扫描表（v0.1/v0.2 tp×杠杆 / v0.3 凯利预算层 / v0.4 利润优化）。

马丁专用口径：**必须同时报已实现曲线和标记曲线**。已实现只平盈利单，永远漂亮；
标记含浮亏，是真实风险。两条曲线的差就是马丁的幻觉来源。
v0.2 报告标注版本 + 锚定价 P0 + 固定档位表（价格/预留预算/qty/TP）。
v0.3 加凯利预算曲线关键点、f_used 末值、凯利归零次数、budget_rejects、derisk 次数/
已实现亏损、标记 Calmar（年化收益/标记最大回撤，按 10m bar 数年化）。
v0.4 报告 guard 门/ATR TP/放宽冷启动/reanchor 口径；``format_martin_v04_scan``
加单笔均利/预算max/门拒列（W1-W5 观察）。
v0.7 报告披露三项平滑（滚动窗/周采样/f_ema，非零才显示，旧预设报告一字不动）；
``format_martin_v07_scan`` 加月均单/预算切换列（三资产同扫观察）。
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Sequence

from dataprice.contracts import QTY_QUANT, q_cash
from dataprice.strategy.sox_martin.backtest import SoxMartinResult
from dataprice.strategy.sox_martin.grid import tp_price
from dataprice.strategy.sox_martin.params import (
    GUARD_DRIFT_DAYS,
    GUARD_SMA,
    SoxMartinParams,
    evaluated_params,
)

# 10m bar 年化：365×24×6 = 52560 根/年。
BARS_PER_YEAR = 365 * 24 * 6


def mark_calmar(result: SoxMartinResult) -> tuple[float, float | None]:
    """标记口径年化收益与 Calmar（年化收益/标记最大回撤）。

    年化按 10m bar 数：(末标记/初始)^(52560/处理bar数) − 1。末标记≤0 或 bar 数 0 →
    年化 None；标记回撤 0 → Calmar None（无回撤不定义）。
    """
    n = len(result.mark_curve)
    if n <= 0 or result.initial_equity <= 0 or result.final_mark_equity <= 0:
        return 0.0, None
    total = float(result.final_mark_equity / result.initial_equity)
    annual = total ** (BARS_PER_YEAR / n) - 1.0
    dd = _max_drawdown(result.mark_curve)
    calmar = annual / dd if dd > 0 else None
    return annual, calmar


def format_sox_martin_report(
    result: SoxMartinResult, params: SoxMartinParams | None = None, *, freq: str = "10m"
) -> str:
    params = params or evaluated_params()
    trades = result.trades
    tp_trades = [t for t in trades if t.reason == "target"]
    liq_trades = [t for t in trades if t.reason == "liquidation"]
    derisk_trades = [t for t in trades if t.reason == "derisk"]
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

    if params.range_mode == "full":
        p0_text = f"{result.anchor_price:.6f}" if result.anchor_price is not None else "未锚定"
        anchor_note = (
            f"reanchor=True：空仓+门健康+收盘>锚时锚上移重建梯（重锚 {result.reanchors} 次，"
            f"凯利样本/预算延续）"
            if params.reanchor
            else "固定不重锚"
        )
        gate_note = {
            "none": "无斜率门、无日线护栏、无 pause。",
            "ema": f"ema 门：EMA{params.ema_fast}≥EMA{params.ema_slow} 且 close≥EMA{params.ema_slow} 才许新档。",
            "guard": (
                f"guard 门：日线 close<SMA{GUARD_SMA} 且 {GUARD_DRIFT_DAYS} 日漂移<0 锁全部新档"
                f"（只用已收完日线，不足 {GUARD_SMA} 根中性放行；拒 {result.gate_rejects}）。"
            ),
        }[params.gate_mode]
        anchor_text = (
            f"锚定 P0 = {p0_text}（交易窗口第一根 bar 收盘，{anchor_note}）；"
            f"档位 down_1..down_{params.rung_count} = P0 × ladder_fractions"
            f"（{'/'.join(f'{f:g}' for f in params.ladder_fractions)}），覆盖 0→P0 全范围，"
            f"顶档=P0 开局即成交，不随 mid/width 滚动。路径下穿 maker 买入，每档一笔，"
            f"TP 后同档位价重新武装，新下穿再进（做T循环）。{gate_note}"
        )
        if params.tp_mode == "atr":
            tp_text = (
                f"TP = entry + max({params.tp_pct:g}×entry, ATR14_at_entry×{params.atr_tp_mult:g})"
                f"（ATR 价格单位，10m TR Wilder 递推，进场用前一根收盘后的 ATR，冻结于成交，maker；"
                f"ATR 未就绪回退 pct 距离）；开盘跳空穿 TP 按 TP 价。"
                f"成本护栏：TP 距离 ≥ {params.cost_multiple:g}×(maker+maker)×entry。"
            )
        else:
            tp_text = (
                f"TP = entry × (1 + {params.tp_pct:g})（冻结，maker）；开盘跳空穿 TP 按 TP 价。"
                f"成本护栏：TP 距离 ≥ {params.cost_multiple:g}×(maker+maker)×entry。"
            )
        if params.kelly_enabled:
            size_text = (
                f"尺寸（凯利开启）：每档名义 = min(当前凯利预算 × 权重/{params.rung_count}, 固定预留 "
                f"初始权益×{params.max_total_leverage:g}/{params.rung_count})；qty = 名义/档位价（向下取整）；"
                f"权重均值 1（weight_decay={params.weight_decay:g}，顶档最大深档衰减）；"
                f"总名义帽 = 初始权益×{params.max_total_leverage:g}（预留上限）与凯利预算双重约束；"
                f"强平检查仍用当前标记权益。"
            )
        else:
            size_text = (
                f"尺寸：每档预算 = 初始权益 × {params.max_total_leverage:g} / {params.rung_count}"
                f"（锚定时固定，TP 利润复利进权益但不改预留预算）；qty = 档预算/档位价（向下取整，深档同币量更大）；"
                f"总名义帽 = 初始权益（锚定时）× {params.max_total_leverage:g}（固定，预留保证："
                f"资金费/浮亏造成的权益微降不拒预留档；强平检查仍用当前标记权益）。"
            )
    else:
        if params.kelly_enabled:
            # v0.6 channel + 凯利层：局部跟价几何 + v0.5 资金层。
            gate_note = {
                "none": "无门（纯马丁）。",
                "ema": f"ema 门：EMA{params.ema_fast}≥EMA{params.ema_slow} 且 close≥EMA{params.ema_slow} 才许新档。",
                "guard": (
                    f"guard 门：日线 close<SMA{GUARD_SMA} 且 {GUARD_DRIFT_DAYS} 日漂移<0 锁全部新档"
                    f"（只用已收完日线，不足 {GUARD_SMA} 根中性放行；拒 {result.gate_rejects}）。"
                ),
            }[params.gate_mode]
            anchor_text = (
                f"通道 mid/width = SMA{params.length} 前移一根（无前视）；买档 down_1..down_{params.rung_count} "
                f"= mid − k×width **每根重算（局部跟价，v0.1 几何）**，路径下穿 maker 买入，每档一笔，"
                f"TP 后重新武装需新下穿（做T循环）。{gate_note}"
                f"channel 不需要 reanchor（mid 自然跟价，reanchor 参数忽略）。"
            )
            size_text = (
                f"尺寸（凯利开启）：每档名义 = 当前凯利预算 × 权重/{params.rung_count}"
                f"（channel 方向：k=1 顶档/k={params.rung_count} 最深档，weight_decay={params.weight_decay:g}，"
                f"decay<1 顶档最大深档递减）；qty = 名义/档位价（向下取整）；"
                f"进场门 总名义+新档 ≤ min(预算, 权益×{params.max_total_leverage:g})；"
                f"名义>预算×{1 + params.rebalance_buffer:g} → deepest-first derisk；"
                f"预算恒≥探针（probe_pct={params.probe_pct:g}）。强平检查仍用当前标记权益。"
            )
        else:
            anchor_text = (
                f"通道 mid/width = SMA{params.length} 前移一根（无前视）；买档 down_1..down_{params.rung_count}，"
                f"路径下穿 maker 买入，每档一笔，TP 后重新武装需新下穿（做T循环）。"
                f"无斜率门、无日线护栏、无 pause。"
            )
            size_text = (
                f"尺寸：每档名义 = 权益 × {params.max_total_leverage:g} / {params.rung_count} × 归一化马丁权重"
                f"（m={params.martin_mult:g}{'，等权' if params.martin_mult == 1 else '，深档加倍'}）；"
                f"总名义帽 = 权益 × {params.max_total_leverage:g}（超限拒新档）；权益复利。"
            )
        tp_text = (
            f"TP = entry + {params.tp_widths:g}×width_at_entry（冻结，maker）；开盘跳空穿 TP 按 TP 价。"
            f"成本护栏：TP 距离 ≥ {params.cost_multiple:g}×(maker+maker)×entry。"
        )
    rung_table: list[str] = []
    if params.range_mode == "full" and result.rung_levels:
        table_title = (
            "固定档位表（预留预算为参考上限；凯利开启时实际每档名义=min(当前预算×权重/5, 预留)）："
            if params.kelly_enabled
            else "固定档位表（预留预算锚定时固定）："
        )
        if params.tp_mode == "atr":
            table_title = (
                table_title.rstrip("：")
                + "。TP 列为 pct 下限；实际 TP = entry + max(pct×entry, ATR14_at_entry×mult)，冻结于成交："
            )
        rung_table = [
            "",
            table_title,
            "| 档位 | 价格 | 预留预算 | qty | TP |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
        for k, (level, budget) in enumerate(
            zip(result.rung_levels, result.rung_budgets), start=1
        ):
            # 与引擎一致：向下取整保证名义 ≤ 预算（预留保证语义）。
            qty = (budget / level).quantize(QTY_QUANT, rounding=ROUND_DOWN)
            target = tp_price(level, level * Decimal(str(params.tp_pct)))
            rung_table.append(
                f"| down_{k} | {level:.6f} | {q_cash(budget):.4f} | {qty} | {target:.6f} |"
            )

    lines = [
        f"SOX 做多马丁网格 {params.version}：只做多、永不止损、每单独立 TP、全仓强平建模。",
        anchor_text,
        tp_text,
        size_text,
        *rung_table,
        (
            f"强平边界：每根 bar 收盘标记权益 ≤ mmr({params.mmr:g})×总名义 → 全部按收盘 taker+滑点强平，回测终止。"
            f"费用：进场/TP maker {params.fee_maker:g}，强平 taker {params.fee_taker:g} + {params.slippage_bps:g} bps。"
            f"资金费逐时点计入已实现权益（多头付正费率），单笔 pnl 不含资金费。"
        ),
        (
            f"{freq} {result.bars} 根（处理 {result.processed_bars}），"
            f"{result.first_open:%Y-%m-%d %H:%M} → {result.last_open:%Y-%m-%d %H:%M}。"
            f"平仓 {count}（TP {len(tp_trades)} / 强平 {len(liq_trades)} / 减仓 {len(derisk_trades)}），"
            f"帽拒 {result.cap_rejects}，预算拒 {result.budget_rejects}，成本护栏跳过 {result.cost_skips}。"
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
    annual, calmar = mark_calmar(result)
    calmar_text = "—" if calmar is None else f"{calmar:.3f}"
    lines.append(
        f"标记口径年化收益（按 10m bar 数 {len(result.mark_curve)} 根年化）：{annual:+.2%}；"
        f"标记 Calmar（年化/标记最大回撤 {mark_dd:.2%}）：{calmar_text}。"
    )
    if params.kelly_enabled:
        lines.extend(_kelly_block(result, params))
    return "\n".join(lines)


def _kelly_block(result: SoxMartinResult, params: SoxMartinParams) -> list[str]:
    """v0.3 凯利预算层报告：配置 + 预算曲线关键点 + 归零/拒档/减仓统计。"""
    derisks = [t for t in result.trades if t.reason == "derisk"]
    derisk_pnl = q_cash(sum((t.pnl for t in derisks), Decimal("0")))
    pts = result.kelly_points
    f_used_text = "—" if result.final_f_used is None else f"{result.final_f_used:.4f}"
    budget_text = "—" if result.final_budget is None else f"{result.final_budget:.4f}"
    opt = []
    if params.weight_decay != 1.0:
        opt.append(f"weight_decay={params.weight_decay:g}（顶档最大深档衰减）")
    if params.gate_mode == "ema":
        opt.append(f"gate_mode=ema（EMA{params.ema_fast}≥EMA{params.ema_slow} 且 close≥EMA{params.ema_slow}，拒 {result.gate_rejects}）")
    elif params.gate_mode == "guard":
        opt.append(
            f"gate_mode=guard（日线 close<SMA{GUARD_SMA} 且 {GUARD_DRIFT_DAYS} 日漂移<0 锁新档，"
            f"只用已收完日线，拒 {result.gate_rejects}）"
        )
    if params.tp_mode == "atr" and params.range_mode == "full":
        opt.append(f"tp_mode=atr（TP距离=max(pct×entry, ATR14×{params.atr_tp_mult:g})，冻结于成交）")
    if params.reanchor:
        if params.range_mode == "channel":
            opt.append("reanchor 在 channel 下忽略（mid 自然跟价，无需重锚）")
        else:
            health = "护栏未锁" if params.gate_mode == "guard" else "趋势健康"
            opt.append(f"reanchor=True（空仓+{health}锚上移，重锚 {result.reanchors} 次）")
    opt_text = "；可选层：" + "，".join(opt) if opt else "；可选层：默认（等权/无门/不重锚）"
    # v0.5 修复披露（probe/floor 非零才显示；旧预设报告一字不动）。
    v05_parts = []
    if params.probe_pct > 0:
        v05_parts.append(
            f"probe_pct={params.probe_pct:g}（永久探针底仓：过暖机后预算=参考权益×"
            f"min({params.max_strategy_pct:g}, max(f_used, {params.probe_pct:g}))，f_used=0 仍恒>0，"
            f"样本持续、正期望段可重新放大；与文章「答案可以是零」有意偏离）"
        )
    if params.exposure_floor > 0:
        v05_parts.append(
            f"exposure_floor={params.exposure_floor:g}（unit_r 分母=max(avg_exposure, 地板)，"
            f"阻止小敞口噪声放大；原始 avg_exposure<1e-6 仍跳过）"
        )
    v05_text = "；v0.5 修复：" + "，".join(v05_parts) if v05_parts else ""
    # v0.7 平滑披露（window/λ 非零才显示；旧预设报告一字不动）。
    v07_parts = []
    if params.kelly_window > 0:
        v07_parts.append(
            f"kelly_window={params.kelly_window}（滚动样本窗：经验凯利只用最近 "
            f"{params.kelly_window} 个 unit_r，n/confidence 按参与估计样本数，更快忘记旧崩溃）"
        )
    if params.kelly_ema_lambda > 0:
        v07_parts.append(
            f"kelly_ema_lambda={params.kelly_ema_lambda:g}（f_ema=(1-λ)×f_raw+λ×f_ema_prev，"
            f"首点=f_raw；f_used=min({params.max_strategy_pct:g}, f_ema×{params.kelly_fraction:g}×confidence)，"
            f"预算渐变而非猛跳；探针仍兜底，归零计数按原始 f_raw）"
        )
    v07_text = "；v0.7 平滑：" + "，".join(v07_parts) if v07_parts else ""
    if params.range_mode == "channel":
        size_gate_text = (
            f"每档名义=预算×权重/{params.rung_count}（channel 跟价档位）；"
            f"进场门≤min(预算, 权益×{params.max_total_leverage:g})"
        )
    else:
        size_gate_text = (
            f"每档名义=min(预算×权重/{params.rung_count}, 固定预留)；进场门≤min(预算,预留帽)"
        )
    lines = [
        "",
        (
            f"凯利预算层：每 {params.sample_interval_bars} 根采样标记权益→unit_r→经验凯利"
            f"（f∈[0,1] 步长 0.01）；f_used=min({params.max_strategy_pct:g}, f_raw×{params.kelly_fraction:g}×min(1,n/{2 * params.min_samples}))；"
            f"n<{params.min_samples} 暖机预算=初始权益×{params.warmup_pct:g}；"
            f"{size_gate_text}；"
            f"名义>预算×{1 + params.rebalance_buffer:g} → deepest-first taker+滑点减仓{opt_text}{v05_text}{v07_text}。"
        ),
        (
            f"凯利采样点 {len(pts)}；f_used 末值 {f_used_text}；末预算 {budget_text}；"
            f"凯利归零（f_raw=0）{result.kelly_zero_count} 次；预算拒档 budget_rejects={result.budget_rejects}"
            f"（帽拒 cap_rejects={result.cap_rejects}）。"
        ),
        (
            f"减仓 derisk：{len(derisks)} 笔，已实现盈亏 {_signed(derisk_pnl)}"
            f"（亏损笔 {sum(1 for t in derisks if t.pnl < 0)}）——已实现曲线不再 100% 胜率的诚实代价。"
        ),
    ]
    if pts:
        # 预算曲线关键点：首/暖机达标首点/最小/最大/末。
        warm = next((p for p in pts if p.n_samples >= params.min_samples), None)
        pmin = min(pts, key=lambda p: p.budget)
        pmax = max(pts, key=lambda p: p.budget)
        key = [pts[0]]
        if warm is not None and warm is not pts[0]:
            key.append(warm)
        if pmin not in key:
            key.append(pmin)
        if pmax not in key:
            key.append(pmax)
        if pts[-1] not in key:
            key.append(pts[-1])
        lines.extend([
            "",
            "凯利预算曲线关键点：",
            "| bar | 时刻(UTC) | n | f_raw | f_used | 预算 | 采样标记 | 采样名义 | 减仓笔 |",
            "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for p in key:
            lines.append(
                f"| {p.bar_index} | {p.ts:%Y-%m-%d %H:%M} | {p.n_samples} | {p.f_raw:.2f} | "
                f"{p.f_used:.4f} | {p.budget:.4f} | {p.mark_equity:.4f} | {q_cash(p.notional):.4f} | {p.derisk_closed} |"
            )
    return lines


def format_martin_scan(rows: Sequence[dict]) -> str:
    """TP×max_total_leverage 扫描表。v0.1 行带 tp_widths；v0.2 行带 tp_pct。

    rows 每项：window/tp_widths 或 tp_pct/leverage/realized_ret/mark_ret/max_float_loss/
    liquidated(bool)/inventory_float(Decimal|None)。
    """
    use_pct = bool(rows) and "tp_pct" in rows[0]
    tp_header = "tp_pct" if use_pct else "tp_widths"
    lines = [
        f"| 窗口 | {tp_header} | 杠杆 | 已实现收益 | 标记收益 | 最大浮亏 | 强平 | 末库存浮亏 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | :---: | ---: |",
    ]
    for r in rows:
        inv = r.get("inventory_float")
        inv_text = _signed(q_cash(Decimal(str(inv)))) if inv is not None else "—"
        tp_text = f"{r['tp_pct']:.0%}" if use_pct else f"{r['tp_widths']:g}"
        lines.append(
            f"| {r['window']} | {tp_text} | {r['leverage']:g} | "
            f"{r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
            f"{Decimal(str(r['max_float_loss'])):.2f} | "
            f"{'有' if r['liquidated'] else '无'} | {inv_text} |"
        )
    return "\n".join(lines)


def format_martin_kelly_scan(rows: Sequence[dict]) -> str:
    """v0.3 变体对照表（文章 §9 基线纪律）。

    rows 每项：window/variant/realized_ret/mark_ret/mark_dd/derisk_count/derisk_loss/
    kelly_zero/trades/win_rate/liquidated(bool)。买入持有对照行 variant="买入持有"，
    只填 realized_ret/mark_ret（=持有收益），其余统计置 None → 显示 "—"。
    """
    lines = [
        "| 窗口 | 变体 | 已实现收益 | 标记收益 | 标记回撤 | derisk笔/亏损 | 凯利归零 | 笔数 | 胜率 | 强平 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for r in rows:
        if r.get("trades") is None:  # 买入持有对照
            lines.append(
                f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
                f"— | — | — | — | — | — |"
            )
            continue
        dl = r.get("derisk_loss")
        dl_text = _signed(q_cash(Decimal(str(dl)))) if dl is not None else "—"
        lines.append(
            f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
            f"{r['mark_dd']:.2%} | {r['derisk_count']}/{dl_text} | {r['kelly_zero']} | "
            f"{r['trades']} | {r['win_rate']:.1%} | {'有' if r['liquidated'] else '无'} |"
        )
    return "\n".join(lines)


def format_martin_v04_scan(rows: Sequence[dict]) -> str:
    """v0.4 变体对照表（契约 v0.4 扫描列：W1-W5 观察）。

    rows 每项：window/variant/realized_ret/mark_ret/mark_dd/trades/win_rate/
    avg_profit（TP 单笔均利，Decimal）/budget_max（Decimal）/kelly_zero/
    derisk_loss（Decimal，可 None）/gate_rejects。买入持有对照行 trades=None → "—"。
    """
    lines = [
        "| 窗口 | 变体 | 已实现收益 | 标记收益 | 标记回撤 | 笔数 | 胜率 | 单笔均利 | 预算max | 归零次数 | derisk亏损 | 门拒次数 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        if r.get("trades") is None:  # 买入持有对照
            lines.append(
                f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
                f"— | — | — | — | — | — | — | — |"
            )
            continue
        dl = r.get("derisk_loss")
        dl_text = _signed(q_cash(Decimal(str(dl)))) if dl is not None else "—"
        lines.append(
            f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
            f"{r['mark_dd']:.2%} | {r['trades']} | {r['win_rate']:.1%} | "
            f"{_signed(q_cash(Decimal(str(r['avg_profit']))))} | {Decimal(str(r['budget_max'])):.2f} | "
            f"{r['kelly_zero']} | {dl_text} | {r['gate_rejects']} |"
        )
    return "\n".join(lines)


def format_martin_v05_scan(rows: Sequence[dict]) -> str:
    """v0.5 变体对照表（契约 v0.5 扫描列：瘫痪治愈观察）。

    rows 每项：window/variant/realized_ret/mark_ret/mark_dd/entries（总进场，含末库存）/
    kelly_zero/budget_min/budget_max（Decimal，采样点预算范围）/derisk_loss（Decimal，可 None）。
    买入持有对照行 entries=None → "—"。
    """
    lines = [
        "| 窗口 | 变体 | 已实现收益 | 标记收益 | 标记回撤 | 总进场 | 凯利归零 | 预算min-max | derisk亏 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        if r.get("entries") is None:  # 买入持有对照
            lines.append(
                f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
                f"— | — | — | — | — |"
            )
            continue
        dl = r.get("derisk_loss")
        dl_text = _signed(q_cash(Decimal(str(dl)))) if dl is not None else "—"
        bmin = Decimal(str(r["budget_min"]))
        bmax = Decimal(str(r["budget_max"]))
        lines.append(
            f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
            f"{r['mark_dd']:.2%} | {r['entries']} | {r['kelly_zero']} | "
            f"{bmin:.2f}-{bmax:.2f} | {dl_text} |"
        )
    return "\n".join(lines)


def format_martin_v07_scan(rows: Sequence[dict]) -> str:
    """v0.7 三资产对照表（契约 v0.7 扫描列：平滑治跳跃又保保护观察）。

    rows 每项：window/variant/realized_ret/mark_ret/mark_dd/entries（总进场，含末库存）/
    per_month/kelly_zero/budget_switches（采样点预算变化次数）/budget_min/budget_max
    （Decimal，采样点预算范围）/derisk_loss（Decimal，可 None）/derisk_n。
    买入持有对照行 entries=None → "—"。
    """
    lines = [
        "| 窗口 | 变体 | 已实现 | 标记 | 标记DD | 总进场 | 月均单 | 归零 | 预算切换 | 预算min-max | derisk亏 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        if r.get("entries") is None:  # 买入持有对照
            lines.append(
                f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
                f"— | — | — | — | — | — | — |"
            )
            continue
        dl = r.get("derisk_loss")
        dl_text = (
            f"{_signed(q_cash(Decimal(str(dl))))}（{r['derisk_n']}笔）" if dl is not None else "—"
        )
        bmin = Decimal(str(r["budget_min"]))
        bmax = Decimal(str(r["budget_max"]))
        lines.append(
            f"| {r['window']} | {r['variant']} | {r['realized_ret']:+.2%} | {r['mark_ret']:+.2%} | "
            f"{r['mark_dd']:.2%} | {r['entries']} | {r['per_month']:.1f} | {r['kelly_zero']} | "
            f"{r['budget_switches']} | {bmin:.0f}-{bmax:.0f} | {dl_text} |"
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


__all__ = [
    "format_martin_kelly_scan",
    "format_martin_scan",
    "format_martin_v04_scan",
    "format_martin_v05_scan",
    "format_martin_v07_scan",
    "format_sox_martin_report",
    "mark_calmar",
]