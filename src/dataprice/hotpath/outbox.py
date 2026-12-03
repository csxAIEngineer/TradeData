"""下单线程上的出站队列。只存事件，不连数据库。"""

from __future__ import annotations

from dataprice.buffer import DEFAULT_EVENT_WATERMARK, BatchBuffer
from dataprice.contracts import FillEvent, OrderEvent


class Outbox(BatchBuffer[OrderEvent | FillEvent]):
    def __init__(self, high_watermark: int = DEFAULT_EVENT_WATERMARK) -> None:
        super().__init__(high_watermark)
        # 落盘连续失败被放弃的事件。只存内存，供排查；不连数据库。
        self.dead_letters: list[OrderEvent | FillEvent] = []
        # persist 的批次失败计数，键是批次首事件的 id()。由 session.persist 维护。
        self.persist_failures: dict[int, int] = {}
