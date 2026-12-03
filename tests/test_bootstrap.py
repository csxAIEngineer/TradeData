"""迁移先查账本再执行：已应用跳过，未应用执行并记账。不连 ClickHouse。"""

import pytest

from dataprice.bootstrap import _apply_clickhouse_file, _ident, clickhouse_sql_files


class _Result:
    def __init__(self, rows):
        self.result_rows = rows


class _Client:
    def __init__(self, applied=()):
        self.applied = set(applied)
        self.commands = []

    def query(self, sql, parameters=None):
        version = parameters["version"]
        return _Result([(1 if version in self.applied else 0,)])

    def command(self, sql, parameters=None):
        self.commands.append(sql)
        if sql.startswith("INSERT INTO schema_migrations"):
            self.applied.add(parameters["version"])


def test_applied_migration_is_skipped_entirely():
    client = _Client(applied={"001_market"})
    _apply_clickhouse_file(client, clickhouse_sql_files()[0], "market")
    assert client.commands == []


def test_unapplied_migration_runs_then_records_and_second_call_skips():
    client = _Client()
    path = clickhouse_sql_files()[0]
    _apply_clickhouse_file(client, path, "market")
    assert any("CREATE TABLE IF NOT EXISTS market.bars" in sql for sql in client.commands)
    assert client.commands[-1].startswith("INSERT INTO schema_migrations")
    before = len(client.commands)
    _apply_clickhouse_file(client, path, "market")
    assert len(client.commands) == before


def test_custom_database_rewrites_qualified_names():
    client = _Client()
    _apply_clickhouse_file(client, clickhouse_sql_files()[0], "quant2")
    creates = [sql for sql in client.commands if sql.startswith("CREATE TABLE")]
    assert creates
    assert all("quant2." in sql and "market." not in sql for sql in creates)


def test_ident_rejects_injection():
    with pytest.raises(ValueError, match="非法数据库名"):
        _ident("bad; DROP TABLE")
    assert _ident("quant_2") == "quant_2"
