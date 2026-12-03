"""persist 毒事件死信：连续失败 N 次后放弃该批，放行后续事件。不连 PostgreSQL。"""

from contextlib import contextmanager
from decimal import Decimal

import pytest

import dataprice.session as session
from dataprice.contracts import OrderEvent
from dataprice.hotpath.outbox import Outbox


def _order(client_order_id: str) -> OrderEvent:
    return OrderEvent(
        client_order_id=client_order_id,
        account_code="acc",
        strategy_code=None,
        symbol="BTC-USDT",
        side="buy",
        qty=Decimal("1"),
        price=Decimal("100"),
        order_type="limit",
        status="new",
        exchange_ts_ns=1,
        local_recv_ts_ns=2,
    )


class _Ledger:
    def __init__(self, fail: bool):
        self.fail = fail
        self.recorded = []

    def record_order(self, event):
        if self.fail:
            raise RuntimeError("毒事件")
        self.recorded.append(event.client_order_id)

    def record_fill(self, event):
        raise AssertionError("不应出现成交")


def _patch(monkeypatch, ledger):
    @contextmanager
    def fake_session(settings=None):
        yield ledger

    monkeypatch.setattr(session, "ledger_session", fake_session)


def test_poison_batch_moves_to_dead_letters_after_three_attempts(monkeypatch):
    outbox = Outbox()
    poison = _order("poison")
    outbox.add(poison)
    _patch(monkeypatch, _Ledger(fail=True))

    for _ in range(2):
        with pytest.raises(RuntimeError, match="毒事件"):
            session.persist(outbox)
        assert len(outbox) == 1  # 批次放回队首

    assert session.persist(outbox) == 0
    assert outbox.dead_letters == [poison]
    assert len(outbox) == 0
    assert outbox.persist_failures == {}


def test_events_after_dead_letter_still_flow(monkeypatch):
    outbox = Outbox()
    outbox.add(_order("poison"))
    _patch(monkeypatch, _Ledger(fail=True))
    for _ in range(2):
        with pytest.raises(RuntimeError):
            session.persist(outbox)
    session.persist(outbox)  # 死信

    good = _Ledger(fail=False)
    _patch(monkeypatch, good)
    outbox.add(_order("good"))
    assert session.persist(outbox) == 1
    assert good.recorded == ["good"]


def test_success_clears_failure_counts(monkeypatch):
    outbox = Outbox()
    outbox.add(_order("x"))
    _patch(monkeypatch, _Ledger(fail=True))
    with pytest.raises(RuntimeError):
        session.persist(outbox)
    assert outbox.persist_failures

    _patch(monkeypatch, _Ledger(fail=False))
    assert session.persist(outbox) == 1
    assert outbox.persist_failures == {}


def test_empty_outbox_is_a_noop(monkeypatch):
    outbox = Outbox()
    _patch(monkeypatch, _Ledger(fail=True))
    assert session.persist(outbox) == 0
