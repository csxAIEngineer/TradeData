"""凯利资金预算层（v0.3，参考 FMZ《网格不该决定仓位》§4-5）。纯函数，不连库。

职责分离：网格层决定何时买/何时退出（v0.2 全范围预留梯保留），凯利层只决定
整套网格当前允许的总资金比例，网格无权自行扩预算。

口径（契约 doc/sox_martin_v0.md v0.3 章节）：
- 每 sample_interval_bars=144 根 10m（每日）采样**标记权益**（含浮亏）：
  equity_return = E_t/E_{t-1} − 1；avg_exposure = (exp_t+exp_{t-1})/2，
  exp = 总名义/参考权益（参考权益=初始权益，固定）；unit_r = equity_return/avg_exposure。
  avg_exposure < 1e-6 的区间不产生样本（空仓区间没有风险收益信息）。
- 经验凯利搜索：f_raw = argmax mean(log(1+f×unit_r))，f∈[0,1] 步长 0.01；
  任何观测使 1+f×r ≤ 0 则该 f 无效；所有正候选不优于空仓（mean log ≤ 0）→ f_raw=0。
  平局取更小的 f（保守）。
- 折扣：confidence = min(1, n/(2×min_samples))，**随 min_samples 联动**（v0.3 预设 30；
  v0.4 默认 10）；f_used = min(max_strategy_pct=0.5, f_raw × kelly_fraction × confidence)
  （kelly_fraction v0.3 预设 0.25，v0.4 默认 0.50）。
- 预算 = 参考权益 × f_used；n < min_samples 暖机预算 = 参考权益 × warmup_pct
  （v0.3 预设 0.10，v0.4 默认 0.30）。
  暖机是文章对「无仓位→无样本→无仓位」悖论的解法：先给小额预算让策略产生样本。
  v0.4 放宽冷启动（W1）：让策略赚到有意义的样本再让凯利审批；凯利层语义不变。

v0.5 两项结构修复（契约 v0.5 章节，修单向陷阱门；旧预设钉 0 退回原语义）：
- probe_pct（永久探针底仓，默认 0.05）：过暖机后预算 = 参考权益 ×
  min(max_strategy_pct, max(f_used, probe_pct))。f_raw=0 不再彻底空仓 → 样本持续 →
  正期望段凯利可重新放大。与文章「答案可以是零」有意偏离：承担恒定小风险换学习能力。
- exposure_floor（敞口地板，默认 0.10）：unit_r 分母 = max(avg_exposure, exposure_floor)，
  阻止小敞口把日收益噪声放大（病灶①：暖机敞口 0.1 → 噪声 10× → 波动拖累主导 f_raw=0）。
  原始 avg_exposure < 1e-6 仍跳过（地板只用于非零样本的分母）。

**不要用已平仓网格交易的胜率算凯利**——最大亏损藏在未平库存里（文章核心警告）。
凯利不能把负期望变正，它只缩放在已有分布上。
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Sequence

from dataprice.contracts import q_cash

# 暴露低于此值的采样区间不产生 unit_r 样本（契约阈值）。
EXPOSURE_EPS = 1e-6
# 凯利搜索网格：f ∈ [0, 1] 步长 0.01（101 个候选，含空仓 f=0）。
KELLY_GRID_STEP = 0.01


def unit_r_sample(
    mark_prev: Decimal,
    mark_now: Decimal,
    notional_prev: Decimal,
    notional_now: Decimal,
    ref_equity: Decimal,
    *,
    exposure_floor: float = 0.0,
) -> float | None:
    """一个采样区间的单位风险收益。avg_exposure < 1e-6 或 prev 权益非正 → None（跳过）。

    exp = 总名义/参考权益（固定初始权益，不复利）；unit_r = equity_return / avg_exposure。
    v0.5 exposure_floor>0 时分母 = max(avg_exposure, exposure_floor)（敞口地板，
    阻止小敞口噪声放大）；跳过判定仍用**原始** avg_exposure（地板不制造样本）。
    exposure_floor=0 退回原行为。
    """
    if ref_equity <= 0 or mark_prev <= 0:
        return None
    exp_prev = float(notional_prev / ref_equity)
    exp_now = float(notional_now / ref_equity)
    avg_exposure = (exp_prev + exp_now) / 2.0
    if avg_exposure < EXPOSURE_EPS:
        return None
    equity_return = float(mark_now / mark_prev) - 1.0
    return equity_return / max(avg_exposure, exposure_floor)


def empirical_kelly(returns: Sequence[float], *, step: float = KELLY_GRID_STEP) -> float:
    """经验凯利：argmax mean(log(1+f×r))，f∈[0,1] 步长 step。

    任何观测使 1+f×r ≤ 0 的 f 无效；所有正候选不优于空仓 → 0。平局取更小的 f。
    空样本 → 0。用整数格点避免浮点累积漂移（f = i×step）。
    """
    if not returns:
        return 0.0
    if step <= 0 or step > 1:
        raise ValueError("step 必须在 (0, 1] 内")
    n_steps = int(round(1.0 / step))
    best_f = 0.0
    best_score = 0.0  # f=0 的 mean log(1) = 0（空仓基准）
    for i in range(1, n_steps + 1):
        f = round(i * step, 10)  # 格点值（0.01 的整数倍），消除浮点乘法漂移
        score = 0.0
        valid = True
        for r in returns:
            growth = 1.0 + f * r
            if growth <= 0.0:
                valid = False
                break
            score += math.log(growth)
        if not valid:
            continue
        score /= len(returns)
        if score > best_score:  # 严格优于才替换 → 平局保留更小的 f
            best_score = score
            best_f = f
    return best_f


def kelly_confidence(n_samples: int, min_samples: int) -> float:
    """confidence = min(1, n/(2×min_samples))。样本刚达标时折扣只有一半。"""
    if min_samples < 1:
        raise ValueError("min_samples 至少为 1")
    if n_samples <= 0:
        return 0.0
    return min(1.0, n_samples / (2.0 * min_samples))


def kelly_f_used(
    f_raw: float,
    n_samples: int,
    *,
    kelly_fraction: float,
    max_strategy_pct: float,
    min_samples: int,
) -> float:
    """f_used = min(max_strategy_pct, f_raw × kelly_fraction × confidence)。"""
    conf = kelly_confidence(n_samples, min_samples)
    return min(max_strategy_pct, f_raw * kelly_fraction * conf)


def kelly_budget(
    ref_equity: Decimal,
    n_samples: int,
    f_used: float,
    *,
    min_samples: int,
    warmup_pct: float,
    probe_pct: float = 0.0,
    max_strategy_pct: float = 1.0,
) -> Decimal:
    """预算 = 参考权益 × f_used；n < min_samples 暖机预算 = 参考权益 × warmup_pct。

    暖机期不看 f_used（样本不足估计不可靠），固定小额预算让策略先产生样本。
    v0.5 probe_pct>0：过暖机后预算 = 参考权益 × min(max_strategy_pct, max(f_used, probe_pct))
    ——永久探针底仓，f_used=0 时仍恒有小额敞口（样本持续，凯利可自愈）。
    probe_pct=0 退回原语义（min(max_strategy_pct, f_used)，f_used 已被 kelly_f_used 帽住）。
    """
    if n_samples < min_samples:
        return q_cash(ref_equity * Decimal(str(warmup_pct)))
    effective = min(max_strategy_pct, max(f_used, probe_pct))
    return q_cash(ref_equity * Decimal(str(effective)))


__all__ = [
    "EXPOSURE_EPS",
    "KELLY_GRID_STEP",
    "empirical_kelly",
    "kelly_budget",
    "kelly_confidence",
    "kelly_f_used",
    "unit_r_sample",
]