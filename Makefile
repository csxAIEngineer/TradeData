.DEFAULT_GOAL := help

.PHONY: help install up down bootstrap smoke feed backfill flow-backfill binance-backfill bn-backfill soxl-backfill backtest sniper-backtest sniper-chart sniper-web sniper-watch sox-channel macro-backfill test health

help:
	@printf '%s\n' \
		'make install    安装 Python 依赖' \
		'make up         启动 ClickHouse 和 PostgreSQL' \
		'make bootstrap  建表并创建 ArcticDB library' \
		'make health     检查三个存储' \
		'make smoke      对三个存储做一次读写验收' \
		'make feed       订阅 OKX books5，把买卖一价写入 ClickHouse' \
		'make backfill   从 OKX 拉 BTC-USDT 30m/60m 历史 K 线写入 ClickHouse' \
		'make flow-backfill  从 Binance USD-M 拉 30m 主动买卖量写入 ClickHouse' \
		'make binance-backfill  从 Binance 现货拉 BTCUSDT 5m，并合成 10m' \
		'make bn-backfill  提示任意 Binance 现货标的回补命令（如 SOXLBUSDT）' \
		'make soxl-backfill  拉 SOXLBUSDT/SOXSBUSDT 代币化 ETF 的 5m/30m/60m' \
		'make backtest   用已入库 K 线跑 TPO+VWAP 回测' \
		'make sniper-backtest  用 60m 和宏观门跑一击必杀' \
		'make sniper-chart  提示如何把顺序单仓画成 HTML。文件写到仓库外' \
		'make sniper-web    本机图表页面，默认 http://127.0.0.1:8765/' \
		'make sniper-watch  常驻监听 SOXLBUSDT/SOXSBUSDT 的 sniper 策略状态' \
		'make sox-channel  SOX 通道震荡 v0.1 回测，默认 2026-10-01 起' \
		'make macro-backfill  提示宏观回补命令。日频用 CSV 或 --fetch' \
		'make test       运行不依赖数据库的单元测试' \
		'make down       停止容器，保留数据卷'

install:
	uv sync

up:
	docker compose up -d --wait

down:
	docker compose down

bootstrap:
	uv run dataprice bootstrap

health:
	uv run dataprice health

smoke:
	uv run dataprice smoke

feed:
	uv run dataprice feed

backfill:
	uv run dataprice backfill

flow-backfill:
	uv run dataprice flow-backfill

binance-backfill:
	uv run dataprice binance-backfill --symbol BTCUSDT --months 36 --freq 5m

bn-backfill:
	@printf '%s\n' \
		'任意 Binance 现货标的（vision 有文件的）：' \
		'  uv run dataprice bn-backfill --symbol SOXLBUSDT --months 6 --freq 30m --freq 60m'

soxl-backfill:
	uv run dataprice bn-backfill --symbol SOXLBUSDT --months 6 --freq 5m --freq 30m --freq 60m
	uv run dataprice bn-backfill --symbol SOXSBUSDT --months 6 --freq 5m --freq 30m --freq 60m

backtest:
	uv run dataprice backtest

sniper-backtest:
	uv run dataprice sniper-backtest

sniper-chart:
	@printf '%s\n' \
		'图表写到仓库外，避免把 HTML 提交进来：' \
		'  uv run dataprice sniper-chart --symbol BTC-USDT --months 24 --limit 400 --output /tmp/btc.sniper.html'

sniper-web:
	uv run dataprice sniper-web --host 127.0.0.1 --port 8765 --output-dir var/sniper-web

sniper-watch:
	uv run dataprice sniper-watch --symbols SOXLBUSDT,SOXSBUSDT --interval 300 --months 3 --output-dir var/sniper-watch

sox-channel:
	uv run dataprice sox-channel-backtest --start 2026-10-01

macro-backfill:
	@printf '%s\n' \
		'宏观日频不在这个目标里直接拉。任选一条：' \
		'  uv run dataprice macro-backfill --csv macro.csv' \
		'  uv run dataprice macro-backfill --fetch'

test:
	uv run pytest
