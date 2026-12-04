"""篮子合成与套利模块单测。不连库。"""

import math

import pytest

from dataprice.strategy.sox_index.basket import (
    CAP_WEIGHTS,
    basket_buy_hold_returns,
    basket_returns,
    compounding_effect,
    equal_weights,
    rebalancing_premium,
)
from dataprice.strategy.sox_index.arb import backtest_basis_arb, backtest_ce_arb


def test_weights_normalize():
    w = equal_weights(["A", "B", "C"])
    assert sum(w.values()) == pytest.approx(1.0)
    # CAP_WEIGHTS 是原始近似权重，basket_returns 内部归一化：
    # 与手动归一化后的权重产生完全相同的篮子收益
    sub = {s: CAP_WEIGHTS[s] for s in ("XNVDA-USDT", "XAVGO-USDT")}
    r = {"XNVDA-USDT": [0.01], "XAVGO-USDT": [0.02]}
    manual = {s: sub[s] / sum(sub.values()) for s in sub}
    assert basket_returns(r, sub) == basket_returns(r, manual)


def test_basket_returns_weighted_sum():
    r = {"A": [0.01, -0.02], "B": [0.03, 0.01]}
    out = basket_returns(r, {"A": 0.5, "B": 0.5})
    assert out[0] == pytest.approx(0.02)
    assert out[1] == pytest.approx(-0.005)


def test_basket_misaligned_raises():
    with pytest.raises(ValueError, match="等长"):
        basket_returns({"A": [0.01], "B": [0.01, 0.02]}, {"A": 0.5, "B": 0.5})


def test_buy_hold_drifts_vs_constant_mix():
    # A 涨 B 跌再反转：constant-mix 与 buy-hold 不同
    r = {"A": [0.10, -0.10], "B": [-0.10, 0.10]}
    cm = basket_returns(r, {"A": 0.5, "B": 0.5})
    bh = basket_buy_hold_returns(r, {"A": 0.5, "B": 0.5})
    assert cm[0] == pytest.approx(0.0)
    assert bh[0] == pytest.approx(0.0)
    # 第二天 cm 仍 0（每日重置），bh 因权重漂移非 0
    assert cm[1] == pytest.approx(0.0)
    assert bh[1] != pytest.approx(0.0)


def test_rebalancing_premium_is_cm_minus_bh():
    r = {"A": [0.10, -0.10], "B": [-0.10, 0.10]}
    w = {"A": 0.5, "B": 0.5}
    prem = rebalancing_premium(r, w)
    cm = basket_returns(r, w)
    bh = basket_buy_hold_returns(r, w)
    assert prem == [a - b for a, b in zip(cm, bh)]


def test_compounding_effect_formula():
    # 标的 +10% 再 -10%；2x LETF
    letf = [0.20, -0.20]
    under = [0.10, -0.10]
    ce = compounding_effect(letf, under, 2.0)
    # cumL = 1.2*0.8 = 0.96 → R_L = -0.04; cumU = 1.1*0.9 = 0.99 → R_U = -0.01
    # CE = -0.04 - 2*(-0.01) = -0.02
    assert ce[-1] == pytest.approx(-0.02)


def test_ce_arb_hold_equity_equals_one_plus_ce():
    letf = [0.20, -0.20, 0.10]
    under = [0.10, -0.10, 0.05]
    r = backtest_ce_arb(letf, under, beta=2.0, mode="hold", borrow_annual=0.0, fee=0.0, slip=0.0)
    ce = compounding_effect(letf, under, 2.0)
    # 无成本无借券：权益 = 1 + CE
    assert r.equity_curve[-1] == pytest.approx(1.0 + ce[-1])


def test_ce_arb_costs_reduce_equity():
    letf = [0.01] * 5
    under = [0.003] * 5
    free = backtest_ce_arb(letf, under, mode="hold", borrow_annual=0.0, fee=0.0, slip=0.0)
    costly = backtest_ce_arb(letf, under, mode="hold", borrow_annual=0.08, fee=0.001, slip=0.0002)
    assert costly.equity_curve[-1] < free.equity_curve[-1]
    assert costly.cost_total > 0
    assert costly.borrow_total > 0


def test_ce_arb_regime_flat_days_frozen():
    letf = [0.05, -0.05, 0.05]
    under = [0.02, -0.02, 0.02]
    phi = [float("nan"), -1.0, 1.0]  # 第2天空仓
    r = backtest_ce_arb(letf, under, mode="hold", phi=phi, phi_thresh=0.0, borrow_annual=0.0, fee=0.0, slip=0.0)
    assert r.active_days < r.days


def test_basis_arb_zero_spread_zero_cost_flat():
    r = backtest_basis_arb([0.01, 0.02], [0.01, 0.02], borrow_annual=0.0, fee=0.0, slip=0.0)
    assert r.equity_curve[-1] == pytest.approx(1.0)


def test_basis_arb_positive_spread_profits():
    r = backtest_basis_arb([0.02, 0.02], [0.01, 0.01], borrow_annual=0.0, fee=0.0, slip=0.0)
    assert r.equity_curve[-1] > 1.0


def test_ce_arb_leverage_scales_payoff():
    letf = [0.20, -0.20, 0.10]
    under = [0.10, -0.10, 0.05]
    r1 = backtest_ce_arb(letf, under, beta=2.0, mode="hold", leverage=1.0, borrow_annual=0.0, fee=0.0, slip=0.0)
    r5 = backtest_ce_arb(letf, under, beta=2.0, mode="hold", leverage=5.0, borrow_annual=0.0, fee=0.0, slip=0.0)
    ce = compounding_effect(letf, under, 2.0)
    # 无成本无借券：lev=1 权益=1+CE，lev=5 权益=1+5×CE
    assert r1.equity_curve[-1] == pytest.approx(1.0 + ce[-1])
    assert r5.equity_curve[-1] == pytest.approx(1.0 + 5.0 * ce[-1])


def test_ce_arb_leverage_below_one_raises():
    with pytest.raises(ValueError, match="leverage"):
        backtest_ce_arb([0.01], [0.01], leverage=0.5)


def test_ce_arb_leverage_financing_cost():
    letf = [0.0] * 10
    under = [0.0] * 10
    free = backtest_ce_arb(letf, under, mode="hold", leverage=5.0, borrow_annual=0.0, fee=0.0, slip=0.0)
    costly = backtest_ce_arb(letf, under, mode="hold", leverage=5.0, borrow_annual=0.08, fee=0.0, slip=0.0)
    # 零收益但 5x 融资+借券成本 → 权益下降
    assert free.equity_curve[-1] == pytest.approx(1.0)
    assert costly.equity_curve[-1] < 1.0
    assert costly.borrow_total > 0
