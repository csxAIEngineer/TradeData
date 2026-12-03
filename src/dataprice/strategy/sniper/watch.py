"""一击必杀策略监听：持续补最新 K 线，评估三层漏斗状态，对齐时告警。

每轮对每个标的：
1. Binance REST 拉最近已完成 60m K 线写入 ``market.bars``（幂等，补 vision 未发布的时段）；
2. 走与 ``sniper-backtest`` 完全相同的 stored view 路径，参数锁死 v0.1；
3. 评估当前会话的宏观门、日线偏向、最近一根已完成 4H 的回踩，以及顺序单仓持仓；
4. 状态写 JSON + 日志；出现新的"三层对齐"可行动信号时 WARNING。

这是监听，不是下单：不发订单，不改策略参数。持仓状态来自顺序单仓回测的
``end`` 收尾笔——数据结束时还敞着的仓。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence

from dataprice.config import Settings
from dataprice.feed.binance_rest import fetch_completed_klines
from dataprice.feed.binance_history import insert_bars
from dataprice.market.repo import market_session
from dataprice.strategy.sniper.backtest import _gate_map, load_stored_sniper_view
from dataprice.strategy.sniper.bias import bias_for_session, daily_bias
from dataprice.strategy.sniper.entry import find_retest
from dataprice.strategy.sniper.params import evaluated_params
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

DEFAULT_SYMBOLS = ("SOXLBUSDT", "SOXSBUSDT")
DEFAULT_INTERVAL_S = 300
DEFAULT_MONTHS = 3


@dataclass(frozen=True)
class WatchState:
    symbol: str
    as_of: str
    last_bar_ts: str
    bars_4h: int
    last_close: float
    gate: int | None
    gate_score: float | None
    bias: str | None
    holding: dict | None
    retest: dict | None
    actionable: bool


def evaluate_watch(
    symbol: str,
    *,
    months: int = DEFAULT_MONTHS,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> WatchState:
    """读 stored view，评估最近一根已完成 4H 的策略状态。不写库。"""
    now = ensure_aware(now or datetime.now(UTC))
    start = now - timedelta(days=months * 30)
    view = load_stored_sniper_view(symbol=symbol, start=start, end=now, settings=settings)
    params = evaluated_params()
    bars = view.bars_4h
    calendar = _gate_map(bars, view.macro, view.gates, params)
    biases = daily_bias(view.daily, params)
    last = bars[-1]
    session = last.open_ts.astimezone(UTC).date()
    gate_row = calendar.get(session)
    bias_row = bias_for_session(biases, session)

    holding: dict | None = None
    trades = view.result.trades
    if trades and trades[-1].reason == "end":
        trade = trades[-1]
        holding = {
            "side": trade.side,
            "entry": str(trade.entry),
            "stop": str(trade.stop),
            "target": str(trade.target),
            "entry_ts": trade.entry_ts.isoformat(),
        }

    retest = find_retest(bars, len(bars) - 1)
    retest_doc: dict | None = None
    aligned = False
    if retest is not None:
        retest_doc = {
            "side": retest.side,
            "kind": retest.kind,
            "zone_low": retest.zone_low,
            "zone_high": retest.zone_high,
        }
        aligned = (
            holding is None
            and gate_row is not None
            and gate_row.gate == 1
            and bias_row is not None
            and (
                (retest.side == "buy" and bias_row.bias == "long")
                or (retest.side == "sell" and bias_row.bias == "short")
            )
        )

    return WatchState(
        symbol=symbol,
        as_of=now.isoformat(),
        last_bar_ts=last.open_ts.isoformat(),
        bars_4h=len(bars),
        last_close=last.close,
        gate=None if gate_row is None else gate_row.gate,
        gate_score=None if gate_row is None else gate_row.score,
        bias=None if bias_row is None else bias_row.bias,
        holding=holding,
        retest=retest_doc,
        actionable=aligned,
    )


def run_watch(
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    *,
    interval_s: int = DEFAULT_INTERVAL_S,
    months: int = DEFAULT_MONTHS,
    output_dir: Path = Path("var/sniper-watch"),
    settings: Settings | None = None,
    refresh_limit: int = 200,
) -> None:
    """常驻循环。Ctrl-C / SIGTERM 退出。每轮刷新 K 线 → 评估 → 落盘 → 告警。"""
    if interval_s < 30:
        raise ValueError("interval 至少 30 秒")
    if months < 1:
        raise ValueError("months 必须 >= 1")
    if not symbols:
        raise ValueError("至少要一个标的")
    output_dir.mkdir(parents=True, exist_ok=True)
    alerted: dict[str, str] = {}
    log.info("开始 sniper 监听: %s，每 %ss 一轮，窗口 %s 个月", ", ".join(symbols), interval_s, months)
    while True:
        for symbol in symbols:
            try:
                bars = fetch_completed_klines(symbol, interval="1h", limit=refresh_limit)
                if bars:
                    with market_session(settings) as repo:
                        insert_bars(repo, bars)
                state = evaluate_watch(symbol, months=months, settings=settings)
            except Exception as exc:
                log.warning("[watch] %s 本轮失败: %s", symbol, exc)
                continue
            path = output_dir / f"{symbol}.json"
            path.write_text(
                json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8"
            )
            log.info(
                "[watch] %s 门=%s 偏向=%s 持仓=%s 回踩=%s 可行动=%s",
                symbol,
                state.gate,
                state.bias,
                (state.holding or {}).get("side", "无"),
                (state.retest or {}).get("side", "无"),
                state.actionable,
            )
            if state.actionable and alerted.get(symbol) != state.last_bar_ts:
                alerted[symbol] = state.last_bar_ts
                log.warning(
                    "[watch] %s 新可行动信号: %s 回踩 %s @ %s（门开、偏向匹配、空仓）",
                    symbol,
                    state.retest["side"],
                    state.retest["kind"],
                    state.last_bar_ts,
                )
        time.sleep(interval_s)
