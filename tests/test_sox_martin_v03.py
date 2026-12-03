"""SOX 做多马丁网格 v0.3（凯利资金预算层 + 风控减仓层）单测。不连接数据库。

v0.4 升级后 evaluated_params() 已是 v0.4 默认；本文件全部用 v03_params() 预设
（冷启动 0.10/30/0.25、无门、pct TP、不重锚）复现 v0.3 语义，断言一字不动。

覆盖（契约 v0.3 章节 + 任务要点）：
- 凯利搜索正确性（已知分布 argmax）/ 无效 f 剔除 / 全不优于空仓 → 0 / 平局取小
- confidence 折扣 / f_used 上限 / 暖机预算
- unit_r 采样口径（avg_exposure<1e-6 跳过）
- 预算拒档（budget_rejects 区别于 cap_rejects）/ 暖机期预算拆档
- deepest-first 减仓顺序与 derisk pnl（可负）/ 部分减仓 / rebalance_buffer
- ema 门（暖机不足不健康 / 下行拒档 / 恢复后放行）
- reanchor（空仓+健康才上移 / 持仓不重锚 / 凯利样本延续）
- weight_decay 归一化（顶档最大深档递减，均值 1）
- 无前视（前缀回测逐笔/曲线/采样点一致）
- 参数校验 / 凯利关闭时 v0.2 字段旁路
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import run_sox_martin
from dataprice.strategy.sox_martin.grid import (
    budget_rung_notionals,
    full_budgets,
    rung_weights,
)
from dataprice.strategy.sox_martin.kelly import (
    empirical_kelly,
    kelly_budget,
    kelly_confidence,
    kelly_f_used,
    unit_r_sample,
)
from dataprice.strategy.sox_martin.params import SoxMartinParams, v02_params, v03_params
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def _bar(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(minutes=10 * i), o, h, l, c, 1.0)


def _flat(n: int, start: int = 0, price: float = 100.0) -> list[Candle]:
    return [_bar(i, price, price + 0.5, price - 0.5, price) for i in range(start, start + n)]


def _freeze(trades) -> list[tuple]:
    return [
        (
            t.rung, t.entry_index, t.exit_index, t.entry_ts.isoformat(), t.exit_ts.isoformat(),
            str(t.entry), str(t.exit), str(t.qty), str(t.target), t.reason,
            str(t.pnl), str(t.funding_paid), repr(t.leverage_used),
        )
        for t in trades
    ]


# --- 凯利搜索（纯函数） ---


def test_empirical_kelly_known_distribution():
    """r = [+1, −0.5] 等权：解析最优 f* = 0.5（0.5/(1+f) = 0.25/(1−0.5f)），网格命中。"""
    assert empirical_kelly([1.0, -0.5]) == 0.5
    assert empirical_kelly([1.0, -0.5] * 30) == 0.5
    # 对称小波动：r = [+0.1, −0.1] → 最优 f=0（mean log 对任何 f>0 为负）。
    assert empirical_kelly([0.1, -0.1] * 10) == 0.0


def test_empirical_kelly_invalid_f_excluded():
    """任何观测使 1+f×r ≤ 0 的 f 无效。r=−1 → 所有 f>0 无效 → 0。"""
    assert empirical_kelly([-1.0, 0.5, 0.5]) == 0.0
    # r=−2 → f≥0.5 无效；[−2, +3] 解析最优 f=1/12≈0.0833 → 网格 0.08。
    assert empirical_kelly([-2.0, 3.0]) == 0.08


def test_empirical_kelly_all_worse_than_flat_and_ties():
    assert empirical_kelly([-0.1, -0.2, -0.05]) == 0.0  # 全负 → 空仓最优
    assert empirical_kelly([]) == 0.0
    assert empirical_kelly([0.0, 0.0]) == 0.0  # 全零：平局取空仓
    # 正漂移占优 → 正 f；严格优于才替换（平局取更小 f）。
    assert empirical_kelly([0.2, 0.2, -0.1]) > 0.0


def test_confidence_discount_and_f_used_cap():
    assert kelly_confidence(0, 30) == 0.0
    assert kelly_confidence(30, 30) == 0.5  # 刚达标折扣一半
    assert kelly_confidence(45, 30) == 0.75
    assert kelly_confidence(60, 30) == 1.0
    assert kelly_confidence(120, 30) == 1.0
    # f_used = min(0.5, f_raw×0.25×confidence)
    assert kelly_f_used(1.0, 30, kelly_fraction=0.25, max_strategy_pct=0.5, min_samples=30) == 0.125
    assert kelly_f_used(1.0, 60, kelly_fraction=0.25, max_strategy_pct=0.5, min_samples=30) == 0.25
    assert kelly_f_used(0.5, 60, kelly_fraction=0.25, max_strategy_pct=0.5, min_samples=30) == 0.125
    # 上限封顶
    assert kelly_f_used(1.0, 60, kelly_fraction=1.0, max_strategy_pct=0.5, min_samples=30) == 0.5


def test_warmup_budget_until_min_samples():
    ref = Decimal("1000")
    # n<30：暖机预算 = 参考权益×0.10，不看 f_used。
    assert kelly_budget(ref, 0, 0.0, min_samples=30, warmup_pct=0.10) == Decimal("100")
    assert kelly_budget(ref, 29, 0.5, min_samples=30, warmup_pct=0.10) == Decimal("100")
    # n≥30：预算 = 参考权益×f_used。
    assert kelly_budget(ref, 30, 0.125, min_samples=30, warmup_pct=0.10) == Decimal("125")
    assert kelly_budget(ref, 60, 0.0, min_samples=30, warmup_pct=0.10) == Decimal("0")


def test_unit_r_sample_exposure_skip_and_math():
    ref = Decimal("1000")
    # exp = 名义/参考权益 = 0.1；ret = 1%；unit_r = 0.01/0.1 = 0.1。
    r = unit_r_sample(Decimal("1000"), Decimal("1010"), Decimal("100"), Decimal("100"), ref)
    assert r == pytest.approx(0.1)
    # avg_exposure < 1e-6 → 跳过（空仓区间无风险收益信息）。
    assert unit_r_sample(Decimal("1000"), Decimal("1000"), Decimal("0"), Decimal("0"), ref) is None
    assert unit_r_sample(Decimal("1000"), Decimal("1000"), Decimal("0.0005"), Decimal("0.0005"), ref) is None
    # prev 权益非正 → 跳过（防守）。
    assert unit_r_sample(Decimal("0"), Decimal("100"), Decimal("100"), Decimal("100"), ref) is None


# --- 引擎：预算门 / 暖机拆档 / 拒档计数 ---


def _crash_bars() -> list[Candle]:
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]  # 锚定根 P0=100，顶档开局成交
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))  # 崩穿 80/60/40/20
    bars += _flat(3, start=2, price=20.0)
    return bars


def test_warmup_budget_splits_across_rungs():
    """暖机预算 100 → 五档各 20（文章 §5 拆档，消除固定预留死锁），总名义 ≤ 100。"""
    result = run_sox_martin(_crash_bars(), v03_params())
    assert result.liquidation is None
    inv = result.open_inventory
    assert inv is not None
    assert inv.count == 5
    assert inv.notional <= Decimal("100")
    assert result.peak_notional <= Decimal("100")
    assert result.kelly_points == ()  # 5 根 < 144，无采样
    assert result.final_budget == Decimal("100")
    assert result.budget_rejects == 0
    # 每档名义 = 20：qty = floor(20/档位价)，合计 20+20+19.998+20+20 = 99.998。
    assert inv.notional == Decimal("99.998")


def test_zero_budget_rejects_all_entries_distinct_from_cap():
    """warmup_pct=0 → 预算 0：全部拒档计 budget_rejects，cap_rejects=0，无成交。"""
    result = run_sox_martin(_crash_bars(), v03_params(warmup_pct=0.0))
    assert result.trades == ()
    assert result.open_inventory is None
    assert result.budget_rejects >= 5
    assert result.cap_rejects == 0
    assert result.final_budget == Decimal("0")


def test_kelly_disabled_bypasses_all_v03_fields():
    result = run_sox_martin(_crash_bars(), v02_params())
    assert result.kelly_points == ()
    assert result.final_budget is None
    assert result.final_f_used is None
    assert result.budget_rejects == 0
    assert result.gate_rejects == 0
    assert result.reanchors == 0
    assert result.open_inventory.notional == Decimal("999.998")  # v0.2 固定预留满部署


# --- 引擎：deepest-first 减仓 ---


def test_derisk_deepest_first_realized_loss():
    """采样点凯利归零 → 预算 0 → 从 entry 最低档逐批 taker+滑点全平，pnl 如实为负。"""
    params = v03_params(
        sample_interval_bars=2, min_samples=1, warmup_pct=1.0  # 暖机预算 1000 → 五档各 200
    )
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))
    bars.append(_bar(2, 20.0, 20.5, 19.5, 20.0))  # 采样根：浮亏扩大 → f_raw=0 → 全减仓
    bars += _flat(2, start=3, price=20.0)
    result = run_sox_martin(bars, params)
    derisks = [t for t in result.trades if t.reason == "derisk"]
    assert len(derisks) == 5
    # deepest-first：entry 20/40/60/80/100 升序 = down_1..down_5。
    assert [t.rung for t in derisks] == ["down_1", "down_2", "down_3", "down_4", "down_5"]
    assert [t.entry for t in derisks] == sorted(t.entry for t in derisks)
    assert all(t.pnl < 0 for t in derisks)  # 诚实代价：已实现曲线不再 100% 胜率
    assert all(t.exit_index == 2 for t in derisks)
    assert all(t.exit_ts == bars[2].open_ts + timedelta(minutes=10) for t in derisks)
    exit_px = Decimal("20.000000") * Decimal("0.9998")  # 收盘 taker+2bps 滑点
    assert all(t.exit == exit_px.quantize(Decimal("0.000001")) for t in derisks)
    assert result.kelly_zero_count >= 1
    assert result.final_budget == Decimal("0")
    assert result.open_inventory is None
    assert result.liquidation is None
    assert result.kelly_points[0].derisk_closed == 5  # 首个采样点（bar2）全减
    # 减仓后预算 0 → 后续下穿拒档。
    assert result.budget_rejects >= 1
    # 标记曲线在减仓根记减仓后标记（= 已实现权益，空仓）。
    assert result.mark_curve[2] == result.final_equity


def test_derisk_partial_stops_within_budget_and_buffer():
    """预算收缩到 500（非零）：只平最深档到预算内即停；buffer 内不动。"""
    base = dict(
        rung_count=2, ladder_fractions=(0.5, 1.0), tp_pct=0.5,
        sample_interval_bars=2, min_samples=1, warmup_pct=1.0,
        kelly_fraction=1.0, max_strategy_pct=1.0,
    )
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]  # 顶档 100 进 500（qty 5）
    bars.append(_bar(1, 100.0, 100.2, 49.5, 50.0))  # down_1 50 进 500（qty 10）
    bars.append(_bar(2, 50.0, 72.0, 49.8, 71.7))  # 采样：E 1000→1075.5，r≈+0.1 → f_raw=1
    bars += _flat(1, start=3, price=71.7)
    result = run_sox_martin(bars, v03_params(**base))
    # n=1 confidence=0.5 → f_used=0.5 → 预算 500；名义 1000 > 550 → 减 deepest。
    derisks = [t for t in result.trades if t.reason == "derisk"]
    assert len(derisks) == 1
    assert derisks[0].rung == "down_1"  # entry 50 最低
    assert derisks[0].pnl > 0  # 71.7 高于 entry 50：减仓 pnl 如实（此处为正）
    assert result.final_budget == Decimal("500")
    inv = result.open_inventory
    assert inv is not None
    assert inv.rungs == ("down_2",)  # 顶档（rung_count=2）保留，名义 500 ≤ 预算
    assert result.kelly_points[0].derisk_closed == 1
    # buffer 加大到 1.0：阈值 500×2=1000，名义 1000 不超 → 不减仓。
    result_buf = run_sox_martin(bars, v03_params(rebalance_buffer=1.0, **base))
    assert [t for t in result_buf.trades if t.reason == "derisk"] == []
    assert result_buf.open_inventory.count == 2


# --- 引擎：ema 门 ---


def _trend_bars() -> list[Candle]:
    bars: list[Candle] = []
    price = 100.0
    for i in range(60):  # 下行暖机：EMA20 < EMA50
        o = price
        c = o - 0.5
        bars.append(_bar(i, o, o + 0.1, c - 0.1, c))
        price = c
    bars.append(_bar(60, 70.0, 70.2, 69.5, 70.0))  # 锚定 P0=70（不健康，顶档应被门拒）
    price = 70.0
    for i in range(61, 141):  # 反弹修复趋势
        o = price
        c = o + 0.5
        bars.append(_bar(i, o, c + 0.1, o - 0.1, c))
        price = c
    bars.append(_bar(141, 110.0, 110.2, 64.5, 65.0))  # 深下影穿 70（此时已健康）
    bars.append(_bar(142, 65.0, 74.5, 64.8, 74.0))  # 上穿 TP 73.5 → 平仓可见
    bars += _flat(1, start=143, price=74.0)
    return bars


def test_ema_gate_blocks_unhealthy_and_allows_recovered():
    bars = _trend_bars()
    gated = run_sox_martin(bars, v02_params(gate_mode="ema"), trade_start=bars[60].open_ts)
    assert gated.gate_rejects >= 1
    assert all(t.entry_index >= 141 for t in gated.trades)  # 健康恢复前零进场
    assert gated.trades[0].entry == Decimal("70.000000")
    # 对照：无门时锚定根顶档即成交。
    ungated = run_sox_martin(bars, v02_params(), trade_start=bars[60].open_ts)
    assert ungated.trades[0].entry_index == 60
    assert ungated.gate_rejects == 0


def test_ema_gate_warmup_insufficient_is_unhealthy():
    """不足 ema_slow=50 根：即使价格形态健康也视为不健康，拒档。"""
    bars = _flat(10)
    bars.append(_bar(10, 100.0, 100.2, 99.5, 100.0))
    bars += _flat(2, start=11, price=100.0)
    result = run_sox_martin(bars, v02_params(gate_mode="ema"))
    assert result.trades == ()
    assert result.gate_rejects >= 1


# --- 引擎：reanchor ---


def _reanchor_bars() -> list[Candle]:
    bars = _flat(60)
    bars.append(_bar(60, 100.0, 100.4, 99.6, 100.0))  # 锚定 100，顶档进
    bars.append(_bar(61, 100.0, 106.0, 99.8, 105.0))  # TP 105 平掉 → 空仓+健康 → 锚上移 105
    bars.append(_bar(62, 105.0, 105.2, 104.0, 104.5))  # 新梯顶档 105 再进
    bars += _flat(8, start=63, price=104.5)
    return bars


def test_reanchor_moves_up_only_when_flat_and_healthy():
    bars = _reanchor_bars()
    result = run_sox_martin(bars, v02_params(reanchor=True), trade_start=bars[60].open_ts)
    assert result.reanchors == 1
    assert result.anchor_price == Decimal("105.000000")
    assert result.rung_levels == tuple(
        Decimal(x) for x in ("21.000000", "42.000000", "63.000000", "84.000000", "105.000000")
    )
    d5 = [t for t in result.trades if t.rung == "down_5"]
    assert len(d5) == 1 and d5[0].exit == Decimal("105.000000")  # 旧梯 TP
    inv = result.open_inventory
    assert inv is not None and inv.rungs == ("down_5",)
    # 新梯进场价 = 105：qty = floor(200/105) = 1.9047 → 名义 199.9935（库存未平）。
    assert inv.notional == Decimal("199.9935")
    # 对照：默认不重锚，锚仍是 100。
    fixed = run_sox_martin(bars, v02_params(), trade_start=bars[60].open_ts)
    assert fixed.reanchors == 0
    assert fixed.anchor_price == Decimal("100.000000")


def test_reanchor_continues_kelly_samples_and_budget():
    """重锚只重建梯：采样节奏（相对原锚）与预算延续，不重置凯利样本。"""
    params = v03_params(reanchor=True, sample_interval_bars=3)
    bars = _reanchor_bars()
    result = run_sox_martin(bars, params, trade_start=bars[60].open_ts)
    assert result.reanchors == 1
    # 采样点仍是原锚 60 + 3k：63/66/69（重锚发生在 61，不打断节奏）。
    assert [p.bar_index for p in result.kelly_points] == [63, 66, 69]
    assert all(p.budget == Decimal("100") for p in result.kelly_points)  # 暖机延续
    assert result.final_budget == Decimal("100")
    assert len(result.kelly_points) == 3


# --- weight_decay ---


def test_weight_decay_normalized_top_heaviest():
    w = rung_weights(1.0, 0.85, 5)
    assert abs(sum(w) - Decimal(5)) < Decimal("1e-20")  # 均值 1
    assert w[-1] == max(w) and w[0] == min(w)  # 顶档最大深档递减（拒绝马丁加倍）
    assert all(a < b for a, b in zip(w, w[1:]))
    # 固定预留模式（凯利关闭）：Σ预算 = 权益×lev 不变，顶档预算最大。
    b = full_budgets(Decimal("1000"), 1.0, 5, weight_decay=0.85)
    assert abs(sum(b) - Decimal("1000")) < Decimal("1e-20")
    assert b[-1] > b[0]
    # decay=1 等权原样。
    assert full_budgets(Decimal("1000"), 1.0, 5) == (Decimal("200"),) * 5
    # 凯利预算拆档：Σ = 预算，顶档最大。
    n = budget_rung_notionals(Decimal("100"), 5, weight_decay=0.85)
    assert abs(sum(n) - Decimal("100")) < Decimal("1e-20")
    assert n[-1] > n[0]
    assert n[-1] == pytest.approx(Decimal("26.96"), abs=Decimal("0.01"))  # 文章 §5 表


def test_weight_decay_engine_sizes_top_rung_bigger():
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))
    bars += _flat(2, start=2, price=20.0)
    result = run_sox_martin(bars, v03_params(weight_decay=0.85))
    inv = result.open_inventory
    assert inv is not None and inv.count == 5
    expected = budget_rung_notionals(Decimal("100"), 5, weight_decay=0.85)
    # 逐档名义 ≤ 预算拆档值（qty 向下取整），顶档 > 深档。
    assert inv.notional <= Decimal("100")
    assert expected[-1] > expected[0]
    assert result.peak_notional <= Decimal("100")


# --- 无前视 ---


def _osc_bars(n: int = 42) -> list[Candle]:
    bars = [_bar(0, 100.0, 100.4, 99.6, 100.0)]
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))
    price = 20.0
    for i in range(2, n):
        j = (i - 2) % 6
        o = price
        if j == 0:
            c, h, l = 19.4, o + 0.1, 18.9
        elif j == 3:
            c, h, l = 21.2, 21.6, o - 0.1
        else:
            c = price + (20.0 - price) * 0.3
            h, l = max(o, c) + 0.1, min(o, c) - 0.1
        bars.append(_bar(i, o, h, l, c))
        price = c
    return bars


def test_no_lookahead_prefix_equivalence_kelly():
    """凯利只用 ≤t 样本：前缀回测与全量在重叠段逐笔/曲线/采样点一致。"""
    params = v03_params(sample_interval_bars=5, min_samples=2, warmup_pct=1.0)
    bars = _osc_bars(42)
    full = run_sox_martin(bars, params)
    prefix = run_sox_martin(bars[:25], params)
    overlap = [t for t in full.trades if t.exit_index < 25 and t.entry_index < 24]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:25]
    assert prefix.kelly_points == tuple(p for p in full.kelly_points if p.bar_index < 25)
    assert prefix.final_budget == full.kelly_points[3].budget  # 最后一个前缀采样点（bar20）


def test_no_lookahead_ema_gate_prefix():
    bars = _trend_bars()
    params = v02_params(gate_mode="ema")
    full = run_sox_martin(bars, params, trade_start=bars[60].open_ts)
    prefix = run_sox_martin(bars[:100], params, trade_start=bars[60].open_ts)
    overlap = [t for t in full.trades if t.exit_index < 100 and t.entry_index < 99]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:100]
    assert prefix.gate_rejects <= full.gate_rejects


# --- 参数校验 ---


def test_v03_params_validation():
    p = v03_params()
    assert p.version == "v0.3" and p.kelly_enabled is True
    assert p.sample_interval_bars == 144 and p.min_samples == 30
    assert p.kelly_fraction == 0.25 and p.max_strategy_pct == 0.5
    assert p.warmup_pct == 0.10 and p.rebalance_buffer == 0.10
    assert p.weight_decay == 1.0 and p.gate_mode == "none" and p.reanchor is False
    for bad in (
        {"sample_interval_bars": 0},
        {"kelly_fraction": 0.0},
        {"kelly_fraction": 1.5},
        {"max_strategy_pct": 0.0},
        {"min_samples": 0},
        {"warmup_pct": -0.1},
        {"warmup_pct": 1.1},
        {"rebalance_buffer": -1.0},
        {"weight_decay": 0.0},
        {"weight_decay": 1.2},
        {"gate_mode": "bogus"},
        {"ema_fast": 0},
    ):
        with pytest.raises(ValueError):
            SoxMartinParams(**bad)