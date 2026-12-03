"""SOX 做多马丁网格 v0.2（full 全范围预留，v02_params() 构造）单测。不连接数据库。

v0.3 升级后 evaluated_params() 已是凯利开启；本文件全部用 v02_params() 预设
（凯利关闭）复现 v0.2 语义。v0.3 单测见 test_sox_martin_v03.py。

覆盖：锚定正确性（P0=窗口首根收盘）/ 固定档位不随 mid 滚动 / 预留预算固定（复利不改预留）/
TP% 与跳空 / 深档重新武装做T循环 / 顶档开局成交 / 1x 永不强平 / lev2 强平仍触发 /
成本护栏 / 无前视 / 参数校验。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import FundingEvent, run_sox_martin
from dataprice.strategy.sox_martin.grid import anchored_rungs, channel_series, full_budgets
from dataprice.strategy.sox_martin.params import (
    SoxMartinParams,
    evaluated_params,
    v01_params,
    v02_params,
)
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def _bar(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(minutes=10 * i), o, h, l, c, 1.0)


def _flat(n: int, start: int = 0, price: float = 100.0) -> list[Candle]:
    return [_bar(i, price, price + 0.5, price - 0.5, price) for i in range(start, start + n)]


def _bottom_cycle_bars(cycles: int = 4) -> list[Candle]:
    """bar0 平台 100（暖机，不交易）；bar1 崩到 20（P0=20，顶档=20 成交）；随后 19↔21 做T循环。"""
    bars = [_bar(0, 100.0, 100.5, 99.5, 100.0)]
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))  # P0 = 20 → 档位 4/8/12/16/20，只穿顶档 20
    i = 2
    for _ in range(cycles):
        bars.append(_bar(i, 20.8, 20.9, 19.2, 19.6))  # dip 下穿 20（高点不过 TP 21）
        bars.append(_bar(i + 1, 19.6, 21.4, 19.4, 21.0))  # rally 上穿 TP 21
        i += 2
    bars.append(_bar(i, 21.0, 21.2, 20.8, 21.0))  # 垫底（最后一根不开新档）
    return bars


def _freeze(trades) -> list[tuple]:
    return [
        (
            t.rung, t.entry_index, t.exit_index, t.entry_ts.isoformat(), t.exit_ts.isoformat(),
            str(t.entry), str(t.exit), str(t.qty), str(t.target), t.reason,
            str(t.pnl), str(t.funding_paid), repr(t.leverage_used),
        )
        for t in trades
    ]


def test_anchor_is_first_trade_bar_close():
    """P0 = 交易窗口第一根 bar 收盘（不是开盘、不是暖机段价格），固定不重锚。"""
    bars = _flat(30)
    bars[10] = _bar(10, 100.0, 100.5, 89.5, 90.0)  # 窗口首根：开 100 收 90 → P0=90
    result = run_sox_martin(bars, v02_params(), trade_start=bars[10].open_ts)
    assert result.anchor_price == Decimal("90.000000")
    assert result.rung_levels == (
        Decimal("18.000000"), Decimal("36.000000"), Decimal("54.000000"),
        Decimal("72.000000"), Decimal("90.000000"),
    )
    assert result.trades  # 顶档=P0 开局即成交
    first = result.trades[0]
    assert first.rung == "down_5"
    assert first.entry == Decimal("90.000000")
    assert first.entry_index == 10
    assert all(t.entry_index >= 10 for t in result.trades)
    # 之后价格回到 100 平台也不重锚：档位仍是 90 系。
    assert result.rung_levels[-1] == Decimal("90.000000")


def test_rungs_fixed_do_not_roll_with_mid():
    """崩溃后 mid 大幅下移，档位价不变：同档两次进出价格完全一致。"""
    bars = _flat(31)  # bar30 = 窗口首根（平台 100）→ P0=100，顶档开局成交
    bars.append(_bar(31, 100.0, 100.2, 35.0, 36.0))  # 崩穿 80/60/40
    bars.append(_bar(32, 36.0, 42.5, 35.8, 41.5))  # down_2 TP=42（收在 40 上方，避免同根再下穿）
    bars.append(_bar(33, 41.5, 41.7, 39.5, 40.2))  # 再下穿 40 → down_2 重新武装再进
    bars.append(_bar(34, 40.2, 42.5, 40.0, 42.2))  # 二次 TP=42
    bars += _flat(1, start=35, price=42.2)
    result = run_sox_martin(bars, v02_params(), trade_start=bars[30].open_ts)
    d2 = [t for t in result.trades if t.rung == "down_2"]
    assert len(d2) == 2
    assert d2[0].entry == d2[1].entry == Decimal("40.000000")
    assert d2[0].entry_index == 31 and d2[1].entry_index == 33
    # mid 确实滚动了（bar33 的通道中枢明显低于 bar31），档位却不动。
    points = channel_series(bars, length=20)
    assert points[33].mid < points[31].mid - 4
    levels = set(result.rung_levels)
    assert all(t.entry in levels for t in result.trades)


def test_reserved_budget_fixed_despite_compounding():
    """TP 利润复利进权益，但预留预算锚定时固定：同档每次进场 qty 完全一致。"""
    bars = _bottom_cycle_bars(cycles=4)
    result = run_sox_martin(bars, v02_params(), trade_start=bars[1].open_ts)
    assert result.liquidation is None
    top = [t for t in result.trades if t.rung == "down_5"]
    assert len(top) == 4  # 每轮 dip 进、rally TP
    assert all(t.qty == Decimal("10.0000") for t in top)  # 200/20，不随权益增长
    assert all(t.entry == Decimal("20.000000") for t in top)
    assert result.final_equity > Decimal("1000")  # 权益确实复利增长了
    assert result.rung_budgets == (Decimal("200"),) * 5
    # 若按 v0.1 复利尺寸，末轮 qty 会 > 10；这里必须恒等。
    assert top[-1].qty == top[0].qty


def test_tp_pct_and_gap_through_tp():
    """TP = entry×(1+tp_pct)；开盘跳空穿 TP 按 TP 价 maker 平。"""
    bars = [_bar(0, 100.0, 100.5, 99.5, 100.0)]
    bars.append(_bar(1, 100.0, 100.2, 19.5, 20.0))  # P0=20，顶档 20 进
    bars.append(_bar(2, 22.0, 22.5, 21.8, 22.2))  # 开盘 22 > TP 21
    result = run_sox_martin(bars, v02_params(), trade_start=bars[1].open_ts)
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.target == Decimal("21.000000")  # 20×1.05
    assert trade.exit == trade.target
    assert trade.exit_index == 2
    # tp_pct=0.10 → TP 22；同一序列开盘 22 恰好触及。
    result10 = run_sox_martin(bars, v02_params(tp_pct=0.10), trade_start=bars[1].open_ts)
    assert result10.trades[0].target == Decimal("22.000000")


def test_deep_rung_rearms_at_same_price():
    """深档（最低价档）TP 后重新武装，档位价不变，再次下穿即再买。"""
    bars = _flat(30)
    bars.append(_bar(30, 100.0, 100.2, 19.0, 100.0))  # 深下影穿全部五档又收回，收 100 → P0=100
    bars.append(_bar(31, 100.0, 100.2, 19.0, 20.5))  # 再崩，深档 20 进场
    bars.append(_bar(32, 20.5, 21.6, 20.2, 21.2))  # down_1 TP=21
    bars.append(_bar(33, 21.2, 21.4, 19.6, 20.2))  # 再下穿 20 → down_1 再进
    bars.append(_bar(34, 20.2, 21.6, 20.0, 21.2))  # 再 TP
    bars += _flat(2, start=35, price=21.2)
    result = run_sox_martin(bars, v02_params(), trade_start=bars[30].open_ts)
    d1 = [t for t in result.trades if t.rung == "down_1"]
    assert len(d1) >= 2
    assert all(t.entry == Decimal("20.000000") for t in d1)
    assert all(t.exit == Decimal("21.000000") for t in d1)
    assert d1[0].exit_index < d1[1].entry_index  # 先平后重新武装再进


def test_top_rung_fills_at_window_open():
    """顶档 = P0：交易窗口第一根 bar 即成交（含 trade_start=None 从首根开始）。"""
    bars = _flat(31)
    bars.append(_bar(31, 100.0, 105.5, 99.8, 105.2))  # 上穿顶档 TP 105 → 平仓可见
    result = run_sox_martin(bars, v02_params(), trade_start=bars[30].open_ts)
    assert result.anchor_price == Decimal("100.000000")
    assert result.trades[0].rung == "down_5"
    assert result.trades[0].entry == Decimal("100.000000")
    assert result.trades[0].entry_index == 30
    result0 = run_sox_martin(bars, v02_params())
    assert result0.trades[0].entry_index == 0


def test_1x_full_reservation_never_liquidates():
    """lev=1 全范围预留：价格跌去 99% 也不强平（构造上标记权益 > mmr×名义）。"""
    bars = _flat(30)
    price = 100.0
    for i in range(30, 230):
        o = price
        c = max(0.5, o - 0.5)
        bars.append(_bar(i, o, o + 0.1, c - 0.1, c))
        price = c
    result = run_sox_martin(bars, v02_params(max_total_leverage=1.0))
    assert result.liquidation is None
    assert result.processed_bars == result.bars
    assert result.open_inventory is not None
    assert result.open_inventory.count == 5  # 五档全穿，全部套牢但不死
    assert result.final_mark_equity > Decimal("0")
    assert result.trades == ()  # 无 SL、无强平、无反弹 TP


def test_lev2_liquidation_still_triggers():
    """同一崩溃 lev=2：预留翻倍部署，标记权益击穿 mmr×名义 → 全仓强平、回测终止。"""
    bars = _flat(30)
    price = 100.0
    for i in range(30, 230):
        o = price
        c = max(0.5, o - 0.5)
        bars.append(_bar(i, o, o + 0.1, c - 0.1, c))
        price = c
    result = run_sox_martin(bars, v02_params(max_total_leverage=2.0))
    liq = result.liquidation
    assert liq is not None
    assert result.processed_bars < result.bars
    assert liq.mark_equity <= Decimal("0.005") * liq.total_notional
    assert all(t.reason == "liquidation" for t in result.trades)
    assert result.open_inventory is None
    assert result.mark_curve[-1] == liq.residual_equity


def test_full_mode_reservation_guaranteed_despite_equity_drain():
    """预留保证（lead 定夺）：帽 = 初始权益（锚定时）×lev 固定。

    资金费把权益抽到低于初始值，满部署的最深档仍必须成交——
    预留部署无条件保证，权益微降不能杀死底部做T循环。强平检查仍用当前标记权益。
    """
    bars = _flat(30)  # bar0 顶档 100 进（名义 200）
    bars.append(_bar(30, 100.0, 100.2, 19.0, 20.0))  # 崩穿 80/60/40/20
    bars += _flat(3, start=31, price=20.0)
    funding = [FundingEvent(ts=bars[29].open_ts, rate=Decimal("0.05"), mark=Decimal("100"))]
    result = run_sox_martin(bars, v02_params(), funding=funding)
    assert result.final_equity == Decimal("990.0000")  # 1000 − 0.05×2×100 < 初始
    assert result.cap_rejects == 0  # 预留保证：权益微降不拒预留档
    assert result.liquidation is None
    inv = result.open_inventory
    assert inv is not None
    assert inv.rungs == ("down_1", "down_2", "down_3", "down_4", "down_5")  # 五档满部署
    assert result.trades == ()


def test_full_mode_qty_rounds_down_never_exceeds_budget():
    """qty 向下取整：档位价除不尽时名义 ≤ 预算，五档合计不超帽（无发丝级帽拒）。

    P0=148.5 → 档位 29.7/59.4/89.1/118.8/148.5；200/89.1=2.244669…
    HALF_UP 会取 2.2447（名义 200.00377 > 预算），向下取整 2.2446 保证 ≤ 200。
    """
    bars = [_bar(0, 148.5, 148.6, 148.4, 148.5)]  # 锚定根 P0=148.5，顶档开局成交
    bars.append(_bar(1, 148.5, 148.6, 29.0, 30.0))  # 崩穿其余四档
    bars.append(_bar(2, 30.0, 156.5, 29.9, 156.0))  # 巨阳全部 TP，逐笔可见 qty
    bars += _flat(2, start=3, price=156.0)
    result = run_sox_martin(bars, v02_params())
    assert result.anchor_price == Decimal("148.500000")
    assert result.cap_rejects == 0
    assert len(result.trades) == 5
    assert result.open_inventory is None
    d3 = next(t for t in result.trades if t.rung == "down_3")
    assert d3.entry == Decimal("89.100000")
    assert d3.qty == Decimal("2.2446")  # 向下取整（HALF_UP 会是 2.2447）
    for t in result.trades:
        assert t.qty * t.entry <= Decimal("200.0000")  # 名义 ≤ 预算
    assert result.peak_notional <= Decimal("1000.0000")


def test_cost_guard_skips_tiny_tp_pct():
    """tp_pct=0.001 < 4×(maker+maker)=0.0016 → 全档不挂，计 cost_skips。"""
    bars = _flat(35)
    result = run_sox_martin(bars, v02_params(tp_pct=0.001))
    assert result.trades == ()
    assert result.cost_skips >= 1
    assert result.open_inventory is None


def test_no_lookahead_prefix_equivalence_full():
    """full 模式前缀回测与全量在重叠段逐笔一致（锚定只用窗口首根收盘）。"""
    bars = _bottom_cycle_bars(cycles=4)
    full = run_sox_martin(bars, v02_params(), trade_start=bars[1].open_ts)
    prefix = run_sox_martin(bars[:6], v02_params(), trade_start=bars[1].open_ts)
    overlap = [t for t in full.trades if t.entry_index < 5]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:6]
    assert prefix.anchor_price == full.anchor_price


def test_anchored_rungs_and_budgets_helpers():
    levels = anchored_rungs(Decimal("100"), (0.2, 0.4, 0.6, 0.8, 1.0))
    assert levels == tuple(Decimal(x) for x in ("20.000000", "40.000000", "60.000000", "80.000000", "100.000000"))
    budgets = full_budgets(Decimal("1000"), 1.0, 5)
    assert budgets == (Decimal("200"),) * 5
    # m>1：深档（k 小）拿大权重，Σ预算 = 权益×lev 不变。
    budgets2 = full_budgets(Decimal("1000"), 1.0, 5, mult=2.0)
    assert budgets2[0] > budgets2[-1]
    assert abs(sum(budgets2) - Decimal("1000")) < Decimal("1e-20")
    with pytest.raises(ValueError):
        anchored_rungs(Decimal("0"), (0.2, 1.0))


def test_v02_params_validation_and_presets():
    # v0.3 升级后 evaluated_params() 是凯利开启的 v0.3；v0.2 语义由 v02_params() 复现。
    assert evaluated_params().version == "v0.3"
    assert evaluated_params().kelly_enabled is True
    assert v02_params().version == "v0.2"
    assert v02_params().kelly_enabled is False
    assert v02_params().range_mode == "full"
    assert v02_params().tp_pct == 0.05
    assert v02_params().max_total_leverage == 1.0
    assert v02_params().ladder_fractions == (0.2, 0.4, 0.6, 0.8, 1.0)
    assert v02_params().weight_decay == 1.0
    assert v02_params().gate_mode == "none"
    assert v02_params().reanchor is False
    assert v01_params().version == "v0.1"
    assert v01_params().range_mode == "channel"
    assert v01_params().kelly_enabled is False
    assert v01_params(max_total_leverage=3.0).max_total_leverage == 3.0
    with pytest.raises(ValueError):
        SoxMartinParams(range_mode="bogus")
    with pytest.raises(ValueError):
        SoxMartinParams(tp_pct=0)
    with pytest.raises(ValueError):
        SoxMartinParams(ladder_fractions=(0.2, 0.4))  # 长度 != rung_count
    with pytest.raises(ValueError):
        SoxMartinParams(ladder_fractions=(0.4, 0.2, 0.6, 0.8, 1.0))  # 非递增
    with pytest.raises(ValueError):
        SoxMartinParams(ladder_fractions=(0.2, 0.4, 0.6, 0.8, 1.2))  # 超出 (0,1]
    with pytest.raises(ValueError):
        SoxMartinParams(version="v0.4")