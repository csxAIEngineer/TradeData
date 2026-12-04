"""sox_unlev v0.1 单测（纯函数，不连库）。

覆盖契约验收：五变体信号（V0 买入持有 / V1 φ 体制 / V2 SMA 趋势 / V3 波动率目标 /
V4 双动量）、无前视（前缀不变 + 未来扰动）、换手成本 |Δpos|×(fee+滑点)、
空仓现金 0 收益、波动率目标 ≤1（无杠杆多头）、暖机空仓、末日信号不计成本、
参数校验、真实 CSV 加载器（tmp_path）。
"""

from __future__ import annotations

import math
from decimal import Decimal

import numpy as np
import pytest

from dataprice.contracts import q_cash
from dataprice.strategy.sox_unlev.backtest import load_real_returns, run_unlev
from dataprice.strategy.sox_unlev.params import VARIANTS, SoxUnlevParams, evaluated_params
from dataprice.strategy.sox_unlev.report import performance_metrics


def ar1_returns(phi: float, drift: float, n: int, seed: float = 0.05) -> list[float]:
    """确定性 AR(1) 对数收益 → 简单日收益（无噪声，OLS 应精确回收 φ）。

    lr_t = phi·lr_{t-1} + drift；r_t = expm1(lr_t)。run_unlev 内部 log1p(r)=lr。
    """
    lr = [seed]
    for _ in range(1, n):
        lr.append(phi * lr[-1] + drift)
    return [math.expm1(v) for v in lr]


def free(**kw) -> SoxUnlevParams:
    """零成本参数（隔离信号/仓位语义）。"""
    return evaluated_params(fee_taker=0.0, slippage_bps=0.0, **kw)


# --- V0 买入持有 ---


def test_v0_buy_hold_zero_cost_equals_underlying() -> None:
    r = ar1_returns(0.9, 0.002, 60)
    res = run_unlev(r, "v0", free())
    assert all(p == 1.0 for p in res.positions)  # 首日即满仓
    assert res.rebalances == 1  # 仅首日建仓
    assert res.cost_total == Decimal("0")
    assert res.flat_days == 0
    # 零成本买入持有：日净收益 == 标的收益（Decimal 4 位量化容差）
    for a, b in zip(res.daily_returns, r):
        assert a == pytest.approx(b, abs=1e-6)
    bh = Decimal("1000")
    for x in r:
        bh *= Decimal("1") + Decimal(str(x))
    assert float(res.final_equity) == pytest.approx(float(bh), rel=1e-6)


def test_v0_entry_cost_exact() -> None:
    r = ar1_returns(0.9, 0.002, 40)
    res = run_unlev(r, "v0", evaluated_params(fee_taker=0.0005, slippage_bps=0.0))
    # 首日建仓 |Δpos|=1，成本 = 1000×1×0.0005 = 0.5
    assert res.cost_total == Decimal("0.5000")
    assert res.turnover_notional == Decimal("1000.0000")
    assert res.rebalances == 1
    expected = (Decimal("999.5") * (Decimal("1") + Decimal(str(r[0])))).quantize(Decimal("0.0001"))
    assert res.equity_curve[1] == expected


# --- V1 φ 体制择时 ---


def test_v1_momentum_holds_after_warmup() -> None:
    r = ar1_returns(0.9, 0.002, 80)
    res = run_unlev(r, "v1", free(ar_window=10))
    # φ 自 t=ar_window=10 有效（lr 无首点 NaN），精确回收 0.9
    assert all(math.isnan(v) for v in res.phi[:10])
    assert all(abs(res.phi[t] - 0.9) < 1e-9 for t in range(10, 80))
    assert all(res.signals[t] == 1.0 for t in range(10, 80))
    assert all(res.positions[t] == 1.0 for t in range(11, 80))
    assert all(res.positions[t] == 0.0 for t in range(11))
    assert res.flat_days == 11
    assert res.long_days == 69


def test_v1_mean_reversion_flat_zero_return() -> None:
    r = ar1_returns(-0.9, 0.0, 80, seed=0.02)
    res = run_unlev(r, "v1", free(ar_window=10))
    assert all(abs(res.phi[t] + 0.9) < 1e-9 for t in range(10, 80))
    assert all(s == 0.0 for s in res.signals)
    assert all(p == 0.0 for p in res.positions)
    # 空仓现金 0 收益：权益不动，日收益全 0，无成本
    assert res.final_equity == Decimal("1000")
    assert res.cost_total == Decimal("0")
    assert res.rebalances == 0
    assert res.flat_ratio == 1.0
    assert all(d == 0.0 for d in res.daily_returns)
    assert all(res.equity_curve[t] == Decimal("1000") for t in range(81))


def test_v1_phi_threshold_margin() -> None:
    # 几何衰减 lr_t=0.05×0.5^t（φ=0.5 漂移 0，非退化）精确回收；阈值上下侧判定。
    # 信号用严格 φ>thresh（相等归空仓，契约口径，与 sox_regime.regime_position 一致）。
    lr = [0.05 * 0.5**t for t in range(60)]
    r = [math.expm1(v) for v in lr]
    below = run_unlev(r, "v1", free(ar_window=10, phi_thresh=0.4))
    above = run_unlev(r, "v1", free(ar_window=10, phi_thresh=0.6))
    assert all(abs(below.phi[t] - 0.5) < 1e-9 for t in range(10, 60))
    assert all(below.signals[t] == 1.0 for t in range(10, 60))  # φ>0.4 持有
    assert all(above.signals[t] == 0.0 for t in range(10, 60))  # φ<0.6 空仓


def test_v1_constant_returns_phi_nan_flat() -> None:
    # 常数收益 → 滞后项方差 0 → φ NaN → 空仓（退化按均值回归处理）
    r = [0.01] * 40
    res = run_unlev(r, "v1", free(ar_window=10))
    assert all(math.isnan(v) for v in res.phi)
    assert all(s == 0.0 for s in res.signals)
    assert res.final_equity == Decimal("1000")


# --- V2 SMA 趋势 ---


def test_v2_uptrend_holds() -> None:
    r = ar1_returns(0.9, 0.002, 80, seed=0.05)  # lr 全正 → 价格单升
    res = run_unlev(r, "v2", free(sma_n=5))
    assert all(math.isnan(v) for v in res.sma[:4])
    assert all(res.signals[t] == 1.0 for t in range(4, 80))  # close>SMA
    assert all(res.positions[t] == 1.0 for t in range(5, 80))


def test_v2_downtrend_flat() -> None:
    r = ar1_returns(0.9, -0.002, 80, seed=-0.05)  # lr 全负 → 价格单降
    res = run_unlev(r, "v2", free(sma_n=5))
    assert all(res.signals[t] == 0.0 for t in range(4, 80))  # close<SMA
    assert all(p == 0.0 for p in res.positions)
    assert res.final_equity == Decimal("1000")


def test_v2_close_equal_sma_flat() -> None:
    # 常数价格 → close==SMA → 「否则空仓」（含相等）
    r = [0.0] * 30
    res = run_unlev(r, "v2", free(sma_n=5))
    assert all(res.signals[t] == 0.0 for t in range(4, 30))


# --- V1 vs V2 vs V4 区分（φ>0 但趋势向下）---


def test_v1_holds_downtrend_v2_v4_flat() -> None:
    r = ar1_returns(0.9, -0.002, 80, seed=-0.05)  # φ≈0.9>0 但价格单降
    kw = dict(ar_window=10, sma_n=5)
    v1 = run_unlev(r, "v1", free(**kw))
    v2 = run_unlev(r, "v2", free(**kw))
    v4 = run_unlev(r, "v4", free(**kw))
    assert v1.long_days > 0  # φ 体制持有（即便下跌）
    assert v2.flat_ratio == 1.0  # 趋势过滤空仓
    assert v4.flat_ratio == 1.0  # 双动量需两者，趋势不满足 → 空仓


def test_v4_dual_momentum_uptrend_holds() -> None:
    r = ar1_returns(0.9, 0.002, 80, seed=0.05)  # φ>0 且 close>SMA
    res = run_unlev(r, "v4", free(ar_window=10, sma_n=5))
    # 两者就绪后（φ t≥10，SMA t≥4）→ t≥10 持有
    assert all(res.signals[t] == 1.0 for t in range(10, 80))
    assert all(res.positions[t] == 1.0 for t in range(11, 80))


# --- V3 波动率目标 ---


def test_v3_high_vol_position_below_one() -> None:
    r = [0.05, -0.05] * 30
    res = run_unlev(r, "v3", free(vol_window=10, target_vol=0.25))
    # realized_vol = std(ddof=1)×√365；pos = min(1, 0.25/vol)
    for t in range(9, 60):
        std = float(np.std(r[t - 9 : t + 1], ddof=1))
        vol = std * math.sqrt(365.0)
        assert res.realized_vol[t] == pytest.approx(vol, rel=1e-9)
        assert res.signals[t] == pytest.approx(min(1.0, 0.25 / vol), rel=1e-9)
    assert all(0.0 <= p <= 1.0 for p in res.positions)
    assert max(res.positions) < 1.0  # 高波动 → 减仓
    assert res.positions[10] == pytest.approx(res.signals[9], rel=1e-12)


def test_v3_low_vol_capped_at_one() -> None:
    r = [0.0001, -0.0001] * 30
    res = run_unlev(r, "v3", free(vol_window=10, target_vol=0.25))
    assert all(res.signals[t] == 1.0 for t in range(9, 60))  # target/vol >> 1 → 帽 1
    assert max(res.positions) == 1.0
    assert all(p <= 1.0 for p in res.positions)


def test_v3_zero_vol_full_position() -> None:
    r = [0.0] * 30
    res = run_unlev(r, "v3", free(vol_window=10, target_vol=0.25))
    assert all(res.realized_vol[t] == 0.0 for t in range(9, 30))
    assert all(res.signals[t] == 1.0 for t in range(9, 30))  # vol=0 → 公式极限 1
    assert all(d == 0.0 for d in res.daily_returns)  # r=0 → 收益 0


def test_v3_warmup_flat() -> None:
    r = [0.05, -0.05] * 30
    res = run_unlev(r, "v3", free(vol_window=10))
    assert all(math.isnan(v) for v in res.realized_vol[:9])
    assert all(res.positions[t] == 0.0 for t in range(10))  # 暖机空仓


def test_v3_target_vol_scales_position() -> None:
    r = [0.03, -0.02] * 40
    low = run_unlev(r, "v3", free(vol_window=10, target_vol=0.15))
    high = run_unlev(r, "v3", free(vol_window=10, target_vol=0.35))
    # 同一波动下，目标越高仓位越大（均 ≤1）
    assert high.positions[20] >= low.positions[20]
    assert all(p <= 1.0 for p in high.positions)


def test_v3_days_per_year_basis() -> None:
    # 年化口径可配（agent-base 交接：真实 ETF 用 252，OKX 用 365）
    r = [0.03, -0.02] * 40
    p365 = run_unlev(r, "v3", free(vol_window=10, target_vol=0.25, days_per_year=365.0))
    p252 = run_unlev(r, "v3", free(vol_window=10, target_vol=0.25, days_per_year=252.0))
    t = 20
    assert p252.realized_vol[t] == pytest.approx(
        p365.realized_vol[t] * math.sqrt(252.0 / 365.0), rel=1e-9
    )
    # 252 口径 vol 更低 → 仓位更高（仍 ≤1）
    assert p252.positions[t] >= p365.positions[t]
    assert all(p <= 1.0 for p in p252.positions)


def test_metrics_days_per_year_rescale() -> None:
    r = ar1_returns(0.9, 0.002, 120)
    m365 = run_unlev(r, "v0", free(days_per_year=365.0)).metrics
    m252 = run_unlev(r, "v0", free(days_per_year=252.0)).metrics
    scale = math.sqrt(252.0 / 365.0)
    assert m252["sharpe"] == pytest.approx(m365["sharpe"] * scale, rel=1e-9)
    assert m252["ann_vol"] == pytest.approx(m365["ann_vol"] * scale, rel=1e-9)
    assert m252["annual"] == pytest.approx((1.0 + m365["annual"]) ** (252.0 / 365.0) - 1.0, rel=1e-9)
    # 相对判据与口径无关：DD/Ulcer/胜率逐值相同
    assert m252["max_dd"] == m365["max_dd"]
    assert m252["ulcer"] == m365["ulcer"]
    assert m252["win_rate"] == m365["win_rate"]


# --- 无杠杆多头硬约束（全变体）---


@pytest.mark.parametrize("variant", VARIANTS)
def test_all_variants_long_only_no_leverage(variant: str) -> None:
    rng = np.random.default_rng(7)
    r = list(rng.normal(0.0005, 0.03, 200))
    res = run_unlev(r, variant, free(ar_window=10, sma_n=5, vol_window=10))
    assert all(0.0 <= p <= 1.0 for p in res.positions)  # 无空头、无杠杆
    assert all(0.0 <= s <= 1.0 for s in res.signals)


# --- 仓位 = 滞后信号（V1–V4）---


@pytest.mark.parametrize("variant", ["v1", "v2", "v3", "v4"])
def test_positions_are_lagged_signals(variant: str) -> None:
    r = ar1_returns(0.9, 0.002, 60)
    res = run_unlev(r, variant, free(ar_window=10, sma_n=5, vol_window=5))
    assert res.positions == (0.0,) + res.signals[:-1]


# --- 无前视：前缀不变 + 未来扰动 ---


@pytest.mark.parametrize("variant", VARIANTS)
def test_prefix_invariance(variant: str) -> None:
    r = ar1_returns(0.9, 0.002, 80)
    params = free(ar_window=10, sma_n=5, vol_window=5)
    full = run_unlev(r, variant, params)
    prefix = run_unlev(r[:40], variant, params)
    assert full.equity_curve[:41] == prefix.equity_curve
    assert full.positions[:40] == prefix.positions
    assert full.signals[:40] == prefix.signals
    assert full.daily_returns[:40] == prefix.daily_returns


@pytest.mark.parametrize("variant", VARIANTS)
def test_future_perturbation(variant: str) -> None:
    r = ar1_returns(0.9, 0.002, 80)
    params = free(ar_window=10, sma_n=5, vol_window=5)
    base = run_unlev(r, variant, params)
    perturbed = r[:50] + [x + 0.03 for x in r[50:]]
    other = run_unlev(perturbed, variant, params)
    assert other.equity_curve[:51] == base.equity_curve[:51]
    assert other.positions[:50] == base.positions[:50]
    assert other.signals[:50] == base.signals[:50]


# --- 换手成本 ---


def test_turnover_cost_consistency_all_rebalances() -> None:
    # 价格先升后降 → V2 信号 0→1→0，两次再平衡
    prices = [100.0]
    for _ in range(20):
        prices.append(prices[-1] * 1.01)
    for _ in range(20):
        prices.append(prices[-1] * 0.99)
    r = [prices[i] / prices[i - 1] - 1.0 for i in range(1, len(prices))]
    params = evaluated_params(sma_n=5, fee_taker=0.0005, slippage_bps=2.0)
    res = run_unlev(r, "v2", params)
    assert res.rebalances == 2  # 建仓 + 平仓
    rate = params.fee_taker + params.slippage_bps / 1e4
    # 独立复算：每次 |Δpos|>0，成本 = q_cash(q_cash(前权益×Δ)×rate)
    expected = Decimal("0")
    prev = 0.0
    for t, pos in enumerate(res.positions):
        delta = abs(pos - prev)
        if delta > 0.0:
            notional = q_cash(res.equity_curve[t] * Decimal(str(delta)))
            expected = q_cash(expected + q_cash(notional * Decimal(str(rate))))
        prev = pos
    assert res.cost_total == expected
    assert res.cost_total > Decimal("0")
    # 零成本对照权益更高
    free_res = run_unlev(r, "v2", free(sma_n=5))
    assert free_res.cost_total == Decimal("0")
    assert free_res.final_equity > res.final_equity


def test_slippage_adds_to_cost() -> None:
    r = ar1_returns(0.9, 0.002, 40)
    base = run_unlev(r, "v0", evaluated_params(fee_taker=0.0005, slippage_bps=0.0))
    slip = run_unlev(r, "v0", evaluated_params(fee_taker=0.0005, slippage_bps=2.0))
    # V0 单边换手 1.0：额外成本 = 1000×2/1e4 = 0.2
    assert slip.cost_total - base.cost_total == Decimal("0.2000")


def test_last_day_signal_no_cost() -> None:
    # 末日收盘信号不产生成本（无下一日可持仓）：成本只由 positions（长度 n）决定
    r = ar1_returns(0.9, 0.002, 40)
    res = run_unlev(r, "v1", evaluated_params(ar_window=10, fee_taker=0.0005, slippage_bps=0.0))
    # 仅一次建仓（t=11），末日信号虽为 1 但不再平衡
    assert res.rebalances == 1
    assert res.cost_total == Decimal("0.5000")


# --- 空仓现金 0 收益（混合段）---


def test_flat_day_no_switch_zero_return() -> None:
    r = ar1_returns(-0.9, 0.0, 60, seed=0.02)
    res = run_unlev(r, "v1", free(ar_window=10))
    for t in range(60):
        if res.positions[t] == 0.0:
            assert res.daily_returns[t] == 0.0
            assert res.equity_curve[t + 1] == res.equity_curve[t]


# --- 曲线 / 收益一致性 / 指标 ---


def test_daily_returns_match_curve() -> None:
    r = ar1_returns(0.9, 0.002, 50)
    res = run_unlev(r, "v3", free(ar_window=10, sma_n=5, vol_window=5))
    assert len(res.daily_returns) == res.days
    assert len(res.equity_curve) == res.days + 1
    for t in range(res.days):
        expected = float(res.equity_curve[t + 1] / res.equity_curve[t]) - 1.0
        assert res.daily_returns[t] == pytest.approx(expected, abs=1e-12)


def test_metrics_full_set() -> None:
    r = ar1_returns(0.9, 0.002, 120)
    res = run_unlev(r, "v1", free(ar_window=10))
    expected_keys = {
        "total_return", "annual", "ann_vol", "sharpe", "sortino", "max_dd", "calmar",
        "ulcer", "var95", "cvar95", "skew", "kurt", "profit_factor", "omega",
        "tail_ratio", "win_rate", "recovery", "turnover", "cost_ratio",
    }
    assert expected_keys <= set(res.metrics)
    assert res.metrics["max_dd"] >= 0.0
    assert 0.0 <= res.metrics["win_rate"] <= 1.0


def test_performance_metrics_ulcer_and_var() -> None:
    r = [0.01, -0.02, 0.015, -0.005, 0.0]
    curve = [1.0]
    for x in r:
        curve.append(curve[-1] * (1 + x))
    m = performance_metrics(r, curve)
    assert m["var95"] == pytest.approx(float(np.percentile(r, 5)))
    assert m["ulcer"] >= 0.0
    assert m["max_dd"] >= 0.0


# --- 参数 / 输入校验 ---


def test_params_validation() -> None:
    for kw in (
        {"ar_window": 1}, {"sma_n": 0}, {"vol_window": 1}, {"phi_thresh": 1.0},
        {"target_vol": 0.0}, {"days_per_year": 0.0}, {"days_per_year": -1.0},
        {"fee_taker": -0.1}, {"slippage_bps": -1.0},
        {"equity": Decimal("0")}, {"version": "v9.9"},
    ):
        with pytest.raises(ValueError):
            SoxUnlevParams(**kw)


def test_variant_validation() -> None:
    with pytest.raises(ValueError):
        run_unlev([0.01] * 10, "v9")


def test_empty_returns() -> None:
    with pytest.raises(ValueError):
        run_unlev([], "v0")


def test_return_at_or_below_minus_one() -> None:
    with pytest.raises(ValueError):
        run_unlev([-1.0, 0.01], "v0")
    with pytest.raises(ValueError):
        run_unlev([0.01, -1.5], "v1")


# --- 真实 CSV 加载器（tmp_path，不依赖 var 数据）---


def test_load_real_returns_and_date_filter(tmp_path) -> None:
    csv_path = tmp_path / "SMH.csv"
    csv_path.write_text(
        "date,open,high,low,close,adjclose,volume\n"
        "2025-01-01,100,100,100,100,100,1\n"
        "2025-01-02,110,110,110,110,110,1\n"
        "2025-01-03,105,105,105,105,105,1\n",
        encoding="utf-8",
    )
    from datetime import date

    dates, rets = load_real_returns("smh", root=tmp_path)
    assert dates == [date(2025, 1, 2), date(2025, 1, 3)]
    assert rets[0] == pytest.approx(0.1)
    assert rets[1] == pytest.approx(105 / 110 - 1.0)
    # 区间首日收益用区间外前收盘（无前视）
    d2, r2 = load_real_returns("smh", start=date(2025, 1, 3), root=tmp_path)
    assert d2 == [date(2025, 1, 3)]
    assert r2[0] == pytest.approx(105 / 110 - 1.0)
    # end 排他
    d3, _ = load_real_returns("smh", end=date(2025, 1, 3), root=tmp_path)
    assert d3 == [date(2025, 1, 2)]


def test_load_real_returns_bad_asset(tmp_path) -> None:
    with pytest.raises(ValueError):
        load_real_returns("soxs", root=tmp_path)
