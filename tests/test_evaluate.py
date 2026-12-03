"""sox_martin.evaluate 指标模块单测（纯函数，不连库）。

已知序列验证：日收益重采样（含时区）/ Sharpe / Sortino / 年化收益 / 最大回撤 /
Calmar / 对数增长 / 交易层指标 / 块自助可复现 / deflated Sharpe 单调性。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pytest

from dataprice.strategy.sox_martin.evaluate import (
    annualized_return,
    annualized_vol,
    avg_log_growth,
    block_bootstrap_sharpe,
    budget_switches,
    calmar,
    daily_returns,
    deflated_sharpe,
    expectancy,
    max_drawdown,
    profit_factor,
    sharpe,
    sortino,
    trade_metrics,
    win_rate,
)

UTC = timezone.utc
SQRT365 = math.sqrt(365.0)


def _ts(day: int, hour: int = 12, tz=UTC) -> datetime:
    return datetime(2026, 1, 1, hour, tzinfo=tz) + timedelta(days=day)


# --- daily_returns ---------------------------------------------------------


def test_daily_returns_utc_resample_last_per_day():
    # 每天两根 bar，日末标记 100/110/121/133.1 → 日收益恒 10%。
    marks = [100.0, 100.0, 110.0, 110.0, 121.0, 121.0, 133.1, 133.1]
    stamps = [_ts(d, h) for d in range(4) for h in (8, 20)]
    r = daily_returns(marks, stamps)
    assert len(r) == 3  # 首日自身盘中变动不计入
    assert r.to_numpy() == pytest.approx([0.1, 0.1, 0.1])


def test_daily_returns_timezone_converted_to_utc():
    # +08:00 的 00:30 属于前一 UTC 日：Jan2 00:30+08 = Jan1 16:30 UTC。
    tz8 = timezone(timedelta(hours=8))
    marks = [100.0, 110.0, 121.0]
    stamps = [
        datetime(2026, 1, 2, 0, 30, tzinfo=tz8),  # Jan1 16:30 UTC
        datetime(2026, 1, 2, 12, 0, tzinfo=tz8),  # Jan2 04:00 UTC
        datetime(2026, 1, 3, 0, 30, tzinfo=tz8),  # Jan2 16:30 UTC
    ]
    r = daily_returns(marks, stamps)
    # UTC 日末：Jan1=100，Jan2=121 → 单收益 21%。
    assert r.to_numpy() == pytest.approx([0.21])


def test_daily_returns_decimal_and_length_check():
    r = daily_returns([Decimal("100"), Decimal("110")], [_ts(0), _ts(1)])
    assert r.to_numpy() == pytest.approx([0.1])
    with pytest.raises(ValueError):
        daily_returns([100.0], [_ts(0), _ts(1)])
    assert daily_returns([], []).empty


# --- sharpe / sortino / vol ------------------------------------------------


def test_sharpe_known_series():
    # mean=0.02, std(ddof=1)=0.01 → Sharpe=2√365。
    assert sharpe([0.01, 0.02, 0.03]) == pytest.approx(2.0 * SQRT365)


def test_sharpe_zero_std_and_empty():
    assert sharpe([0.01, 0.01, 0.01]) == 0.0
    assert math.isnan(sharpe([]))
    assert math.isnan(sharpe([0.01]))


def test_sortino_known_series():
    r = [0.01, -0.01, 0.02, -0.03]
    mean = sum(r) / 4
    downside = math.sqrt((0.01**2 + 0.03**2) / 4)
    assert sortino(r) == pytest.approx(mean / downside * SQRT365)


def test_sortino_no_downside():
    assert sortino([0.01, 0.02, 0.03]) == float("inf")
    assert sortino([0.0, 0.0, 0.0]) == 0.0


def test_annualized_vol():
    r = [0.01, 0.02, 0.03]
    assert annualized_vol(r) == pytest.approx(0.01 * SQRT365)


def test_annualized_return_geometric():
    r = [0.001] * 365
    assert annualized_return(r) == pytest.approx(1.001**365 - 1.0)
    assert math.isnan(annualized_return([-1.0, 0.5]))  # 总权益归零不可年化
    assert math.isnan(annualized_return([]))


def test_avg_log_growth():
    assert avg_log_growth([0.01] * 10) == pytest.approx(math.log(1.01) * 365)
    assert avg_log_growth([0.1, -1.0]) == float("-inf")
    assert math.isnan(avg_log_growth([]))


# --- drawdown / calmar -----------------------------------------------------


def test_max_drawdown_known_curve():
    assert max_drawdown([100, 120, 90, 110, 80]) == pytest.approx(40 / 120)
    assert max_drawdown([100, 110, 105, 120]) == pytest.approx(5 / 110)
    assert max_drawdown([100, 110, 120]) == 0.0
    assert max_drawdown([]) == 0.0


def test_max_drawdown_decimal():
    curve = [Decimal("100"), Decimal("120"), Decimal("90")]
    assert max_drawdown(curve) == pytest.approx(0.25)


def test_calmar():
    assert calmar(0.2, 0.1) == pytest.approx(2.0)
    assert calmar(0.2, 0.0) is None
    assert calmar(None, 0.1) is None
    assert calmar(float("nan"), 0.1) is None


# --- trade layer -----------------------------------------------------------


def test_profit_factor_expectancy_win_rate():
    pnls = [Decimal("10"), Decimal("-5"), Decimal("20"), Decimal("-5")]
    assert profit_factor(pnls) == pytest.approx(3.0)
    assert expectancy(pnls) == pytest.approx(5.0)
    assert win_rate(pnls) == pytest.approx(0.5)
    assert profit_factor([1.0, 2.0]) == float("inf")
    assert profit_factor([-1.0]) == 0.0
    assert math.isnan(profit_factor([]))
    assert math.isnan(expectancy([]))
    assert math.isnan(win_rate([]))


def test_trade_metrics_costs_and_turnover():
    # target 单：qty2 entry100 exit101，双边 maker 0.0002 → 费 0.0804，pnl 1.9196。
    t1 = SimpleNamespace(
        pnl=Decimal("1.9196"), qty=Decimal("2"), entry=Decimal("100"),
        exit=Decimal("101"), reason="target",
    )
    # derisk 单：qty1 entry100 exit95（含 2bps 滑点），进 maker 0.02 出 taker 0.0475。
    t2 = SimpleNamespace(
        pnl=Decimal("-5.0675"), qty=Decimal("1"), entry=Decimal("100"),
        exit=Decimal("95"), reason="derisk",
    )
    m = trade_metrics([t1, t2], funding_total=Decimal("0.5"), slippage_bps=2.0, mean_equity=1000.0)
    close2 = 95.0 / (1.0 - 2.0 / 1e4)
    slip2 = close2 - 95.0
    fees = (2.0 - 1.9196) + (-5.0 - (-5.0675))
    assert m["n_trades"] == 2
    assert m["win_rate"] == pytest.approx(0.5)
    assert m["profit_factor"] == pytest.approx(1.9196 / 5.0675)
    assert m["expectancy"] == pytest.approx((1.9196 - 5.0675) / 2)
    assert m["gross_profit"] == pytest.approx(2.0)
    assert m["fees"] == pytest.approx(fees)
    assert m["slippage_cost"] == pytest.approx(slip2)
    assert m["total_cost"] == pytest.approx(fees + slip2 + 0.5)
    assert m["cost_ratio"] == pytest.approx((fees + slip2 + 0.5) / 2.0)
    assert m["turnover"] == pytest.approx((200 + 202 + 100 + 95) / 1000)


def test_trade_metrics_empty():
    m = trade_metrics([])
    assert m["n_trades"] == 0
    assert m["cost_ratio"] is None
    assert m["turnover"] is None
    assert math.isnan(m["win_rate"])


def test_budget_switches():
    assert budget_switches([Decimal("100"), Decimal("100"), Decimal("50"), Decimal("50"), Decimal("75")]) == 2
    assert budget_switches([]) == 0
    assert budget_switches([100]) == 0


# --- block bootstrap -------------------------------------------------------


def test_bootstrap_reproducible_and_covers_point():
    rng = np.random.default_rng(7)
    r = rng.normal(0.001, 0.01, 400)
    ci1 = block_bootstrap_sharpe(r, block=20, n=500, seed=42)
    ci2 = block_bootstrap_sharpe(r, block=20, n=500, seed=42)
    assert ci1 == ci2  # 同 seed 完全可复现
    lo, hi = ci1
    point = sharpe(r)
    assert lo < point < hi  # iid 正态样本：点估计应落在 CI 内
    assert lo < hi
    ci3 = block_bootstrap_sharpe(r, block=20, n=500, seed=43)
    assert ci3 != ci1  # 不同 seed 路径不同


def test_bootstrap_degenerate():
    lo, hi = block_bootstrap_sharpe([0.01], block=20, n=100, seed=1)
    assert math.isnan(lo) and math.isnan(hi)


def test_bootstrap_negative_drift_ci_below_zero():
    # 强负漂移日收益：CI 应整体在 0 以下。
    r = [-0.004 + 0.0001 * (i % 7) for i in range(300)]
    lo, hi = block_bootstrap_sharpe(r, block=20, n=500, seed=3)
    assert hi < 0.0


# --- deflated Sharpe -------------------------------------------------------


def test_deflated_monotone_in_sharpe():
    hi, p_hi = deflated_sharpe(0.10, n_trials=35, n_obs=500, skew=0.0, kurt=3.0)
    lo, p_lo = deflated_sharpe(0.05, n_trials=35, n_obs=500, skew=0.0, kurt=3.0)
    assert hi > lo
    assert p_hi == pytest.approx(1.0 - hi)
    assert p_lo == pytest.approx(1.0 - lo)
    assert 0.0 <= lo <= hi <= 1.0


def test_deflated_monotone_decreasing_in_trials():
    few, _ = deflated_sharpe(0.08, n_trials=10, n_obs=500, skew=0.0, kurt=3.0)
    many, _ = deflated_sharpe(0.08, n_trials=100, n_obs=500, skew=0.0, kurt=3.0)
    assert many < few  # 试验越多，期望最大 Sharpe 越高，DSR 越低


def test_deflated_extremes():
    # 零 Sharpe + 多试验 → DSR < 0.5；极强 Sharpe → DSR ≈ 1。
    zero, _ = deflated_sharpe(0.0, n_trials=35, n_obs=500, skew=0.0, kurt=3.0)
    assert zero < 0.5
    strong, p = deflated_sharpe(0.5, n_trials=35, n_obs=1000, skew=0.0, kurt=3.0)
    assert strong > 0.999
    assert p < 0.001
    # N=1 退化：SR*=0 → 正 Sharpe 的 DSR>0.5。
    one, _ = deflated_sharpe(0.05, n_trials=1, n_obs=500, skew=0.0, kurt=3.0)
    assert one > 0.5
    nan_dsr, nan_p = deflated_sharpe(0.1, n_trials=35, n_obs=1, skew=0.0, kurt=3.0)
    assert math.isnan(nan_dsr) and math.isnan(nan_p)


def test_deflated_fat_tails_penalty():
    # 负偏+高峰度（马丁典型）应降低 DSR（同 Sharpe 下尾部风险更大）。
    normal, _ = deflated_sharpe(0.08, n_trials=35, n_obs=500, skew=0.0, kurt=3.0)
    fat, _ = deflated_sharpe(0.08, n_trials=35, n_obs=500, skew=-1.5, kurt=12.0)
    assert fat < normal