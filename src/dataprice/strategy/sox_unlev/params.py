"""sox_unlev v0.1 参数（契约 doc/sox_unlev_v0.md）。

无杠杆多头日频择时：持有 SMH/SOXL 或合成篮子，靠体制/趋势/波动率目标降回撤。
**全部无杠杆、多头、空仓部分现金 0 收益、无借券（无空头）**。信号 t 日收盘判定、
t+1 日生效（无前视）。换手成本 |Δpos|×(taker+滑点)。

变体：V0 买入持有 / V1 φ 体制择时 / V2 SMA 趋势 / V3 波动率目标(≤1) / V4 双动量。

扫描对象（防过拟合邻域，agent-robust 用）：
ar_window{20,30,40,50,60} × phi_thresh{−0.1,0,0.1} × sma_n{20,50,100,200}
× target_vol{0.15,0.25,0.35}。改规则 = 新版本号 + 新金样。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

SOX_UNLEV_VERSION = "v0.1"

# 五个变体（契约锁死）。run_unlev 校验 variant ∈ VARIANTS。
VARIANTS = ("v0", "v1", "v2", "v3", "v4")


@dataclass(frozen=True)
class SoxUnlevParams:
    """全部数字。``evaluated_params`` 返回 v0.1 默认（契约锁死）。

    年化口径 ``days_per_year`` 可配（默认 365，与 sox_martin.evaluate 一致）：
    realized_vol 按 √days_per_year 年化，指标按该口径年化。真实 ETF 绝对阈值
    裁决可用 252（agent-base 交接）；DD/Ulcer/波动比值等相对判据与口径无关。
    """

    ar_window: int = 40  # 滚动 AR(1) 窗（日）；φ_t 用 window 个收益对（V1/V4）
    phi_thresh: float = 0.0  # φ>thresh → 动量体制持有；否则空仓（边界相等归空仓）
    sma_n: int = 50  # 趋势 SMA（日）：close>SMA_n 持有，否则空仓（V2/V4，含相等归空仓）
    target_vol: float = 0.25  # 波动率目标（年化，按 days_per_year 口径）；pos=min(1, target/realized_vol)（V3）
    vol_window: int = 20  # realized_vol 窗（日）：最近 n 个简单收益 std(ddof=1)×√days_per_year（V3）
    days_per_year: float = 365.0  # 年化口径（可配）：默认 365（与 evaluate 一致）；真实 ETF 绝对阈值裁决可用 252
    fee_taker: float = 0.0005  # 换手 taker 费（每边）
    slippage_bps: float = 2.0  # 换手不利滑点（每边，基点）
    equity: Decimal = Decimal("1000")
    version: str = SOX_UNLEV_VERSION

    def __post_init__(self) -> None:
        if self.ar_window < 2:
            raise ValueError("ar_window 至少为 2（含截距 OLS 至少 2 个收益对）")
        if self.sma_n < 1:
            raise ValueError("sma_n 至少为 1")
        if self.vol_window < 2:
            raise ValueError("vol_window 至少为 2（样本 std ddof=1 至少 2 点）")
        if not math.isfinite(self.phi_thresh) or not -1.0 < self.phi_thresh < 1.0:
            raise ValueError("phi_thresh 必须在 (-1, 1) 内")
        if not math.isfinite(self.target_vol) or self.target_vol <= 0:
            raise ValueError("target_vol 必须为正且有限")
        if not math.isfinite(self.days_per_year) or self.days_per_year <= 0:
            raise ValueError("days_per_year 必须为正且有限")
        if self.fee_taker < 0 or self.slippage_bps < 0:
            raise ValueError("费用和滑点不能为负")
        if self.equity <= 0:
            raise ValueError("equity 必须为正")
        if self.version != SOX_UNLEV_VERSION:
            raise ValueError(f"版本只能是 {SOX_UNLEV_VERSION}")


def evaluated_params(**overrides: Any) -> SoxUnlevParams:
    """锁死的 v0.1 默认：ar_window=40 / phi_thresh=0 / sma_n=50 / target_vol=0.25 /
    vol_window=20 / fee_taker=0.0005 / slippage_bps=2 / equity=1000。"""
    return SoxUnlevParams(**overrides)


__all__ = ["SOX_UNLEV_VERSION", "VARIANTS", "SoxUnlevParams", "evaluated_params"]
