"""sox_martin v0.4（guard 门 + ATR TP + 放宽冷启动 + reanchor）锁定参数下的逐笔金样。
不连接数据库。v0.5 升级后 evaluated_params() 已是 v0.5 默认（probe_pct=0.05/
exposure_floor=0.10）；本金样改用 v04_params() 预设构造（钉 probe_pct=0/exposure_floor=0），
冻结值一字不动原样通过。

合成 10m 序列（固定种子 20261206，9072 根）覆盖契约 v0.4 验收场景：
**guard 放行震荡段 → 预算离开暖机增长 → ATR TP 密集做T → 崩溃段 guard 锁 + 凯利收缩减仓**。

- 震荡段（0..2303，16 天 = 10 个做T日 + 6 个平盘日）：背景 ±3% 锯齿（TR≈6% →
  ATR14≈5.2~6.7 > pct 5% → ATR 分支），日收缓升（+0.2%/日）→ 日线护栏恒放行
  （close≥SMA10）。锚定 P0=97.009466（首根收盘），首笔 ATR 未就绪回退 pct；
  bar 1 收盘重锚 102.956967（空仓+护栏中性+收盘>锚，不要求 EMA 健康）。
  顶档 down_5 反复做T：9 笔 TP（7 笔 ATR 分支 target>entry×1.05），单笔 +2.97~+3.87
  （对照 v0.3+ema 的 +0.99）。
- 凯利冷启动（放宽 0.30/10/0.50）：暖机预算 300；n=10（bar1440）confidence=0.5 →
  预算 250（短暂低于暖机），n=12 回 300，n=14（bar2016）350 **离开暖机增长**，
  n=16（bar2304）400。f_raw 恒 1（正期望段）。
- 闪崩日（2304..2447）：103.4→41.36 日内渐跌（−60%），当日护栏仍放行（只用已收完
  日线）→ down_4@82.37（bar2352）、down_3@61.77（bar2400）进场，连同库存 down_5
  共 3 仓名义 229.98。
- 采样 bar2448：标记权益 1031.87→923.46，unit_r≈−0.70 → 经验凯利 f_raw=0 →
  预算 400→0 → deepest-first 减仓 3 笔（down_3→down_4→down_5）taker+2bps
  @41.186092，pnl −26.70/−40.03/−42.02（合计 −108.75，诚实代价）。
- 阴跌段（2448..8927，45 天 −12%/日）：次日起日线护栏锁（close<SMA10 且漂移<0）
  → down_2/down_1 下穿拒档计 gate_rejects=4；预算 0 空仓 → 无凯利样本（n 停在 17），
  f_raw=0 计 46 次。尾部平盘空仓收尾，双曲线收敛（末标记=末已实现 923.3300）。

冻结口径：trades 逐字段（Decimal 用 str、float 用 repr）+ 双曲线长度 + 凯利采样关键点
+ 拒档/归零/重锚计数。金样是行为保持型重构的验收线，改生成器等于换金样。
v0.1/v0.2/v0.3 金样原样保留在各自文件（v01/v02/v03_params() 构造）。
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from decimal import Decimal

from dataprice.strategy.candles import Candle
from dataprice.strategy.sox_martin.backtest import run_sox_martin
from dataprice.strategy.sox_martin.params import v04_params
from dataprice.timeutil import UTC

GOLDEN_V04_BARS = 9072

# --- 冻结聚合 ---
GOLDEN_V04_FINAL_EQUITY = "923.3300"
GOLDEN_V04_FINAL_MARK = "923.3300"
GOLDEN_V04_PEAK = 3
GOLDEN_V04_PEAK_NOTIONAL = "229.9812"
GOLDEN_V04_CAP_REJECTS = 0
GOLDEN_V04_BUDGET_REJECTS = 0
GOLDEN_V04_GATE_REJECTS = 4
GOLDEN_V04_COST_SKIPS = 0
GOLDEN_V04_FUNDING_TOTAL = "0"
GOLDEN_V04_MAX_FLOAT_LOSS = "108.6227"
GOLDEN_V04_REALIZED_LEN = 13
GOLDEN_V04_MARK_LEN = GOLDEN_V04_BARS
GOLDEN_V04_ANCHOR = "102.956967"
GOLDEN_V04_LEVELS = ("20.591393", "41.182787", "61.774180", "82.365574", "102.956967")
GOLDEN_V04_KELLY_POINTS = 62
GOLDEN_V04_KELLY_ZERO = 46
GOLDEN_V04_REANCHORS = 1
GOLDEN_V04_FINAL_BUDGET = "0.0000"
GOLDEN_V04_FINAL_F_USED = 0.0
# 首采样点（bar144，n=1，暖机 300）；预算离开暖机增长关键点；闪崩减仓点；末点。
GOLDEN_V04_KP_FIRST = (144, 1, 1.0, "300.0000", 0)
GOLDEN_V04_KP_N10 = (1440, 10, 1.0, "250.0000")  # confidence=0.5 → 短暂低于暖机
GOLDEN_V04_KP_N14 = (2016, 14, 1.0, "350.0000")  # 离开暖机增长
GOLDEN_V04_KP_N16 = (2304, 16, 1.0, "400.0000")  # 震荡段末预算峰值
GOLDEN_V04_KP_DERISK = (2448, 17, 0.0, "0.0000", 3, "923.4609", "229.9811547354")
GOLDEN_V04_KP_LAST = (8928, 17, 0.0, "0.0000", 0, "923.3300", "0")

GOLDEN_V04_TRADES: list[tuple] = [
    ('down_5', 0, 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:10:00+00:00', '97.009466', '101.859939', '0.6184', '101.859939', 'target', '2.9749', '0.0000', '0.0599906537744'),
    ('down_5', 2, 141, '2026-01-01T00:20:00+00:00', '2026-01-01T23:30:00+00:00', '102.956967', '108.104815', '0.5827', '108.104815', 'target', '2.9751', '0.0000', '0.05981508078706656'),
    ('down_5', 141, 573, '2026-01-01T23:30:00+00:00', '2026-01-04T23:30:00+00:00', '102.956967', '109.485647', '0.5827', '109.485647', 'target', '3.7795', '0.0000', '0.059638177514687606'),
    ('down_5', 573, 717, '2026-01-04T23:30:00+00:00', '2026-01-05T23:30:00+00:00', '102.956967', '109.517396', '0.5827', '109.517396', 'target', '3.7980', '0.0000', '0.05941494694460249'),
    ('down_5', 717, 1005, '2026-01-05T23:30:00+00:00', '2026-01-07T23:30:00+00:00', '102.956967', '109.537682', '0.5827', '109.537682', 'target', '3.8098', '0.0000', '0.05919230082153666'),
    ('down_5', 1005, 1293, '2026-01-07T23:30:00+00:00', '2026-01-09T23:30:00+00:00', '102.956967', '109.567053', '0.5827', '109.567053', 'target', '3.8269', '0.0000', '0.058970633113422655'),
    ('down_5', 1293, 1581, '2026-01-09T23:30:00+00:00', '2026-01-11T23:30:00+00:00', '102.956967', '109.580864', '0.5827', '109.580864', 'target', '3.8349', '0.0000', '0.05874963563244775'),
    ('down_5', 1581, 1869, '2026-01-11T23:30:00+00:00', '2026-01-13T23:30:00+00:00', '102.956967', '109.610725', '0.4856', '109.610725', 'target', '3.2105', '0.0000', '0.048776533730810104'),
    ('down_5', 1869, 2157, '2026-01-13T23:30:00+00:00', '2026-01-15T23:30:00+00:00', '102.956967', '109.647876', '0.5827', '109.647876', 'target', '3.8740', '0.0000', '0.05834707696845079'),
    ('down_3', 2400, 2448, '2026-01-17T16:00:00+00:00', '2026-01-18T00:10:00+00:00', '61.774180', '41.186092', '1.2950', '64.862889', 'derisk', '-26.7043', '0.0000', '0.077510739536991'),
    ('down_4', 2352, 2448, '2026-01-17T08:00:00+00:00', '2026-01-18T00:10:00+00:00', '82.365574', '41.186092', '0.9712', '86.483853', 'derisk', '-40.0295', '0.0000', '0.07750674990746874'),
    ('down_5', 2157, 2448, '2026-01-15T23:30:00+00:00', '2026-01-18T00:10:00+00:00', '102.956967', '41.186092', '0.6798', '109.669441', 'derisk', '-42.0198', '0.0000', '0.06781441558280744'),
]


def _golden_bars() -> list[Candle]:
    """震荡 16 天（10 做T日 + 6 平盘日）+ 闪崩日 + 阴跌 45 天 + 尾部平盘 1 天。"""
    rng = random.Random(20261206)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[Candle] = []
    i = 0

    def push(o, h, l, c):
        nonlocal i
        bars.append(Candle(start + timedelta(minutes=10 * i), o, h, l, c, 1.0))
        i += 1

    # --- 震荡段：每天 144 bar = 1 cycle（140 锯齿 + dip + spike + 2 过渡） ---
    c = 100.0
    cycle_days, flat_days = 10, 6
    total_osc_days = cycle_days + flat_days
    flat_at = set(range(cycle_days // 2, total_osc_days, max(1, total_osc_days // max(1, flat_days))))
    zig = 0.03
    for day in range(total_osc_days):
        if day not in flat_at:
            for j in range(140):
                if j % 2 == 0:
                    o, cl = (1 + zig) * c, (1 - zig) * c
                else:
                    o, cl = (1 - zig) * c, (1 + zig) * c
                cl += rng.uniform(-0.0005, 0.0005) * c
                push(o, max(o, cl) + 0.002 * c, min(o, cl) - 0.002 * c, cl)
            push((1 + zig) * c, (1 + zig + 0.002) * c, (1 - zig - 0.02) * c, (1 - zig - 0.01) * c)  # dip
            push((1 - zig - 0.01) * c, (1 + zig + 0.06) * c, (1 - zig - 0.015) * c, 1.001 * c)  # spike TP
            push(1.001 * c, 1.002 * c, 1.0005 * c, 1.0015 * c)
            push(1.0015 * c, 1.0025 * c, 1.001 * c, 1.002 * c)
        else:
            # 平盘日：围绕 c 微幅噪声（日收仍缓升，护栏放行；无 spike → 无 TP）
            for j in range(144):
                o = c * (1 + rng.uniform(-0.001, 0.001))
                cl = c * (1 + rng.uniform(-0.001, 0.001)) + 0.0001 * c
                push(o, max(o, cl) + 0.001 * c, min(o, cl) - 0.001 * c, cl)
        c *= 1.002
    # --- 闪崩日：锚价 → 0.40×锚，日内渐跌穿深档（当日护栏仍放行） ---
    p0 = bars[-1].close
    target = p0 * 0.40
    for j in range(144):
        o = p0 + (target - p0) * j / 144
        cl = p0 + (target - p0) * (j + 1) / 144
        push(o, o * 1.0005, cl * 0.9995, cl)
    p = target
    # --- 阴跌段：−12%/日几何渐跌（次日起护栏锁） ---
    f = 0.88 ** (1.0 / 144)
    for _ in range(45 * 144):
        o = p
        cl = p * f
        push(o, o * 1.0005, cl * 0.9995, cl)
        p = cl
    # --- 尾部平盘（guard 锁 + 预算 0，空仓收尾） ---
    for _ in range(144):
        push(p, p * 1.0005, p * 0.9995, p)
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
    # v0.5 升级后 evaluated_params() 已是 v0.5 默认；本金样用 v04_params() 预设构造，
    # probe_pct=0/exposure_floor=0 完整复现 v0.4 语义，冻结值一字不动。
    return run_sox_martin(bars, v04_params())


def test_golden_v04_trades_under_locked_params():
    result = _run()
    assert result.bars == GOLDEN_V04_BARS
    assert result.processed_bars == GOLDEN_V04_BARS
    assert str(result.final_equity) == GOLDEN_V04_FINAL_EQUITY
    assert str(result.final_mark_equity) == GOLDEN_V04_FINAL_MARK
    assert result.peak_concurrent == GOLDEN_V04_PEAK
    assert str(result.peak_notional) == GOLDEN_V04_PEAK_NOTIONAL
    assert result.cap_rejects == GOLDEN_V04_CAP_REJECTS
    assert result.budget_rejects == GOLDEN_V04_BUDGET_REJECTS
    assert result.gate_rejects == GOLDEN_V04_GATE_REJECTS
    assert result.cost_skips == GOLDEN_V04_COST_SKIPS
    assert str(result.funding_total) == GOLDEN_V04_FUNDING_TOTAL
    assert str(result.max_float_loss) == GOLDEN_V04_MAX_FLOAT_LOSS
    assert len(result.realized_curve) == GOLDEN_V04_REALIZED_LEN
    assert len(result.mark_curve) == GOLDEN_V04_MARK_LEN
    assert result.liquidation is None
    assert result.open_inventory is None  # 减仓后空仓收尾
    assert str(result.anchor_price) == GOLDEN_V04_ANCHOR
    assert tuple(str(x) for x in result.rung_levels) == GOLDEN_V04_LEVELS
    assert _freeze(result.trades) == GOLDEN_V04_TRADES


def test_golden_v04_guard_passes_oscillation_and_locks_crash():
    """guard 放行震荡（9 笔 TP 全在震荡段）；闪崩次日起锁 → gate_rejects=4。"""
    result = _run()
    tps = [t for t in result.trades if t.reason == "target"]
    assert len(tps) == 9
    assert all(t.exit_index <= 2304 for t in tps)  # 震荡段内全部做T完成
    # ATR 分支：7 笔 target > entry×1.05（前 2 笔 ATR 未就绪回退 pct）。
    atr_branch = [t for t in tps if t.target > t.entry * Decimal("1.05")]
    assert len(atr_branch) == 7
    assert all(t.entry_index < 14 for t in tps if t.target <= t.entry * Decimal("1.05"))
    # 崩溃段 guard 锁：down_2/down_1 下穿被拒（区别于预算拒）。
    assert result.gate_rejects == GOLDEN_V04_GATE_REJECTS
    assert result.budget_rejects == 0
    # 重锚 1 次：bar 1 收盘空仓+护栏中性+收盘>锚（不要求 EMA 健康）。
    assert result.reanchors == GOLDEN_V04_REANCHORS


def test_golden_v04_budget_leaves_warmup_and_grows():
    """W1：暖机 300 → n=10 折扣 250 → n=14 离开暖机 350 → n=16 峰值 400。"""
    result = _run()
    pts = {p.bar_index: p for p in result.kelly_points}
    assert len(result.kelly_points) == GOLDEN_V04_KELLY_POINTS
    first = result.kelly_points[0]
    assert (
        first.bar_index, first.n_samples, first.f_raw, str(first.budget), first.derisk_closed
    ) == GOLDEN_V04_KP_FIRST
    for key, bar in (
        (GOLDEN_V04_KP_N10, 1440),
        (GOLDEN_V04_KP_N14, 2016),
        (GOLDEN_V04_KP_N16, 2304),
    ):
        p = pts[bar]
        assert (p.bar_index, p.n_samples, p.f_raw, str(p.budget)) == key
    assert max(p.budget for p in result.kelly_points) == Decimal("400.0000")
    # 暖机期（n<10）预算恒 300；震荡段 f_raw 恒 1（正期望）。
    assert all(str(p.budget) == "300.0000" for p in result.kelly_points if p.n_samples < 10)
    assert all(p.f_raw == 1.0 for p in result.kelly_points if p.bar_index <= 2304)


def test_golden_v04_kelly_shrink_and_deepest_derisk():
    """闪崩采样 unit_r 深负 → f_raw=0 → 预算 400→0 → deepest-first 减仓 3 笔 realized 亏损。"""
    result = _run()
    pts = {p.bar_index: p for p in result.kelly_points}
    p = pts[2448]
    assert (
        p.bar_index, p.n_samples, p.f_raw, str(p.budget), p.derisk_closed,
        str(p.mark_equity), str(p.notional),
    ) == GOLDEN_V04_KP_DERISK
    last = result.kelly_points[-1]
    assert (
        last.bar_index, last.n_samples, last.f_raw, str(last.budget), last.derisk_closed,
        str(last.mark_equity), str(last.notional),
    ) == GOLDEN_V04_KP_LAST
    assert result.kelly_zero_count == GOLDEN_V04_KELLY_ZERO
    assert str(result.final_budget) == GOLDEN_V04_FINAL_BUDGET
    assert result.final_f_used == GOLDEN_V04_FINAL_F_USED
    # 减仓：3 笔 deepest-first（entry 升序 61.77/82.37/102.96），pnl 全负，同一根收盘。
    derisks = [t for t in result.trades if t.reason == "derisk"]
    assert len(derisks) == 3
    assert [t.rung for t in derisks] == ["down_3", "down_4", "down_5"]
    assert [t.entry for t in derisks] == sorted(t.entry for t in derisks)
    assert all(t.pnl < 0 for t in derisks)
    assert all(t.exit_index == 2448 for t in derisks)
    assert all(t.exit == Decimal("41.186092") for t in derisks)  # 收盘×(1−2bps)
    assert sum((t.pnl for t in derisks), Decimal("0")) == Decimal("-108.7536")
    # 胜率 9/12 = 75%（不再 100%）；减仓后空仓，双曲线收敛。
    wins = sum(1 for t in result.trades if t.pnl > 0)
    assert wins == 9 and len(result.trades) == 12
    # 减仓根标记 = 减仓后已实现权益（空仓），双曲线收敛。
    assert result.mark_curve[2448] == Decimal("923.3300")
    assert result.final_mark_equity == result.final_equity
    # 阴跌段空仓（无 exposure → 无样本），n 停在 17。
    assert all(p.n_samples == 17 for p in result.kelly_points if p.bar_index > 2448)
    assert all(p.notional == 0 for p in result.kelly_points if p.bar_index > 2448)