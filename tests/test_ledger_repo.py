"""账本落盘幂等：重复订单/成交返回已有 id，不重复动账。不连 PostgreSQL。"""

from decimal import Decimal

from dataprice.contracts import FillEvent, OrderEvent
from dataprice.ledger.repo import LedgerRepository


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _Conn:
    """按调用顺序回放预设结果，记录每条 SQL。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return _Cursor(self.script.pop(0) if self.script else None)


def _order(client_order_id="o-1") -> OrderEvent:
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


def _fill(client_order_id="o-1") -> FillEvent:
    return FillEvent(
        client_order_id=client_order_id,
        symbol="BTC-USDT",
        side="buy",
        qty=Decimal("1"),
        price=Decimal("100"),
        fee=Decimal("0.05"),
        exchange_ts_ns=3,
        local_recv_ts_ns=4,
        position_qty=Decimal("1"),
        avg_cost=Decimal("100"),
        buying_power=Decimal("9900"),
    )


def test_record_order_inserts_with_on_conflict():
    conn = _Conn([{"account_id": 1, "currency": "CNY"}, {"order_id": 7}])
    assert LedgerRepository(conn).record_order(_order()) == 7
    insert_sql = conn.calls[1][0]
    assert "ON CONFLICT (client_order_id) DO NOTHING" in insert_sql


def test_duplicate_order_returns_existing_id():
    conn = _Conn(
        [{"account_id": 1, "currency": "CNY"}, None, {"order_id": 7}]
    )
    assert LedgerRepository(conn).record_order(_order()) == 7
    assert "SELECT order_id FROM ledger.orders WHERE client_order_id" in conn.calls[2][0]


def test_duplicate_fill_returns_existing_id_without_touching_cash():
    conn = _Conn(
        [
            {"order_id": 7, "account_id": 1},  # 查订单
            None,  # INSERT 冲突
            {"fill_id": 99},  # 回查已有成交
        ]
    )
    assert LedgerRepository(conn).record_fill(_fill()) == 99
    assert len(conn.calls) == 3
    assert not any("cash_balances" in sql for sql, _ in conn.calls)
    assert not any("cash_journal" in sql for sql, _ in conn.calls)
    assert not any("INSERT INTO ledger.positions" in sql for sql, _ in conn.calls)


def test_new_fill_still_updates_position_cash_and_journal():
    conn = _Conn(
        [
            {"order_id": 7, "account_id": 1},
            {"fill_id": 10},
            None,  # positions upsert
            {"available": Decimal("10000"), "currency": "CNY"},
            None,  # cash update
            None,  # journal
        ]
    )
    assert LedgerRepository(conn).record_fill(_fill()) == 10
    assert len(conn.calls) == 6
    assert "ON CONFLICT (order_id, exchange_ts_ns, qty, price) DO NOTHING" in conn.calls[1][0]
    assert any("cash_journal" in sql for sql, _ in conn.calls)
