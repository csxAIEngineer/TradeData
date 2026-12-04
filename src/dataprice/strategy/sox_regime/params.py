"""sox_regime v0.1 锁死参数（契约 doc/sox_regime_v0.md）。

滚动 AR(1) 体制择时趋势跟随：φ>phi_thresh → 动量体制（趋势方向多空），
否则均值回归体制（空仓避 LETF 损耗）。日频再平衡，信号 t 日收盘、t+1 日生效。

扫描对象：ar_window{20,60,120} × phi_thresh{0,0.1,0.2} × trend_sma{20,50} × lev{1,2,3}。
改规则 = 新版本号 + 新金样。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

SOX_REGIME_VERSION = "v0.1"


@dataclass(frozen=True)
class SoxRegimeParams:
    """全部数字。``evaluated_params`` 返回 v0.1 默认（契约锁死）。"""

    ar_window: int = 60  # 滚动 AR(1) 窗（日）；φ_t 用 window 个收益对（window+1 个收益）
    phi_thresh: float = 0.0  # φ>thresh → 动量；否则均值回归（空仓）
    trend_sma: int = 20  # 日收盘 vs SMA_trend：上方 up，否则 down（契约「否则」含相等）
    leverage: float = 1.0  # 目标仓位 ±lev（自有杠杆，直接多空 SOXL perp）
    fee_taker: float = 0.0005  # 换手 taker 费（每边）
    slippage_bps: float = 2.0  # 换手不利滑点（每边，基点）
    equity: Decimal = Decimal("1000")
    version: str = SOX_REGIME_VERSION

    def __post_init__(self) -> None:
        if self.ar_window < 2:
            raise ValueError("ar_window 至少为 2（含截距 OLS 至少 2 个收益对）")
        if self.trend_sma < 1:
            raise ValueError("trend_sma 至少为 1")
        if not math.isfinite(self.phi_thresh) or not -1.0 < self.phi_thresh < 1.0:
            raise ValueError("phi_thresh 必须在 (-1, 1) 内")
        if self.leverage <= 0:
            raise ValueError("leverage 必须为正")
        if self.fee_taker < 0 or self.slippage_bps < 0:
            raise ValueError("费用和滑点不能为负")
        if self.equity <= 0:
            raise ValueError("equity 必须为正")
        if self.version != SOX_REGIME_VERSION:
            raise ValueError(f"版本只能是 {SOX_REGIME_VERSION}")


def evaluated_params(**overrides: Any) -> SoxRegimeParams:
    """锁死的 v0.1 默认：ar_window=60 / phi_thresh=0 / trend_sma=20 / lev=1 /
    fee_taker=0.0005 / slippage_bps=2 / equity=1000。"""
    return SoxRegimeParams(**overrides)


__all__ = ["SOX_REGIME_VERSION", "SoxRegimeParams", "evaluated_params"]
