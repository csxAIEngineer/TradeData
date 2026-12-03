"""SOX 做多马丁网格 v0.6（channel 局部跟价几何 + v0.5 凯利资金层）单测。不连库。

覆盖（契约 v0.6 章节）：
- channel 档位跟价：mid 移动档位移动（entry == mid(entry_index) − k×width(entry_index)）
- channel+凯利尺寸：每档名义 = 预算×w_k/5（qty 向下取整 ≤ 预算）
- 进场门：总名义+新档 ≤ min(预算, 权益×lev)（帽拒/预算拒分别计数）
- deepest-first derisk（entry 最低先平，pnl 如实可负）+ 探针底仓恒>0 + 探针重进
- guard 日线护栏锁崩溃段新档（channel 下同样生效）；中性段放行
- TP = entry + tp_widths×width_at_entry 冻结（width 后续变化不改已成交目标）/跳空按 TP 价
- 凯利预算帽（≤0.5 权益）构造上不强平（深崩仍标记诚实）
- 资金费沿用 / 无前视（前缀逐笔/曲线/采样点一致）/ channel 下 reanchor 忽略
- 版本纪律：v06_params()=v0.6（日采样/全历史/无平滑）；v01..v05 预设完整复现旧版

v0.7 升级后 evaluated_params() 已是 v0.7 默认（三项平滑）；本文件全部用 v06_params() 预设。

channel TP = entry+width 离 mid 很近：崩穿多档后若当根 H 回到 mid 附近会当根做T。
需要持仓跨根的场景用「低开盘+低 H」的阴跌 bar 逐根接档（_mw 按已收完 bar 算 mid/width）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from dataprice.contracts import QTY_QUANT, q_px
from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import FundingEvent, run_sox_martin
from dataprice.strategy.sox_martin.grid import channel_rung_weights, channel_series
from dataprice.strategy.sox_martin.params import (
    v01_params,
    v02_params,
    v03_params,
    v04_params,
    v05_params,
    v06_params,
)
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def _bar(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(minutes=10 * i), o, h, l, c, 1.0)


def _freeze(trades) -> list[tuple]:
    return [
        (
            t.rung, t.entry_index, t.exit_index, t.entry_ts.isoformat(), t.exit_ts.isoformat(),
            str(t.entry), str(t.exit), str(t.qty), str(t.target), t.reason,
            str(t.pnl), str(t.funding_paid), repr(t.leverage_used),
        )
        for t in trades
    ]


def _compact_params(**overrides):
    """紧凑凯利节奏（length=3 通道暖机 3 根、每 2 根采样、n≥2 过暖机）。"""
    base = dict(length=3, sample_interval_bars=2, min_samples=2)
    base.update(overrides)
    return v06_params(**base)


def _flat_bars(n: int, px: float = 100.0, start: int = 0) -> list[Candle]:
    return [_bar(start + i, px, px + 0.1, px - 0.1, px) for i in range(n)]


def _mw(bars: list[Candle], length: int = 3) -> tuple[float, float]:
    """下一根 bar 的 mid/width（只用已收完的最近 length 根，与 channel_series 同源）。"""
    w = bars[-length:]
    mid = sum((b.high + b.low) / 2 for b in w) / length
    width = (sum(b.high for b in w) - sum(b.low for b in w)) / length
    return mid, width


def _daily_flat(closes: list[float]) -> list[Candle]:
    """每天 144 根 10m，日内平盘（O=C=当日收盘，H/L ±0.1）。"""
    bars: list[Candle] = []
    for d, c in enumerate(closes):
        for j in range(144):
            bars.append(_bar(d * 144 + j, c, c + 0.1, c - 0.1, c))
    return bars


# --- channel 档位跟价（mid 移动档位移动） ---


def test_channel_rungs_follow_mid():
    bars = _flat_bars(6)  # mid=100 width=0.2 → 档 99.8/99.6/...
    bars.append(_bar(6, 100.0, 100.05, 99.5, 99.7))  # 下穿 down_1/down_2
    bars.append(_bar(7, 100.5, 110.1, 100.4, 110.0))  # 跳空穿 TP → 按 TP 价平
    bars.extend(_flat_bars(6, 110.0, start=8))  # mid 滚到 110
    bars.append(_bar(14, 110.0, 110.05, 109.5, 109.7))  # 新档位 109.8/109.6 下穿
    bars.append(_bar(15, 109.7, 109.75, 109.65, 109.7))
    bars.append(_bar(16, 110.5, 110.6, 110.4, 110.5))  # 跳空穿 TP → 新档两笔按 TP 价平
    bars.append(_bar(17, 110.5, 110.55, 110.45, 110.5))  # 垫一根（最后一根不开新档）
    result = run_sox_martin(bars, _compact_params())
    early = [t for t in result.trades if t.entry_index == 6]
    late = [t for t in result.trades if t.entry_index == 14]
    assert {t.entry for t in early} == {Decimal("99.8"), Decimal("99.6")}
    assert {t.entry for t in late} == {Decimal("109.8"), Decimal("109.6")}  # 档位跟着 mid 上移
    # 每笔进场价 == 进场根 mid − k×width（channel_series 同源，无前视）。
    points = channel_series(bars, length=3)
    for t in result.trades:
        k = int(t.rung.removeprefix("down_"))
        p = points[t.entry_index]
        assert p is not None
        # 与引擎同口径：_px = q_px(Decimal(format(x, ".10f")))，rung = q_px(mid − k×width)。
        mid_d = q_px(Decimal(format(p.mid, ".10f")))
        width_d = q_px(Decimal(format(p.width, ".10f")))
        assert t.entry == q_px(mid_d - k * width_d)


# --- channel+凯利尺寸：预算拆档 ---


def test_channel_kelly_sizing_splits_budget():
    bars = _flat_bars(6)
    bars.append(_bar(6, 100.0, 100.05, 39.98, 40.0))  # 崩穿五档（暖机预算 300 拆五档各 60）
    bars.extend(_flat_bars(3, 40.0, start=7))
    # tp_widths=50 把 TP 推远：崩溃根不当根做T，五档持仓跨根（尺寸检验不受做T干扰）。
    result = run_sox_martin(bars, _compact_params(tp_widths=50.0))
    first = [t for t in result.trades if t.entry_index == 6]
    assert len(first) == 5
    for t in first:
        # qty 向下取整：名义 ≤ 60（预算×w/5，等权 w=1）。
        assert t.qty == (Decimal("60") / t.entry).quantize(QTY_QUANT, rounding=ROUND_DOWN)
        assert t.qty * t.entry <= Decimal("60")
    assert sum((t.qty * t.entry for t in first), Decimal("0")) <= Decimal("300")


def test_channel_kelly_weights_direction():
    # channel 方向：k=1 顶档（最浅）/k=5 最深档；decay<1 顶档最大深档递减。
    w = channel_rung_weights(1.0, 0.85, 5)
    assert w[0] > w[1] > w[4]
    assert abs(sum(w) - Decimal("5")) < Decimal("1e-20")
    assert channel_rung_weights(1.0, 1.0, 5) == (Decimal("1"),) * 5
    # mult>1 深档加倍（v0.1 马丁方向）。
    w2 = channel_rung_weights(2.0, 1.0, 5)
    assert w2[4] > w2[0] and abs(sum(w2) - Decimal("5")) < Decimal("1e-20")


# --- 进场门：min(预算, 权益×lev) ---


def test_channel_entry_gate_cap_binding():
    # lev=0.05 → 帽 50 < 暖机预算 300：每档名义 60 > 帽 → 全部帽拒。
    bars = _flat_bars(6)
    bars.append(_bar(6, 100.0, 100.05, 39.98, 40.0))
    bars.extend(_flat_bars(3, 40.0, start=7))
    result = run_sox_martin(bars, _compact_params(max_total_leverage=0.05))
    assert result.trades == ()
    assert result.cap_rejects >= 5
    assert result.budget_rejects == 0  # 帽先于预算判定


def test_channel_entry_gate_budget_zero_rejects():
    # 暖机预算 0 + probe=0 → 每档名义 0 → 预算拒（网格无权自行扩预算）。
    bars = _flat_bars(6)
    bars.append(_bar(6, 100.0, 100.05, 39.98, 40.0))
    bars.extend(_flat_bars(3, 40.0, start=7))
    result = run_sox_martin(bars, _compact_params(warmup_pct=0.0, probe_pct=0.0))
    assert result.trades == ()
    assert result.budget_rejects >= 5
    assert result.cap_rejects == 0


def test_channel_kelly_budget_cap_prevents_liquidation():
    # 凯利预算 ≤ 0.5×参考权益：即使价格贴地，标记权益仍远高于 mmr×名义 → 不强平。
    # tp_widths=50 把 TP 推远，避免崩溃根当根做T（持仓跨根检验强平边界）。
    bars = _flat_bars(6)
    bars.append(_bar(6, 100.0, 100.05, 0.49, 0.5))  # 崩穿五档后贴地
    bars.extend(_flat_bars(4, 0.5, start=7))
    result = run_sox_martin(bars, v06_params(length=3, tp_widths=50.0))
    assert result.liquidation is None
    assert result.peak_notional <= Decimal("500")  # max_strategy_pct 帽
    inv = result.open_inventory
    assert inv is not None and inv.count == 5 and inv.floating_pnl < 0
    assert result.final_mark_equity > 0  # 诚实标记，不归零


# --- derisk deepest-first + 探针底仓 ---


def _crash_probe_bars() -> list[Candle]:
    """阴跌逐根接档（持仓跨根）→ 采样归零 derisk → 探针重进。

    bar6 低开盘接 down_5@99.0（H<目标 99.2 不做T）；bar7 mid 跟落后接 down_4；
    bar8 采样 n=2 样本 [0, 负] → f_raw=0 → 预算=探针 50 → deepest-first 减两档；
    bar9 探针预算 50 拆五档各 10 重进；bar10..13 零幅平盘收尾。
    """
    bars = _flat_bars(6)
    bars.append(_bar(6, 99.1, 99.15, 98.9, 99.0))  # 只穿 down_5=99.0，H<99.2 持仓
    mid7, w7 = _mw(bars)
    l4 = mid7 - 4 * w7  # bar7 的 down_4（mid 已跟落）
    bars.append(_bar(7, l4 + 0.02, l4 + 0.04, l4 - 0.3, l4 - 0.2))  # 穿 down_4，H<其目标
    c8 = bars[-1].close
    bars.append(_bar(8, c8, c8 + 0.005, c8 - 0.005, c8))  # 采样根：n=2 → 预算 50 → derisk
    mid9, w9 = _mw(bars)
    o9 = mid9 - 0.5 * w9
    # C=H：收盘在高位，避免 H→C 下行段对刚 TP 重新武装的档位二次进场。
    bars.append(_bar(9, o9, o9 + 0.01, mid9 - 5.5 * w9, o9 + 0.01))  # 探针重进五档
    # bar10 跳空把 down_1（目标高于 bar9 的 H）也 TP 掉；其后零幅平盘收尾。
    bars.append(_bar(10, 99.0, 99.05, 98.95, 99.0))
    bars.extend(_bar(i, 99.0, 99.0, 99.0, 99.0) for i in range(11, 14))
    return bars


def test_channel_derisk_deepest_first_then_probe_reentry():
    result = run_sox_martin(_crash_probe_bars(), _compact_params())
    derisks8 = [t for t in result.trades if t.reason == "derisk" and t.exit_index == 8]
    # entry 最低（最深）先平：down_4@≈98.81 → down_5@99.0。
    assert [t.rung for t in derisks8] == ["down_4", "down_5"]
    assert all(t.pnl < 0 for t in derisks8)  # 诚实兑现浮亏
    # 探针重进：bar9 五档各名义 ≤ 10（预算 50/5）。
    reentry = [t for t in result.trades if t.entry_index == 9]
    assert len(reentry) == 5
    assert all(t.qty * t.entry <= Decimal("10") for t in reentry)


def test_channel_probe_budget_always_positive():
    result = run_sox_martin(_crash_probe_bars(), _compact_params())
    pts = result.kelly_points
    assert pts  # channel 也有采样（基线=交易窗口第一根）
    # 过暖机后预算恒 ≥ 探针 50（永不彻底空仓）。
    assert all(p.budget >= Decimal("50") for p in pts if p.n_samples >= 2)
    assert result.final_budget is not None and result.final_budget >= Decimal("50")
    assert result.kelly_zero_count >= 1  # 负样本归零但预算不归零


def test_channel_kelly_samples_baseline_at_trade_start():
    # 采样基线 = 交易窗口第一根 bar（channel 无锚定根）；暖机段不采样。
    bars = _crash_probe_bars()
    result = run_sox_martin(bars, _compact_params(), trade_start=bars[6].open_ts)
    pts = result.kelly_points
    assert pts
    assert all(p.bar_index >= 6 and (p.bar_index - 6) % 2 == 0 for p in pts)
    assert result.trades and all(t.entry_index >= 6 for t in result.trades)


# --- guard 门（channel 下同样锁崩溃段新档） ---


def test_channel_guard_locks_crash_rungs():
    closes = [100.0 - d for d in range(12)]  # 100→89 单边下行，day10/11 锁
    bars = _daily_flat(closes)
    i = len(bars)
    bars.append(_bar(i, 89.0, 89.1, 17.0, 18.0))  # 崩穿全部跟价档位
    bars.append(_bar(i + 1, 18.0, 18.1, 17.9, 18.0))
    result = run_sox_martin(bars, v06_params(), trade_start=bars[11 * 144].open_ts)
    assert result.trades == ()
    assert result.gate_rejects >= 5
    assert result.budget_rejects == 0 and result.cap_rejects == 0  # guard 先于预算/帽


def test_channel_guard_neutral_passes_early_days():
    bars = _daily_flat([100.0] * 3)  # <10 根已收完日线 → 中性放行
    i = len(bars)
    bars.append(_bar(i, 100.0, 100.05, 99.5, 99.7))  # 下穿 down_1/down_2（红盘 H→L 接档）
    bars.append(_bar(i + 1, 99.7, 99.75, 99.65, 99.7))
    bars.append(_bar(i + 2, 100.5, 100.6, 100.4, 100.5))  # 跳空穿 TP
    bars.append(_bar(i + 3, 100.5, 100.55, 100.45, 100.5))
    result = run_sox_martin(bars, v06_params())
    assert result.gate_rejects == 0
    assert len([t for t in result.trades if t.entry_index == i]) == 2


# --- TP width 冻结 / 跳空 ---


def test_channel_tp_width_frozen_and_gap_exit():
    # 宽通道（width=2）进场 down_1@98 → TP=100 冻结；随后 width 缩到 0.2 不改目标。
    # min_samples=10：短序列全程暖机，不触发 derisk 干扰持仓。
    bars = [_bar(i, 100.0, 101.0, 99.0, 100.0) for i in range(3)]
    bars.append(_bar(3, 100.0, 100.5, 97.5, 98.0))  # 下穿 down_1=98（width_at_entry=2）
    bars.extend(_bar(i, 98.0, 98.1, 97.9, 98.0) for i in range(4, 9))  # 窄通道
    bars.append(_bar(9, 101.0, 101.1, 100.9, 101.0))  # 开盘跳空穿 TP
    result = run_sox_martin(bars, _compact_params(min_samples=10))
    entries = [t for t in result.trades if t.entry_index == 3]
    assert len(entries) == 1
    t = entries[0]
    assert t.entry == Decimal("98") and t.target == Decimal("100")  # entry + 1.0×width_at_entry
    assert t.reason == "target" and t.exit == Decimal("100")  # 跳空按 TP 价（不是 101）
    assert t.exit_index == 9
    # width 已缩到 0.2（bar8 通道），冻结目标仍是 100。
    p = channel_series(bars, length=3)[8]
    assert p is not None and abs(p.width - 0.2) < 1e-9


# --- 资金费沿用 ---


def test_channel_kelly_funding_still_accrues():
    # 阴跌 bar 只接 down_3@99.4（H=99.55 < 目标 99.6，持仓跨根）；资金费逐时点扣。
    bars = _flat_bars(6)
    bars.append(_bar(6, 99.5, 99.55, 99.3, 99.4))
    bars.extend(_bar(i, 99.4, 99.42, 99.38, 99.4) for i in range(7, 10))
    bars.append(_bar(10, 100.5, 100.6, 100.4, 100.5))  # 跳空穿 TP
    events = [FundingEvent(ts=bars[8].open_ts, rate=Decimal("0.001"), mark=Decimal("100"))]
    result = run_sox_martin(bars, _compact_params(min_samples=10), funding=events)
    assert result.funding_total > 0
    tps = [t for t in result.trades if t.reason == "target"]
    assert tps and all(t.funding_paid > 0 for t in tps)


# --- 无前视 / reanchor 忽略 ---


def test_no_lookahead_v06_prefix():
    bars = _crash_probe_bars()
    params = _compact_params()
    cut = 9  # 前缀最后一根（bar8）是采样根，无新进场 → 前缀/全量逐笔一致
    full = run_sox_martin(bars, params)
    prefix = run_sox_martin(bars[:cut], params)
    overlap = [t for t in full.trades if t.exit_index < cut and t.entry_index < cut - 1]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:cut]
    assert prefix.kelly_points == tuple(p for p in full.kelly_points if p.bar_index < cut)


def test_channel_reanchor_ignored():
    bars = _crash_probe_bars()
    a = run_sox_martin(bars, _compact_params(reanchor=True))
    b = run_sox_martin(bars, _compact_params(reanchor=False))
    assert _freeze(a.trades) == _freeze(b.trades)
    assert a.mark_curve == b.mark_curve
    assert a.kelly_points == b.kelly_points
    assert a.reanchors == 0 and b.reanchors == 0  # channel 无锚可重
    assert a.anchor_price is None and a.rung_levels == ()


# --- 版本纪律 ---


def test_v06_defaults_and_old_presets():
    p = v06_params()
    assert p.version == "v0.6"
    assert p.range_mode == "channel" and p.kelly_enabled is True
    assert p.probe_pct == 0.05 and p.exposure_floor == 0.10
    assert p.gate_mode == "guard" and p.tp_widths == 1.0
    assert p.max_total_leverage == 3.0
    assert p.sample_interval_bars == 144 and p.kelly_fraction == 0.5
    # v0.7 平滑关闭钉：v0.6 = 日采样/全历史/无平滑。
    assert p.kelly_window == 0 and p.kelly_ema_lambda == 0.0
    assert p.min_samples == 10 and p.warmup_pct == 0.30 and p.max_strategy_pct == 0.5
    # v0.1 = channel + 凯利关 + lev1；v0.2-v0.5 = full + lev1 + 各自凯利配置。
    assert v01_params().range_mode == "channel" and v01_params().kelly_enabled is False
    assert v01_params().max_total_leverage == 1.0
    for preset in (v02_params, v03_params, v04_params, v05_params):
        q = preset()
        assert q.range_mode == "full" and q.max_total_leverage == 1.0
    assert v02_params().kelly_enabled is False
    for preset in (v01_params, v02_params, v03_params, v04_params):
        assert preset().probe_pct == 0.0 and preset().exposure_floor == 0.0
    assert v05_params().probe_pct == 0.05 and v05_params().exposure_floor == 0.10
    assert v05_params().version == "v0.5"
    # 预设可覆盖。
    assert v06_params(max_total_leverage=1.0).max_total_leverage == 1.0
    assert v05_params(range_mode="channel").range_mode == "channel"