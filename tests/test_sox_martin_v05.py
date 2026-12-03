"""SOX 做多马丁网格 v0.5（永久探针底仓 probe_pct + 敞口地板 exposure_floor）单测。不连库。

覆盖（契约 v0.5 章节两项结构修复）：
- probe 底仓：f_used=0 时过暖机预算 = ref×probe_pct 恒>0 / max_strategy_pct 帽 /
  暖机语义不变 / probe=0 退回原语义 / f_used>probe 不受影响
- exposure_floor 分母：小敞口不放大（分母=max(avg,floor)）/ 原始 avg<1e-6 仍跳过
  （地板不制造样本）/ floor=0 退回原行为 / 大敞口不受影响
- 版本纪律：v05_params()=v0.5（full + 0.05/0.10，其余同 v0.4；v0.6 升级后
  evaluated_params() 已是 channel+凯利，本文件引擎测试改用 v05_params() 预设）；
  v01..v04 预设全部钉 probe_pct=0/exposure_floor=0
- 恢复场景（引擎）：归零→探针维持样本→正期望→预算放大；v0.4 预设同序列瘫痪对照
- probe=0/floor=0 引擎级退回 v0.4 语义（逐笔一致）
- 无前视：v0.5 默认前缀回测逐笔/曲线/采样点一致
- 参数校验：probe_pct / exposure_floor
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import run_sox_martin
from dataprice.strategy.sox_martin.kelly import kelly_budget, unit_r_sample
from dataprice.strategy.sox_martin.params import (
    SoxMartinParams,
    evaluated_params,
    v01_params,
    v02_params,
    v03_params,
    v04_params,
    v05_params,
)
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)
REF = Decimal("1000")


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


# --- probe 底仓：kelly_budget 纯函数 ---


def test_probe_budget_positive_when_f_used_zero():
    # 过暖机 f_used=0 → 预算 = ref×probe_pct 恒>0（单向陷阱门修复）。
    b = kelly_budget(REF, 10, 0.0, min_samples=10, warmup_pct=0.30,
                     probe_pct=0.05, max_strategy_pct=0.5)
    assert b == Decimal("50")
    assert b > 0
    # f_raw=0 持续多久都不归零。
    for n in (10, 100, 1000):
        assert kelly_budget(REF, n, 0.0, min_samples=10, warmup_pct=0.30,
                            probe_pct=0.05, max_strategy_pct=0.5) == Decimal("50")


def test_probe_budget_capped_by_max_strategy_pct():
    # probe_pct 超过 max_strategy_pct 时被帽住（预算 ≤ ref×max_strategy_pct）。
    b = kelly_budget(REF, 10, 0.0, min_samples=10, warmup_pct=0.30,
                     probe_pct=0.8, max_strategy_pct=0.5)
    assert b == Decimal("500")


def test_probe_does_not_touch_warmup():
    # 暖机期（n<min_samples）语义不变：probe 不影响暖机预算。
    for probe in (0.0, 0.05, 0.5):
        assert kelly_budget(REF, 9, 0.0, min_samples=10, warmup_pct=0.30,
                            probe_pct=probe, max_strategy_pct=0.5) == Decimal("300")


def test_probe_zero_restores_old_semantics():
    # probe=0 退回原语义：预算 = ref×f_used（f_used 已被 kelly_f_used 帽住）。
    for f in (0.0, 0.125, 0.25, 0.5):
        assert kelly_budget(REF, 30, f, min_samples=10, warmup_pct=0.30,
                            probe_pct=0.0, max_strategy_pct=0.5) == REF * Decimal(str(f))
    # 与 v0.4 金样口径一致（0.25×1000=250）。
    assert kelly_budget(REF, 10, 0.25, min_samples=10, warmup_pct=0.30) == Decimal("250")


def test_f_used_above_probe_unchanged():
    # f_used > probe 时探针不干预（凯利审批语义不变）。
    assert kelly_budget(REF, 20, 0.25, min_samples=10, warmup_pct=0.30,
                        probe_pct=0.05, max_strategy_pct=0.5) == Decimal("250")
    assert kelly_budget(REF, 20, 0.5, min_samples=10, warmup_pct=0.30,
                        probe_pct=0.05, max_strategy_pct=0.5) == Decimal("500")


# --- exposure_floor：unit_r_sample 纯函数 ---


def test_exposure_floor_denominator_small_exposure():
    # 敞口 0.06、日收益 +0.3%：floor=0 放大 16.7×；floor=0.10 分母抬到 0.10 → 10×。
    args = (Decimal("1000"), Decimal("1003"), Decimal("60"), Decimal("60"), REF)
    r0 = unit_r_sample(*args, exposure_floor=0.0)
    r1 = unit_r_sample(*args, exposure_floor=0.10)
    assert r0 == pytest.approx(0.003 / 0.06)
    assert r1 == pytest.approx(0.003 / 0.10)
    assert abs(r1) < abs(r0)  # 小敞口噪声不再被放大


def test_exposure_floor_does_not_create_samples():
    # 原始 avg_exposure<1e-6 仍 None（地板只用于非零样本的分母，不制造样本）。
    assert unit_r_sample(Decimal("1000"), Decimal("1000"), Decimal("0"), Decimal("0"),
                         REF, exposure_floor=0.10) is None
    assert unit_r_sample(Decimal("1000"), Decimal("1000"), Decimal("0.0005"), Decimal("0.0005"),
                         REF, exposure_floor=0.10) is None
    # prev 权益非正仍 None。
    assert unit_r_sample(Decimal("0"), Decimal("100"), Decimal("100"), Decimal("100"),
                         REF, exposure_floor=0.10) is None


def test_exposure_floor_zero_restores_old_behavior():
    args = (Decimal("1000"), Decimal("1010"), Decimal("100"), Decimal("100"), REF)
    assert unit_r_sample(*args, exposure_floor=0.0) == pytest.approx(0.01 / 0.1)
    assert unit_r_sample(*args) == pytest.approx(0.01 / 0.1)  # 默认 0 = 原行为


def test_exposure_floor_no_effect_on_large_exposure():
    # avg_exposure=0.3 > floor → 分母不变。
    args = (Decimal("1000"), Decimal("1030"), Decimal("300"), Decimal("300"), REF)
    assert unit_r_sample(*args, exposure_floor=0.10) == pytest.approx(0.03 / 0.3)
    assert unit_r_sample(*args, exposure_floor=0.10) == unit_r_sample(*args, exposure_floor=0.0)


# --- 版本纪律：默认与预设 ---


def test_v05_defaults_and_old_presets_pin_zero():
    # v0.6 升级后 evaluated_params() 是 v0.6 默认；v0.5 语义由 v05_params() 复现。
    p = v05_params()
    assert p.version == "v0.5"
    assert p.range_mode == "full" and p.max_total_leverage == 1.0
    assert p.probe_pct == 0.05 and p.exposure_floor == 0.10
    # 其余同 v0.4：guard/atr/0.30/10/0.50/reanchor。
    assert p.gate_mode == "guard" and p.tp_mode == "atr" and p.atr_tp_mult == 1.0
    assert p.warmup_pct == 0.30 and p.min_samples == 10 and p.kelly_fraction == 0.50
    assert p.reanchor is True and p.kelly_enabled is True
    assert p.max_strategy_pct == 0.5 and p.sample_interval_bars == 144
    for preset in (v01_params, v02_params, v03_params, v04_params):
        q = preset()
        assert q.probe_pct == 0.0 and q.exposure_floor == 0.0
    assert v04_params().version == "v0.4"
    assert v04_params().gate_mode == "guard" and v04_params().tp_mode == "atr"
    assert v04_params().warmup_pct == 0.30 and v04_params().min_samples == 10
    # 预设可覆盖（不冲突）。
    assert v04_params(probe_pct=0.05).probe_pct == 0.05
    assert evaluated_params(probe_pct=0.0).probe_pct == 0.0


def test_v05_params_validation():
    for bad in (
        {"probe_pct": -0.01},
        {"probe_pct": 1.01},
        {"exposure_floor": -0.01},
    ):
        with pytest.raises(ValueError):
            SoxMartinParams(**bad)
    # 边界合法：probe=0/floor=0（退回原语义）、probe=1/floor 大值。
    assert SoxMartinParams(probe_pct=0.0, exposure_floor=0.0).probe_pct == 0.0
    assert SoxMartinParams(probe_pct=1.0, exposure_floor=2.0).exposure_floor == 2.0


# --- 引擎：恢复场景（归零→探针维持样本→正期望→预算放大） ---


def _recovery_bars(cycles: int = 60) -> list[Candle]:
    """紧凑恢复序列（sample_interval=2）：平盘暖机 → 归零 derisk → 探针重进 →
    闪崩探针小额接档 → 每 2 bar 一轮 down_2 做T（正期望）→ 凯利翻正预算放大。"""
    bars = [_bar(i, 100.0, 100.1, 99.9, 100.0) for i in range(6)]  # b0 锚定顶档 60；b4 n=2 归零
    bars.append(_bar(6, 100.0, 100.05, 39.98, 40.0))  # 闪崩：探针 down_4/3/2 各 10
    bars.append(_bar(7, 42.9, 43.0, 39.9, 40.0))      # 过渡（down_2 占用）
    i = 8
    for _ in range(cycles):
        # 上穿平 down_2：H=47 覆盖 TP=40+max(2, ATR)（崩溃 TR 种子使 ATR 峰值 ≈6.24）。
        bars.append(_bar(i, 40.0, 47.0, 39.95, 42.9))
        bars.append(_bar(i + 1, 42.9, 43.0, 39.9, 40.0))  # 下穿 40 再进
        i += 2
    bars.append(_bar(i, 42.9, 43.0, 42.8, 42.9))  # 垫一根（最后一根不开新档）
    return bars


def _recovery_params(**overrides):
    base = dict(sample_interval_bars=2, min_samples=2)
    base.update(overrides)
    return v05_params(**base)


def test_engine_recovery_probe_keeps_samples_and_budget_regrows():
    bars = _recovery_bars()
    r = run_sox_martin(bars, _recovery_params())
    pts = r.kelly_points
    # 归零点：n=2 f_raw=0 → 预算=探针 50（非 0），derisk 顶档 1 笔到预算内。
    zero = next(p for p in pts if p.n_samples >= 2)
    assert zero.f_raw == 0.0
    assert zero.budget == Decimal("50")
    derisks = [t for t in r.trades if t.reason == "derisk"]
    assert len(derisks) == 1 and derisks[0].pnl == Decimal("-0.0540")
    # 过暖机后预算恒 ≥ 50（探针底仓）。
    assert all(p.budget >= Decimal("50") for p in pts if p.n_samples >= 2)
    # 闪崩后探针库存维持样本：n 持续推进（病灶②修复），名义恒>0。
    crash_pt = next(p for p in pts if p.bar_index == 6)
    assert crash_pt.notional > 0
    assert pts[-1].n_samples > crash_pt.n_samples + 20
    assert all(p.notional > 0 for p in pts if p.bar_index >= 6)
    # 正期望段凯利翻正 → 预算重新放大（>探针 50）。
    assert any(p.f_raw > 0 for p in pts)
    assert r.final_budget is not None and r.final_budget > Decimal("50")
    # 做T恢复：大量 TP 单。
    tps = [t for t in r.trades if t.reason == "target"]
    assert len(tps) >= 40
    assert all(t.pnl > 0 for t in tps)


def test_engine_v04_preset_paralyzed_on_same_bars():
    # 对照：probe=0/floor=0 同序列 → 归零后空仓无样本，n 冻结，预算永久 0。
    bars = _recovery_bars()
    old = run_sox_martin(bars, v04_params(sample_interval_bars=2, min_samples=2))
    zero = next(p for p in old.kelly_points if p.n_samples >= 2)
    assert zero.budget == Decimal("0")
    assert all(p.budget == Decimal("0") for p in old.kelly_points if p.bar_index > zero.bar_index)
    assert all(p.n_samples == 2 for p in old.kelly_points if p.bar_index > zero.bar_index)
    assert len(old.trades) == 1  # 仅归零 derisk
    assert old.budget_rejects > 0
    assert old.open_inventory is None


def test_engine_probe_zero_floor_zero_equals_v04():
    # 引擎级退回：v0.5 默认钉 probe=0/floor=0 与 v04_params 逐笔/曲线/采样点一致。
    bars = _recovery_bars(cycles=20)
    a = run_sox_martin(bars, _recovery_params(probe_pct=0.0, exposure_floor=0.0))
    b = run_sox_martin(bars, v04_params(sample_interval_bars=2, min_samples=2))
    assert _freeze(a.trades) == _freeze(b.trades)
    assert a.mark_curve == b.mark_curve
    assert a.kelly_points == b.kelly_points
    assert a.final_budget == b.final_budget


def test_engine_derisk_stops_at_probe_budget_not_zero():
    # 归零 derisk 减到探针预算内即停（不是清仓到 0 语义）：60 → 平 1 笔 → 0 ≤ 50，
    # 下一根探针立即重进（bar5 采样名义 10 > 0）。
    bars = _recovery_bars(cycles=4)
    r = run_sox_martin(bars, _recovery_params())
    pts = {p.bar_index: p for p in r.kelly_points}
    assert pts[4].derisk_closed == 1
    assert pts[4].budget == Decimal("50")
    assert pts[6].notional > 0  # 探针重进 + 闪崩接档


# --- 无前视：v0.5 默认（probe+floor+guard+atr+reanchor） ---


def test_no_lookahead_v05_prefix():
    bars = _recovery_bars(cycles=30)
    params = _recovery_params()
    cut = 40
    full = run_sox_martin(bars, params)
    prefix = run_sox_martin(bars[:cut], params)
    overlap = [t for t in full.trades if t.exit_index < cut and t.entry_index < cut - 1]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:cut]
    assert prefix.kelly_points == tuple(p for p in full.kelly_points if p.bar_index < cut)
    # 前缀已含归零+探针维持+部分恢复；全量预算放大。
    assert prefix.final_budget is not None and prefix.final_budget >= Decimal("50")
    assert full.final_budget is not None and full.final_budget > Decimal("50")