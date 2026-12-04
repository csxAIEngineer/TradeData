"""sox_regime v0.1 金样：合成体制切换序列逐日仓位/权益冻结。不连库。

三相位确定性序列（120 日线，无随机噪声，完全确定）覆盖契约验收场景：
**动量体制捕获复利（多/空两段）+ 均值回归体制空仓避损耗**。

- A 动量上（t0..39，lr_t = 0.9·lr_{t-1} + 0.002，种子 0.05）：φ̂=0.9 精确回收，
  t11 起 φ 有效（lr[0]=NaN），t12 起 +1 持仓，权益 1000 → 1946.5830（t40 收盘峰值，+94.7% 复利）。
- B 震荡（t40..79，lr_t = −0.9·lr_{t-1}）：φ̂=−0.9，混合窗 φ 跌破 0 后 t44 平多
  （付换手成本），t44..82 空仓权益恒 1912.8453——**震荡段零损耗零换手**。
- C 动量下（t80..119，lr_t = 0.9·lr_{t-1} − 0.002）：φ̂=0.9，t83 起 −1 持仓，
  权益 1912.8453 → 3437.9585（空头复利 +79.7%）。
- 资金费夹具：t20..29 日费率 +0.0003（多头付），t90..99 +0.0002（空头收）→
  净额 −0.2244（净收）。换手 3 次（建多/平多/建空），名义 4827.0305，成本 3.3789。
- 末日收盘不再平衡：signal[119] 不产生成本。

冻结口径：positions 逐日 + equity_curve 逐日（Decimal str）+ 聚合计数 + φ 关键点
（approx 1e-9）+ 前缀无前视（前 60 日重跑逐位一致）。金样是行为保持型重构的
验收线，改生成器等于换金样。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_regime.backtest import run_sox_regime
from dataprice.strategy.sox_regime.params import evaluated_params
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)

GOLDEN_DAYS = 120
GOLDEN_FINAL_EQUITY = "3437.9585"
GOLDEN_TURNOVER_NOTIONAL = "4827.0305"
GOLDEN_COST_TOTAL = "3.3789"
GOLDEN_FUNDING_TOTAL = "-0.2244"
GOLDEN_REBALANCES = 3
GOLDEN_FLAT_DAYS = 51
GOLDEN_LONG_DAYS = 32
GOLDEN_SHORT_DAYS = 37
GOLDEN_MOMENTUM_DAYS = 70
GOLDEN_TURNOVER = 2.535098337028758
GOLDEN_FLAT_RATIO = 0.425
GOLDEN_MOMENTUM_PEAK = "1946.5830"  # t40 收盘（动量上段末峰值）
GOLDEN_FLAT_EQUITY = "1912.8453"  # t44..82 空仓段恒定权益

GOLDEN_POSITIONS = (
    (0.0,) * 12 + (1.0,) * 32 + (0.0,) * 39 + (-1.0,) * 37
)

GOLDEN_EQUITY_CURVE = (
    "1000", "1000", "1000", "1000", "1000", "1000",
    "1000", "1000", "1000", "1000", "1000", "1000",
    "1000", "1029.1303", "1058.8538", "1088.5131", "1118.1502", "1147.8062",
    "1177.5212", "1207.3341", "1237.2826", "1267.0320", "1296.9708", "1327.1328",
    "1357.5504", "1388.2549", "1419.2763", "1450.6436", "1482.3848", "1514.5268",
    "1547.0957", "1580.5810", "1614.5628", "1649.0655", "1684.1128", "1719.7277",
    "1755.9330", "1792.7510", "1830.2035", "1868.3121", "1907.0982", "1946.5830",
    "1911.0104", "1942.9962", "1914.1852", "1912.8453", "1912.8453", "1912.8453",
    "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453",
    "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453",
    "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453",
    "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453",
    "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453",
    "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453", "1912.8453",
    "1921.4188", "1934.2097", "1949.6434", "1967.5176", "1987.6580", "2009.9140",
    "2034.1554", "2060.6761", "2088.9821", "2118.9895", "2150.6254", "2183.8269",
    "2218.5396", "2254.7167", "2292.3182", "2331.3100", "2371.6634", "2412.8802",
    "2455.3985", "2499.2018", "2544.2772", "2590.6152", "2638.2090", "2687.0546",
    "2737.1505", "2788.4974", "2841.0983", "2894.9580", "2950.0831", "3006.4821",
    "3064.1649", "3123.1429", "3183.4291", "3245.0377", "3307.9841", "3372.2851",
    "3437.9585",
)


def golden_daily() -> list[Candle]:
    """三相位确定性体制切换日线（生成器即金样的一部分，改动=换金样）。"""
    lr = [0.05]
    for t in range(1, 120):
        if t < 40:
            lr.append(0.9 * lr[-1] + 0.002)  # A 动量上
        elif t < 80:
            lr.append(-0.9 * lr[-1])  # B 震荡（均值回归）
        else:
            lr.append(0.9 * lr[-1] - 0.002)  # C 动量下
    closes = [100.0]
    for r in lr[:-1]:
        closes.append(closes[-1] * math.exp(r))
    out: list[Candle] = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev if i > 0 else c
        out.append(
            Candle(
                open_ts=START + timedelta(days=i),
                open=o,
                high=max(o, c),
                low=min(o, c),
                close=c,
                volume=1.0,
            )
        )
        prev = c
    return out


def golden_funding() -> dict:
    funding = {}
    for t in range(20, 30):
        funding[(START + timedelta(days=t)).date()] = Decimal("0.0003")
    for t in range(90, 100):
        funding[(START + timedelta(days=t)).date()] = Decimal("0.0002")
    return funding


def golden_params():
    return evaluated_params(
        ar_window=10, trend_sma=5, leverage=1.0, fee_taker=0.0005, slippage_bps=2.0
    )


def test_golden_positions_and_equity_frozen() -> None:
    res = run_sox_regime(golden_daily(), golden_params(), funding_daily=golden_funding())
    assert res.days == GOLDEN_DAYS
    assert res.trade_days == GOLDEN_DAYS
    assert res.positions == GOLDEN_POSITIONS
    assert tuple(str(v) for v in res.equity_curve) == GOLDEN_EQUITY_CURVE
    assert res.realized_curve == res.equity_curve  # 日频 MTM：已实现=标记
    assert len(res.strategy_returns) == GOLDEN_DAYS


def test_golden_aggregates_frozen() -> None:
    res = run_sox_regime(golden_daily(), golden_params(), funding_daily=golden_funding())
    assert str(res.final_equity) == GOLDEN_FINAL_EQUITY
    assert str(res.turnover_notional) == GOLDEN_TURNOVER_NOTIONAL
    assert str(res.cost_total) == GOLDEN_COST_TOTAL
    assert str(res.funding_total) == GOLDEN_FUNDING_TOTAL
    assert res.rebalances == GOLDEN_REBALANCES
    assert res.flat_days == GOLDEN_FLAT_DAYS
    assert res.long_days == GOLDEN_LONG_DAYS
    assert res.short_days == GOLDEN_SHORT_DAYS
    assert res.momentum_days == GOLDEN_MOMENTUM_DAYS
    assert res.turnover == GOLDEN_TURNOVER
    assert res.flat_ratio == GOLDEN_FLAT_RATIO
    assert not res.wiped_out


def test_golden_regime_behavior() -> None:
    """体制择时语义：动量段持仓复利、震荡段空仓恒定、φ 精确回收。"""
    res = run_sox_regime(golden_daily(), golden_params(), funding_daily=golden_funding())
    # φ 回收（纯相位窗）
    assert res.phi[20] == pytest.approx(0.9, abs=1e-9)
    assert res.phi[60] == pytest.approx(-0.9, abs=1e-9)
    assert res.phi[100] == pytest.approx(0.9, abs=1e-9)
    # 暖机空仓（t0..11），t12 建多
    assert all(p == 0.0 for p in res.positions[:12])
    assert res.positions[12] == 1.0
    # 震荡段空仓：t44..82 权益恒定（零损耗零换手）
    flat = res.equity_curve[45:84]
    assert all(str(v) == GOLDEN_FLAT_EQUITY for v in flat)
    # 动量上段末峰值
    assert str(res.equity_curve[41]) == GOLDEN_MOMENTUM_PEAK
    # 动量下段空头复利
    assert all(p == -1.0 for p in res.positions[83:])
    assert res.final_equity > res.equity_curve[84]


def test_golden_prefix_no_lookahead() -> None:
    """前 60 日重跑：权益/仓位逐位一致（未来数据不影响历史）。"""
    params = golden_params()
    funding = golden_funding()
    full = run_sox_regime(golden_daily(), params, funding_daily=funding)
    prefix = run_sox_regime(golden_daily()[:60], params, funding_daily=funding)
    assert full.equity_curve[: len(prefix.equity_curve)] == prefix.equity_curve
    assert full.positions[: len(prefix.positions)] == prefix.positions
    for a, b in zip(full.phi[:60], prefix.phi[:60]):
        assert (math.isnan(a) and math.isnan(b)) or a == b
