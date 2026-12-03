"""SOX 做多马丁网格 v0.7（平滑凯利）单测。不连库。

覆盖（契约 v0.7 章节，保留 v0.6 局部网格+guard+探针+地板）：
- 滚动样本窗 kelly_window=60：经验凯利只用最近 N 个 unit_r（0=全历史旧语义）；
  n/confidence 按参与估计样本数；旧崩溃样本滑出尾窗后 f_raw 恢复（反弹批准更快）
- 周采样 sample_interval_bars=1008（v0.7 默认；旧预设 144）
- f_ema 平滑 kelly_ema_lambda=0.5：f_ema=(1-λ)×f_raw+λ×f_ema_prev（首点=f_raw）；
  单根极端负样本 → 预算渐变下降（非猛降）；λ 越大降落越缓；λ=0 不平滑
- λ=0/window=0/interval=144 退回 v0.6 逐笔一致（v0.6 金样序列双跑对照）
- 探针底仓仍兜底（预算恒≥probe）/ 无前视（前缀逐笔/曲线/采样点一致）
- 版本纪律：evaluated_params()=v0.7；v06..v01 预设钉 window=0/interval=144/lambda=0
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin import backtest as bt
from dataprice.strategy.sox_martin.backtest import run_sox_martin
from dataprice.strategy.sox_martin.kelly import empirical_kelly
from dataprice.strategy.sox_martin.params import (
    SoxMartinParams,
    evaluated_params,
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
    """紧凑凯利节奏（length=3 通道暖机 3 根、每 2 根采样、n≥2 过暖机），v0.7 默认平滑。"""
    base = dict(length=3, sample_interval_bars=2, min_samples=2)
    base.update(overrides)
    return evaluated_params(**base)


def _flat_bars(n: int, px: float = 100.0, start: int = 0) -> list[Candle]:
    return [_bar(start + i, px, px + 0.1, px - 0.1, px) for i in range(n)]


# --- 版本纪律：v0.7 默认 + 旧预设平滑关闭钉 ---


def test_v07_defaults_and_old_presets_pin_smoothing_off():
    p = evaluated_params()
    assert p.version == "v0.7"
    assert p.range_mode == "channel" and p.kelly_enabled is True
    assert p.probe_pct == 0.05 and p.exposure_floor == 0.10
    assert p.gate_mode == "guard" and p.tp_widths == 1.0
    assert p.max_total_leverage == 3.0
    # 三项平滑默认。
    assert p.kelly_window == 60
    assert p.sample_interval_bars == 1008
    assert p.kelly_ema_lambda == 0.5
    assert p.kelly_fraction == 0.5 and p.min_samples == 5  # 周采样联动（lead 定夺）
    assert p.warmup_pct == 0.30 and p.max_strategy_pct == 0.5
    # v0.1-v0.6 预设全部钉 window=0/interval=144/lambda=0（完整复现旧版）。
    for preset in (v01_params, v02_params, v03_params, v04_params, v05_params, v06_params):
        q = preset()
        assert q.kelly_window == 0, preset.__name__
        assert q.sample_interval_bars == 144, preset.__name__
        assert q.kelly_ema_lambda == 0.0, preset.__name__
    # 旧预设 min_samples 钉不变：v0.4/v0.5/v0.6=10，v0.3=30（旧金样不动）。
    for preset in (v04_params, v05_params, v06_params):
        assert preset().min_samples == 10, preset.__name__
    assert v03_params().min_samples == 30
    # v0.6 预设其余同 v0.7（channel+凯利全套+guard+lev3）。
    q = v06_params()
    assert q.version == "v0.6"
    assert q.range_mode == "channel" and q.kelly_enabled is True
    assert q.probe_pct == 0.05 and q.exposure_floor == 0.10
    assert q.gate_mode == "guard" and q.max_total_leverage == 3.0
    # 预设可覆盖。
    assert evaluated_params(kelly_window=0).kelly_window == 0
    assert v06_params(kelly_ema_lambda=0.7).kelly_ema_lambda == 0.7


def test_v07_params_validation():
    for bad in (
        {"kelly_window": -1},
        {"kelly_ema_lambda": -0.01},
        {"kelly_ema_lambda": 1.0},
        {"kelly_ema_lambda": 1.5},
    ):
        with pytest.raises(ValueError):
            SoxMartinParams(**bad)
    # 边界合法：window=0（全历史）、λ=0（不平滑）、λ 接近 1。
    assert SoxMartinParams(kelly_window=0, kelly_ema_lambda=0.0).kelly_window == 0
    assert SoxMartinParams(kelly_ema_lambda=0.99).kelly_ema_lambda == 0.99


# --- min_samples 与采样间隔联动（lead 定夺 2026-12-04） ---


def test_min_samples_interval_linkage():
    # 周样本每个覆盖 7× 时间，所需个数更少：max(5, ceil(1440/interval))。
    assert evaluated_params().min_samples == 5  # 周采样 1008 → 5（5 周日历证据）
    assert evaluated_params(sample_interval_bars=144).min_samples == 10  # 日采样 → 10（v0.6 语义）
    assert evaluated_params(sample_interval_bars=288).min_samples == 5  # 2 日 → 5（10 天证据）
    assert evaluated_params(sample_interval_bars=72).min_samples == 20  # 12h → 20（10 天证据）
    assert evaluated_params(sample_interval_bars=2016).min_samples == 5  # 双周 → 下限 5
    # 显式覆盖尊重（CLI --min-samples 仍可覆盖）。
    assert evaluated_params(min_samples=30).min_samples == 30
    assert evaluated_params(sample_interval_bars=144, min_samples=7).min_samples == 7
    # 旧预设钉死不受联动影响。
    assert v06_params().min_samples == 10 and v05_params().min_samples == 10
    assert v04_params().min_samples == 10 and v03_params().min_samples == 30
    with pytest.raises(ValueError):
        SoxMartinParams(min_samples=0)


# --- 周采样间隔（v0.7 默认 1008） ---


def test_weekly_sampling_interval_default():
    assert evaluated_params().sample_interval_bars == 1008
    # 22 天平盘（3168 根）：基线=交易窗口第一根（bar0），采样点 1008/2016/3024。
    bars = _flat_bars(22 * 144)
    result = run_sox_martin(bars, evaluated_params())
    assert [p.bar_index for p in result.kelly_points] == [1008, 2016, 3024]
    # 采样基线随 trade_start 移动。
    start = bars[144].open_ts
    result2 = run_sox_martin(bars, evaluated_params(), trade_start=start)
    assert [p.bar_index for p in result2.kelly_points] == [144 + 1008, 144 + 2016]


def test_daily_sampling_still_available_by_override():
    bars = _flat_bars(3 * 144)
    result = run_sox_martin(bars, evaluated_params(sample_interval_bars=144))
    assert [p.bar_index for p in result.kelly_points] == [144, 288]


# --- 滚动样本窗：只用最近 N 个样本 ---


def _smooth_crash_bars() -> list[Candle]:
    """正样本暖机 → 单根跳空大跌（极端负样本）→ 平盘延续 → V 型反弹恢复。

    bar6 下穿 down_1@99.8 持仓；bar7 跳空 TP（正样本）；bar8 采样 n=2 f_raw=1
    （λ=0.5 → f_ema=0.5 → 预算 125）；bar9 单根跳空 100→40 崩穿五档（预算 125 拆档）；
    bar10 采样极端负样本 → f_raw=0 但 f_ema=0.25 → 预算渐变（非猛降到探针）；
    bar12/14 平盘样本 0 → f_ema 继续衰减；bar15 起 V 型反弹 TP 全部库存（正样本）。
    """
    bars = _flat_bars(6)
    bars.append(_bar(6, 100.0, 100.05, 99.75, 99.8))  # 只穿 down_1=99.8，持仓
    bars.append(_bar(7, 99.8, 100.1, 99.75, 100.05))  # 跳空穿 TP=100.0 → 正样本
    bars.append(_bar(8, 100.05, 100.05, 100.05, 100.05))  # 采样根 n=2（零幅不进场）
    bars.append(_bar(9, 99.9, 99.95, 39.98, 40.0))  # 单根跳空大跌崩穿五档
    bars.extend(_bar(i, 40.0, 40.0, 40.0, 40.0) for i in range(10, 15))  # 平盘（采样 10/12/14）
    # V 型反弹：40→100，库存 TP（target≈99.x）→ 大额正样本。
    bars.append(_bar(15, 40.0, 70.0, 39.9, 70.0))
    bars.append(_bar(16, 70.0, 100.5, 69.9, 100.0))
    bars.extend(_flat_bars(8, 100.0, start=17))  # 采样 16/18/20/22（正样本推进）
    return bars


def test_rolling_window_only_recent_samples(monkeypatch):
    # 直接捕获 empirical_kelly 收到的样本数：window=3 → 恒 ≤3；window=0 → 全历史递增。
    seen: list[int] = []
    real = empirical_kelly

    def spy(returns, **kw):
        seen.append(len(returns))
        return real(returns, **kw)

    monkeypatch.setattr(bt, "empirical_kelly", spy)
    bars = _smooth_crash_bars()
    r3 = run_sox_martin(bars, _compact_params(kelly_window=3, kelly_ema_lambda=0.0))
    assert seen and max(seen) <= 3
    assert all(p.n_samples <= 3 for p in r3.kelly_points)
    seen.clear()
    r0 = run_sox_martin(bars, _compact_params(kelly_window=0, kelly_ema_lambda=0.0))
    assert seen == sorted(seen) and seen[-1] > 3  # 全历史：样本数单调增长
    assert r0.kelly_points[-1].n_samples > 3


def test_rolling_window_forgets_crash_and_reapproves():
    # 反弹后尾窗忘掉崩溃负样本 → f_raw 恢复 1（预算重新放大）；
    # 全历史（window=0）崩溃负样本永远留在分布里 → 恢复更慢/更弱。
    bars = _smooth_crash_bars()
    rw = run_sox_martin(bars, _compact_params(kelly_window=2, kelly_ema_lambda=0.0))
    rh = run_sox_martin(bars, _compact_params(kelly_window=0, kelly_ema_lambda=0.0))
    assert rw.kelly_points[-1].f_raw == 1.0  # 尾窗只剩正样本
    assert rh.kelly_points[-1].f_raw < 1.0  # 全历史仍被崩溃负样本拖累
    assert rw.final_budget > rh.final_budget


def test_rolling_window_n_is_estimation_count():
    # n/confidence/暖机判定用参与估计的样本数（≤window），不是累计采样数。
    bars = _smooth_crash_bars()
    r = run_sox_martin(bars, _compact_params(kelly_window=2, kelly_ema_lambda=0.0))
    ns = [p.n_samples for p in r.kelly_points]
    # bar2/4 空仓无样本（n=0）；bar6 首样本 n=1；此后累计 >2 但估计只用尾窗 2。
    assert ns[:3] == [0, 0, 1] and all(x == 2 for x in ns[3:])


# --- f_ema 平滑：单根极端负样本 → 预算渐变而非猛降 ---


def test_f_ema_recurrence_and_first_point():
    bars = _smooth_crash_bars()
    lam = 0.5
    r = run_sox_martin(bars, _compact_params(kelly_ema_lambda=lam, kelly_window=0))
    pts = r.kelly_points
    assert pts and pts[0].f_ema == pts[0].f_raw  # 首点 f_ema=f_raw
    for prev, cur in zip(pts, pts[1:]):
        assert cur.f_ema == pytest.approx((1 - lam) * cur.f_raw + lam * prev.f_ema)
        # f_used = min(max_pct, f_ema×fraction×confidence)。
        conf = min(1.0, cur.n_samples / 4.0)
        assert cur.f_used == pytest.approx(min(0.5, cur.f_ema * 0.5 * conf))


def test_single_crash_budget_gradual_not_cliff():
    bars = _smooth_crash_bars()
    smooth = run_sox_martin(bars, _compact_params(kelly_ema_lambda=0.5, kelly_window=0))
    cliff = run_sox_martin(bars, _compact_params(kelly_ema_lambda=0.0, kelly_window=0))
    sp = {p.bar_index: p for p in smooth.kelly_points}
    cp = {p.bar_index: p for p in cliff.kelly_points}
    # 崩溃前预算离开暖机（正样本批准）。
    assert sp[8].budget > Decimal("50")
    # 单根极端负样本：v0.6 猛降到探针 50；v0.7 渐变（严格介于探针与崩溃前预算之间）。
    assert cp[10].budget == Decimal("50.0000")
    assert Decimal("50") < sp[10].budget < sp[8].budget
    # 后续负/零样本继续渐降（非一步到位），探针仍兜底。
    assert sp[12].budget < sp[10].budget
    assert sp[12].budget >= Decimal("50")
    assert all(p.budget >= Decimal("50") for p in smooth.kelly_points if p.n_samples >= 2)
    # 归零计数按原始 f_raw（平滑不掩盖负判定）。
    assert smooth.kelly_zero_count >= 1
    assert smooth.kelly_zero_count == cliff.kelly_zero_count


def test_larger_lambda_slower_descent():
    bars = _smooth_crash_bars()
    r05 = run_sox_martin(bars, _compact_params(kelly_ema_lambda=0.5, kelly_window=0))
    r07 = run_sox_martin(bars, _compact_params(kelly_ema_lambda=0.7, kelly_window=0))
    p05 = {p.bar_index: p for p in r05.kelly_points}
    p07 = {p.bar_index: p for p in r07.kelly_points}
    # 崩溃点 f_raw=0 → f_ema 保留率 = λ：λ 越大降落越缓。
    assert p07[10].f_ema / p07[8].f_ema == pytest.approx(0.7)
    assert p05[10].f_ema / p05[8].f_ema == pytest.approx(0.5)
    # confidence 饱和后（n=4 conf=1）预算 ∝ f_ema：λ=0.7 预算高于 λ=0.5，均>探针。
    assert p07[12].budget > p05[12].budget > Decimal("50")


# --- λ=0/window=0/interval=144 退回 v0.6 逐笔一致 ---


def test_smoothing_off_reproduces_v06_trade_by_trade():
    from test_sox_martin_golden_v06 import _golden_bars

    bars = _golden_bars()
    off = evaluated_params(kelly_window=0, kelly_ema_lambda=0.0, sample_interval_bars=144)
    a = run_sox_martin(bars, off)
    b = run_sox_martin(bars, v06_params())
    assert _freeze(a.trades) == _freeze(b.trades)
    assert a.mark_curve == b.mark_curve
    assert a.realized_curve == b.realized_curve
    assert a.kelly_points == b.kelly_points  # f_ema 双方均 None
    assert all(p.f_ema is None for p in a.kelly_points)
    assert a.final_equity == b.final_equity
    assert a.final_mark_equity == b.final_mark_equity
    assert a.kelly_zero_count == b.kelly_zero_count
    assert a.budget_rejects == b.budget_rejects and a.gate_rejects == b.gate_rejects


def test_smoothing_off_compact_equals_v06():
    bars = _smooth_crash_bars()
    a = run_sox_martin(
        bars, _compact_params(kelly_window=0, kelly_ema_lambda=0.0)
    )
    b = run_sox_martin(
        bars, v06_params(length=3, sample_interval_bars=2, min_samples=2)
    )
    assert _freeze(a.trades) == _freeze(b.trades)
    assert a.kelly_points == b.kelly_points


# --- 探针仍兜底 / 无前视 ---


def test_probe_still_floors_budget_under_smoothing():
    bars = _smooth_crash_bars()
    r = run_sox_martin(bars, _compact_params())
    assert all(p.budget >= Decimal("50") for p in r.kelly_points if p.n_samples >= 2)
    assert r.final_budget is not None and r.final_budget >= Decimal("50")
    assert r.liquidation is None


def test_no_lookahead_v07_prefix():
    bars = _smooth_crash_bars()
    params = _compact_params()
    cut = 13  # 前缀末根 bar12 是采样根；bar13/14 零幅平盘无新进场
    full = run_sox_martin(bars, params)
    prefix = run_sox_martin(bars[:cut], params)
    overlap = [t for t in full.trades if t.exit_index < cut and t.entry_index < cut - 1]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:cut]
    assert prefix.kelly_points == tuple(p for p in full.kelly_points if p.bar_index < cut)