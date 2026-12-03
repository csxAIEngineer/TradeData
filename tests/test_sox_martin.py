"""SOX 做多马丁网格 v0.1 语义单测（v01_params() 构造）。不连接数据库。

v0.2（full 模式）单测见 test_sox_martin_v02.py。

覆盖：档位武装与做T循环 / TP 冻结与跳空 / 名义帽 / 马丁权重归一 / 强平触发与终止 /
双曲线正确性 / 资金费逐时点 / 无前视 / 样本末库存 / 成本护栏 / 无 SL 无斜率门。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.contracts import q_cash, q_px
from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import FundingEvent, run_sox_martin
from dataprice.strategy.sox_martin.grid import channel_series, martin_weights
from dataprice.strategy.sox_martin.params import SoxMartinParams, evaluated_params, v01_params
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def _bar(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(minutes=10 * i), o, h, l, c, 1.0)


def _flat(n: int, start: int = 0, price: float = 100.0) -> list[Candle]:
    """平台 bar：mid=price，width=1（h=price+0.5，l=price−0.5）。"""
    return [_bar(i, price, price + 0.5, price - 0.5, price) for i in range(start, start + n)]


def _dip(i: int, low: float = 97.5, close: float = 98.0) -> Candle:
    return _bar(i, 100.0, 100.5, low, close)


def _rally(i: int, high: float = 100.6, close: float = 100.2, open_: float = 98.0) -> Candle:
    return _bar(i, open_, high, min(open_, close) - 0.2, close)


def _t_cycle_bars() -> list[Candle]:
    """30 根暖机 + dip(30) 进 down_1/down_2 + rally(31) 双 TP + 平台 + 二次 dip(35)/rally(36)。"""
    bars = _flat(30)
    bars.append(_dip(30))
    bars.append(_rally(31))
    bars += _flat(3, start=32)
    bars.append(_bar(35, 100.0, 100.5, 96.5, 98.5))
    bars.append(_bar(36, 98.5, 101.0, 98.3, 100.8))
    bars += _flat(2, start=37)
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


def test_rung_arming_and_t_cycle():
    """每档一笔；TP 后重新武装需新下穿；同档两次进出 = 做T循环。"""
    result = run_sox_martin(_t_cycle_bars(), v01_params())
    assert result.liquidation is None
    assert result.open_inventory is None
    assert len(result.trades) == 4
    assert [t.rung for t in result.trades] == ["down_2", "down_1", "down_2", "down_1"]
    assert all(t.reason == "target" for t in result.trades)
    assert all(t.pnl > 0 for t in result.trades)
    # 第一轮：bar30 进、bar31 平；第二轮：bar35 进、bar36 平。
    assert [(t.entry_index, t.exit_index) for t in result.trades] == [
        (30, 31), (30, 31), (35, 36), (35, 36)
    ]
    # down_3 及以下没被下穿，不挂。
    assert result.peak_concurrent == 2


def test_tp_frozen_at_entry_width():
    """TP = entry + tp_widths×width_at_entry 冻结；之后 width 膨胀不改 TP。"""
    bars = _flat(30)
    bars.append(_dip(30, low=98.5, close=98.8))  # 只进 down_1（99）
    # 之后几根巨幅 bar 把 width 撑大（深档也会进场，不影响本断言）。
    bars.append(_bar(31, 98.8, 99.5, 88.0, 92.0))
    bars.append(_bar(32, 92.0, 99.0, 91.0, 98.0))
    bars.append(_bar(33, 98.0, 101.5, 97.5, 101.0))  # 上穿冻结 TP=100
    result = run_sox_martin(bars, v01_params())
    trade = next(t for t in result.trades if t.entry_index == 30 and t.rung == "down_1")
    points = channel_series(bars, length=20)
    point = points[30]
    mid_d = q_px(Decimal(format(point.mid, ".10f")))
    width_d = q_px(Decimal(format(point.width, ".10f")))
    entry = q_px(mid_d - width_d)
    assert trade.entry == entry == Decimal("99.000000")
    assert trade.target == q_px(entry + width_d) == Decimal("100.000000")
    # bar33 当根 width 已远大于进场时的 1，TP 仍是冻结的 100。
    assert points[33].width > 1.5
    assert trade.exit == Decimal("100.000000")
    assert trade.exit_index == 33


def test_gap_through_tp_exits_at_target():
    """开盘跳空穿 TP → 按 TP 价 maker 平（有利跳空按目标价，不按开盘价）。"""
    bars = _flat(30)
    bars.append(_dip(30, low=98.5, close=98.8))
    bars.append(_bar(31, 101.0, 101.5, 100.8, 101.2))  # 开盘 101 > TP 100
    result = run_sox_martin(bars, v01_params())
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.reason == "target"
    assert trade.exit == trade.target == Decimal("100.000000")
    assert trade.exit_index == 31


def test_notional_cap_rejects_after_funding_drain():
    """资金费抽走权益后帽收窄，新档超限被拒并计数。"""
    bars = _flat(30)
    bars.append(_dip(30, low=95.5, close=95.8))  # 进 down_1..down_4，名义≈800
    bars.append(_bar(31, 95.8, 96.0, 92.5, 93.0))  # 深穿 down_5 → 应被帽拒
    bars += _flat(2, start=32, price=93.0)
    funding = [
        FundingEvent(
            ts=bars[31].open_ts, rate=Decimal("0.3"), mark=Decimal("96")
        )
    ]
    result = run_sox_martin(bars, v01_params(), funding=funding)
    assert result.cap_rejects >= 1
    assert result.liquidation is None
    assert result.open_inventory is not None
    assert "down_5" not in result.open_inventory.rungs
    assert result.open_inventory.count == 4
    # 权益被资金费抽走 ~236，帽 < 已占名义。
    assert result.final_equity < Decimal("800")


def test_martin_weights_normalized():
    """m=1 等权（全 1）；m=2 权重 1:2:4:8:16 归一化到均值 1（Σ=rung_count）。"""
    assert martin_weights(1.0, 5) == (Decimal("1"),) * 5
    w = martin_weights(2.0, 5)
    expected = tuple(Decimal(5) * Decimal(2) ** k / Decimal(31) for k in range(5))
    assert w == expected
    assert abs(sum(w) - Decimal(5)) < Decimal("1e-20")
    with pytest.raises(ValueError):
        martin_weights(0.5, 5)


def test_martin_mult_sizes_deep_rungs_bigger():
    """m=2 时深档名义按 2 倍递增（取整误差内）。"""
    bars = _flat(30)
    bars.append(_dip(30, low=94.5, close=94.8))  # 五档全穿
    bars.append(_bar(31, 94.8, 101.0, 94.6, 100.5))  # 全部 TP
    params = v01_params(martin_mult=2.0)
    result = run_sox_martin(bars, params)
    notionals = {t.rung: t.qty * t.entry for t in result.trades}
    assert len(notionals) >= 4
    for k in range(1, len(notionals)):
        a, b = notionals.get(f"down_{k}"), notionals.get(f"down_{k + 1}")
        if a is not None and b is not None:
            assert abs(float(b / a) - 2.0) < 0.01
    # 归一化权重总和=1 → 总名义贴着帽，取整可能拒最后一档（严格帽语义）。
    assert len(notionals) == 5 or result.cap_rejects == 1


def test_liquidation_triggers_and_terminates():
    """m=1/lev=3 单边下跌 → 标记权益 ≤ mmr×名义 → 全仓 taker 强平，回测终止。"""
    bars = _flat(30)
    bars.append(_dip(30, low=94.5, close=94.8))  # 五档全进，名义≈3000
    price = 94.8
    for i in range(31, 90):
        o = price
        c = o - 1.0
        bars.append(_bar(i, o, o + 0.2, c - 0.2, c))
        price = c
    params = v01_params(max_total_leverage=3.0)
    result = run_sox_martin(bars, params)
    liq = result.liquidation
    assert liq is not None
    assert liq.positions_closed == 5
    assert liq.mark_equity <= Decimal("0.005") * liq.total_notional
    assert all(t.reason == "liquidation" for t in result.trades)
    assert all(t.exit_index == liq.bar_index for t in result.trades)
    # 终止：处理 bar 数 < 输入 bar 数；mark 曲线停在强平那根（残值）。
    assert result.processed_bars < result.bars
    assert len(result.mark_curve) == result.processed_bars
    assert result.mark_curve[-1] == result.final_equity == liq.residual_equity
    assert result.open_inventory is None
    # 残值≈触发线附近（扣 taker+滑点后略低）。
    assert liq.residual_equity < Decimal("20")
    # 强平价 = 收盘 × (1 − 2bps)。
    close_d = q_px(Decimal(format(bars[liq.bar_index].close, ".10f")))
    assert result.trades[0].exit == q_px(close_d * Decimal("0.9998"))


def test_low_leverage_survives_same_crash_with_float_loss():
    """同一崩盘 lev=1 → 不强平，浮亏累积，样本末记库存（永不止损）。"""
    bars = _flat(30)
    bars.append(_dip(30, low=94.5, close=94.8))
    price = 94.8
    for i in range(31, 90):
        o = price
        c = o - 1.0
        bars.append(_bar(i, o, o + 0.2, c - 0.2, c))
        price = c
    result = run_sox_martin(bars, v01_params(max_total_leverage=1.0))
    assert result.liquidation is None
    assert result.trades == ()  # 没有 SL，也没有 end 强平
    assert result.open_inventory is not None
    # 五档全穿时总名义贴帽，qty 取整超限会拒档；档位重新武装后在更深处再进。
    assert result.open_inventory.count == 5
    assert result.cap_rejects >= 1
    assert result.open_inventory.floating_pnl < Decimal("-500")
    assert result.final_equity == Decimal("1000")  # 已实现不动
    assert result.final_mark_equity < Decimal("500")  # 标记含浮亏
    assert result.max_float_loss > Decimal("500")


def test_dual_curves_correctness():
    """realized 每笔平仓后一点；mark 每根 bar 一点，且可逐 bar 独立复算。"""
    bars = _t_cycle_bars()
    result = run_sox_martin(bars, v01_params())
    assert len(result.realized_curve) == 1 + len(result.trades)
    assert len(result.mark_curve) == len(bars)
    # 全 TP 场景已实现曲线单调不减。
    assert all(a <= b for a, b in zip(result.realized_curve, result.realized_curve[1:]))
    # 逐 bar 独立复算 mark：已实现（exit_index ≤ i 的 pnl）+ 在持仓浮亏。
    for i, bar in enumerate(bars):
        realized = Decimal("1000") + sum(
            (t.pnl for t in result.trades if t.exit_index <= i), Decimal("0")
        )
        floating = sum(
            (
                t.qty * (q_px(Decimal(format(bar.close, ".10f"))) - t.entry)
                for t in result.trades
                if t.entry_index <= i < t.exit_index
            ),
            Decimal("0"),
        )
        assert result.mark_curve[i] == q_cash(realized + floating)
    # dip 那根 mark < realized（浮亏），rally 平仓后两者收敛。
    assert result.mark_curve[30] < result.realized_curve[1]
    assert result.mark_curve[-1] == result.final_equity


def test_funding_charged_per_event_to_realized_equity():
    """资金费逐时点扣已实现权益：entry_ts < ev.ts ≤ exit_ts；负费率多头收钱。"""
    bars = _flat(30)
    bars.append(_dip(30, low=98.5, close=98.8))  # down_1 进
    bars.append(_bar(31, 98.8, 99.2, 98.6, 99.0))
    bars.append(_bar(32, 99.0, 99.4, 98.8, 99.2))
    bars.append(_bar(33, 99.2, 100.6, 99.0, 100.2))  # 上穿 TP=100
    bars += _flat(2, start=34)
    qty = None
    events = [
        FundingEvent(ts=bars[30].open_ts, rate=Decimal("0.001"), mark=Decimal("99")),  # ==entry_ts，不收
        FundingEvent(ts=bars[31].open_ts, rate=Decimal("0.001"), mark=Decimal("99")),
        FundingEvent(ts=bars[32].open_ts, rate=Decimal("-0.0005"), mark=Decimal("99")),
        FundingEvent(ts=bars[33].open_ts, rate=Decimal("0.0002"), mark=Decimal("99")),  # ==exit_ts，收
    ]
    result = run_sox_martin(bars, v01_params(), funding=events)
    assert len(result.trades) == 1
    trade = result.trades[0]
    qty = trade.qty
    expected_funding = q_cash(
        (Decimal("0.001") - Decimal("0.0005") + Decimal("0.0002")) * qty * Decimal("99")
    )
    assert trade.funding_paid == expected_funding
    assert result.funding_total == expected_funding
    # pnl 不含资金费；权益 = 初始 + pnl − funding。
    assert trade.pnl == q_cash(
        qty * (trade.exit - trade.entry)
        - q_cash(qty * trade.entry * Decimal("0.0002"))
        - q_cash(qty * trade.exit * Decimal("0.0002"))
    )
    assert result.final_equity == q_cash(Decimal("1000") + trade.pnl - expected_funding)


def test_no_lookahead_prefix_equivalence():
    """前缀回测与全量回测在重叠段逐笔一致（决策只用 ≤ t 的 bar）。"""
    bars = _t_cycle_bars()
    full = run_sox_martin(bars, v01_params())
    prefix = run_sox_martin(bars[:33], v01_params())
    overlap = [t for t in full.trades if t.entry_index < 32]
    assert _freeze(prefix.trades) == _freeze(overlap)
    assert prefix.mark_curve == full.mark_curve[:33]


def test_end_of_sample_inventory_not_liquidated():
    """样本末未平：不强平、不记 end 单，按最后收盘标记进 open_inventory。"""
    bars = _flat(30)
    bars.append(_dip(30, low=96.5, close=97.2))  # 进 down_1..down_3（收盘不够 TP）
    bars.append(_bar(31, 97.2, 97.4, 97.0, 97.2))
    bars.append(_bar(32, 97.2, 97.4, 97.0, 97.2))
    result = run_sox_martin(bars, v01_params())
    assert result.trades == ()
    inv = result.open_inventory
    assert inv is not None
    assert inv.count == 3
    assert inv.rungs == ("down_1", "down_2", "down_3")
    assert inv.floating_pnl < 0
    assert inv.last_close == Decimal("97.200000")
    assert result.final_equity == Decimal("1000")
    assert result.final_mark_equity == q_cash(Decimal("1000") + inv.floating_pnl)
    assert result.mark_curve[-1] == result.final_mark_equity


def test_cost_guard_skips_narrow_tp():
    """TP 距离 < 4×(maker+maker)×entry → 该档不挂，计 cost_skips。"""
    bars = [_bar(i, 100.0, 100.001, 99.999, 100.0) for i in range(30)]
    bars.append(_bar(30, 100.0, 100.001, 99.99, 99.995))  # 下穿 down_1≈99.998
    bars.append(_bar(31, 100.0, 100.001, 99.999, 100.0))  # 最后一根不开新档，需垫一根
    result = run_sox_martin(bars, v01_params())
    assert result.trades == ()
    assert result.cost_skips >= 1
    assert result.open_inventory is None


def test_no_slope_gate_entries_in_downtrend():
    """无斜率门：强下行漂移中照样挂档进场（sox_grid 会拦，这里不拦）。"""
    bars = _flat(30)
    price = 100.0
    for i in range(30, 80):
        o = price
        c = o - 0.3
        bars.append(_bar(i, o, o + 0.05, c - 0.05, c))
        price = c
    result = run_sox_martin(bars, v01_params(max_total_leverage=0.5))
    assert result.liquidation is None
    assert result.open_inventory is not None
    assert result.open_inventory.count >= 2  # 深档随价格下移陆续进场
    points = channel_series(bars, length=20)
    # 确实存在强下行段（drift < −width，sox_grid 斜率门会拦新单的那段）。
    drifted = [
        t for t in range(40, 80)
        if points[t] is not None and points[t - 20] is not None
        and points[t].mid - points[t - 20].mid < -points[t].width
    ]
    assert drifted


def test_params_validation():
    with pytest.raises(ValueError):
        SoxMartinParams(martin_mult=0.9)
    with pytest.raises(ValueError):
        SoxMartinParams(max_total_leverage=0)
    with pytest.raises(ValueError):
        SoxMartinParams(mmr=1.0)
    with pytest.raises(ValueError):
        SoxMartinParams(tp_widths=0)
    with pytest.raises(ValueError):
        SoxMartinParams(equity=Decimal("0"))
    assert evaluated_params().rung_count == 5
    # v0.6 升级后 evaluated_params() 是 v0.6 默认（channel+凯利，lev3）；v0.1 语义由 v01_params() 复现。
    assert evaluated_params().max_total_leverage == 3.0
    assert v01_params().max_total_leverage == 1.0