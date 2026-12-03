"""SOX 做多马丁网格 v0.4（guard 门 / ATR TP / 放宽冷启动 / reanchor 扩展）单测。不连库。

v0.5 升级后 evaluated_params() 已是 v0.5 默认（probe_pct=0.05/exposure_floor=0.10）；
本文件全部用 v04_params() 预设构造（钉 probe_pct=0/exposure_floor=0），v0.4 语义原样。

覆盖（契约 v0.4 章节四项改动）：
- guard 门：日线 close<SMA10 且 5 日漂移<0 锁全部新档 / 不足 10 根中性放行 /
  上行震荡放行 / 恢复后放行；只用已收完日线（复用 sox_channel.daily_guard_map）
- ATR TP：Wilder 种子与递推 / max(pct, ATR×mult) 语义 / 冻结于成交（后续 ATR 不改目标）/
  进场用前一根收盘后的 ATR（无前视）/ 未就绪回退 pct / tp_mode=pct 保留 v0.3 行为
- 冷启动参数联动：confidence=min(1,n/(2×min_samples)) 随 min_samples 联动 /
  暖机预算 300 拆档 / v0.4 默认与 v0.3 预设
- reanchor guard 条件：护栏未锁（中性）即可重锚（不要求 EMA 健康）/ 护栏锁住不重锚 /
  凯利样本与预算延续
- 无前视：guard+atr+reanchor 全开的前缀回测逐笔/曲线/采样点一致
- 参数校验：tp_mode / atr_tp_mult
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_channel.channel import daily_guard_map
from dataprice.strategy.sox_martin.backtest import run_sox_martin
from dataprice.strategy.sox_martin.grid import atr_update, true_range
from dataprice.strategy.sox_martin.kelly import kelly_budget, kelly_confidence, kelly_f_used
from dataprice.strategy.sox_martin.params import (
    SoxMartinParams,
    v04_params,
    v03_params,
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


def _daily_flat(closes: list[float]) -> list[Candle]:
    """每天 144 根 10m，日内平盘（O=C=当日收盘，H/L ±0.1）。"""
    bars: list[Candle] = []
    for d, c in enumerate(closes):
        for j in range(144):
            bars.append(_bar(d * 144 + j, c, c + 0.1, c - 0.1, c))
    return bars


# --- guard 门：daily_guard_map 口径（复用 sox_channel，只读） ---


def test_guard_map_locks_daily_downtrend():
    closes = [100.0 - d for d in range(12)]  # 100→89 单边下行
    bars = _daily_flat(closes)
    gmap = daily_guard_map(bars, bar_minutes=10, sma=10, drift_days=5)
    days = sorted({b.open_ts.astimezone(UTC).date() for b in bars})
    # 不足 10 根已收完日线 → 中性放行（day 0..9）。
    assert all(not gmap[d].long_blocked for d in days[:10])
    # day 10/11：last<SMA10 且 5 日漂移<0 → 锁买档。
    assert gmap[days[10]].long_blocked
    assert gmap[days[11]].long_blocked


def test_guard_map_neutral_insufficient_days():
    bars = _daily_flat([100.0, 99.0, 98.0, 97.0, 96.0])  # 只有 5 天
    gmap = daily_guard_map(bars, bar_minutes=10, sma=10, drift_days=5)
    assert all(not g.long_blocked for g in gmap.values())


def test_guard_map_passes_rising_oscillation():
    # 上行震荡：收盘围绕 SMA 上下穿，但 5 日漂移恒正 → 不锁（只挡崩溃，放行震荡）。
    closes = [100.0 + 0.5 * d + (1.0 if d % 2 else -1.0) for d in range(15)]
    bars = _daily_flat(closes)
    gmap = daily_guard_map(bars, bar_minutes=10, sma=10, drift_days=5)
    assert all(not g.long_blocked for g in gmap.values())


def test_guard_map_unlocks_after_recovery():
    closes = [100.0 - d for d in range(12)] + [90.0 + r for r in range(1, 11)]
    bars = _daily_flat(closes)
    gmap = daily_guard_map(bars, bar_minutes=10, sma=10, drift_days=5)
    days = sorted({b.open_ts.astimezone(UTC).date() for b in bars})
    assert gmap[days[11]].long_blocked  # 崩溃段锁
    assert not gmap[days[-1]].long_blocked  # 恢复段放行（last≥SMA10）


# --- guard 门：引擎集成 ---


def test_guard_gate_blocks_all_new_rungs_in_crash():
    closes = [100.0 - d for d in range(12)]
    bars = _daily_flat(closes)
    # 末日追加一根崩穿全部深档的 bar：guard 锁住 → 全部拒档计 gate_rejects。
    i = len(bars)
    bars.append(_bar(i, 89.0, 89.1, 17.0, 18.0))
    bars.append(_bar(i + 1, 18.0, 18.1, 17.9, 18.0))  # 最后一根不开新档，垫一根
    result = run_sox_martin(bars, v04_params(), trade_start=bars[11 * 144].open_ts)
    assert result.trades == ()
    assert result.open_inventory is None
    assert result.gate_rejects >= 5  # 顶档 + 4 深档全被护栏拒
    assert result.budget_rejects == 0  # guard 先于预算判定
    assert result.cap_rejects == 0


def test_guard_gate_neutral_passes_early_days():
    bars = _daily_flat([100.0] * 3)  # 3 天 < 10 根已收完日线 → 中性
    result = run_sox_martin(bars, v04_params())
    assert result.gate_rejects == 0
    inv = result.open_inventory
    assert inv is not None and inv.rungs == ("down_5",)  # 顶档开局成交
    # v0.4 暖机预算 300 → 顶档名义 60（qty 0.6）。
    assert inv.notional == Decimal("60.0000")


# --- ATR：纯函数（Wilder 口径） ---


def test_true_range_with_and_without_prev_close():
    assert true_range(105.0, 95.0, None) == 10.0  # 首根 H−L
    assert true_range(105.0, 95.0, 100.0) == 10.0
    assert true_range(105.0, 99.0, 90.0) == 15.0  # |H−C_prev| 跳空
    assert true_range(101.0, 95.0, 100.0) == 6.0  # |L−C_prev|


def test_atr_wilder_seed_and_recursion():
    atr, seed = None, 0.0
    for seen in range(13):
        atr, seed = atr_update(atr, seed, seen, 1.0, 14)
        assert atr is None  # 不足 14 根未就绪
    atr, seed = atr_update(atr, seed, 13, 1.0, 14)
    assert atr == pytest.approx(1.0)  # 第 14 根：简单均值种子
    atr, _ = atr_update(atr, seed, 14, 2.0, 14)
    assert atr == pytest.approx((1.0 * 13 + 2.0) / 14)  # Wilder 递推
    with pytest.raises(ValueError):
        atr_update(None, 0.0, 0, 1.0, 0)


# --- ATR TP：引擎 ---


def _atr_bars(warm_h: float, warm_l: float, rally_h: float) -> list[Candle]:
    bars = [_bar(i, 100.0, warm_h, warm_l, 100.0) for i in range(20)]  # 暖机建 ATR
    bars.append(_bar(20, 100.0, 100.4, 99.6, 100.0))  # 锚定根：顶档 100 进
    bars += [_bar(i, 100.0, 100.05, 99.95, 100.0) for i in range(21, 26)]  # ATR 收缩
    bars.append(_bar(26, 100.0, rally_h, 99.9, 100.0))  # 上穿 TP
    bars.append(_bar(27, 100.0, 100.1, 99.9, 100.0))
    return bars


def test_atr_tp_max_semantics_atr_branch_and_freeze():
    # 暖机 TR=10 → ATR=10 > pct 距离 5 → TP = 100+10×1.0 = 110。
    bars = _atr_bars(105.0, 95.0, 111.0)
    result = run_sox_martin(bars, v04_params(), trade_start=bars[20].open_ts)
    tp = [t for t in result.trades if t.reason == "target"]
    assert len(tp) == 1
    assert tp[0].entry == Decimal("100.000000")
    assert tp[0].target == Decimal("110.000000")  # ATR 分支胜出
    assert tp[0].exit == Decimal("110.000000")  # maker 按目标价
    # 冻结于成交：进场后 ATR 从 10 收缩（bars 21..25 TR=0.1），目标仍是 110。
    assert tp[0].exit_index == 26


def test_atr_tp_max_semantics_pct_branch():
    # 暖机 TR=1 → ATR=1 < pct 距离 5 → TP = 105（pct 分支，v0.3 行为）。
    bars = _atr_bars(100.5, 99.5, 106.0)
    result = run_sox_martin(bars, v04_params(), trade_start=bars[20].open_ts)
    tp = [t for t in result.trades if t.reason == "target"]
    assert len(tp) == 1
    assert tp[0].target == Decimal("105.000000")


def test_atr_tp_mult_scales_atr_distance():
    bars = _atr_bars(105.0, 95.0, 121.0)
    result = run_sox_martin(
        bars, v04_params(atr_tp_mult=2.0), trade_start=bars[20].open_ts
    )
    tp = [t for t in result.trades if t.reason == "target"]
    assert len(tp) == 1
    assert tp[0].target == Decimal("120.000000")  # 100 + 10×2.0


def test_atr_tp_not_ready_falls_back_to_pct():
    # 锚定在 bar 0（ATR 未就绪 <14 根）→ 回退 pct 距离。
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]
    bars.append(_bar(1, 100.0, 106.0, 99.8, 105.5))
    bars += [_bar(i, 105.5, 105.6, 105.4, 105.5) for i in range(2, 5)]
    result = run_sox_martin(bars, v04_params())
    tp = [t for t in result.trades if t.reason == "target"]
    assert len(tp) == 1
    assert tp[0].target == Decimal("105.000000")


def test_atr_tp_no_lookahead_uses_prior_bar_atr():
    # bar 0..19 TR=1 → ATR=1；bar 20 锚定进 100，TP=105（pct）。
    bars = [_bar(i, 100.0, 100.5, 99.5, 100.0) for i in range(20)]
    bars.append(_bar(20, 100.0, 100.4, 99.6, 100.0))
    # bar 21 巨幅 TR=60（H=160，prevC=100）：上穿 105 平旧仓；L=100.01 不触 100 → 无新进场。
    bars.append(_bar(21, 100.01, 160.0, 100.01, 100.01))
    # bar 22 新进场（重锚后顶档 100.01）：只能用 bar 21 收盘后的 ATR=(13×1+60)/14，
    # 不得含 bar 22 自身 TR。dist=5.214285… > pct 5.0005 → target=105.224286。
    bars.append(_bar(22, 100.01, 100.5, 99.6, 100.0))
    bars += [_bar(i, 100.0, 100.1, 99.9, 100.0) for i in range(23, 26)]
    result = run_sox_martin(bars, v04_params(), trade_start=bars[20].open_ts)
    assert len(result.trades) >= 1
    assert result.trades[0].target == Decimal("105.000000")  # 旧仓冻结
    assert result.reanchors == 1  # bar 21 收盘 100.01 > 锚 100，空仓+中性 → 重锚
    inv = result.open_inventory
    assert inv is not None and inv.rungs == ("down_5",)
    # 新仓目标 = 100.01 + ATR21；ATR20=(13×1+0.8)/14（bar 20 TR=0.8），
    # ATR21=(ATR20×13+60)/14（若前视当根 TR≈0.9 会退回 pct 105.0105）。
    atr20 = (13.0 * 1.0 + 0.8) / 14
    atr21 = (atr20 * 13 + 60.0) / 14
    expected = Decimal("100.01") + Decimal(str(atr21))
    # 让新仓 TP：bar 26 上穿 expected。
    bars.append(_bar(26, 100.0, float(expected) + 1.0, 99.9, 100.0))
    bars.append(_bar(27, 100.0, 100.1, 99.9, 100.0))
    result2 = run_sox_martin(bars, v04_params(), trade_start=bars[20].open_ts)
    tp = [t for t in result2.trades if t.reason == "target" and t.entry_index == 22]
    assert len(tp) == 1
    assert tp[0].target == expected.quantize(Decimal("0.000001"))


def test_tp_mode_pct_preserves_v03_behavior():
    bars = _atr_bars(105.0, 95.0, 111.0)
    v04_pct = v04_params(
        tp_mode="pct", gate_mode="none", reanchor=False,
        warmup_pct=0.10, min_samples=30, kelly_fraction=0.25,
    )
    a = run_sox_martin(bars, v04_pct, trade_start=bars[20].open_ts)
    b = run_sox_martin(bars, v03_params(), trade_start=bars[20].open_ts)
    assert _freeze(a.trades) == _freeze(b.trades)
    assert a.mark_curve == b.mark_curve
    assert a.kelly_points == b.kelly_points


# --- 冷启动参数联动 ---


def test_confidence_and_f_used_scale_with_min_samples():
    # confidence = min(1, n/(2×min_samples))：min_samples=10 → n=10 折扣一半。
    assert kelly_confidence(5, 10) == 0.25
    assert kelly_confidence(10, 10) == 0.5
    assert kelly_confidence(20, 10) == 1.0
    assert kelly_confidence(30, 30) == 0.5  # v0.3 口径不变
    # f_used = min(0.5, f_raw×0.5×confidence)（v0.4 半凯利）。
    assert kelly_f_used(1.0, 10, kelly_fraction=0.5, max_strategy_pct=0.5, min_samples=10) == 0.25
    assert kelly_f_used(1.0, 20, kelly_fraction=0.5, max_strategy_pct=0.5, min_samples=10) == 0.5
    assert kelly_f_used(1.0, 30, kelly_fraction=0.25, max_strategy_pct=0.5, min_samples=30) == 0.125


def test_warmup_budget_relaxed_to_300_and_splits():
    ref = Decimal("1000")
    assert kelly_budget(ref, 9, 0.9, min_samples=10, warmup_pct=0.30) == Decimal("300")
    assert kelly_budget(ref, 10, 0.25, min_samples=10, warmup_pct=0.30) == Decimal("250")
    # 引擎：暖机预算 300 拆五档各 60（qty 向下取整，合计恰 300）。
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))
    bars += [_bar(i, 20.0, 20.5, 19.5, 20.0) for i in range(2, 5)]
    result = run_sox_martin(bars, v04_params())
    assert result.final_budget == Decimal("300")
    inv = result.open_inventory
    assert inv is not None and inv.count == 5
    assert inv.notional == Decimal("300.0000")


def test_v04_defaults_and_v03_preset():
    p = v04_params()
    assert p.version == "v0.4"
    assert p.gate_mode == "guard" and p.tp_mode == "atr" and p.atr_tp_mult == 1.0
    assert p.warmup_pct == 0.30 and p.min_samples == 10 and p.kelly_fraction == 0.50
    assert p.reanchor is True and p.kelly_enabled is True
    q = v03_params()
    assert q.version == "v0.3"
    assert q.gate_mode == "none" and q.tp_mode == "pct" and q.reanchor is False
    assert q.warmup_pct == 0.10 and q.min_samples == 30 and q.kelly_fraction == 0.25
    # 预设可覆盖（不冲突）。
    assert v03_params(gate_mode="ema").gate_mode == "ema"
    assert v04_params(reanchor=False).reanchor is False


# --- reanchor guard 条件 ---


def _reanchor_guard_bars() -> list[Candle]:
    bars: list[Candle] = []
    price = 100.0
    for i in range(60):  # 下行暖机：EMA20 < EMA50（EMA 不健康）
        o = price
        c = o - 0.5
        bars.append(_bar(i, o, o + 0.1, c - 0.1, c))
        price = c
    bars.append(_bar(60, 70.0, 70.2, 69.5, 70.0))  # 锚定 70，顶档进（guard 中性）
    bars.append(_bar(61, 70.0, 76.0, 69.8, 75.5))  # TP 73.5 平 → 空仓，收盘 75.5 > 锚
    bars.append(_bar(62, 75.5, 75.7, 74.5, 75.0))  # 新梯顶档 75.5 再进
    bars += [_bar(i, 75.0, 75.2, 74.8, 75.0) for i in range(63, 71)]
    return bars


def test_reanchor_guard_neutral_does_not_require_ema_health():
    bars = _reanchor_guard_bars()
    # v0.4：guard 中性（<10 天）→ 空仓+收盘>锚即重锚，尽管 EMA 不健康。
    result = run_sox_martin(bars, v04_params(), trade_start=bars[60].open_ts)
    assert result.reanchors == 1
    assert result.anchor_price == Decimal("75.500000")
    assert result.gate_rejects == 0
    # 对照 v0.3（ema 健康判定）：同样数据不重锚。
    old = run_sox_martin(bars, v03_params(reanchor=True), trade_start=bars[60].open_ts)
    assert old.reanchors == 0
    assert old.anchor_price == Decimal("70.000000")


def test_reanchor_guard_blocked_does_not_reanchor():
    # 12 天下行 → day 11 护栏锁；空仓+收盘>锚也不重锚。
    closes = [100.0 - d for d in range(12)]
    bars = _daily_flat(closes)
    i = len(bars)
    bars.append(_bar(i, 89.0, 90.5, 88.9, 90.0))  # 收盘 90 > 锚 89，空仓（guard 拒档）
    bars.append(_bar(i + 1, 90.0, 90.2, 89.8, 90.0))
    result = run_sox_martin(bars, v04_params(), trade_start=bars[11 * 144].open_ts)
    assert result.trades == ()
    assert result.gate_rejects >= 1
    assert result.reanchors == 0
    assert result.anchor_price == Decimal("89.000000")


def test_reanchor_guard_continues_kelly_samples_and_budget():
    bars = _reanchor_guard_bars()
    params = v04_params(sample_interval_bars=3)
    result = run_sox_martin(bars, params, trade_start=bars[60].open_ts)
    assert result.reanchors == 1
    # 采样节奏相对原锚 60：63/66/69（重锚发生在 61，不打断）；暖机预算 300 延续。
    assert [p.bar_index for p in result.kelly_points] == [63, 66, 69]
    assert all(p.budget == Decimal("300") for p in result.kelly_points)
    assert result.final_budget == Decimal("300")


# --- 无前视：guard+atr+reanchor 全开 ---


def _guard_prefix_bars() -> list[Candle]:
    bars: list[Candle] = []
    for d in range(12):
        for j in range(144):
            i = d * 144 + j
            if d < 10:  # 震荡段：94↔106（TR≈12 → ATR 分支活跃），日收 106
                c = 94.0 if j % 2 == 0 else 106.0
                o = 106.0 if j % 2 == 0 else 94.0
                bars.append(_bar(i, o, max(o, c) + 0.5, min(o, c) - 0.5, c))
            elif d == 10:  # 崩溃日 1：106→90 日内渐跌（路径穿档）
                o = 106.0 - 16.0 * j / 144
                c = 106.0 - 16.0 * (j + 1) / 144
                bars.append(_bar(i, o, o + 0.05, c - 0.05, c))
            else:  # 崩溃日 2：90→80，日收 80 → day 11 护栏锁（last<SMA10 且漂移<0）
                o = 90.0 - 10.0 * j / 144
                c = 90.0 - 10.0 * (j + 1) / 144
                bars.append(_bar(i, o, o + 0.05, c - 0.05, c))
    return bars


def test_no_lookahead_guard_atr_reanchor_prefix():
    bars = _guard_prefix_bars()
    params = v04_params()
    cut = 11 * 144  # day 11 起点（护栏刚开始锁）
    full = run_sox_martin(bars, params)
    prefix = run_sox_martin(bars[:cut], params)
    overlap = [t for t in full.trades if t.exit_index < cut and t.entry_index < cut - 1]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:cut]
    assert prefix.kelly_points == tuple(p for p in full.kelly_points if p.bar_index < cut)
    assert prefix.gate_rejects == 0  # day 10 及以前护栏未锁
    assert full.gate_rejects > 0  # day 11 锁买档
    assert full.reanchors > 0 and prefix.reanchors > 0


# --- 参数校验 ---


def test_v04_params_validation():
    for bad in (
        {"tp_mode": "bogus"},
        {"atr_tp_mult": 0.0},
        {"atr_tp_mult": -1.0},
        {"gate_mode": "bogus"},
    ):
        with pytest.raises(ValueError):
            SoxMartinParams(**bad)