"""半导体指数套利分析入口（活库）。CLI sox-index-arb 调用。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Sequence

from dataprice.config import Settings
from dataprice.market.repo import market_session
from dataprice.strategy.sox_index.arb import (
    ArbResult,
    backtest_basis_arb,
    backtest_ce_arb,
    backtest_rebalance_premium,
)
from dataprice.strategy.sox_index.basket import (
    CAP_WEIGHTS,
    basket_returns,
    compounding_effect,
    equal_weights,
)
from dataprice.strategy.sox_regime.regime import rolling_ar1
from dataprice.timeutil import UTC, ensure_aware

DEFAULT_SYMBOLS = list(CAP_WEIGHTS) + ["XSOXL-USDT", "XSMH-USDT"]


def _lag(phi: Sequence[float]) -> list[float]:
    return [float("nan")] + list(phi[:-1])


def run_index_arb(
    *,
    start: datetime,
    end: datetime,
    ar_window: int = 40,
    borrow_annual: float = 0.08,
    fee: float = 0.001,
    slip: float = 0.0002,
    settings: Settings | None = None,
) -> dict:
    """加载日线→对齐共同日历→篮子→关系统计→四结构回测。返回结果 dict。"""
    start = ensure_aware(start)
    end = ensure_aware(end)
    symbols = DEFAULT_SYMBOLS
    with market_session(settings) as repo:
        data = {}
        for s in symbols:
            f = repo.query_bars([s], "1d", start, end).sort_values("exchange_ts")
            data[s] = {r.exchange_ts.date(): float(r.close) for r in f.itertuples(index=False)}
    common = sorted(set.intersection(*[set(data[s]) for s in symbols]))
    if len(common) < 30:
        raise RuntimeError(f"共同交易日历仅 {len(common)} 天，不足 30 天，无法分析")

    def rets(s: str) -> list[float]:
        c = [data[s][d] for d in common]
        return [c[i] / c[i - 1] - 1 for i in range(1, len(c))]

    R = {s: rets(s) for s in symbols}
    core = list(CAP_WEIGHTS)
    bw = basket_returns(R, CAP_WEIGHTS)
    bw_eq = basket_returns(R, equal_weights(core))
    log_bw = [math.log(1 + x) for x in bw]
    phi = _lag(rolling_ar1(log_bw, ar_window))

    def corr(a, b):
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
        va = sum((x - ma) ** 2 for x in a)
        vb = sum((y - mb) ** 2 for y in b)
        return cov / math.sqrt(va * vb) if va > 0 and vb > 0 else float("nan")

    def beta_of(y, x):
        mx, my = sum(x) / len(x), sum(y) / len(y)
        cov = sum((a - mx) * (b - my) for a, b in zip(x, y))
        vx = sum((a - mx) ** 2 for a in x)
        return cov / vx if vx > 0 else float("nan")

    stats = {
        "days": len(common) - 1,
        "first": common[0],
        "last": common[-1],
        "corr_basket_smh": corr(bw, R["XSMH-USDT"]),
        "beta_soxxl_basket": beta_of(R["XSOXL-USDT"], bw),
        "beta_soxxl_smh": beta_of(R["XSOXL-USDT"], R["XSMH-USDT"]),
        "ce_basket_final": compounding_effect(R["XSOXL-USDT"], bw, 3.0)[-1],
        "ce_smh_final": compounding_effect(R["XSOXL-USDT"], R["XSMH-USDT"], 3.0)[-1],
    }
    kw = dict(borrow_annual=borrow_annual, fee=fee, slip=slip)
    results: list[ArbResult] = [
        backtest_ce_arb(R["XSOXL-USDT"], bw, mode="hold", name="CE持有(篮子)", **kw),
        backtest_ce_arb(R["XSOXL-USDT"], bw, mode="hold", phi=phi, phi_thresh=0.0, name=f"CE持有+φ{ar_window}择时", **kw),
        backtest_ce_arb(R["XSOXL-USDT"], R["XSMH-USDT"], mode="hold", phi=phi, phi_thresh=0.0, name=f"CE持有XSMH+φ{ar_window}", **kw),
        backtest_basis_arb(bw_eq, R["XSMH-USDT"], name="多等权篮子空XSMH", **kw),
        backtest_basis_arb(R["XSMH-USDT"], bw_eq, name="多XSMH空等权篮子", **kw),
        backtest_rebalance_premium(R, equal_weights(core), name="等权再平衡溢价", **kw),
    ]
    return {"stats": stats, "results": results}


def format_index_arb(out: dict) -> str:
    s = out["stats"]
    lines = [
        f"共同日历 {s['first']} → {s['last']}（{s['days']} 天）",
        f"篮子 vs XSMH corr={s['corr_basket_smh']:.4f} | XSOXL beta(篮子)={s['beta_soxxl_basket']:.3f}（理论3） | XSOXL beta(XSMH)={s['beta_soxxl_smh']:.3f}",
        f"累积CE 末值：vs 3×篮子 {s['ce_basket_final']*100:+.2f}% | vs 3×XSMH {s['ce_smh_final']*100:+.2f}%",
        "",
        "| 结构 | 总收益 | 年化 | Sharpe | 最大DD | 成本 | 借券 | 持仓天 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in out["results"]:
        lines.append(
            f"| {r.name} | {r.total_return*100:+.2f}% | {r.annualized*100:+.1f}% | {r.sharpe:.2f} | "
            f"{r.max_drawdown*100:.1f}% | {r.cost_total:.3f} | {r.borrow_total:.3f} | {r.active_days}/{r.days} |"
        )
    return "\n".join(lines)
