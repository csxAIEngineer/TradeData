-- 合约辅助数据：标记价 K 线和资金费率。给强平建模和资金费记账用。
-- 不改 001–004 的列。futures  symbols 带 -PERP 后缀，与现货区分。

CREATE TABLE IF NOT EXISTS market.mark_bars
(
    symbol          LowCardinality(String),
    exchange_ts     DateTime64(9, 'UTC'),
    ingest_ts       DateTime64(9, 'UTC'),
    open            Float64,
    high            Float64,
    low             Float64,
    close           Float64
)
ENGINE = ReplacingMergeTree(ingest_ts)
PARTITION BY toYYYYMM(toTimeZone(exchange_ts, 'Asia/Shanghai'))
ORDER BY (symbol, exchange_ts);

CREATE TABLE IF NOT EXISTS market.funding_rates
(
    symbol          LowCardinality(String),
    exchange_ts     DateTime64(9, 'UTC'),
    ingest_ts       DateTime64(9, 'UTC'),
    funding_rate    Float64
)
ENGINE = ReplacingMergeTree(ingest_ts)
PARTITION BY toYYYYMM(toTimeZone(exchange_ts, 'Asia/Shanghai'))
ORDER BY (symbol, exchange_ts);
