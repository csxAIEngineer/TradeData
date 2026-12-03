"""锁定参数（evaluated_params）下的逐笔金样 + 关键规则护栏。不连接数据库。

金样是行为保持型重构（如 entry 增量失效扫描）的验收线：
任何改动后 trades 必须逐字段一致（Decimal 用 str、float 用 repr 冻结）。
生成器是确定性的（固定种子），改生成器等于换金样，必须重新审视。
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from decimal import Decimal

from dataprice.strategy.candles import Candle
from dataprice.strategy.sniper.backtest import run_sniper
from dataprice.strategy.sniper.entry import RetestScanner, find_retest, liquidity_zones
from dataprice.strategy.sniper.macro_gate import GateCalendar, MacroBook, MacroPoint
from dataprice.strategy.sniper.params import SniperParams, evaluated_params
from dataprice.timeutil import UTC

GOLDEN_BARS = 600
GOLDEN_SKIPPED = 0
# 冻结自当前锁定实现（2026-12-03）。行为保持型重构后必须逐字段一致。
GOLDEN_TRADES: list[tuple] = [
    ('buy', 4, 5, '2025-01-01T16:00:00+00:00', '2025-01-01T20:00:00+00:00', '102.207127', '101.741396', '391.3621', '101.761748', '104.034161', 'stop', '-222.1784', '-1.0', '-1.0', '3.878262344572296', '3.000000900177515', '19.99999792884335', 'long'),
    ('buy', 8, 12, '2025-01-02T08:00:00+00:00', '2025-01-03T00:00:00+00:00', '102.413004', '105.107403', '390.5754', '101.671824', '105.128429', 'target', '1011.8398', '3.5382133486711997', '3.0000002964896515', '3.5382133486711997', '3.0000002964896515', '20.0000000012508', 'long'),
    ('buy', 16, 17, '2025-01-03T16:00:00+00:00', '2025-01-03T20:00:00+00:00', '106.141803', '105.814322', '376.8543', '105.835489', '107.570540', 'stop', '-163.3509', '-1.0', '-1.0', '4.297113420320568', '3.0000006121790577', '19.99999743515145', 'long'),
    ('buy', 19, 24, '2025-01-04T04:00:00+00:00', '2025-01-05T00:00:00+00:00', '105.493676', '108.223711', '379.1696', '104.745377', '108.245360', 'target', '994.6287', '3.5489660031615293', '3.0001194463120497', '3.5489660031615293', '3.0001194463120497', '19.9999974657248', 'long'),
    ('buy', 28, 29, '2025-01-05T16:00:00+00:00', '2025-01-05T20:00:00+00:00', '109.216389', '108.574062', '366.2454', '108.595781', '111.602884', 'stop', '-275.1317', '-1.0', '-1.0', '3.6806393005431812', '3.000145021456997', '20.0000000379303', 'long'),
    ('buy', 30, 34, '2025-01-06T00:00:00+00:00', '2025-01-06T16:00:00+00:00', '107.987648', '110.037303', '370.4127', '107.470015', '110.059315', 'target', '718.8386', '3.8018036566523286', '3.0001661104609525', '3.8018036566523286', '3.0001661104609525', '19.9999981311648', 'long'),
    ('buy', 53, 54, '2025-01-09T20:00:00+00:00', '2025-01-10T00:00:00+00:00', '116.140177', '115.678263', '344.4114', '115.701403', '118.014315', 'stop', '-199.0089', '-1.0', '-1.0', '4.006232761942699', '3.0', '20.0000004784089', 'long'),
    ('buy', 92, 95, '2025-01-16T08:00:00+00:00', '2025-01-16T20:00:00+00:00', '125.436435', '126.989932', '318.8866', '125.110957', '127.015335', 'target', '455.1417', '4.4322310984308135', '3.0', '4.4322310984308135', '3.0', '19.9999991366355', 'long'),
    ('buy', 101, 102, '2025-01-17T20:00:00+00:00', '2025-01-18T00:00:00+00:00', '129.083027', '128.867714', '309.8781', '128.893493', '130.271610', 'stop', '-106.6874', '-1.0', '-1.0', '5.3992513224933', '3.0', '20.00000157450435', 'long'),
    ('buy', 148, 149, '2025-01-25T16:00:00+00:00', '2025-01-25T20:00:00+00:00', '142.256825', '141.740388', '281.1816', '141.768742', '144.404471', 'stop', '-185.1400', '-1.0', '-1.0', '4.102659182049311', '3.0002149724532785', '20.00000083221', 'long'),
    ('buy', 161, 162, '2025-01-27T20:00:00+00:00', '2025-01-28T00:00:00+00:00', '144.923497', '144.288939', '276.0077', '144.317803', '147.436642', 'stop', '-215.0553', '-1.0', '-1.0', '3.9139968292890486', '3.0', '20.00000054146345', 'long'),
    ('buy', 174, 179, '2025-01-30T00:00:00+00:00', '2025-01-30T20:00:00+00:00', '146.715673', '148.756228', '272.6362', '146.260459', '148.785985', 'target', '516.0510', '4.211967403285267', '3.0', '4.211967403285267', '3.0', '20.0000017835813', 'long'),
    ('buy', 232, 233, '2025-02-08T16:00:00+00:00', '2025-02-08T20:00:00+00:00', '163.092606', '162.714875', '245.2594', '162.747424', '164.911641', 'stop', '-132.5958', '-1.0', '-1.0', '4.728372836754198', '3.000300914508604', '19.9999973459982', 'long'),
    ('buy', 235, 240, '2025-02-09T04:00:00+00:00', '2025-02-10T00:00:00+00:00', '162.499770', '165.052227', '246.1542', '161.898106', '165.085244', 'target', '587.9839', '4.025678028654163', '3.000000510218139', '4.025678028654163', '3.000000510218139', '20.000000442267', 'long'),
    ('buy', 257, 258, '2025-02-12T20:00:00+00:00', '2025-02-13T00:00:00+00:00', '169.137942', '168.694956', '236.4934', '168.728702', '171.178195', 'stop', '-144.7109', '-1.0', '-1.0', '4.528398188656075', '3.0002757221467076', '20.0000034862914', 'long'),
    ('buy', 268, 269, '2025-02-14T16:00:00+00:00', '2025-02-14T20:00:00+00:00', '173.720034', '173.281344', '230.2555', '173.316007', '175.766659', 'stop', '-140.9603', '-1.0', '-1.0', '4.5851785999224965', '3.000283767841016', '19.9999966443435', 'long'),
    ('buy', 292, 293, '2025-02-18T16:00:00+00:00', '2025-02-18T20:00:00+00:00', '179.494777', '179.251469', '222.8477', '179.287326', '180.979235', 'stop', '-94.1935', '-1.0', '-1.0', '5.952381343811137', '3.0', '19.99999910823145', 'long'),
    ('buy', 304, 305, '2025-02-20T16:00:00+00:00', '2025-02-20T20:00:00+00:00', '182.345614', '181.869238', '219.3637', '181.905619', '184.541398', 'stop', '-144.4474', '-1.0', '-1.0', '4.531873981896653', '3.0', '20.0000042829059', 'long'),
    ('buy', 317, 318, '2025-02-22T20:00:00+00:00', '2025-02-23T00:00:00+00:00', '185.352733', '184.776413', '215.8047', '184.813376', '187.861232', 'stop', '-164.3104', '-1.0', '-1.0', '4.287421918378678', '3.000242833076908', '19.99999546962255', 'long'),
    ('buy', 328, 329, '2025-02-24T16:00:00+00:00', '2025-02-24T20:00:00+00:00', '189.583292', '188.934602', '210.9891', '188.972396', '192.326540', 'stop', '-176.7981', '-1.0', '-1.0', '4.169607979157996', '3.000000565616938', '20.0000040770586', 'long'),
    ('buy', 340, 341, '2025-02-26T16:00:00+00:00', '2025-02-26T20:00:00+00:00', '192.959355', '192.347446', '207.2975', '192.385923', '195.606427', 'stop', '-166.7838', '-1.0', '-1.0', '4.2619915706420395', '3.0', '19.99999594655625', 'long'),
    ('buy', 365, 366, '2025-03-02T20:00:00+00:00', '2025-03-03T00:00:00+00:00', '198.219774', '197.762393', '201.7962', '197.801953', '200.425474', 'stop', '-132.2515', '-1.0', '-1.0', '4.73481626914979', '3.0003016979013473', '19.9999985790294', 'long'),
    ('buy', 376, 377, '2025-03-04T16:00:00+00:00', '2025-03-04T20:00:00+00:00', '201.830368', '201.298393', '198.1862', '201.338661', '204.274874', 'stop', '-145.3774', '-1.0', '-1.0', '4.518353306076413', '3.0000006878648264', '19.9999968392608', 'long'),
    ('buy', 389, 390, '2025-03-06T20:00:00+00:00', '2025-03-07T00:00:00+00:00', '204.551783', '204.219319', '195.5495', '204.260171', '206.409074', 'stop', '-104.9807', '-1.0', '-1.0', '5.462272606958949', '3.0', '19.99999944487925', 'long'),
    ('buy', 424, 425, '2025-03-12T16:00:00+00:00', '2025-03-12T20:00:00+00:00', '214.515561', '214.188373', '186.4667', '214.231219', '216.398897', 'stop', '-100.9792', '-1.0', '-1.0', '5.6238492854261155', '3.0', '20.00000437915935', 'long'),
    ('buy', 437, 438, '2025-03-14T20:00:00+00:00', '2025-03-15T00:00:00+00:00', '217.650463', '217.220354', '183.7809', '217.263807', '219.856016', 'stop', '-119.0063', '-1.0', '-1.0', '5.02566093711129', '3.00033611665937', '19.99999898777835', 'long'),
    ('buy', 442, 446, '2025-03-15T16:00:00+00:00', '2025-03-16T08:00:00+00:00', '218.422364', '221.783215', '183.1314', '217.636983', '221.827581', 'target', '575.1696', '4.054552495572488', '3.0', '4.054552495572488', '3.0', '19.9999966553148', 'long'),
    ('buy', 462, 468, '2025-03-19T00:00:00+00:00', '2025-03-20T00:00:00+00:00', '224.587281', '226.263619', '178.1045', '224.372976', '226.308881', 'target', '258.4140', '6.46785245775137', '3.0', '6.46785245775137', '3.0', '20.00000269443225', 'long'),
    ('buy', 472, 473, '2025-03-20T16:00:00+00:00', '2025-03-20T20:00:00+00:00', '228.128474', '227.450031', '175.3398', '227.495530', '231.122999', 'stop', '-158.8986', '-1.0', '-1.0', '4.3456856360814395', '3.0', '20.0000005027326', 'long'),
    ('buy', 496, 497, '2025-03-24T16:00:00+00:00', '2025-03-24T20:00:00+00:00', '234.378980', '233.750337', '170.6638', '233.797096', '237.250578', 'stop', '-147.2330', '-1.0', '-1.0', '4.492451200442859', '3.0002703198331897', '20.000003683462', 'long'),
    ('buy', 508, 509, '2025-03-26T16:00:00+00:00', '2025-03-26T20:00:00+00:00', '237.508278', '237.182452', '168.4152', '237.229898', '239.484163', 'stop', '-94.8467', '-1.0', '-1.0', '5.9172318967792625', '3.0', '20.0000020705128', 'long'),
    ('buy', 510, 516, '2025-03-27T00:00:00+00:00', '2025-03-28T00:00:00+00:00', '236.235544', '238.501215', '169.3225', '235.842706', '238.548925', 'target', '343.4373', '5.149170354108003', '3.0003485757317905', '5.149170354108003', '3.0003485757317905', '19.99999644947', 'long'),
    ('buy', 522, 529, '2025-03-29T00:00:00+00:00', '2025-03-30T04:00:00+00:00', '239.610788', '242.391889', '166.9374', '239.051205', '242.440377', 'target', '424.0377', '4.57875049597213', '3.0', '4.57875049597213', '3.0', '20.0000009803356', 'long'),
    ('buy', 544, 545, '2025-04-01T16:00:00+00:00', '2025-04-01T20:00:00+00:00', '246.853729', '246.167438', '162.0393', '246.216681', '249.950501', 'stop', '-151.1505', '-1.0', '-1.0', '4.4394899539699635', '3.0', '20.00000272477485', 'long'),
    ('buy', 557, 558, '2025-04-03T20:00:00+00:00', '2025-04-04T00:00:00+00:00', '249.449194', '248.867603', '160.3533', '248.917386', '252.242712', 'stop', '-133.2134', '-1.0', '-1.0', '4.716491486285036', '3.000000750675232', '20.0000007201201', 'long'),
    ('buy', 568, 569, '2025-04-05T16:00:00+00:00', '2025-04-05T20:00:00+00:00', '252.608358', '252.037768', '158.3479', '252.088186', '255.382142', 'stop', '-130.3065', '-1.0', '-1.0', '4.771741530696297', '3.0', '20.0000015058741', 'long'),
    ('buy', 570, 571, '2025-04-06T00:00:00+00:00', '2025-04-06T04:00:00+00:00', '251.507082', '251.156654', '159.0412', '251.206895', '253.615620', 'stop', '-95.7046', '-1.0', '-1.0', '5.872290456242081', '3.0', '19.9999940648892', 'long'),
    ('buy', 581, 583, '2025-04-07T20:00:00+00:00', '2025-04-08T04:00:00+00:00', '255.823150', '255.184540', '156.3580', '255.235587', '258.814804', 'stop', '-139.8019', '-1.0', '-1.0', '4.6035780836504285', '3.0002861191443033', '19.99999804385', 'long'),
    ('buy', 592, 593, '2025-04-09T16:00:00+00:00', '2025-04-09T20:00:00+00:00', '259.660949', '259.118881', '154.0470', '259.170715', '262.378791', 'stop', '-123.4621', '-1.0', '-1.0', '4.917032549421844', '3.0', '19.9999951053015', 'long'),
]


def _freeze(trades) -> list[tuple]:
    return [
        (
            t.side,
            t.entry_index,
            t.exit_index,
            t.entry_ts.isoformat(),
            t.exit_ts.isoformat(),
            str(t.entry),
            str(t.exit),
            str(t.qty),
            str(t.stop),
            str(t.target),
            t.reason,
            str(t.pnl),
            repr(t.price_r),
            repr(t.account_r),
            repr(t.planned_price_r),
            repr(t.planned_account_r),
            repr(t.leverage_used),
            t.bias,
        )
        for t in trades
    ]


def _golden_4h(n: int = GOLDEN_BARS) -> list[Candle]:
    """上升趋势 + 周期性回踩，制造订单块/缺口和回踩。固定种子。"""
    rng = random.Random(42)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    price = 100.0
    bars: list[Candle] = []
    for i in range(n):
        phase = i % 12
        if phase in (0, 1, 2):
            drift = 1.2
        elif phase in (3, 4, 5, 6):
            drift = -0.5
        else:
            drift = 0.3
        open_ = price
        close = open_ + drift + rng.uniform(-0.3, 0.3)
        high = max(open_, close) + rng.uniform(0.1, 0.6)
        low = min(open_, close) - rng.uniform(0.1, 0.6)
        bars.append(Candle(start + timedelta(hours=4 * i), open_, high, low, close, 1.0))
        price = close
    return bars


def _golden_daily() -> list[Candle]:
    """4H 窗口前 60 天起的稳定上升趋势，暖 EMA50 和 20 日结构。"""
    start = date(2024, 11, 2)
    bars: list[Candle] = []
    for i in range(162):
        close = 50.0 + 2.0 * i
        day = start + timedelta(days=i)
        bars.append(
            Candle(datetime(day.year, day.month, day.day, tzinfo=UTC), close, close + 0.5, close - 0.5, close, 1.0)
        )
    return bars


def _golden_macro() -> MacroBook:
    """四条序列单调下行（risk-on），覆盖 4H 窗口前 85 个工作日到窗口末。"""
    days: list[date] = []
    cursor = date(2024, 9, 2)
    while cursor <= date(2025, 4, 12):
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)

    def points(offset: float) -> tuple[MacroPoint, ...]:
        return tuple(MacroPoint(day, 1000.0 + offset - 0.5 * i) for i, day in enumerate(days))

    return MacroBook(dxy=points(0), tips_10y=points(1), hy_oas=points(2), vix=points(3))


def test_golden_trades_under_locked_params():
    result = run_sniper(_golden_4h(), _golden_daily(), evaluated_params(), macro=_golden_macro())
    assert result.bars == GOLDEN_BARS
    assert result.skipped == GOLDEN_SKIPPED
    assert _freeze(result.trades) == GOLDEN_TRADES


def test_scanner_matches_find_retest_bar_by_bar():
    """增量扫描与逐 bar 重扫在随机数据上逐 bar 等价（R1 的等价性护栏）。"""
    rng = random.Random(7)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    price = 100.0
    bars: list[Candle] = []
    for i in range(200):
        open_ = price
        close = open_ + rng.uniform(-1.5, 1.8)
        high = max(open_, close) + rng.uniform(0, 0.8)
        low = min(open_, close) - rng.uniform(0, 0.8)
        bars.append(Candle(start + timedelta(hours=4 * i), open_, high, low, close, 1.0))
        price = close
    zones = liquidity_zones(bars)
    scanner = RetestScanner(bars, zones)
    for t in range(len(bars)):
        assert scanner.retest(t) == find_retest(bars, t, zones), f"bar {t}"
        scanner.advance(t)


# ---- 规则护栏（小参数、零费用，构造数据） ----


def _small_params() -> SniperParams:
    return SniperParams(
        fee_bps=0.0,
        slippage_bps=0.0,
        ema_span=3,
        structure_days=3,
        pivot_k=1,
        macro_lookback=3,
        macro_min_obs=3,
    )


def _h4(day: date, hour: int, open_: float, high: float, low: float, close: float) -> Candle:
    return Candle(datetime(day.year, day.month, day.day, hour, tzinfo=UTC), open_, high, low, close, 1.0)


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cursor = start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _book(closes: list[float]) -> MacroBook:
    days = _weekdays(date(2026, 1, 5), len(closes))
    points = tuple(MacroPoint(day, value) for day, value in zip(days, closes))
    return MacroBook(dxy=points, tips_10y=points, hy_oas=points, vix=points)


def _dailies(closes: list[float]) -> list[Candle]:
    days = _weekdays(date(2026, 1, 5), len(closes))
    return [
        Candle(datetime(d.year, d.month, d.day, tzinfo=UTC), c, c + 1, c - 1, c, 1.0)
        for d, c in zip(days, closes)
    ]


def _long_path(signal: Candle, *after: Candle) -> list[Candle]:
    """末尾三根留下看涨缺口 [90, 100]；信号收 102、低 98 回踩。止损 98、目标 114。"""
    bars: list[Candle] = []
    slots = [(day, hour) for day in (date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)) for hour in (0, 4, 8, 12, 16, 20)]
    for day, hour in slots[:-3]:
        bars.append(_h4(day, hour, 94.0, 96, 93, 94.0))
    day, hour = slots[-3]
    bars.append(_h4(day, hour, 88, 90, 86, 89))
    day, hour = slots[-2]
    bars.append(_h4(day, hour, 91, 99, 91, 98))
    day, hour = slots[-1]
    bars.append(_h4(day, hour, 100, 104, 100, 103))
    return bars + [signal, *after]


def _signal() -> Candle:
    return _h4(date(2026, 1, 12), 0, 102, 106, 98, 102)


def test_same_bar_hits_stop_first_then_target():
    both = _h4(date(2026, 1, 12), 4, 102, 150, 90, 148)
    result = run_sniper(_long_path(_signal(), both), _dailies([10, 20, 30, 40, 50]), _small_params(), macro=_book([5, 4, 3, 2, 1]))
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.reason == "stop"
    assert trade.exit == Decimal("98")


def test_gap_through_stop_fills_at_open():
    gap = _h4(date(2026, 1, 12), 4, 90, 95, 88, 92)
    result = run_sniper(_long_path(_signal(), gap), _dailies([10, 20, 30, 40, 50]), _small_params(), macro=_book([5, 4, 3, 2, 1]))
    trade = result.trades[0]
    assert trade.reason == "stop"
    assert trade.exit == Decimal("90")


def test_gap_through_target_still_fills_at_target():
    gap = _h4(date(2026, 1, 12), 4, 120, 150, 119, 148)
    result = run_sniper(_long_path(_signal(), gap), _dailies([10, 20, 30, 40, 50]), _small_params(), macro=_book([5, 4, 3, 2, 1]))
    trade = result.trades[0]
    assert trade.reason == "target"
    assert trade.exit == Decimal("114")


def test_zone_entered_in_between_is_not_fresh():
    bars = [
        _h4(date(2026, 1, 5), 0, 11, 12, 7, 8),
        _h4(date(2026, 1, 5), 4, 12, 15, 12, 14),  # 看涨订单块 [7,12] formed=1
        _h4(date(2026, 1, 5), 8, 13, 14, 9, 13),  # 中间根进过区
        _h4(date(2026, 1, 5), 12, 13, 14, 9, 13),  # 再回踩不算
    ]
    assert find_retest(bars, 2) is not None
    assert find_retest(bars, 3) is None


def test_both_sides_hold_on_same_bar_gives_up():
    bars = [
        _h4(date(2026, 1, 5), 0, 11, 12, 7, 8),
        _h4(date(2026, 1, 5), 4, 12, 15, 12, 14),  # 买区 [7,12] formed=1
        _h4(date(2026, 1, 5), 8, 21, 25, 20, 24),
        _h4(date(2026, 1, 5), 12, 20, 21, 18, 19),  # 卖区 [20,25] formed=3
        _h4(date(2026, 1, 5), 16, 15, 22, 10, 15),  # 低进买区、高进卖区、收在中间
    ]
    assert find_retest(bars, 4) is None


def test_last_bar_never_opens():
    result = run_sniper(_long_path(_signal()), _dailies([10, 20, 30, 40, 50]), _small_params(), macro=_book([5, 4, 3, 2, 1]))
    assert result.trades == ()


def test_explicit_gates_override_macro():
    daily = _dailies([10, 20, 30, 40, 50])
    params = _small_params()
    target = _h4(date(2026, 1, 12), 4, 102, 150, 101, 148)
    session = date(2026, 1, 12)
    open_row = GateCalendar(_book([5, 4, 3, 2, 1]), params).on(session)
    closed_row = GateCalendar(_book([1, 2, 3, 4, 5]), params).on(session)
    assert open_row is not None and closed_row is not None

    # gates 开门 + macro 关门 → 按 gates 成交
    allowed = run_sniper(
        _long_path(_signal(), target), daily, params,
        macro=_book([1, 2, 3, 4, 5]), gates={session: open_row},
    )
    assert len(allowed.trades) == 1
    # gates 关门 + macro 开门 → 不成交
    blocked = run_sniper(
        _long_path(_signal(), target), daily, params,
        macro=_book([5, 4, 3, 2, 1]), gates={session: closed_row},
    )
    assert blocked.trades == ()
