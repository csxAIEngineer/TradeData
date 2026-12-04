"""sox_regime v0.1 单测（纯函数，不连库）。

覆盖契约验收：AR(1) 估计正确性（已知 φ 合成序列回收）、体制信号边界、
趋势方向、无前视（前缀不变 + 未来扰动）、均值回归空仓、换手成本、资金费、
杠杆、穿仓终止、暖机 trade_start、φ 前向分组统计。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_regime.backtest import run_sox_regime
from dataprice.strategy.sox_regime.params import SoxRegimeParams, evaluated_params
from dataprice.strategy.sox_regime.regime import (
    log_returns_from_closes,
    phi_forward_stats,
    regime_position,
    regime_signals,
    rolling_ar1,
    sma_series,
)
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def daily_candles(closes: list[float], start: datetime = START) -> list[Candle]:
    out: list[Candle] = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev if i > 0 else c
        out.append(
            Candle(
                open_ts=start + timedelta(days=i),
                open=o,
                high=max(o, c),
                low=min(o, c),
                close=c,
                volume=1.0,
            )
        )
        prev = c
    return out


def ar1_closes(phi: float, drift: float, n: int, seed_r: float = 0.05, p0: float = 100.0) -> list[float]:
    """确定性 AR(1) 对数收益 → 收盘序列（无噪声，OLS 应精确回收 φ）。

    种子避开不动点 drift/(1−phi)（否则序列恒定、方差 0）。
    """
    lr = [seed_r]
    for _ in range(1, n):
        lr.append(phi * lr[-1] + drift)
    closes = [p0]
    for r in lr[:-1]:
        closes.append(closes[-1] * math.exp(r))
    return closes


def oscillating_closes(n: int, p0: float = 100.0) -> list[float]:
    """φ=−0.9 无漂移震荡段（均值回归体制；−0.5 衰减太快，末段价格低于浮点分辨率）。"""
    return ar1_closes(-0.9, 0.0, n, seed_r=0.02, p0=p0)


# --- rolling_ar1：已知 φ 回收 ---


@pytest.mark.parametrize("phi", [0.5, -0.3])
def test_ar1_recovery_known_phi(phi: float) -> None:
    rng = np.random.default_rng(7)
    n = 4000
    eps = rng.normal(0.0, 0.01, n)
    r = np.empty(n)
    r[0] = 0.0
    for t in range(1, n):
        r[t] = phi * r[t - 1] + eps[t]
    # 窗 250： Hurwicz 偏差 ≈ −(1+3φ)/250 ≈ −0.01，容差 0.02 内回收
    est = rolling_ar1(r, 250)
    assert len(est) == n
    assert all(math.isnan(v) for v in est[:250])
    valid = [v for v in est[250:] if not math.isnan(v)]
    assert len(valid) == n - 250
    assert abs(float(np.mean(valid)) - phi) < 0.02
    # 确定性无噪声零漂移几何衰减序列：y=φx 精确成立，OLS 逐点回收
    # （含截距 OLS 截距估 0；衰减序列均值/方差同阶，永不数值退化）
    lr = [0.05 * phi**t for t in range(200)]
    exact = rolling_ar1(lr, 10)
    assert all(abs(v - phi) < 1e-9 for v in exact[10:])


def test_ar1_matches_numpy_polyfit() -> None:
    rng = np.random.default_rng(3)
    r = rng.normal(0.0, 0.02, 200)
    est = rolling_ar1(r, 30)
    for t in (30, 77, 199):
        expected = float(np.polyfit(r[t - 30 : t], r[t - 30 + 1 : t + 1], 1)[0])
        assert est[t] == pytest.approx(expected, abs=1e-12)


def test_ar1_nan_and_degenerate() -> None:
    # 前 window 个 NaN
    est = rolling_ar1([0.01] * 50, 10)
    assert all(math.isnan(v) for v in est[:10])
    # 常数滞后项（方差 0）→ NaN
    assert all(math.isnan(v) for v in est[10:])
    # 窗内 NaN 传播：首点 NaN → 第一个含它的窗 NaN，之后恢复
    r = [float("nan")] + [0.01, 0.02, 0.015, 0.03, 0.025, 0.04, 0.035, 0.05, 0.045, 0.06, 0.055]
    est = rolling_ar1(r, 10)
    assert math.isnan(est[10])  # 窗含 r[0]=NaN
    assert not math.isnan(est[11])
    with pytest.raises(ValueError):
        rolling_ar1([0.0] * 10, 1)


def test_ar1_prefix_invariance_no_lookahead() -> None:
    rng = np.random.default_rng(11)
    r = list(rng.normal(0.0, 0.02, 150))
    full = rolling_ar1(r, 20)
    prefix = rolling_ar1(r[:80], 20)
    # 未来数据不影响历史 φ（NaN 位按 NaN 相等比较）
    assert len(prefix) == 80
    for a, b in zip(full[:80], prefix):
        assert (math.isnan(a) and math.isnan(b)) or a == b


# --- SMA / 对数收益 ---


def test_sma_series() -> None:
    s = sma_series([1, 2, 3, 4, 5, 6], 3)
    assert math.isnan(s[0]) and math.isnan(s[1])
    assert s[2] == pytest.approx(2.0)
    assert s[5] == pytest.approx(5.0)
    assert sma_series([7.0], 1) == (7.0,)


def test_log_returns_from_closes() -> None:
    lr = log_returns_from_closes([100.0, 110.0, 99.0])
    assert math.isnan(lr[0])
    assert lr[1] == pytest.approx(math.log(1.1))
    assert lr[2] == pytest.approx(math.log(0.9))


# --- 体制信号边界 / 趋势方向 ---


def test_regime_position_boundaries() -> None:
    kw = dict(phi_thresh=0.0, leverage=2.0)
    # φ 恰好等于阈值 → 均值回归（空仓）
    assert regime_position(0.0, 110.0, 100.0, **kw) == 0.0
    # φ 略高于阈值 → 动量
    assert regime_position(1e-12, 110.0, 100.0, **kw) == 2.0
    assert regime_position(1e-12, 90.0, 100.0, **kw) == -2.0
    # 收盘==SMA → 「否则 down」（契约口径）
    assert regime_position(0.5, 100.0, 100.0, **kw) == -2.0
    # NaN φ / NaN SMA → 空仓
    assert regime_position(float("nan"), 110.0, 100.0, **kw) == 0.0
    assert regime_position(0.5, 110.0, float("nan"), **kw) == 0.0
    # φ<0 → 空仓
    assert regime_position(-0.3, 110.0, 100.0, **kw) == 0.0
    # 阈值抬高
    assert regime_position(0.15, 110.0, 100.0, phi_thresh=0.2, leverage=1.0) == 0.0
    assert regime_position(0.25, 110.0, 100.0, phi_thresh=0.2, leverage=1.0) == 1.0


def test_regime_signals_momentum_up_and_flat() -> None:
    up = ar1_closes(0.9, 0.002, 80)
    sig = regime_signals(up, ar_window=10, phi_thresh=0.0, trend_sma=5, leverage=1.0)
    assert all(math.isnan(v) for v in sig.phi[:11])  # lr[0]=NaN → φ 自 11 起有效
    assert all(abs(sig.phi[t] - 0.9) < 1e-9 for t in range(11, 80))
    assert all(v == 1.0 for v in sig.signal[15:])
    assert sig.momentum_days == 69
    osc = oscillating_closes(80)
    sig2 = regime_signals(osc, ar_window=10, phi_thresh=0.0, trend_sma=5, leverage=1.0)
    assert all(abs(sig2.phi[t] + 0.9) < 1e-9 for t in range(11, 80))
    assert all(v == 0.0 for v in sig2.signal)
    assert sig2.momentum_days == 0


def test_regime_signals_downtrend_short() -> None:
    down = ar1_closes(0.9, -0.002, 80)
    sig = regime_signals(down, ar_window=10, phi_thresh=0.0, trend_sma=5, leverage=1.5)
    assert all(v == -1.5 for v in sig.signal[15:])


# --- 回测：无前视 ---


def test_backtest_prefix_invariance() -> None:
    closes = ar1_closes(0.9, 0.002, 80)
    params = evaluated_params(ar_window=10, trend_sma=5)
    full = run_sox_regime(daily_candles(closes), params)
    prefix = run_sox_regime(daily_candles(closes[:40]), params)
    assert full.equity_curve[: len(prefix.equity_curve)] == prefix.equity_curve
    assert full.positions[: len(prefix.positions)] == prefix.positions
    assert full.signals[:40] == prefix.signals


def test_backtest_future_perturbation() -> None:
    closes = ar1_closes(0.9, 0.002, 80)
    params = evaluated_params(ar_window=10, trend_sma=5)
    base = run_sox_regime(daily_candles(closes), params)
    perturbed = closes[:50] + [c * 1.5 for c in closes[50:]]
    other = run_sox_regime(daily_candles(perturbed), params)
    # 第 50 日起未来数据改变 → 基线+前 50 个交易日权益/仓位/信号逐位不变
    assert other.equity_curve[:51] == base.equity_curve[:51]
    assert other.positions[:50] == base.positions[:50]
    assert other.signals[:50] == base.signals[:50]


# --- 回测：均值回归空仓 ---


def test_mean_reversion_flat_no_cost() -> None:
    closes = oscillating_closes(60)
    params = evaluated_params(ar_window=10, trend_sma=5)
    res = run_sox_regime(daily_candles(closes), params)
    assert all(p == 0.0 for p in res.positions)
    assert res.final_equity == Decimal("1000")
    assert res.flat_ratio == 1.0
    assert res.rebalances == 0
    assert res.cost_total == Decimal("0")
    assert res.turnover == 0.0


# --- 回测：仓位恒等式 / 换手成本 ---


def test_positions_are_lagged_signals() -> None:
    closes = ar1_closes(0.9, 0.002, 60)
    params = evaluated_params(ar_window=10, trend_sma=5)
    res = run_sox_regime(daily_candles(closes), params)
    # t 日生效仓位 = t-1 日收盘信号；首日无前日 → 0；末日信号不生效
    assert res.positions == (0.0,) + res.signals[:-1]


def test_turnover_cost_exact() -> None:
    closes = ar1_closes(0.9, 0.002, 40)
    params = evaluated_params(ar_window=10, trend_sma=5, fee_taker=0.0005, slippage_bps=0.0)
    res = run_sox_regime(daily_candles(closes), params)
    # φ 自 t=11 有效 → signal[11]=+1 → 第 12 日建仓，成本 1000×1×0.0005=0.5
    first_long = next(t for t, p in enumerate(res.positions) if p == 1.0)
    assert first_long == 12
    assert res.rebalances == 1
    assert res.cost_total == Decimal("0.5000")
    assert res.turnover_notional == Decimal("1000.0000")
    # 第 12 日权益 = (1000−0.5)×(1+r_12)（与引擎同口径 Decimal 运算）
    r12 = closes[12] / closes[11] - 1.0
    expected = (Decimal("999.5") * (Decimal("1") + Decimal(str(r12)))).quantize(Decimal("0.0001"))
    assert res.equity_curve[13] == expected  # 基线占 idx0
    # 零成本对照：权益 = 纯复利
    free = run_sox_regime(
        daily_candles(closes),
        evaluated_params(ar_window=10, trend_sma=5, fee_taker=0.0, slippage_bps=0.0),
    )
    assert free.cost_total == Decimal("0")
    assert free.final_equity > res.final_equity


def test_slippage_adds_to_cost() -> None:
    closes = ar1_closes(0.9, 0.002, 40)
    base = evaluated_params(ar_window=10, trend_sma=5, fee_taker=0.0005, slippage_bps=0.0)
    slip = evaluated_params(ar_window=10, trend_sma=5, fee_taker=0.0005, slippage_bps=2.0)
    r0 = run_sox_regime(daily_candles(closes), base)
    r2 = run_sox_regime(daily_candles(closes), slip)
    # 单边换手 1.0：额外成本 = 1000×2/1e4 = 0.2
    assert r2.cost_total - r0.cost_total == Decimal("0.2000")


# --- 回测：资金费 ---


def test_funding_long_pays_short_receives() -> None:
    up = ar1_closes(0.9, 0.002, 40)
    down = ar1_closes(0.9, -0.002, 40)
    params = evaluated_params(ar_window=10, trend_sma=5, fee_taker=0.0, slippage_bps=0.0)
    funding = { (START + timedelta(days=t)).date(): Decimal("0.001") for t in range(40) }
    long_res = run_sox_regime(daily_candles(up), params, funding_daily=funding)
    short_res = run_sox_regime(daily_candles(down), params, funding_daily=funding)
    no_fund = run_sox_regime(daily_candles(up), params)
    assert long_res.funding_total > 0  # 多头付正费率
    assert short_res.funding_total < 0  # 空头收正费率
    assert long_res.final_equity < no_fund.final_equity
    assert short_res.final_equity > run_sox_regime(daily_candles(down), params).final_equity


# --- 回测：杠杆 / 穿仓 / 暖机 ---


def test_leverage_scales_daily_returns() -> None:
    closes = ar1_closes(0.9, 0.002, 40)
    kw = dict(ar_window=10, trend_sma=5, fee_taker=0.0, slippage_bps=0.0)
    r1 = run_sox_regime(daily_candles(closes), evaluated_params(leverage=1.0, **kw))
    r2 = run_sox_regime(daily_candles(closes), evaluated_params(leverage=2.0, **kw))
    assert len(r1.strategy_returns) == len(r2.strategy_returns)
    for a, b in zip(r1.strategy_returns, r2.strategy_returns):
        assert b == pytest.approx(2.0 * a, abs=2e-6)  # Decimal 4 位量化容差


def test_wipeout_stops_trading() -> None:
    closes = [100.0, 101.0, 102.0, 103.0, 60.0, 61.0, 62.0, 63.0, 64.0, 65.0]
    params = evaluated_params(ar_window=2, trend_sma=2, phi_thresh=-0.9, leverage=3.0)
    res = run_sox_regime(daily_candles(closes), params)
    assert res.wiped_out
    assert res.wipeout_day == START + timedelta(days=4)
    assert res.final_equity < 0
    # 穿仓后强制空仓，权益平走残值
    assert all(p == 0.0 for p in res.positions[5:])
    assert res.equity_curve[-1] == res.equity_curve[5]


def test_trade_start_warmup() -> None:
    closes = ar1_closes(0.9, 0.002, 80)
    params = evaluated_params(ar_window=10, trend_sma=5)
    res = run_sox_regime(
        daily_candles(closes), params, trade_start=START + timedelta(days=30)
    )
    assert res.trade_days == 50
    assert res.trade_start_index == 30
    assert res.equity_curve[0] == Decimal("1000")  # 暖机不动权益
    # 首个交易日仓位来自暖机日（第 29 日）收盘信号
    assert res.positions[0] == res.signals[29]
    assert len(res.positions) == 50
    with pytest.raises(ValueError):
        run_sox_regime(daily_candles(closes), params, trade_start=START + timedelta(days=200))


def test_realized_equals_mark_and_returns_consistent() -> None:
    closes = ar1_closes(0.9, 0.002, 50)
    res = run_sox_regime(daily_candles(closes), evaluated_params(ar_window=10, trend_sma=5))
    assert res.realized_curve == res.equity_curve  # 日频 MTM：已实现=标记
    assert len(res.strategy_returns) == res.trade_days
    for t, r in enumerate(res.strategy_returns):
        expected = float(res.equity_curve[t + 1] / res.equity_curve[t]) - 1.0
        assert r == pytest.approx(expected, abs=1e-12)


# --- φ 前向分组统计（体制检测有效性工具） ---


def test_phi_forward_stats_groups() -> None:
    closes = [100.0 * math.exp(0.01 * t) for t in range(15)]
    peak = closes[-1]
    closes += [peak * math.exp(-0.01 * (t - 14)) for t in range(15, 30)]
    phi = [0.5] * 15 + [-0.5] * 15
    stats = phi_forward_stats(phi, closes, horizon=5)
    assert stats["n_pos"] == 15  # t=0..14（t+5<30）
    assert stats["n_neg"] == 10  # t=15..24
    assert stats["mean_pos"] > 0.0 > stats["mean_neg"]
    assert stats["welch_t"] > 0.0


# --- 参数校验 ---


def test_params_validation() -> None:
    with pytest.raises(ValueError):
        SoxRegimeParams(ar_window=1)
    with pytest.raises(ValueError):
        SoxRegimeParams(trend_sma=0)
    with pytest.raises(ValueError):
        SoxRegimeParams(leverage=0.0)
    with pytest.raises(ValueError):
        SoxRegimeParams(phi_thresh=1.0)
    with pytest.raises(ValueError):
        SoxRegimeParams(fee_taker=-0.1)
    with pytest.raises(ValueError):
        SoxRegimeParams(equity=Decimal("0"))
    with pytest.raises(ValueError):
        SoxRegimeParams(version="v9.9")
