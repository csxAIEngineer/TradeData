"""sox_martin v0.2（全范围预留网格）锁定参数下的逐笔金样（v02_params() 构造，
冻结值一字不动）。不连接数据库。v0.3 升级后 evaluated_params() 已是凯利开启；
本金样全部用 v02_params() 预设（凯利关闭）复现 v0.2 语义。

合成 10m 序列（固定种子）覆盖用户指定的核心场景：
- 暖机（0..59）：平台 100；
- 开局（60）：锚定 P0=100，顶档 down_5=P0 开局即成交；
- 崩溃（61..110）：单边跌穿全部深档 80/60/40/20；
- 底部做T（111..350）：20 附近震荡，**底部档 down_1 在低位持续做T循环**（核心场景）；
- 反弹（351..420）：部分解套（down_2 TP=42），深档仍套牢；
- 尾部（421..519）：回落，down_2 在 40 重新武装再进，收尾库存 down_2..down_5。

两个冻结场景：
1. 默认 v0.2（tp_pct=0.05 / lev=1.0）：全量逐笔 + 双曲线口径 + 末库存；
2. lev=2（同一序列）：崩溃段标记权益击穿 mmr×名义 → 全仓强平、回测终止。

金样是行为保持型重构的验收线：任何改动后 trades 必须逐字段一致
（Decimal 用 str、float 用 repr 冻结）。改生成器等于换金样，必须重新审视。
v0.1 金样（channel 语义）原样保留在 test_sox_martin_golden.py。
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta
from decimal import Decimal

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import FundingEvent, run_sox_martin
from dataprice.strategy.sox_martin.params import v02_params
from dataprice.timeutil import UTC

GOLDEN_V02_BARS = 520

# --- 场景 1：默认 v0.2（tp_pct=0.05 / lev=1.0） ---
GOLDEN_V02_FINAL_EQUITY = "1218.9973"
GOLDEN_V02_PEAK = 5
GOLDEN_V02_CAP_REJECTS = 0
GOLDEN_V02_COST_SKIPS = 0
GOLDEN_V02_FUNDING_TOTAL = "-0.8013"
GOLDEN_V02_MAX_FLOAT_LOSS = "566.5916"
GOLDEN_V02_REALIZED_LEN = 23
GOLDEN_V02_MARK_LEN = GOLDEN_V02_BARS
GOLDEN_V02_INVENTORY = (4, "799.9980", "-359.0091", "34.362860", ("down_2", "down_3", "down_4", "down_5"))
GOLDEN_V02_TRADES: list[tuple] = [
    ('down_1', 110, 117, '2026-01-01T18:20:00+00:00', '2026-01-01T19:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0421', '0.19992398889942045'),
    ('down_1', 123, 129, '2026-01-01T20:30:00+00:00', '2026-01-01T21:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0172', '0.19793337760443214'),
    ('down_1', 135, 141, '2026-01-01T22:30:00+00:00', '2026-01-01T23:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0018', '0.19600191376268597'),
    ('down_1', 147, 153, '2026-01-02T00:30:00+00:00', '2026-01-02T01:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0189', '0.19411090798482986'),
    ('down_1', 159, 165, '2026-01-02T02:30:00+00:00', '2026-01-02T03:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0063', '0.1922522349322311'),
    ('down_1', 170, 177, '2026-01-02T04:20:00+00:00', '2026-01-02T05:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0059', '0.19043246355527316'),
    ('down_1', 182, 189, '2026-01-02T06:20:00+00:00', '2026-01-02T07:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0145', '0.18865334994111657'),
    ('down_1', 194, 201, '2026-01-02T08:20:00+00:00', '2026-01-02T09:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0179', '0.18689477048808223'),
    ('down_1', 207, 213, '2026-01-02T10:30:00+00:00', '2026-01-02T11:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0086', '0.1851714859243284'),
    ('down_1', 218, 225, '2026-01-02T12:20:00+00:00', '2026-01-02T13:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0108', '0.18348618803132438'),
    ('down_1', 230, 237, '2026-01-02T14:20:00+00:00', '2026-01-02T15:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0065', '0.18182760379401477'),
    ('down_1', 242, 249, '2026-01-02T16:20:00+00:00', '2026-01-02T17:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0006', '0.18020732492317762'),
    ('down_1', 253, 261, '2026-01-02T18:10:00+00:00', '2026-01-02T19:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0084', '0.17861137691956996'),
    ('down_1', 267, 273, '2026-01-02T20:30:00+00:00', '2026-01-02T21:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0093', '0.17704420103227392'),
    ('down_1', 279, 285, '2026-01-02T22:30:00+00:00', '2026-01-02T23:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0029', '0.1755000676991511'),
    ('down_1', 291, 297, '2026-01-03T00:30:00+00:00', '2026-01-03T01:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0068', '0.17398811556777802'),
    ('down_1', 302, 309, '2026-01-03T02:20:00+00:00', '2026-01-03T03:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0024', '0.17250209633172567'),
    ('down_1', 315, 321, '2026-01-03T04:30:00+00:00', '2026-01-03T05:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0081', '0.17104231390147262'),
    ('down_1', 327, 333, '2026-01-03T06:30:00+00:00', '2026-01-03T07:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0018', '0.1696063978246962'),
    ('down_1', 336, 345, '2026-01-03T08:00:00+00:00', '2026-01-03T09:30:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '0.0170', '0.16819624330326657'),
    ('down_1', 348, 352, '2026-01-03T10:00:00+00:00', '2026-01-03T10:40:00+00:00', '20.000000', '21.000000', '10.0000', '21.000000', 'target', '9.9180', '-0.0017', '0.1668103598908493'),
    ('down_2', 97, 411, '2026-01-01T16:10:00+00:00', '2026-01-03T20:30:00+00:00', '40.000000', '42.000000', '5.0000', '42.000000', 'target', '9.9180', '-0.0282', '0.19993028430986115'),
]

# --- 场景 2：lev=2 强平（预留保证帽 + qty 向下取整后重新冻结 2026-12-03） ---
GOLDEN_V02_LIQ_FINAL_EQUITY = "-23.7206"
GOLDEN_V02_LIQ_PROCESSED = 109
GOLDEN_V02_LIQ_EVENT = ("2026-01-01T18:10:00+00:00", 108, "-22.9973", "1599.9960", 4, "-23.7206")
GOLDEN_V02_LIQ_TRADES: list[tuple] = [
    ('down_5', 60, 108, '2026-01-01T10:00:00+00:00', '2026-01-01T18:10:00+00:00', '100.000000', '22.446403', '4.0000', '105.000000', 'liquidation', '-310.3393', '-0.3610', '0.4'),
    ('down_4', 73, 108, '2026-01-01T12:10:00+00:00', '2026-01-01T18:10:00+00:00', '80.000000', '22.446403', '5.0000', '84.000000', 'liquidation', '-287.9041', '-0.2144', '0.39992421436137854'),
    ('down_3', 85, 108, '2026-01-01T14:10:00+00:00', '2026-01-01T18:10:00+00:00', '60.000000', '22.446403', '6.6666', '63.000000', 'liquidation', '-250.5096', '-0.1607', '0.3998526927949023'),
    ('down_2', 97, 108, '2026-01-01T16:10:00+00:00', '2026-01-01T18:10:00+00:00', '40.000000', '22.446403', '10.0000', '42.000000', 'liquidation', '-175.7282', '-0.0245', '0.39972115452260504'),
]


def _golden_bars() -> list[Candle]:
    rng = random.Random(20261204)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[Candle] = []
    price = 100.0
    for i in range(GOLDEN_V02_BARS):
        if i < 60:  # 暖机：平台 100
            o = price
            c = 100.0 + rng.uniform(-0.2, 0.2)
            h = max(o, c) + rng.uniform(0.1, 0.3)
            l = min(o, c) - rng.uniform(0.1, 0.3)
        elif i == 60:  # 锚定根：P0 = 收盘 100，顶档开局即成交
            o, h, l, c = 100.0, 100.4, 99.6, 100.0
        elif i < 111:  # 崩溃：100 → ~20，跌穿全部深档
            o = price
            c = o - 1.6 + rng.uniform(-0.2, 0.2)
            h = max(o, c) + rng.uniform(0.05, 0.2)
            l = min(o, c) - rng.uniform(0.05, 0.2)
        elif i < 351:  # 底部震荡：down_1（20）持续做T循环
            j = (i - 111) % 12
            o = price
            if j == 0:  # dip 下穿 20
                c = 19.5 + rng.uniform(-0.2, 0.2)
                h = max(o, c) + rng.uniform(0.1, 0.3)
                l = min(o, c) - rng.uniform(0.4, 0.9)
            elif j == 6:  # rally 上穿 TP 21
                h = 21.5 + rng.uniform(0.0, 0.5)
                c = 21.0 + rng.uniform(-0.1, 0.1)
                l = min(o, c) - rng.uniform(0.1, 0.3)
            else:  # 均值回归到 20 附近
                c = price + (20.0 - price) * 0.3 + rng.uniform(-0.15, 0.15)
                h = max(o, c) + rng.uniform(0.05, 0.2)
                l = min(o, c) - rng.uniform(0.05, 0.2)
        elif i < 421:  # 反弹：20 → ~45，部分解套（down_2 TP 42）
            o = price
            c = o + 0.36 + rng.uniform(-0.05, 0.05)
            h = max(o, c) + rng.uniform(0.05, 0.2)
            l = min(o, c) - rng.uniform(0.05, 0.2)
        else:  # 尾部回落：45 → ~34，down_2 在 40 再进，留库存
            o = price
            c = o - 0.11 + rng.uniform(-0.03, 0.03)
            h = max(o, c) + rng.uniform(0.02, 0.1)
            l = min(o, c) - rng.uniform(0.02, 0.1)
        bars.append(Candle(start + timedelta(minutes=10 * i), o, h, l, c, 1.0))
        price = c
    return bars


def _golden_funding(bars: list[Candle]) -> list[FundingEvent]:
    """合成资金费时点（每 8 根 10m 一个）；mark 用当根 close。

    崩溃/底部段费率偏负（perp 折价、多头收钱），后段转正——净效果权益增长，
    固定预留（合计=初始权益×lev）恰好满部署不被当前权益帽拒。
    """
    frng = random.Random(7)
    events: list[FundingEvent] = []
    for i in range(0, len(bars), 8):
        rate = 0.0004 * math.sin(i / 200) - 0.00035 + frng.uniform(-0.0001, 0.0001)
        rate = max(-0.0047, min(0.0047, rate))
        events.append(
            FundingEvent(
                ts=bars[i].open_ts,
                rate=Decimal(format(rate, ".10f")),
                mark=Decimal(format(bars[i].close, ".10f")),
            )
        )
    return events


def _freeze(trades) -> list[tuple]:
    return [
        (
            t.rung, t.entry_index, t.exit_index, t.entry_ts.isoformat(), t.exit_ts.isoformat(),
            str(t.entry), str(t.exit), str(t.qty), str(t.target), t.reason,
            str(t.pnl), str(t.funding_paid), repr(t.leverage_used),
        )
        for t in trades
    ]


def _run_default():
    bars = _golden_bars()
    return run_sox_martin(
        bars, v02_params(), funding=_golden_funding(bars), trade_start=bars[60].open_ts
    )


def _run_liquidation():
    bars = _golden_bars()
    return run_sox_martin(
        bars,
        v02_params(max_total_leverage=2.0),
        funding=_golden_funding(bars),
        trade_start=bars[60].open_ts,
    )


def test_golden_v02_default_trades_under_locked_params():
    result = _run_default()
    assert result.bars == GOLDEN_V02_BARS
    assert result.processed_bars == GOLDEN_V02_BARS
    assert str(result.final_equity) == GOLDEN_V02_FINAL_EQUITY
    assert result.peak_concurrent == GOLDEN_V02_PEAK
    assert result.cap_rejects == GOLDEN_V02_CAP_REJECTS
    assert result.cost_skips == GOLDEN_V02_COST_SKIPS
    assert str(result.funding_total) == GOLDEN_V02_FUNDING_TOTAL
    assert str(result.max_float_loss) == GOLDEN_V02_MAX_FLOAT_LOSS
    assert len(result.realized_curve) == GOLDEN_V02_REALIZED_LEN
    assert len(result.mark_curve) == GOLDEN_V02_MARK_LEN
    assert result.liquidation is None
    inv = result.open_inventory
    assert inv is not None
    assert (
        inv.count, str(inv.notional), str(inv.floating_pnl), str(inv.last_close), inv.rungs
    ) == GOLDEN_V02_INVENTORY
    assert _freeze(result.trades) == GOLDEN_V02_TRADES


def test_golden_v02_covers_anchor_crash_bottom_t_cycle():
    """核心场景覆盖：锚定/顶档开局成交/崩溃穿全档/底部持续做T/反弹部分解套/收尾库存。"""
    result = _run_default()
    # 锚定：P0=100，档位 20/40/60/80/100，预留预算各 200（锚定时固定）。
    assert result.anchor_price == Decimal("100.000000")
    assert result.rung_levels == tuple(
        Decimal(x) for x in ("20.000000", "40.000000", "60.000000", "80.000000", "100.000000")
    )
    assert result.rung_budgets == (Decimal("200"),) * 5
    # 顶档开局即成交：bar60 锚定根收盘 100 建 down_5（qty=200/100=2），
    # bar61 收盘浮亏立刻进标记曲线（顶档未平，不在 trades 里，用 mark 逐 bar 复算验证）。
    bars = _golden_bars()
    close61 = Decimal(format(bars[61].close, ".10f")).quantize(Decimal("0.000001"))
    assert result.mark_curve[61] == (Decimal("1000") + Decimal("2") * (close61 - Decimal("100"))).quantize(Decimal("0.0001"))
    # 崩溃段五档全进（并发峰值 5），预留满部署无帽拒。
    assert result.peak_concurrent == 5
    assert result.cap_rejects == 0
    # 底部档 down_1 在低位持续做T：≥15 轮，全部 20 进 21 平，预算固定 qty=10。
    d1 = [t for t in result.trades if t.rung == "down_1"]
    assert len(d1) >= 15
    assert all(t.entry == Decimal("20.000000") for t in d1)
    assert all(t.exit == Decimal("21.000000") for t in d1)
    assert all(t.qty == Decimal("10.0000") for t in d1)
    assert all(t.reason == "target" for t in d1)
    assert all(100 <= t.entry_index < 351 for t in d1)  # 全部在崩溃末/底部段
    # 反弹部分解套：down_2 崩溃进场后在反弹段 TP=42。
    d2 = [t for t in result.trades if t.rung == "down_2"]
    assert any(t.entry_index < 111 and 351 <= t.exit_index < 421 for t in d2)
    # 收尾库存：down_2 尾部重新武装再进 + 深档 down_3/4/5 套牢。
    inv = result.open_inventory
    assert inv is not None
    assert inv.rungs == ("down_2", "down_3", "down_4", "down_5")
    # 全部平仓单盈利（100% 胜率），已实现曲线恢复增长，标记曲线含深坑。
    assert all(t.pnl > 0 for t in result.trades)
    assert result.final_equity > Decimal("1000")
    assert result.final_mark_equity < result.final_equity
    assert result.max_float_loss > Decimal("500")
    assert result.funding_total != 0


def test_golden_v02_liquidation_under_lev2():
    result = _run_liquidation()
    liq = result.liquidation
    assert liq is not None
    assert str(result.final_equity) == GOLDEN_V02_LIQ_FINAL_EQUITY
    assert result.processed_bars == GOLDEN_V02_LIQ_PROCESSED
    assert result.processed_bars < result.bars  # 终止
    assert (
        liq.ts.isoformat(), liq.bar_index, str(liq.mark_equity),
        str(liq.total_notional), liq.positions_closed, str(liq.residual_equity),
    ) == GOLDEN_V02_LIQ_EVENT
    assert len(result.mark_curve) == result.processed_bars
    assert result.mark_curve[-1] == liq.residual_equity
    assert result.open_inventory is None
    assert _freeze(result.trades) == GOLDEN_V02_LIQ_TRADES
    assert all(t.reason == "liquidation" for t in result.trades if t.exit_index == liq.bar_index)