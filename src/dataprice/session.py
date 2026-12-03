"""L0 和 L3 之间的唯一桥梁。

preload 在开盘前把账本放进内存。
persist 在别的线程里把出站事件写入 PostgreSQL。
这两件事都不能放进 evaluate / apply_fill。

persist 失败把批次放回队首重试；同一批连续失败 ``PERSIST_MAX_ATTEMPTS`` 次
后移入 ``outbox.dead_letters`` 并记 ERROR，放行后续事件，避免毒事件永久堵死账本。
"""

from __future__ import annotations

import logging

from dataprice.config import Settings
from dataprice.contracts import FillEvent, OrderEvent
from dataprice.hotpath.outbox import Outbox
from dataprice.hotpath.state import TradingState
from dataprice.ledger.repo import LedgerRepository, TradingSnapshot, ledger_session

log = logging.getLogger(__name__)
PERSIST_MAX_ATTEMPTS = 3


def preload(state: TradingState, ledger: LedgerRepository, account_code: str) -> TradingSnapshot:
    snapshot = ledger.load_trading_snapshot(account_code)
    if not snapshot.loaded or snapshot.max_order_notional is None:
        state.halt()
        return snapshot
    state.load_snapshot(
        positions=list(snapshot.positions),
        halted=snapshot.halted,
        buying_power=snapshot.buying_power,
        max_order_notional=snapshot.max_order_notional,
        max_position_qty=snapshot.max_position_qty,
    )
    return snapshot


def persist(
    outbox: Outbox,
    settings: Settings | None = None,
    *,
    max_attempts: int = PERSIST_MAX_ATTEMPTS,
) -> int:
    events = outbox.take()
    if not events:
        return 0
    try:
        with ledger_session(settings) as ledger:
            for event in events:
                if isinstance(event, OrderEvent):
                    ledger.record_order(event)
                elif isinstance(event, FillEvent):
                    ledger.record_fill(event)
                else:
                    raise TypeError(f"无法落盘的事件: {type(event)!r}")
    except Exception as exc:
        key = id(events[0])
        attempts = outbox.persist_failures.get(key, 0) + 1
        if attempts >= max_attempts:
            outbox.persist_failures.pop(key, None)
            outbox.dead_letters.extend(events)
            log.error(
                "账本落盘连续 %s 次失败，%s 条事件移入死信，放行后续事件: %s",
                attempts,
                len(events),
                exc,
            )
            return 0
        outbox.persist_failures[key] = attempts
        outbox.prepend(events)
        raise
    outbox.persist_failures.clear()
    return len(events)
