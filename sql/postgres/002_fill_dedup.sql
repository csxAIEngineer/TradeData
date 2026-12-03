-- 成交幂等：同一订单、同一纳秒、同量同价只记一次。
-- 重试/重放的重复 FillEvent 不再产生重复成交和重复动账。
-- NULLS NOT DISTINCT 需要 PostgreSQL 15+；docker-compose 锁 16。
-- 已发布的 001 不改列；本文件只加索引。

CREATE UNIQUE INDEX IF NOT EXISTS fills_dedup_idx
    ON ledger.fills (order_id, exchange_ts_ns, qty, price)
    NULLS NOT DISTINCT;

INSERT INTO ledger.schema_migrations (version)
VALUES ('002_fill_dedup')
ON CONFLICT (version) DO NOTHING;
