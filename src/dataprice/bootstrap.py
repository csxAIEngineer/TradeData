"""创建库表和 ArcticDB library。"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path

import clickhouse_connect
import psycopg

from dataprice.config import Settings, get_settings, repo_root
from dataprice.factors.store import FactorStore
from dataprice.sqlutil import read_sql

log = logging.getLogger(__name__)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 与 001_ledger.sql / 001_market.sql 里的账本 DDL 一致，先幂等预建，
# 让第一次运行也有账本可查。已发布的 001 不改。
_PG_MIGRATIONS_DDL = """
CREATE SCHEMA IF NOT EXISTS ledger;
CREATE TABLE IF NOT EXISTS ledger.schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
_CH_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS {database}.schema_migrations
(
    version     String,
    applied_at  DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(applied_at)
ORDER BY version
"""


def bootstrap(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    wait_postgres(settings)
    apply_postgres(settings)
    wait_clickhouse(settings)
    apply_clickhouse(settings)
    store = FactorStore(settings)
    libraries = store.ensure_libraries()
    log.info("ArcticDB 已就绪: %s (%s)", ", ".join(libraries), settings.arctic_connection_string())


def apply_postgres(settings: Settings) -> None:
    """按文件名顺序应用迁移。先查 ledger.schema_migrations，已应用的整文件跳过。

    账本表本身在 001 里建；这里先幂等预建，保证第一次也有账本可查。
    """
    paths = sorted(
        path for path in (repo_root() / "sql" / "postgres").glob("*.sql") if path.is_file()
    )
    if not paths:
        raise FileNotFoundError("sql/postgres 下没有迁移文件")
    with psycopg.connect(
        host=settings.postgres_host,
        port=settings.postgres_port,
        user=settings.postgres_user,
        password=settings.postgres_password,
        dbname=settings.postgres_db,
        connect_timeout=5,
    ) as conn:
        conn.execute(_PG_MIGRATIONS_DDL)
        for path in paths:
            version = path.stem
            found = conn.execute(
                "SELECT 1 FROM ledger.schema_migrations WHERE version = %s", (version,)
            ).fetchone()
            if found is not None:
                log.info("PostgreSQL 迁移已应用，跳过: %s", version)
                continue
            for statement in read_sql(path):
                try:
                    conn.execute(statement)
                except Exception:
                    log.error("PostgreSQL 语句失败 (%s): %s", version, statement[:240])
                    raise
            conn.execute(
                "INSERT INTO ledger.schema_migrations (version) VALUES (%s) "
                "ON CONFLICT (version) DO NOTHING",
                (version,),
            )
            log.info("PostgreSQL 迁移已应用: %s", version)


def apply_clickhouse(settings: Settings) -> None:
    database = _ident(settings.clickhouse_db)
    admin = _clickhouse(settings, database="default")
    try:
        admin.command(f"CREATE DATABASE IF NOT EXISTS {database}")
    finally:
        admin.close()
    # HTTP 连接不保留 USE，建表语句写全限定名，后续查询走目标库。
    client = _clickhouse(settings, database=database)
    try:
        client.command(_CH_MIGRATIONS_DDL.format(database=database))
        paths = clickhouse_sql_files()
        if not paths:
            raise FileNotFoundError("sql/clickhouse 下没有迁移文件")
        for path in paths:
            _apply_clickhouse_file(client, path, database)
    finally:
        client.close()
    log.info("ClickHouse 行情库已应用")


def clickhouse_sql_files() -> list[Path]:
    """按文件名顺序返回 ClickHouse 迁移。001 仍是 CREATE IF NOT EXISTS。"""
    sql_dir = repo_root() / "sql" / "clickhouse"
    return sorted(path for path in sql_dir.glob("*.sql") if path.is_file())


def _apply_clickhouse_file(client, path: Path, database: str) -> None:
    """先查账本，已应用整文件跳过。未来的 ALTER 迁移不会被重复执行。"""
    version = path.stem
    found = client.query(
        "SELECT count() FROM schema_migrations WHERE version = {version:String}",
        parameters={"version": version},
    ).result_rows[0][0]
    if found:
        log.info("ClickHouse 迁移已应用，跳过: %s", version)
        return
    statements = read_sql(path)
    for statement in statements:
        qualified = re.sub(r"\bmarket\.", f"{database}.", statement)
        try:
            client.command(qualified)
        except Exception:
            log.error("ClickHouse 语句失败 (%s): %s", version, qualified[:240])
            raise
    client.command(
        "INSERT INTO schema_migrations (version) VALUES ({version:String})",
        parameters={"version": version},
    )
    log.info("ClickHouse 迁移已应用: %s", version)


def wait_postgres(settings: Settings, timeout_s: float = 60) -> None:
    _wait("PostgreSQL", timeout_s, lambda: _ping_postgres(settings))


def wait_clickhouse(settings: Settings, timeout_s: float = 60) -> None:
    _wait("ClickHouse", timeout_s, lambda: _ping_clickhouse(settings))


def _ping_postgres(settings: Settings) -> None:
    with psycopg.connect(
        host=settings.postgres_host,
        port=settings.postgres_port,
        user=settings.postgres_user,
        password=settings.postgres_password,
        dbname=settings.postgres_db,
        connect_timeout=3,
    ) as conn:
        conn.execute("SELECT 1")


def _ping_clickhouse(settings: Settings) -> None:
    client = _clickhouse(settings)
    try:
        client.command("SELECT 1")
    finally:
        client.close()


def _ident(name: str) -> str:
    if _IDENT.fullmatch(name) is None:
        raise ValueError(f"非法数据库名: {name}")
    return name


def _clickhouse(settings: Settings, database: str | None = None):
    return clickhouse_connect.get_client(
        host=settings.clickhouse_host,
        port=settings.clickhouse_http_port,
        username=settings.clickhouse_user,
        password=settings.clickhouse_password,
        database=database or settings.clickhouse_db,
    )


def _wait(name: str, timeout_s: float, probe) -> None:
    deadline = time.monotonic() + timeout_s
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            probe()
            log.info("%s 已连接", name)
            return
        except Exception as exc:
            last = exc
            time.sleep(1)
    raise TimeoutError(f"{name} 在 {timeout_s:.0f}s 内没有就绪: {last}") from last
