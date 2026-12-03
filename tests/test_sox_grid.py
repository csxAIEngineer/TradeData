"""SOX 中枢网格 v0.1 语义的规则单测（v01_params 基座）。不连接数据库。

覆盖 doc 验收清单：斜率门边界 / 档位武装与占用 / 路径事件排序（同价出场先于入场、
开仓段不自平）/ 动态 mid TP / 跳空 / 总名义帽 / pause / 资金费 / 无前视。
规则测试多用零费用零滑点参数构造干净数字；这些几何数字按 v0.1（SL2w、无护栏）冻结，
v0.2 升级后改用 v01_params() 基座保持原语义。v0.2 新规则测试见 test_sox_grid_v02.py。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_grid.backtest import (
    FundingEvent,
    _Position,
    _funding_cost,
    _gap_exit,
    _segment_exit,
    run_sox_grid,
)
from dataprice.strategy.sox_grid.grid import (
    cost_guard_ok,
    entry_crosses,
    grid_series,
    rung_level,
    segments,
)
from dataprice.strategy.sox_grid.params import SoxGridParams, evaluated_params, v01_params
from dataprice.timeutil import UTC

START = datetime(2026, 1, 1, tzinfo=UTC)


def _zero() -> SoxGridParams:
    # v0.1 基座（SL2w、无护栏）：本文件的几何数字全部按 v0.1 冻结。
    return replace(v01_params(), fee_maker=0.0, fee_taker=0.0, slippage_bps=0.0)


def _c(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(START + timedelta(minutes=10 * i), o, h, l, c, 1.0)


def _flat(n: int, price: float = 100.0, wick: float = 0.5) -> list[Candle]:
    return [_c(i, price, price + wick, price - wick, price) for i in range(n)]


def _ts(i: int) -> datetime:
    return START + timedelta(minutes=10 * i)


def _pos(
    side: str = "buy",
    entry: str = "99",
    stop: str = "97",
    qty: str = "2.5",
    target: str = "100",
    entry_index: int = 60,
) -> _Position:
    return _Position(
        side=side,  # type: ignore[arg-type]
        rung="down_1" if side == "buy" else "up_1",
        rung_key=(side, 1),  # type: ignore[arg-type]
        entry=Decimal(entry),
        qty=Decimal(qty),
        stop=Decimal(stop),
        target_at_entry=Decimal(target),
        risk_cash=Decimal("5"),
        leverage_used=0.25,
        entry_index=entry_index,
        entry_ts=_ts(entry_index),
    )


# ---- 斜率门 ----


def _mid_bars(mids: list[float], wick: float = 0.5) -> list[Candle]:
    return [_c(i, m, m + wick, m - wick, m) for i, m in enumerate(mids)]


def test_grid_series_slope_boundary_inclusive():
    # mid 在 t=40 台阶 +1，width 恒为 1。t=60 处 drift=1.0。
    bars = _mid_bars([100.0] * 40 + [101.0] * 40)
    g = grid_series(bars, length=20, slope_max=1.0)
    assert g[39] is None
    assert g[60] is not None
    assert g[60].drift == pytest.approx(1.0)
    assert g[60].width == pytest.approx(1.0)
    assert g[60].in_range is True  # |drift| == slope_max×width，边界含等号
    tight = grid_series(bars, length=20, slope_max=0.999)
    assert tight[60].in_range is False
    loose = grid_series(bars, length=20, slope_max=1.5)
    assert loose[60].in_range is True


def test_grid_series_drift_sign_and_none_warmup():
    bars = _mid_bars([100.0] * 40 + [99.0] * 40)
    g = grid_series(bars, length=20, slope_max=1.0)
    assert g[60].drift == pytest.approx(-1.0)
    assert g[60].in_range is True
    assert all(g[t] is None for t in range(40))


def test_grid_series_no_lookahead_prefix():
    bars = _mid_bars([100.0] * 40 + [101.0] * 40)
    full = grid_series(bars, length=20, slope_max=1.0)
    assert full[:60] == grid_series(bars[:60], length=20, slope_max=1.0)


# ---- 档位 / 成本护栏 / 路径分段（纯函数）----


def test_rung_level_symmetric():
    mid, width = Decimal("100"), Decimal("1")
    assert rung_level(mid, width, "buy", 1) == Decimal("99")
    assert rung_level(mid, width, "buy", 3) == Decimal("97")
    assert rung_level(mid, width, "sell", 2) == Decimal("102")


def test_cost_guard_distance():
    mid = Decimal("100")
    # down_1 距离 1 ≥ 4×(0.0002+0.0002)×99 = 0.1584 → 通过
    assert cost_guard_ok(Decimal("99"), mid, cost_multiple=4.0, fee_maker=0.0002) is True
    # 距离 0.1 < 0.1584 → 拒绝
    assert cost_guard_ok(Decimal("99.9"), mid, cost_multiple=4.0, fee_maker=0.0002) is False
    # 零费用 → 护栏恒通过
    assert cost_guard_ok(Decimal("99.99"), mid, cost_multiple=4.0, fee_maker=0.0) is True


def test_segments_green_and_red():
    assert segments(100, 103, 97, 101) == [(100, 97), (97, 103), (103, 101)]  # 绿 O→L→H→C
    assert segments(100, 103, 97, 99) == [(100, 103), (103, 97), (97, 99)]  # 红 O→H→L→C


def test_entry_crosses_direction():
    assert entry_crosses(Decimal("100"), Decimal("98"), Decimal("99"), "buy") is True
    assert entry_crosses(Decimal("98"), Decimal("100"), Decimal("99"), "buy") is False  # 上行不成交买
    assert entry_crosses(Decimal("98"), Decimal("100"), Decimal("99"), "sell") is True
    assert entry_crosses(Decimal("100"), Decimal("98"), Decimal("99"), "sell") is False


def test_segment_exit_uses_dynamic_mid_not_frozen_target():
    pos = _pos(entry="99", stop="97", target="100")
    # 当根 mid=100.5（≠ target_at_entry 100）：上穿按 100.5 平，证明 TP 是动态 mid。
    assert _segment_exit(pos, Decimal("99"), Decimal("101"), Decimal("100.5")) == (
        "target",
        Decimal("100.5"),
    )
    assert _segment_exit(pos, Decimal("98"), Decimal("96"), Decimal("100")) == ("stop", Decimal("97"))
    short = _pos(side="sell", entry="101", stop="103", target="100")
    assert _segment_exit(short, Decimal("101"), Decimal("99"), Decimal("100")) == ("target", Decimal("100"))
    assert _segment_exit(short, Decimal("102"), Decimal("104"), Decimal("100")) == ("stop", Decimal("103"))


def test_gap_exit_stop_priority_and_target_at_mid():
    long = _pos(entry="99", stop="97", target="100")
    assert _gap_exit(long, Decimal("96"), Decimal("100")) == ("stop", Decimal("96"), False)
    assert _gap_exit(long, Decimal("101"), Decimal("100")) == ("target", Decimal("100"), True)
    assert _gap_exit(long, Decimal("98"), Decimal("100")) is None
    short = _pos(side="sell", entry="101", stop="103", target="100")
    assert _gap_exit(short, Decimal("104"), Decimal("100")) == ("stop", Decimal("104"), False)
    assert _gap_exit(short, Decimal("99"), Decimal("100")) == ("target", Decimal("100"), True)


# ---- 多仓路径排序 / 开仓段不自平 ----


def test_symmetric_v_bar_opens_and_closes_six_rungs():
    # 一根对称 V 形 bar：下探 97 开 down_1..3，反抽 103 开 up_1..3，回 mid 平。
    bars = _flat(60) + [_c(60, 100, 103, 97, 100), _c(61, 100, 100.5, 99.5, 100)]
    result = run_sox_grid(bars, _zero())
    assert len(result.trades) == 6
    assert all(t.reason == "target" for t in result.trades)
    assert all(t.entry_index == 60 and t.exit_index == 60 for t in result.trades)
    assert {t.rung for t in result.trades} == {"down_1", "down_2", "down_3", "up_1", "up_2", "up_3"}
    assert sum(t.side == "buy" for t in result.trades) == 3
    assert result.peak_concurrent == 3
    assert result.final_equity > Decimal("1000")
    # 动态 mid TP：每笔 target 出场价 == 出场那根的 mid。
    g = grid_series(bars, length=20, slope_max=1.0)
    for t in result.trades:
        assert t.exit == Decimal(format(g[t.exit_index].mid, ".6f"))


def test_entry_segment_does_not_self_close():
    # bar60 下探 96 开 down_1..3（stop 97/96/95 都在开仓段被穿过），但开仓段不自平。
    # bar61 开在 97.5 之上、不触 stop/mid → 三仓存活到样本末按 end 平。
    bars = _flat(60) + [_c(60, 100, 100, 96, 96), _c(61, 97.5, 98, 97.2, 97.6)]
    result = run_sox_grid(bars, _zero())
    assert len(result.trades) == 3
    assert all(t.entry_index == 60 for t in result.trades)
    assert all(t.exit_index == 61 and t.reason == "end" for t in result.trades)
    assert {t.rung for t in result.trades} == {"down_1", "down_2", "down_3"}


def test_rung_occupied_until_close_then_rearmed():
    # bar60 开 down_1（dip 到 98.5，不触 down_2=98）；bar61 再探 98.5 仍占用 → 不加仓；
    # bar62 回 mid 平 → 重新武装；bar63 再探 → 再成交。
    bars = _flat(60) + [
        _c(60, 100, 100, 98.5, 99),
        _c(61, 99, 99, 98.5, 99),
        _c(62, 99, 100.5, 99, 100.2),
        _c(63, 100, 100, 98.5, 99),
        _c(64, 99, 100.5, 99, 100.2),
    ]
    result = run_sox_grid(bars, _zero())
    down1 = [t for t in result.trades if t.rung == "down_1"]
    assert len(down1) == 2  # 占用期间不重复成交，平仓后重新武装再成交
    assert down1[0].entry_index == 60
    assert down1[1].entry_index == 63


def test_same_price_exit_before_entry_pause_blocks_rearm():
    # down_1 多单 stop=97=down_3 档位。下行段同价：先平 down_1（stop→pause），
    # 再武装的 down_3 入场被 pause 拦 → down_3 当根不成交。
    bars = _flat(60) + [
        _c(60, 100, 100, 98.5, 99),   # 开 down_1（stop 97），down_2/3 仍武装
        _c(61, 98, 98, 96, 96),       # 下行穿 97：down_1 stop 先于 down_3 入场
        _c(62, 96, 96.5, 95.5, 96),
    ]
    result = run_sox_grid(bars, _zero())
    stop61 = [t for t in result.trades if t.reason == "stop" and t.exit_index == 61]
    assert any(t.rung == "down_1" for t in stop61)
    # down_3 在 bar61 同价出场之后被 pause 拦，不在 bar61 开仓。
    assert not any(t.rung == "down_3" and t.entry_index == 61 for t in result.trades)


# ---- 总名义帽 ----


def test_notional_cap_rejects_third_rung():
    # width 0.2 → SL 距离 0.4，qty 12.5，单档名义 ~1247。三档合计 > 3000 → 拒 down_3。
    bars = _flat(60, wick=0.1) + [_c(60, 100, 100, 99.3, 99.3), _c(61, 99.2, 99.25, 99.15, 99.2)]
    result = run_sox_grid(bars, _zero())
    assert result.cap_rejects >= 1
    assert result.peak_concurrent == 2
    assert not any(t.rung == "down_3" for t in result.trades)


# ---- pause ----


def test_pause_blocks_new_rungs_within_6h():
    # bar61 止损 → pause 到 bar61+36 根（6h）。bar70 的信号被拦，bar100 允许。
    bars = _flat(60) + [
        _c(60, 100, 100, 96, 96),     # 开 down_1..3
        _c(61, 96, 96, 90, 90),       # 全部 gap/段止损 → pause
    ]
    bars += _flat(38, price=90.0, wick=0.5)  # 62..99 平台在 90
    # 把索引对齐：_flat 从 0 重新计时，需要重建。改用显式构造。
    bars = _flat(60) + [_c(60, 100, 100, 96, 96), _c(61, 96, 96, 90, 90)]
    for i in range(62, 110):
        if i == 70 or i == 100:
            bars.append(_c(i, 90, 90, 86, 87))   # dip 信号（在 90 平台）
        else:
            bars.append(_c(i, 90, 90.5, 89.5, 90))
    result = run_sox_grid(bars, _zero())
    # pause 期内（61 < entry_index < 97）不开新档。
    assert not any(61 < t.entry_index < 97 for t in result.trades)
    # pause 结束后 bar100 的信号可以成交。
    assert any(t.entry_index == 100 for t in result.trades)


# ---- 资金费 ----


def test_funding_cost_boundaries_long_and_short():
    long = _pos(qty="2", entry_index=60)
    events = [
        FundingEvent(_ts(60), Decimal("0.001"), Decimal("100")),  # entry_ts，排除
        FundingEvent(_ts(63), Decimal("0.001"), Decimal("100")),  # 持仓内
        FundingEvent(_ts(65), Decimal("0.001"), Decimal("100")),  # exit_ts，含
    ]
    assert _funding_cost(long, _ts(65), events) == Decimal("0.4000")  # 2×0.001×100×2
    short = _pos(side="sell", qty="2", entry_index=60)
    assert _funding_cost(short, _ts(65), events) == Decimal("-0.4000")


def test_funding_integration_nonzero():
    bars = _flat(60) + [_c(60, 100, 103, 97, 100), _c(61, 100, 100.5, 99.5, 100)]
    events = [FundingEvent(_ts(60), Decimal("0.001"), Decimal("100"))]
    # entry_ts==60 排除；改用一个持仓内时点。V 形 bar 当根开平，entry_ts==exit_ts，
    # (entry_ts, exit_ts] 为空 → 资金费 0。用跨根持仓验证非零。
    bars2 = _flat(60) + [
        _c(60, 100, 100, 98.5, 99),
        _c(61, 99, 99.3, 98.7, 99),
        _c(62, 99, 99.3, 98.7, 99),
        _c(63, 99, 100.5, 99, 100.2),
    ]
    events2 = [FundingEvent(_ts(62), Decimal("0.001"), Decimal("100"))]
    result = run_sox_grid(bars2, _zero(), funding=events2)
    assert result.trades
    assert any(t.funding_paid != 0 for t in result.trades)


# ---- 收尾 / 无前视 ----


def test_end_close_at_last_bar():
    bars = _flat(60) + [_c(60, 100, 100, 98.5, 99), _c(61, 99, 99.3, 98.7, 99)]
    result = run_sox_grid(bars, _zero())
    assert len(result.trades) == 1
    t = result.trades[0]
    assert t.reason == "end"
    assert t.exit_index == 61
    assert t.exit == Decimal("99")


def test_no_lookahead_future_bars_do_not_change_history():
    bars = _flat(60) + [
        _c(60, 100, 100, 98.5, 99),
        _c(61, 99, 100.5, 99, 100.2),
    ]
    bars += _flat(40, price=100.0, wick=0.5)  # 62..101
    # 重建索引正确的尾部
    bars = _flat(60) + [_c(60, 100, 100, 98.5, 99), _c(61, 99, 100.5, 99, 100.2)]
    for i in range(62, 120):
        bars.append(_c(i, 100, 100.5, 99.5, 100))
    full = run_sox_grid(bars, _zero())
    wild = bars[:100] + [_c(i, 50, 200, 1, 50) for i in range(100, 120)]
    modified = run_sox_grid(wild, _zero())
    early_full = [t for t in full.trades if t.exit_index < 100]
    early_mod = [t for t in modified.trades if t.exit_index < 100]
    assert early_full
    assert [(t.side, t.rung, t.entry_index, t.exit_index, str(t.pnl)) for t in early_full] == [
        (t.side, t.rung, t.entry_index, t.exit_index, str(t.pnl)) for t in early_mod
    ]


def test_trade_start_skips_warmup():
    bars = _flat(60) + [_c(60, 100, 103, 97, 100), _c(61, 100, 100.5, 99.5, 100)]
    late = run_sox_grid(bars, _zero(), trade_start=_ts(61))
    assert late.trades == ()
    early = run_sox_grid(bars, _zero(), trade_start=_ts(50))
    assert len(early.trades) == 6


def test_slope_gate_out_of_range_stops_new_entries_only():
    # 趋势段 |drift| > width → 不开新档；已有仓仍按 TP/SL 走完。
    bars = _flat(60) + [_c(60, 100, 100, 98.5, 99)]  # 开 down_1
    # 之后强趋势上行，mid 快速抬升，drift 出界。
    price = 99.0
    for i in range(61, 120):
        price += 1.0
        bars.append(_c(i, price - 1, price + 0.5, price - 1.5, price))
    result = run_sox_grid(bars, _zero())
    g = grid_series(bars, length=20, slope_max=1.0)
    # 出界后没有新入场。
    for t in result.trades:
        assert g[t.entry_index] is None or g[t.entry_index].in_range


def test_params_validation():
    with pytest.raises(ValueError):
        SoxGridParams(slope_max=0)
    with pytest.raises(ValueError):
        SoxGridParams(rung_count=0)
    with pytest.raises(ValueError):
        SoxGridParams(risk_fraction=0)
    with pytest.raises(ValueError):
        SoxGridParams(version="v9")
    assert evaluated_params().slope_max == 1.0
    assert evaluated_params().rung_count == 3
