"""sox_martin v0.3（凯利资金预算层）锁定参数下的逐笔金样。不连接数据库。

合成 10m 序列（固定种子 20261205，4450 根）覆盖任务指定的核心场景：
**浮亏扩大 → 凯利收缩 → 最深档减仓 realized 亏损**。

- 暖机（0..59）：平台 100；
- 锚定（60）：P0=100，凯利暖机预算=初始权益×0.10=100 → 五档各 20（文章 §5 拆档），
  顶档 down_5=100 开局即成交（qty 0.2）；
- 崩溃（61..110）：单边跌穿全部深档 80/60/40/20，五档满部署（名义 ~100），浮亏扩大；
- 底部做T（111..230）：20 附近震荡，down_1 在低位做T循环（10 轮 TP，已实现曲线漂亮）；
- 阴跌（231..4380）：20→~12.65 缓慢下行、无反弹过 21 → 库存浮亏持续扩大，
  每 144 根采样标记权益得 unit_r 全负 → 经验凯利 f_raw=0（凯利识别负期望）；
  暖机期（n<30）预算地板 100 维持，**第 30 个样本（bar 4380）n 达标 → 预算 100→0**；
- 减仓（4380）：名义 99.998 > 预算 0×1.10 → 从 entry 最低档逐批 taker+滑点全平，
  reason=derisk，down_1(20)→down_2(40)→down_3(60)→down_4(80)→down_5(100)，pnl 全负
  （已实现曲线不再 100% 胜率——诚实代价）；
- 尾部（4381..4449）：反弹回 20 上方再回落，预算 0 → 下穿拒档计 budget_rejects=2，空仓收尾。

冻结口径：trades 逐字段（Decimal 用 str、float 用 repr）+ 双曲线长度 + 凯利采样关键点
+ 预算拒档/归零计数。金样是行为保持型重构的验收线，改生成器等于换金样。
v0.1/v0.2 金样原样保留在各自文件（v01_params()/v02_params() 构造）。
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from decimal import Decimal

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import run_sox_martin
from dataprice.strategy.sox_martin.params import v03_params
from dataprice.timeutil import UTC

GOLDEN_V03_BARS = 4450

# --- 冻结聚合 ---
GOLDEN_V03_FINAL_EQUITY = "938.7717"
GOLDEN_V03_FINAL_MARK = "938.7717"
GOLDEN_V03_PEAK = 5
GOLDEN_V03_PEAK_NOTIONAL = "99.9980"
GOLDEN_V03_CAP_REJECTS = 0
GOLDEN_V03_BUDGET_REJECTS = 2
GOLDEN_V03_GATE_REJECTS = 0
GOLDEN_V03_COST_SKIPS = 0
GOLDEN_V03_FUNDING_TOTAL = "0"
GOLDEN_V03_MAX_FLOAT_LOSS = "71.1060"
GOLDEN_V03_REALIZED_LEN = 16
GOLDEN_V03_MARK_LEN = GOLDEN_V03_BARS
GOLDEN_V03_ANCHOR = "100.000000"
GOLDEN_V03_LEVELS = ("20.000000", "40.000000", "60.000000", "80.000000", "100.000000")
GOLDEN_V03_KELLY_POINTS = 30
GOLDEN_V03_KELLY_ZERO = 30
GOLDEN_V03_REANCHORS = 0
GOLDEN_V03_FINAL_BUDGET = "0.0000"
GOLDEN_V03_FINAL_F_USED = 0.0
# 首个采样点（bar204，n=1，暖机预算 100）与末采样点（bar4380，n=30，预算归零减仓 5）。
GOLDEN_V03_KP_FIRST = (204, 1, 0.0, "100.0000", 0)
GOLDEN_V03_KP_LAST = (4380, 30, 0.0, "0.0000", 5, "938.8120", "99.9980000000")

GOLDEN_V03_TRADES: list[tuple] = [
    ('down_1', 110, 117, '2026-01-01T18:20:00+00:00', '2026-01-01T19:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.02'),
    ('down_1', 122, 129, '2026-01-01T20:20:00+00:00', '2026-01-01T21:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.01998018365385211'),
    ('down_1', 135, 141, '2026-01-01T22:30:00+00:00', '2026-01-01T23:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019960406537592033'),
    ('down_1', 146, 153, '2026-01-02T00:20:00+00:00', '2026-01-02T01:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019940668534841433'),
    ('down_1', 159, 165, '2026-01-02T02:30:00+00:00', '2026-01-02T03:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019920969529681847'),
    ('down_1', 168, 177, '2026-01-02T04:00:00+00:00', '2026-01-02T05:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019901309406652412'),
    ('down_1', 182, 189, '2026-01-02T06:20:00+00:00', '2026-01-02T07:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019881688050747613'),
    ('down_1', 193, 201, '2026-01-02T08:10:00+00:00', '2026-01-02T09:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019862105347415036'),
    ('down_1', 207, 213, '2026-01-02T10:30:00+00:00', '2026-01-02T11:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.01984256118255315'),
    ('down_1', 219, 225, '2026-01-02T12:30:00+00:00', '2026-01-02T13:30:00+00:00', '20.000000', '21.000000', '1.0000', '21.000000', 'target', '0.9918', '0.0000', '0.019823055442509077'),
    ('down_1', 308, 4380, '2026-01-03T03:20:00+00:00', '2026-01-31T10:10:00+00:00', '20.000000', '12.651072', '1.0000', '21.000000', 'derisk', '-7.3592', '0.0000', '0.01980358801407639'),
    ('down_2', 98, 4380, '2026-01-01T16:20:00+00:00', '2026-01-31T10:10:00+00:00', '40.000000', '12.651072', '0.5000', '42.000000', 'derisk', '-13.6817', '0.0000', '0.02'),
    ('down_3', 86, 4380, '2026-01-01T14:20:00+00:00', '2026-01-31T10:10:00+00:00', '60.000000', '12.651072', '0.3333', '63.000000', 'derisk', '-15.7875', '0.0000', '0.019998'),
    ('down_4', 73, 4380, '2026-01-01T12:10:00+00:00', '2026-01-31T10:10:00+00:00', '80.000000', '12.651072', '0.2500', '84.000000', 'derisk', '-16.8428', '0.0000', '0.02'),
    ('down_5', 60, 4380, '2026-01-01T10:00:00+00:00', '2026-01-31T10:10:00+00:00', '100.000000', '12.651072', '0.2000', '105.000000', 'derisk', '-17.4751', '0.0000', '0.02'),
]


def _golden_bars() -> list[Candle]:
    rng = random.Random(20261205)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[Candle] = []
    price = 100.0
    for i in range(GOLDEN_V03_BARS):
        if i < 60:  # 暖机：平台 100
            o = price
            c = 100.0 + rng.uniform(-0.2, 0.2)
            h = max(o, c) + rng.uniform(0.1, 0.3)
            l = min(o, c) - rng.uniform(0.1, 0.3)
        elif i == 60:  # 锚定根：P0=100，顶档开局即成交
            o, h, l, c = 100.0, 100.4, 99.6, 100.0
        elif i < 111:  # 崩溃：100→~20，跌穿全部深档
            o = price
            c = o - 1.6 + rng.uniform(-0.2, 0.2)
            h = max(o, c) + rng.uniform(0.05, 0.2)
            l = min(o, c) - rng.uniform(0.05, 0.2)
        elif i < 231:  # 底部震荡：down_1（20）做T循环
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
        elif i <= 4380:  # 阴跌：20→~12.65，无反弹过 21 → 浮亏持续扩大、凯利样本全负
            o = price
            c = o - 0.0018 + rng.uniform(-0.0005, 0.0005)
            h = max(o, c) + rng.uniform(0.0005, 0.002)
            l = min(o, c) - rng.uniform(0.0005, 0.002)
        elif i <= 4420:  # 尾部反弹回 20 上方（空仓，预算 0）
            o = price
            c = o + 0.2 + rng.uniform(-0.02, 0.02)
            h = max(o, c) + rng.uniform(0.02, 0.08)
            l = min(o, c) - rng.uniform(0.02, 0.08)
        else:  # 尾部回落：下穿 20 → 预算 0 拒档
            o = price
            c = o - 0.05 + rng.uniform(-0.01, 0.01)
            h = max(o, c) + rng.uniform(0.01, 0.04)
            l = min(o, c) - rng.uniform(0.01, 0.04)
        bars.append(Candle(start + timedelta(minutes=10 * i), o, h, l, c, 1.0))
        price = c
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


def _run():
    bars = _golden_bars()
    # v0.4 升级后 evaluated_params() 已是 v0.4 默认；本金样用 v03_params() 预设构造，
    # 冻结值一字不动原样通过。
    return run_sox_martin(bars, v03_params(), trade_start=bars[60].open_ts)


def test_golden_v03_trades_under_locked_params():
    result = _run()
    assert result.bars == GOLDEN_V03_BARS
    assert result.processed_bars == GOLDEN_V03_BARS
    assert str(result.final_equity) == GOLDEN_V03_FINAL_EQUITY
    assert str(result.final_mark_equity) == GOLDEN_V03_FINAL_MARK
    assert result.peak_concurrent == GOLDEN_V03_PEAK
    assert str(result.peak_notional) == GOLDEN_V03_PEAK_NOTIONAL
    assert result.cap_rejects == GOLDEN_V03_CAP_REJECTS
    assert result.budget_rejects == GOLDEN_V03_BUDGET_REJECTS
    assert result.gate_rejects == GOLDEN_V03_GATE_REJECTS
    assert result.cost_skips == GOLDEN_V03_COST_SKIPS
    assert str(result.funding_total) == GOLDEN_V03_FUNDING_TOTAL
    assert str(result.max_float_loss) == GOLDEN_V03_MAX_FLOAT_LOSS
    assert len(result.realized_curve) == GOLDEN_V03_REALIZED_LEN
    assert len(result.mark_curve) == GOLDEN_V03_MARK_LEN
    assert result.liquidation is None
    assert result.open_inventory is None  # 减仓后空仓收尾
    assert str(result.anchor_price) == GOLDEN_V03_ANCHOR
    assert tuple(str(x) for x in result.rung_levels) == GOLDEN_V03_LEVELS
    assert _freeze(result.trades) == GOLDEN_V03_TRADES


def test_golden_v03_kelly_shrink_and_deepest_derisk():
    """核心场景：浮亏扩大→凯利归零→预算 100→0→最深档逐批减仓 realized 亏损。"""
    result = _run()
    # 凯利采样：30 个点（bar 204..4380，每 144 根），f_raw 全 0（负期望）。
    assert len(result.kelly_points) == GOLDEN_V03_KELLY_POINTS
    assert result.kelly_zero_count == GOLDEN_V03_KELLY_ZERO
    assert result.reanchors == GOLDEN_V03_REANCHORS
    assert str(result.final_budget) == GOLDEN_V03_FINAL_BUDGET
    assert result.final_f_used == GOLDEN_V03_FINAL_F_USED
    first, last = result.kelly_points[0], result.kelly_points[-1]
    assert (
        first.bar_index, first.n_samples, first.f_raw, str(first.budget), first.derisk_closed
    ) == GOLDEN_V03_KP_FIRST
    assert (
        last.bar_index, last.n_samples, last.f_raw, str(last.budget), last.derisk_closed,
        str(last.mark_equity), str(last.notional),
    ) == GOLDEN_V03_KP_LAST
    # 暖机期（n<30）预算地板 100；第 30 样本 n 达标 → 预算归零。
    assert all(str(p.budget) == "100.0000" for p in result.kelly_points[:-1])
    assert all(p.n_samples < 30 for p in result.kelly_points[:-1])
    assert last.n_samples == 30
    # 减仓：5 笔 deepest-first（entry 升序 20/40/60/80/100），pnl 全负，同一根收盘。
    derisks = [t for t in result.trades if t.reason == "derisk"]
    assert len(derisks) == 5
    assert [t.rung for t in derisks] == ["down_1", "down_2", "down_3", "down_4", "down_5"]
    assert [t.entry for t in derisks] == sorted(t.entry for t in derisks)
    assert all(t.pnl < 0 for t in derisks)
    assert all(t.exit_index == 4380 for t in derisks)
    assert all(t.exit == Decimal("12.651072") for t in derisks)  # 收盘×(1−2bps)
    # 做T循环：down_1 底部 10 轮 TP（全盈利），与减仓亏损共存 → 已实现曲线不再 100% 胜率。
    tps = [t for t in result.trades if t.reason == "target"]
    assert len(tps) == 10
    assert all(t.rung == "down_1" and t.pnl > 0 for t in tps)
    wins = sum(1 for t in result.trades if t.pnl > 0)
    assert wins == 10 and len(result.trades) == 15  # 胜率 10/15 < 100%
    # 预算归零后尾部下穿拒档（区别于帽拒）。
    assert result.budget_rejects == 2 and result.cap_rejects == 0
    # 减仓根标记 = 减仓后已实现权益（空仓），双曲线收敛。
    assert result.mark_curve[4380] == result.final_equity
    assert result.final_mark_equity == result.final_equity