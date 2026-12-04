"""体制检测与趋势信号（纯函数，不连库）。

文献 2504.20116（Compounding Beyond Volatility Drag）：LETF 在动量体制
（日收益 AR(1) φ>0）复利增强、均值回归体制（φ<0）震荡损耗。本模块用滚动
OLS（含截距）估 φ 做体制检测器，SMA 定趋势方向。

无前视口径：φ_t 只用 r_{t-window..t}（window 个收益对，全部 ≤t）；
SMA_t 含 t 日收盘；signal_t 在 t 日收盘算出，**t+1 日才生效**（回测层执行）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np


def rolling_ar1(log_returns: Sequence[float], window: int) -> tuple[float, ...]:
    """滚动 OLS（含截距）估 AR(1) 系数 φ：r_t = a + φ·r_{t-1} + ε。

    时点 t 的估计用收益对 (r_{t-window}, r_{t-window+1}) … (r_{t-1}, r_t)
    （window 个对，全部 ≤t，无前视）。**前 window 个输出为 NaN**（t<window）。
    窗内含 NaN → 该点 NaN（日收益序列首点天然 NaN，故管线里 φ 自 window+1 起有效）。
    滞后项方差为 0（常数序列）→ NaN（斜率不可估，体制判定按均值回归处理）。
    """
    if window < 2:
        raise ValueError("window 至少为 2（含截距 OLS 至少 2 个收益对）")
    r = np.asarray([float(v) for v in log_returns], dtype=float)
    n = r.size
    out = np.full(n, np.nan)
    for t in range(window, n):
        x = r[t - window : t]  # 滞后项 r_{t-window..t-1}
        y = r[t - window + 1 : t + 1]  # 当期 r_{t-window+1..t}
        if np.isnan(x).any() or np.isnan(y).any():
            continue
        dx = x - x.mean()
        denom = float(dx @ dx)
        # 相对退化判定：浮点均值残差会让常数序列留下 ~1e-35 的伪方差，
        # 用 denom ≤ 1e-12×Σx² 判常数（真实收益窗的方差/均方比远大于此）。
        if denom == 0.0 or denom <= 1e-12 * float(x @ x):
            continue
        out[t] = float(dx @ (y - y.mean()) / denom)
    return tuple(float(v) for v in out)


def sma_series(closes: Sequence[float], window: int) -> tuple[float, ...]:
    """简单移动平均（含当前收盘）。前 window-1 个为 NaN。"""
    if window < 1:
        raise ValueError("window 至少为 1")
    c = np.asarray([float(v) for v in closes], dtype=float)
    n = c.size
    out = np.full(n, np.nan)
    if n >= window:
        cum = np.cumsum(np.insert(c, 0, 0.0))
        out[window - 1 :] = (cum[window:] - cum[:-window]) / window
    return tuple(float(v) for v in out)


def log_returns_from_closes(closes: Sequence[float]) -> tuple[float, ...]:
    """日对数收益 ln(c_t/c_{t-1})；首点 NaN（无前收盘）。"""
    c = [float(v) for v in closes]
    out: list[float] = [float("nan")]
    for prev, cur in zip(c, c[1:]):
        if prev <= 0 or cur <= 0:
            out.append(float("nan"))
        else:
            out.append(math.log(cur / prev))
    return tuple(out)


def regime_position(
    phi: float,
    close: float,
    sma: float,
    *,
    phi_thresh: float,
    leverage: float,
) -> float:
    """单点体制+趋势 → 目标仓位（t 日收盘判定，t+1 日生效）。

    - φ NaN 或 φ ≤ phi_thresh → 0（均值回归体制，空仓避损耗；边界相等归均值回归）。
    - SMA NaN（暖机不足）→ 0。
    - 动量体制：close > SMA → +leverage；**否则**（含相等，契约口径）→ −leverage。
    """
    if math.isnan(phi) or phi <= phi_thresh:
        return 0.0
    if math.isnan(sma) or math.isnan(close):
        return 0.0
    return leverage if close > sma else -leverage


@dataclass(frozen=True)
class RegimeSignal:
    """全序列信号。``signal[t]`` 是 t 日收盘算出的目标仓位，t+1 日生效。"""

    phi: tuple[float, ...]
    sma: tuple[float, ...]
    signal: tuple[float, ...]
    momentum_days: int  # φ>thresh 且有效（非 NaN）的天数（全序列）


def regime_signals(
    closes: Sequence[float],
    *,
    ar_window: int,
    phi_thresh: float,
    trend_sma: int,
    leverage: float,
    log_returns: Sequence[float] | None = None,
) -> RegimeSignal:
    """日收盘序列 → 逐日 φ / SMA / 目标仓位。纯函数，只用 ≤t 数据。"""
    c = [float(v) for v in closes]
    lr = list(log_returns) if log_returns is not None else list(log_returns_from_closes(c))
    if len(lr) != len(c):
        raise ValueError("log_returns 与 closes 必须等长")
    phi = rolling_ar1(lr, ar_window)
    sma = sma_series(c, trend_sma)
    signal = tuple(
        regime_position(phi[t], c[t], sma[t], phi_thresh=phi_thresh, leverage=leverage)
        for t in range(len(c))
    )
    momentum = sum(1 for v in phi if not math.isnan(v) and v > phi_thresh)
    return RegimeSignal(phi=phi, sma=sma, signal=signal, momentum_days=momentum)


def phi_forward_stats(
    phi: Sequence[float],
    closes: Sequence[float],
    horizon: int = 20,
) -> dict[str, float | int]:
    """体制检测有效性（文献 H1/H2）：φ>0 组 vs φ≤0 组的后续 horizon 日收益。

    前向收益 fwd_t = close[t+horizon]/close[t] − 1（只用 t 之后的价格做**评估**，
    不参与信号）。重叠窗口 → 样本自相关，Welch t 是朴素口径（显著性高估），
    报告需注明。分组按 φ 符号（NaN 剔除）；末 horizon 日无 fwd 剔除。
    """
    if horizon < 1:
        raise ValueError("horizon 至少为 1")
    p = [float(v) for v in phi]
    c = [float(v) for v in closes]
    if len(p) != len(c):
        raise ValueError("phi 与 closes 必须等长")
    pos: list[float] = []
    neg: list[float] = []
    for t in range(len(c) - horizon):
        if math.isnan(p[t]) or c[t] <= 0:
            continue
        fwd = c[t + horizon] / c[t] - 1.0
        (pos if p[t] > 0 else neg).append(fwd)
    out: dict[str, float | int] = {
        "n_pos": len(pos),
        "n_neg": len(neg),
        "mean_pos": float(np.mean(pos)) if pos else float("nan"),
        "mean_neg": float(np.mean(neg)) if neg else float("nan"),
        "median_pos": float(np.median(pos)) if pos else float("nan"),
        "median_neg": float(np.median(neg)) if neg else float("nan"),
        "welch_t": float("nan"),
    }
    if len(pos) >= 2 and len(neg) >= 2:
        v1 = float(np.var(pos, ddof=1))
        v2 = float(np.var(neg, ddof=1))
        se = math.sqrt(v1 / len(pos) + v2 / len(neg))
        if se > 0:
            out["welch_t"] = (float(np.mean(pos)) - float(np.mean(neg))) / se
    return out


__all__ = [
    "RegimeSignal",
    "log_returns_from_closes",
    "phi_forward_stats",
    "regime_position",
    "regime_signals",
    "rolling_ar1",
    "sma_series",
]
