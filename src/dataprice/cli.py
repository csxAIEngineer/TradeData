"""dataprice 命令行。"""

from __future__ import annotations

import argparse
import logging


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="dataprice", description="量化数据平面")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("bootstrap", help="创建 PostgreSQL / ClickHouse 表和 ArcticDB library")
    sub.add_parser("health", help="检查三个存储是否可连接")
    sub.add_parser("smoke", help="对三个存储做一次读写验收")
    sub.add_parser("feed", help="订阅 OKX books5，把买卖一价写入 ClickHouse")
    backfill = sub.add_parser("backfill", help="从 OKX 拉历史 K 线写入 ClickHouse market.bars")
    backfill.add_argument("--symbol", default="BTC-USDT")
    backfill.add_argument("--months", type=int, default=24, help="大约 30 天算一个月，默认 24")
    backfill.add_argument(
        "--freq",
        action="append",
        default=None,
        help="30m 或 60m（1h 会写成 60m）。可重复，默认两个都拉",
    )
    flow = sub.add_parser(
        "flow-backfill",
        help="从 Binance USD-M 拉 30m 主动买卖量写入 ClickHouse market.taker_flow",
    )
    flow.add_argument("--symbol", default="BTC-USDT")
    flow.add_argument("--months", type=int, default=24, help="大约 30 天算一个月，默认 24")
    spot = sub.add_parser(
        "binance-backfill",
        help="从 data.binance.vision 拉现货 BTCUSDT 5m，并合成 UTC 对齐的 10m",
    )
    spot.add_argument("--symbol", default="BTCUSDT")
    spot.add_argument("--months", type=int, default=36, help="大约 30 天算一个月，默认 36")
    spot.add_argument("--freq", default="5m", help="只支持 5m。10m 由完整的两根 5m 合成后一起写入")
    bn = sub.add_parser(
        "bn-backfill",
        help="从 data.binance.vision 拉任意 Binance 现货标的（如 SOXLBUSDT/SOXSBUSDT）写入 market.bars",
        description=(
            "从 data.binance.vision 拉任意 Binance 现货标的写入 market.bars。"
            "支持 5m、30m、60m（1h）；选 5m 时同时写入能配齐的 10m。"
            "新标的上市前的月份没有文件，自动跳过。BTCUSDT 请用 binance-backfill。"
        ),
    )
    bn.add_argument("--symbol", required=True, help="Binance 现货标的，如 SOXLBUSDT、SOXSBUSDT")
    bn.add_argument("--months", type=int, default=6, help="大约 30 天算一个月，默认 6")
    bn.add_argument(
        "--freq",
        action="append",
        default=None,
        help="5m、30m 或 60m（1h 会写成 60m）。可重复，默认 30m 和 60m",
    )
    perp = sub.add_parser(
        "perp-backfill",
        help="从 Binance USD-M 合约拉 5m 写入 market.bars（标的加 -PERP），并合成 UTC 对齐的 10m",
        description=(
            "从 fapi.binance.com 按 startTime/endTime 分页拉合约 5m（只收已完成根），"
            "合成 10m（两根 UTC 对齐的 5m，缺一半不生成），两档都写 market.bars。"
            "标的加 -PERP 后缀（SOXLUSDT → SOXLUSDT-PERP）。幂等，不读 API key。"
        ),
    )
    perp.add_argument("--symbol", required=True, help="Binance 合约标的，如 SOXLUSDT、SOXSUSDT")
    perp.add_argument("--start", required=True, help="UTC 起始，包含该时刻。YYYY-MM-DD 或 ISO 时间")
    perp.add_argument("--end", help="UTC 结束，不包含该时刻。默认现在")
    perp.add_argument("--interval", default="5m", help="只支持 5m。10m 由完整的两根 5m 合成后一起写入")
    backtest = sub.add_parser(
        "backtest",
        help="用 market.bars 跑 TPO 价值区加当日 VWAP 收回",
        description="用 market.bars 跑 TPO 价值区加当日 VWAP 收回。参数锁在 tpo_vwap.evaluated_params()。",
    )
    backtest.add_argument("--symbol", default="BTC-USDT")
    backtest.add_argument("--months", type=int, default=24, help="回测窗口，大约 30 天算一个月")
    backtest.add_argument(
        "--freq",
        default="30m",
        help="30m、5m 或 10m。默认 30m",
    )
    backtest.add_argument("--fee-bps", type=float, default=5.0, help="每边手续费，基点。默认 5")
    backtest.add_argument("--slippage-bps", type=float, default=2.0, help="每边不利滑点，基点。默认 2")
    sniper = sub.add_parser(
        "sniper-backtest",
        help="用 60m 合成 4H，跑一击必杀 v0",
        description=(
            "一击必杀 v0。宏观门、日线偏向、4H 回踩订单块或公允价值缺口。"
            "参数锁在 sniper.evaluated_params()。命令行只覆盖手续费和滑点。"
        ),
    )
    sniper.add_argument("--symbol", default="BTC-USDT")
    sniper.add_argument("--months", type=int, default=24, help="回测窗口，大约 30 天算一个月")
    sniper.add_argument("--fee-bps", type=float, default=5.0, help="每边手续费，基点。默认 5")
    sniper.add_argument("--slippage-bps", type=float, default=2.0, help="每边不利滑点，基点。默认 2")
    chart = sub.add_parser(
        "sniper-chart",
        help="把一击必杀的 4H / 日线和顺序单仓画成 HTML",
        description=(
            "用与 sniper-backtest 相同的顺序单仓画 4H K 线和 UTC 日线偏向。"
            "不另跑独立信号。策略参数仍锁在 sniper.evaluated_params()，命令行只覆盖手续费和滑点。"
        ),
    )
    chart.add_argument("--symbol", default="BTC-USDT")
    window = chart.add_mutually_exclusive_group()
    window.add_argument(
        "--months",
        type=int,
        default=None,
        help="回测窗口，大约 30 天算一个月。默认 24。和 --start 二选一",
    )
    window.add_argument(
        "--start",
        help="UTC 起始，包含该时刻。YYYY-MM-DD 或 ISO 时间。给出后不用 --months",
    )
    chart.add_argument("--end", help="UTC 结束，不包含该时刻。默认现在")
    chart.add_argument(
        "--limit",
        type=int,
        default=None,
        help="只画时间窗内最近的 N 根 4H。这些入场的出场若更晚，会把 K 线补到出场，补上的部分不再增加入场",
    )
    chart.add_argument(
        "--output",
        required=True,
        help="HTML 路径。不要写进仓库，例如 /tmp/btc.sniper.html",
    )
    chart.add_argument("--fee-bps", type=float, default=5.0, help="每边手续费，基点。默认 5")
    chart.add_argument("--slippage-bps", type=float, default=2.0, help="每边不利滑点，基点。默认 2")
    web = sub.add_parser(
        "sniper-web",
        help="在本机打开一击必杀图表页面",
        description=(
            "本机网页跑与 sniper-chart 相同的顺序单仓，并把每次结果写到输出目录。"
            "默认只监听 127.0.0.1。不开启 debug，也不自动重载。"
        ),
    )
    web.add_argument("--host", default="127.0.0.1", help="默认 127.0.0.1")
    web.add_argument("--port", type=int, default=8765, help="默认 8765")
    web.add_argument(
        "--output-dir",
        default="var/sniper-web",
        help="运行结果目录。默认 var/sniper-web，已在 .gitignore 的 var/ 里",
    )
    watch = sub.add_parser(
        "sniper-watch",
        help="常驻监听标的的 sniper 策略状态：补最新 K 线，三层对齐时告警",
        description=(
            "常驻监听。每轮从 Binance REST 补已完成 60m K 线，走与 sniper-backtest 相同的"
            "stored view 评估宏观门、日线偏向、最近 4H 回踩和持仓。参数锁死 v0.1，只监听不下单。"
        ),
    )
    watch.add_argument("--symbols", default="SOXLBUSDT,SOXSBUSDT", help="逗号分隔的 Binance 现货标的")
    watch.add_argument("--interval", type=int, default=300, help="轮询间隔秒，默认 300，至少 30")
    watch.add_argument("--months", type=int, default=3, help="回测窗口，大约 30 天算一个月，默认 3")
    watch.add_argument(
        "--output-dir",
        default="var/sniper-watch",
        help="状态 JSON 目录。默认 var/sniper-watch，已在 .gitignore 的 var/ 里",
    )
    macro = sub.add_parser(
        "macro-backfill",
        help="写入 DXY、10Y TIPS、HY OAS、VIX，并合成 factor_macro_gate v0.1",
        description="把四条日频写入 macro_daily，并合成 factor_macro_gate v0.1。",
    )
    macro_source = macro.add_mutually_exclusive_group(required=True)
    macro_source.add_argument("--csv", help="series_id,obs_date,close。序列名是 dxy、tips_10y、hy_oas、vix")
    macro_source.add_argument(
        "--fetch",
        action="store_true",
        help="从 FRED 和 Yahoo 拉日频。拉不到就改用 --csv",
    )
    ft = sub.add_parser(
        "ft-import",
        help="把 freqtrade feather 数据一次性迁入 ClickHouse（合约标的加 -PERP 后缀）",
        description=(
            "迁移 freqtrade user_data/data/binance/futures 下的 feather："
            "futures → market.bars，mark → market.mark_bars，funding_rate → market.funding_rates。"
            "幂等，坏行跳过。"
        ),
    )
    ft.add_argument("--source", required=True, help="freqtrade futures 数据目录")
    okxeq = sub.add_parser(
        "okx-equity-backfill",
        help="回补 OKX 代币化股票/ETF（X 前缀）日线，原名入库",
        description="拉 OKX X 前缀代币化股票/ETF 历史日线入 market.bars（原名如 XNVDA-USDT）。幂等。",
    )
    okxeq.add_argument("--symbols", required=True, help="逗号分隔，如 XNVDA-USDT,XSOXL-USDT,XSMH-USDT")
    okxeq.add_argument("--freq", default="1d", help="周期，默认 1d（支持 1d/4h/60m/30m）")
    okxeq.add_argument("--start", default="2026-07-01", help="UTC 起始，默认 2026-07-01")
    okxeq.add_argument("--end", help="UTC 结束，默认现在")
    sox = sub.add_parser(
        "sox-channel-backtest",
        help="用 5m/10m/30m/60m 跑 SOX 通道震荡 v0.1（range 回归中轨 + trend 顺势 + 日线护栏）",
        description=(
            "SOX 通道震荡 v0.1。通道 SMA20 前移一根，regime 滞回，日线护栏反接飞刀，"
            "波动率目标风险（权益×1.5%，名义帽 3x），资金费按 rate×qty×mark 建模。"
            "参数锁在 sox_channel.evaluated_params()。命令行只覆盖 fee/slippage/equity/窗口/freq。"
            "length 等按 bar 计数：10m 下通道跨度是 200 分钟（实验意图，不缩放参数）。"
        ),
    )
    sox.add_argument("--symbol", default="SOXLUSDT-PERP")
    sox.add_argument(
        "--freq",
        choices=("5m", "10m", "30m", "60m"),
        default="60m",
        help="K 线周期，默认 60m。日线护栏按周期换算 bar_minutes",
    )
    sox.add_argument("--start", default="2026-10-01", help="UTC 起始，包含该时刻。YYYY-MM-DD 或 ISO 时间。默认 2026-10-01")
    sox.add_argument("--end", help="UTC 结束，不包含该时刻。默认现在")
    sox.add_argument("--equity", type=float, default=1000.0, help="初始权益，默认 1000")
    sox.add_argument("--fee-maker", type=float, default=None, help="止盈 maker 费率，默认 0.0002")
    sox.add_argument("--fee-taker", type=float, default=None, help="进场/止损 taker 费率，默认 0.0005")
    sox.add_argument("--slippage-bps", type=float, default=None, help="不利滑点基点，默认 2")
    grid = sub.add_parser(
        "sox-grid-backtest",
        help="用 10m 跑 SOX 中枢网格 v0.2（震荡确认市价网格 + 动态中枢止盈 + 趋势保护 + 日线护栏）",
        description=(
            "SOX 中枢网格。中枢 SMA20 前移一根，斜率门 |drift| ≤ slope_max×width 确认震荡，"
            "买 down_1..3 / 卖 up_1..3 市价网格，TP=当根动态 mid（maker），SL=entry∓sl_widths×width 冻结。"
            "v0.2（默认）：SL=1×width + 日线护栏（SMA10+5 日漂移，锁逆势新挂单）；"
            "v0.1：SL=2×width、无护栏（sox_grid.v01_params() 复现）。"
            "多仓并发账本，每档风险现金权益×0.5%，总名义帽 3x，止损后 6h pause，资金费按 rate×qty×mark。"
            "参数锁在 sox_grid.evaluated_params()。命令行只覆盖 version/slope_max/fee/slippage/equity/窗口。"
        ),
    )
    grid.add_argument("--symbol", default="SOXLUSDT-PERP")
    grid.add_argument(
        "--version",
        choices=("v0.1", "v0.2"),
        default="v0.2",
        help="规则版本，默认 v0.2（SL1w+日线护栏）；v0.1 复现旧金样语义（SL2w、无护栏）",
    )
    grid.add_argument("--start", default="2026-10-01", help="UTC 起始，包含该时刻。YYYY-MM-DD 或 ISO 时间。默认 2026-10-01")
    grid.add_argument("--end", help="UTC 结束，不包含该时刻。默认现在")
    grid.add_argument("--equity", type=float, default=1000.0, help="初始权益，默认 1000")
    grid.add_argument("--slope-max", type=float, default=None, help="斜率门阈值（扫描对象），默认 1.0")
    grid.add_argument("--fee-maker", type=float, default=None, help="入场/止盈 maker 费率，默认 0.0002")
    grid.add_argument("--fee-taker", type=float, default=None, help="止损/end taker 费率，默认 0.0005")
    grid.add_argument("--slippage-bps", type=float, default=None, help="不利滑点基点，默认 2")
    martin = sub.add_parser(
        "sox-martin-backtest",
        help="用 10m 跑 SOX 做多马丁网格 v0.7（平滑凯利：滚动窗60+周采样1008+f_ema λ0.5，保留 v0.6 局部网格+guard+探针+地板）",
        description=(
            "SOX 做多马丁网格。v0.7（默认）：平滑凯利，治「一个下跌卡没预算」——保留 v0.6 "
            "局部跟价网格+guard+探针+地板，加三项平滑：①kelly_window=60 滚动样本窗"
            "（经验凯利只用最近 60 个 unit_r，0=全历史旧语义，更快忘记旧崩溃）；"
            "②sample_interval_bars=1008 周采样（聚合极端样本更平滑）；"
            "③kelly_ema_lambda=0.5：f_ema=(1-λ)×f_raw+λ×f_ema_prev（首点=f_raw），"
            "f_used=min(max_pct, f_ema×kelly_fraction×confidence)，预算轨迹渐变而非猛跳"
            "（λ=0 不平滑）。探针底仓仍兜底；平滑只缓降落速度，不取消保护。"
            "v0.6（--version v0.6）：局部跟价网格 + 凯利层（日采样144/全历史/无平滑）——"
            "range_mode=channel：rung_k=mid−k×width 每根重算（跟价，v0.1 几何），"
            "TP=entry+tp_widths×width_at_entry（冻结，默认 1.0，忽略 tp_mode）；"
            "尺寸/进场门/derisk 走 v0.5 凯利预算：每档名义=预算×w_k/5（归一权重），"
            "进场门 总名义+新档≤min(预算, 权益×max_total_leverage=3)，名义>预算×1.1→deepest-first derisk，"
            "预算恒≥探针 probe_pct=0.05；exposure_floor=0.10/sample_interval=144/kelly_fraction=0.5/"
            "min_samples=10/warmup_pct=0.30/max_strategy_pct=0.5；gate_mode=guard 日线护栏锁崩溃段新档。"
            "无 SL；强平检查保留；channel 不需要 reanchor（mid 自然跟价，参数忽略）。"
            "v0.5（--version v0.5）：full 全范围梯 + v0.4 架构，修凯利单向陷阱门（归零→空仓→无样本→永久归零）："
            "①probe_pct=0.05 永久探针底仓——过暖机后预算=参考权益×min(max_strategy_pct, max(f_used, probe_pct))，"
            "f_used=0 仍恒有小额敞口→样本持续→正期望段凯利重新放大（与文章「答案可以是零」有意偏离）；"
            "②exposure_floor=0.10 敞口地板——unit_r 分母=max(avg_exposure, 地板)，阻止小敞口噪声放大"
            "（原始 avg_exposure<1e-6 仍跳过）。probe_pct=0/exposure_floor=0 退回原语义。"
            "v0.4（--version v0.4）：保留 v0.3 架构（全范围预留梯+凯利预算层+derisk 减仓），"
            "四项针对性改动——①gate_mode=guard：日线护栏（close<SMA10 且 5 日漂移<0 锁全部新档，"
            "只用已收完日线，不足 10 根中性放行）替代 EMA10m 门；②冷启动放宽 warmup_pct=0.30/"
            "min_samples=10/kelly_fraction=0.50（confidence=min(1,n/(2×min_samples)) 联动）；"
            "③tp_mode=atr：TP=entry+max(tp_pct×entry, ATR14_at_entry×atr_tp_mult)，ATR 价格单位，"
            "10m TR Wilder 递推，进场用前一根收盘后的 ATR，冻结于成交；④reanchor=True：空仓+护栏未锁"
            "+收盘>锚即锚上移重建梯（凯利样本/预算延续）。凯利层语义不变：每 144 根采样标记权益→unit_r→"
            "经验凯利→f_used=min(0.5,f_raw×kelly_fraction×confidence)；每档名义=min(预算×权重/5,固定预留)，"
            "进场门≤min(预算,预留帽)；名义>预算×1.10→deepest-first taker+滑点减仓（derisk，pnl 如实可负）。"
            "v0.3（--version v0.3）：冷启动 0.10/30/0.25、无门、pct TP、不重锚（可选 --gate-mode ema/--reanchor）。"
            "v0.2（--version v0.2）：凯利关闭，固定预留预算+预留保证帽，完整复现旧金样。"
            "v0.1（--version v0.1）：通道 SMA20 前移一根，买档=mid−k×width 随中枢滚动，"
            "TP=entry+tp_widths×width_at_entry，每档名义=当前权益×杠杆/5×马丁权重（复利），帽=当前权益×杠杆。"
            "风控=总名义帽+全仓强平（当前标记权益≤mmr×总名义→全部按收盘 taker+滑点强平，回测终止；"
            "1x 构造上不触发）+凯利预算门与 derisk。资金费逐时点计入已实现权益。"
            "报告双权益曲线（已实现+标记）+凯利预算曲线关键点/f_used 末值/归零次数/budget_rejects/derisk 统计/标记 Calmar。"
            "参数锁在 sox_martin.evaluated_params()（v0.6/v0.5/v0.4/v0.3/v0.2/v0.1 用 v06_params()/v05_params()/v04_params()/v03_params()/v02_params()/v01_params()，"
            "v0.1-v0.6 预设钉 kelly_window=0/sample_interval=144/kelly_ema_lambda=0，"
            "v0.1-v0.4 钉 probe_pct=0/exposure_floor=0，v0.2-v0.5 钉 full/lev1 完整复现）。"
            "命令行覆盖 version/tp_pct/tp_widths/max_leverage/martin_mult/mmr/fee/slippage/equity/"
            "kelly_fraction/weight_decay/gate_mode/tp_mode/warmup_pct/min_samples/atr_tp_mult/reanchor/"
            "probe_pct/exposure_floor/sample_interval_bars/kelly_window/kelly_ema_lambda/窗口。"
        ),
    )
    martin.add_argument("--symbol", default="SOXLUSDT-PERP")
    martin.add_argument(
        "--version",
        choices=("v0.1", "v0.2", "v0.3", "v0.4", "v0.5", "v0.6", "v0.7"),
        default="v0.7",
        help="规则版本，默认 v0.7（v0.6 基础上三项平滑：滚动窗60+周采样1008+f_ema λ0.5）；"
        "v0.6 channel 局部跟价+凯利全套+guard，lev3（日采样/全历史/无平滑）；v0.5 full+探针底仓+敞口地板；"
        "v0.4 guard 门+ATR TP+放宽冷启动+reanchor（瘫痪对照）；"
        "v0.3 凯利预算层原默认；v0.2 全范围预留（凯利关闭）；v0.1 通道档位+width TP（凯利关闭）",
    )
    martin.add_argument("--start", default="2026-10-01", help="UTC 起始，包含该时刻。YYYY-MM-DD 或 ISO 时间。默认 2026-10-01")
    martin.add_argument("--end", help="UTC 结束，不包含该时刻。默认现在")
    martin.add_argument("--equity", type=float, default=1000.0, help="初始权益，默认 1000")
    martin.add_argument("--tp-pct", type=float, default=None, help="v0.2 TP 百分比（扫描对象），默认 0.05")
    martin.add_argument("--tp-widths", type=float, default=None, help="v0.1 TP 宽度倍数（扫描对象），默认 1.0")
    martin.add_argument("--max-leverage", type=float, default=None, help="总名义杠杆帽（扫描对象），v0.6 默认 3.0（凯利预算是主约束）；v0.1-v0.5 预设 1.0")
    martin.add_argument("--martin-mult", type=float, default=None, help="马丁加倍系数 m（深档权重 m^(k-1) 归一化），默认 1.0 等权")
    martin.add_argument("--mmr", type=float, default=None, help="维持保证金率（强平线），默认 0.005")
    martin.add_argument("--fee-maker", type=float, default=None, help="进场/TP maker 费率，默认 0.0002")
    martin.add_argument("--fee-taker", type=float, default=None, help="强平/减仓 taker 费率，默认 0.0005")
    martin.add_argument("--slippage-bps", type=float, default=None, help="强平/减仓不利滑点基点，默认 2")
    martin.add_argument("--kelly-fraction", type=float, default=None, help="分数凯利系数，v0.4 默认 0.50（半凯利）；v0.3 预设 0.25")
    martin.add_argument("--weight-decay", type=float, default=None, help="v0.3 档位衰减权重，默认 1.0 等权；0.85=文章衰减（顶档最大深档递减）")
    martin.add_argument("--gate-mode", choices=("none", "ema", "guard"), default=None, help="进场门：v0.4 默认 guard（日线 close<SMA10 且 5 日漂移<0 锁新档）；ema=EMA20≥EMA50 且 close≥EMA50；none=纯马丁")
    martin.add_argument("--reanchor", action="store_true", default=None, help="空仓+门健康时锚上移现价重建梯（v0.4 默认开；guard=护栏未锁即可，ema/none=趋势健康）")
    martin.add_argument("--no-reanchor", dest="reanchor", action="store_false", default=None, help="关闭重锚（复现 v0.3 默认行为）")
    martin.add_argument("--tp-mode", choices=("pct", "atr"), default=None, help="TP 模式：v0.4 默认 atr=entry+max(tp_pct×entry, ATR14×atr_tp_mult) 冻结于成交；pct=v0.3 行为 entry×(1+tp_pct)")
    martin.add_argument("--warmup-pct", type=float, default=None, help="凯利暖机预算比例（n<min_samples），v0.4 默认 0.30；v0.3 预设 0.10")
    martin.add_argument("--min-samples", type=int, default=None, help="凯利暖机样本阈值；v0.7 未指定时按采样间隔联动 max(5,ceil(1440/interval))：周采样 1008→5、日采样 144→10；v0.3 预设 30。confidence=min(1,n/(2×min_samples))")
    martin.add_argument("--atr-tp-mult", type=float, default=None, help="ATR TP 倍数（ATR 价格单位），默认 1.0；仅 tp_mode=atr 生效")
    martin.add_argument("--probe-pct", type=float, default=None, help="v0.5 永久探针底仓比例，默认 0.05（过暖机后预算下限=参考权益×probe_pct）；0=退回文章纯语义（v0.1-v0.4 预设钉 0）")
    martin.add_argument("--exposure-floor", type=float, default=None, help="v0.5 unit_r 分母敞口地板，默认 0.10（分母=max(avg_exposure,地板)，原始 avg<1e-6 仍跳过）；0=退回原 eps 行为（旧预设钉 0）")
    martin.add_argument("--sample-interval", type=int, default=None, help="凯利采样间隔 bar 数，v0.7 默认 1008（10m 每周）；144=每日（v0.1-v0.6 预设钉 144）")
    martin.add_argument("--kelly-window", type=int, default=None, help="v0.7 滚动样本窗：经验凯利只用最近 N 个 unit_r 样本，默认 60；0=全历史（旧预设钉 0）")
    martin.add_argument("--kelly-ema-lambda", type=float, default=None, help="v0.7 f_raw 指数平滑系数 λ∈[0,1)：f_ema=(1-λ)×f_raw+λ×f_ema_prev（首点=f_raw），默认 0.5；0=不平滑（旧预设钉 0）")
    regime = sub.add_parser(
        "sox-regime-backtest",
        help="用 10m 合成日线跑 SOX 滚动 AR(1) 体制择时 v0.1（动量体制趋势跟随，均值回归空仓）",
        description=(
            "SOX 滚动 AR(1) 体制择时趋势跟随 v0.1（文献 2504.20116）。"
            "日对数收益滚动窗 OLS（含截距）估 φ：φ>phi_thresh → 动量体制，"
            "日收盘>SMA_trend 做多 +lev、否则做空 −lev；均值回归体制空仓避 LETF 损耗。"
            "信号 t 日收盘判定、t+1 日生效（无前视），日频再平衡，权益复利，"
            "日频 MTM（已实现=标记）。换手成本 |Δpos|×(taker+滑点)，资金费按日聚合计当日持仓。"
            "10m 合成 UTC 日线（缺根日不合成），暖机 max(ar_window+1,trend_sma)+10 天。"
            "参数锁在 sox_regime.evaluated_params()，命令行覆盖全部扫描对象。"
        ),
    )
    regime.add_argument("--symbol", default="SOXLUSDT-PERP")
    regime.add_argument("--start", default="2026-05-15", help="UTC 起始，包含该时刻。YYYY-MM-DD 或 ISO 时间。默认 2026-05-15（SOXL 数据起点）")
    regime.add_argument("--end", help="UTC 结束，不包含该时刻。默认现在")
    regime.add_argument("--ar-window", type=int, default=60, help="滚动 AR(1) 窗（日），默认 60（扫描对象）")
    regime.add_argument("--phi-thresh", type=float, default=0.0, help="动量体制阈值 φ>thresh，默认 0.0（扫描对象）")
    regime.add_argument("--trend-sma", type=int, default=20, help="趋势 SMA（日），默认 20（扫描对象）")
    regime.add_argument("--leverage", type=float, default=1.0, help="目标仓位 ±lev，默认 1.0（扫描对象）")
    regime.add_argument("--equity", type=float, default=1000.0, help="初始权益，默认 1000")
    regime.add_argument("--fee-taker", type=float, default=None, help="换手 taker 费率，默认 0.0005")
    regime.add_argument("--slippage-bps", type=float, default=None, help="换手不利滑点基点，默认 2")
    idxarb = sub.add_parser(
        "sox-index-arb",
        help="半导体成分股合成篮子 + XSOXL/XSMH 对冲套利分析（CE 套利/基差/再平衡溢价）",
        description=(
            "用 OKX 代币化半导体成分股合成指数篮子，与 XSOXL/XSMH 对冲套利。"
            "做空约束：成分股+XSMH 可保证金做空，XSOXL/XSOXS 不可空。"
            "结构：CE 套利（多XSOXL+空3×篮子，φ 体制择时）、篮子vsXSMH基差、等权再平衡溢价。"
            "成本含手续费+滑点+借券。日线，共同交易日历对齐。"
        ),
    )
    idxarb.add_argument("--start", default="2026-07-01", help="UTC 起始，默认 2026-07-01")
    idxarb.add_argument("--end", help="UTC 结束，默认现在")
    idxarb.add_argument("--ar-window", type=int, default=40, help="CE 择时滚动 AR(1) 窗（日），默认 40（利润点平台 40-50）")
    idxarb.add_argument("--borrow-annual", type=float, default=0.08, help="借券年化成本，默认 0.08")
    idxarb.add_argument("--fee", type=float, default=0.001, help="单边手续费，默认 0.001")
    idxarb.add_argument("--slippage-bps", type=float, default=2.0, help="单边滑点基点，默认 2")
    unlev = sub.add_parser(
        "sox-unlev-backtest",
        help="无杠杆多头日频择时持有 SMH/SOXL/篮子 v0.1（V0买入持有/V1 φ体制/V2 SMA趋势/V3波动目标/V4双动量）",
        description=(
            "SOX 无杠杆多头日频择时 v0.1（契约 doc/sox_unlev_v0.md）。"
            "全部无杠杆、多头、空仓部分现金 0 收益、无借券（无空头）。信号 t 收盘判定、t+1 生效（无前视）。"
            "V0 买入持有（首日满仓）/ V1 φ 体制（rolling_ar1>thresh 持有否则空仓）/ "
            "V2 SMA 趋势（close>SMA_n 持有否则空仓）/ V3 波动率目标（pos=min(1,target_vol/realized_vol)，≤1）/ "
            "V4 双动量（φ>thresh 且 close>SMA_n）。换手成本 |Δpos|×(taker+滑点)，末日收盘不再平衡。"
            "资产：smh|soxl 读真实 var/sox-index/real/{SMH,SOXL}.csv 的 adjclose 日收益；"
            "basket_eq|basket_cap 读 OKX market.bars 10 成分股日线合成等权/市值权 constant-mix 篮子。"
            "指标复用 sox_martin.evaluate + 扩展（Ulcer/VaR95/CVaR95/偏度/峰度/Omega/尾比/恢复因子/成本占比）。"
            "年化 days_per_year 可配（默认 365，真实 ETF 绝对阈值裁决可用 252）。"
            "参数锁在 sox_unlev.evaluated_params()，命令行覆盖全部扫描对象。"
        ),
    )
    unlev.add_argument(
        "--asset",
        choices=("smh", "soxl", "basket_eq", "basket_cap"),
        default="smh",
        help="标的，默认 smh（真实 SMH 长样本主战场）；basket_eq/basket_cap 为 OKX 合成篮子",
    )
    unlev.add_argument(
        "--variant",
        choices=("v0", "v1", "v2", "v3", "v4"),
        default="v0",
        help="策略变体，默认 v0 买入持有",
    )
    unlev.add_argument("--start", default="2025-01-01", help="起始（包含）。YYYY-MM-DD 或 ISO。默认 2025-01-01（真实数据起点）")
    unlev.add_argument("--end", help="结束（不包含）。默认现在")
    unlev.add_argument("--ar-window", type=int, default=40, help="滚动 AR(1) 窗（日），默认 40（扫描对象 20-60）")
    unlev.add_argument("--phi-thresh", type=float, default=0.0, help="φ 体制阈值 φ>thresh，默认 0.0（扫描对象 -0.1/0/0.1）")
    unlev.add_argument("--sma-n", type=int, default=50, help="趋势 SMA（日），默认 50（扫描对象 20/50/100/200）")
    unlev.add_argument("--target-vol", type=float, default=0.25, help="波动率目标（年化），默认 0.25（扫描对象 0.15/0.25/0.35）")
    unlev.add_argument("--vol-window", type=int, default=20, help="realized_vol 窗（日），默认 20")
    unlev.add_argument("--days-per-year", type=float, default=365.0, help="年化口径，默认 365；真实 ETF 绝对阈值裁决可用 252")
    unlev.add_argument("--fee", type=float, default=0.0005, help="换手 taker 费率（每边），默认 0.0005")
    unlev.add_argument("--slippage-bps", type=float, default=2.0, help="换手不利滑点基点（每边），默认 2")
    unlev.add_argument("--equity", type=float, default=1000.0, help="初始权益，默认 1000")
    args = parser.parse_args(argv)
    if args.command == "bootstrap":
        from dataprice.bootstrap import bootstrap

        bootstrap()
    elif args.command == "health":
        from dataprice.health import health

        health()
    elif args.command == "smoke":
        from dataprice.smoke import smoke

        smoke()
    elif args.command == "feed":
        from dataprice.feed.runner import main as run_feed

        run_feed()
    elif args.command == "backfill":
        from datetime import datetime

        from dataprice.feed.history import backfill
        from dataprice.timeutil import UTC

        freqs = tuple(_freq(item) for item in args.freq) if args.freq else ("30m", "60m")
        written = backfill(
            symbol=args.symbol,
            freqs=freqs,
            months=args.months,
            now=datetime.now(UTC),
        )
        logging.info("回补完成: %s", written)
    elif args.command == "flow-backfill":
        from datetime import datetime

        from dataprice.feed.flow_history import backfill_taker_flow
        from dataprice.timeutil import UTC

        written = backfill_taker_flow(
            symbol=args.symbol,
            months=args.months,
            now=datetime.now(UTC),
        )
        logging.info("主动成交回补完成: %s", written)
    elif args.command == "binance-backfill":
        from datetime import datetime

        from dataprice.feed.binance_history import backfill_spot_klines
        from dataprice.timeutil import UTC

        try:
            spot_result = backfill_spot_klines(
                symbol=args.symbol,
                months=args.months,
                freq=args.freq,
                now=datetime.now(UTC),
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info(
            "%s 5m %s 根，10m %s 根，%s → %s",
            spot_result.symbol,
            spot_result.bars_5m,
            spot_result.bars_10m,
            spot_result.first_open,
            spot_result.last_open,
        )
        if spot_result.skipped:
            logging.info("跳过 %s 个缺失文件: %s", len(spot_result.skipped), ", ".join(spot_result.skipped))
    elif args.command == "bn-backfill":
        from datetime import datetime

        from dataprice.feed.binance_spot import backfill_binance_spot
        from dataprice.timeutil import UTC

        freqs = tuple(args.freq) if args.freq else ("30m", "60m")
        try:
            bn_result = backfill_binance_spot(
                symbol=args.symbol,
                freqs=freqs,
                months=args.months,
                now=datetime.now(UTC),
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info(
            "%s 写入完成: %s，%s → %s",
            bn_result.symbol,
            ", ".join(f"{freq} {count} 根" for freq, count in bn_result.written.items()),
            bn_result.first_open,
            bn_result.last_open,
        )
        if bn_result.skipped:
            logging.info("跳过 %s 个缺失文件: %s", len(bn_result.skipped), ", ".join(bn_result.skipped))
    elif args.command == "perp-backfill":
        from datetime import datetime

        from dataprice.feed.perp_history import backfill_perp
        from dataprice.strategy.sox_channel.backtest import parse_time
        from dataprice.timeutil import UTC

        try:
            start_at = parse_time(args.start)
            end_at = parse_time(args.end) if args.end else None
            perp_result = backfill_perp(
                args.symbol,
                interval=args.interval,
                start=start_at,
                end=end_at,
                now=datetime.now(UTC),
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info(
            "%s 5m %s 根，10m %s 根，%s → %s",
            perp_result.symbol,
            perp_result.bars_5m,
            perp_result.bars_10m,
            perp_result.first_open,
            perp_result.last_open,
        )
    elif args.command == "backtest":
        from dataclasses import replace
        from datetime import datetime, timedelta

        from dataprice.strategy.tpo_vwap import (
            TPO_FREQ_MINUTES,
            evaluated_params as tpo_vwap_evaluated_params,
            format_tpo_vwap_report,
            run_stored_tpo_vwap,
        )
        from dataprice.timeutil import UTC

        tpo_freq = args.freq.strip().lower()
        if tpo_freq not in TPO_FREQ_MINUTES:
            parser.error(f"backtest 只支持 5m、10m、30m，收到 {args.freq}")
        end = datetime.now(UTC)
        start = end - timedelta(days=args.months * 30)
        tpo_params = replace(
            tpo_vwap_evaluated_params(),
            fee_bps=args.fee_bps,
            slippage_bps=args.slippage_bps,
            bar_minutes=TPO_FREQ_MINUTES[tpo_freq],
        )
        try:
            tpo = run_stored_tpo_vwap(
                symbol=args.symbol,
                start=start,
                end=end,
                params=tpo_params,
                freq=tpo_freq,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info("%s %s %s 根", args.symbol, tpo_freq, tpo.bars)
        for line in format_tpo_vwap_report(tpo, tpo_params).splitlines():
            logging.info("%s", line)
    elif args.command == "sniper-backtest":
        from dataclasses import replace
        from datetime import datetime, timedelta

        from dataprice.strategy.sniper.backtest import run_stored_sniper
        from dataprice.strategy.sniper.params import evaluated_params as sniper_evaluated_params
        from dataprice.strategy.sniper.report import format_sniper_report
        from dataprice.timeutil import UTC

        end = datetime.now(UTC)
        start = end - timedelta(days=args.months * 30)
        sniper_params = replace(
            sniper_evaluated_params(),
            fee_bps=args.fee_bps,
            slippage_bps=args.slippage_bps,
        )
        try:
            sniper_result = run_stored_sniper(
                symbol=args.symbol,
                start=start,
                end=end,
                params=sniper_params,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        for line in format_sniper_report(sniper_result, sniper_params).splitlines():
            logging.info("%s", line)
    elif args.command == "sniper-chart":
        from dataclasses import replace
        from datetime import datetime

        from dataprice.strategy.sniper.chart import (
            parse_chart_time,
            resolve_chart_window,
            write_sniper_chart_from_store,
        )
        from dataprice.strategy.sniper.params import evaluated_params as sniper_evaluated_params
        from dataprice.timeutil import UTC

        if args.limit is not None and args.limit < 1:
            parser.error("limit 至少为 1")
        now = datetime.now(UTC)
        try:
            start_at = parse_chart_time(args.start) if args.start else None
            end_at = parse_chart_time(args.end) if args.end else None
            start_at, end_at = resolve_chart_window(
                months=args.months,
                start=start_at,
                end=end_at,
                now=now,
            )
        except ValueError as exc:
            parser.error(str(exc))
        chart_params = replace(
            sniper_evaluated_params(),
            fee_bps=args.fee_bps,
            slippage_bps=args.slippage_bps,
        )
        try:
            chart_path = write_sniper_chart_from_store(
                symbol=args.symbol,
                start=start_at,
                end=end_at,
                output=args.output,
                limit=args.limit,
                params=chart_params,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info("图表已写入 %s", chart_path)
    elif args.command == "sniper-web":
        from pathlib import Path

        from dataprice.strategy.sniper.web import serve_sniper_web

        if not str(args.host).strip():
            parser.error("host 不能为空")
        if args.port < 1 or args.port > 65535:
            parser.error("port 必须在 1 到 65535")
        serve_sniper_web(host=args.host, port=args.port, output_dir=Path(args.output_dir))
    elif args.command == "sniper-watch":
        from pathlib import Path

        from dataprice.strategy.sniper.watch import run_watch

        symbols = tuple(part.strip() for part in args.symbols.split(",") if part.strip())
        if not symbols:
            parser.error("symbols 不能为空")
        if args.interval < 30:
            parser.error("interval 至少 30 秒")
        if args.months < 1:
            parser.error("months 必须 >= 1")
        try:
            run_watch(
                symbols,
                interval_s=args.interval,
                months=args.months,
                output_dir=Path(args.output_dir),
            )
        except KeyboardInterrupt:
            logging.info("监听已停止")
    elif args.command == "ft-import":
        from pathlib import Path

        from dataprice.feed.ft_import import import_ft_data

        try:
            counts = import_ft_data(Path(args.source))
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info(
            "freqtrade 数据迁移完成: bars %s 行, mark %s 行, funding %s 行, 跳过坏行 %s",
            counts["bars"],
            counts["mark"],
            counts["funding"],
            counts["skipped"],
        )
    elif args.command == "okx-equity-backfill":
        from dataprice.feed.okx_equity import backfill_okx_equity
        from dataprice.strategy.sox_channel.backtest import parse_time as eq_parse_time

        symbols = tuple(s.strip() for s in args.symbols.split(",") if s.strip())
        try:
            start_at = eq_parse_time(args.start)
            end_at = eq_parse_time(args.end) if args.end else None
            written = backfill_okx_equity(symbols, freq=args.freq, start=start_at, end=end_at)
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info("OKX 代币化股票回补完成: %s", written)
    elif args.command == "macro-backfill":
        from dataprice.strategy.sniper.fetch import fetch_macro_book
        from dataprice.strategy.sniper.macro_gate import parse_macro_csv
        from dataprice.strategy.sniper.store import write_macro

        try:
            if args.csv:
                from pathlib import Path

                book = parse_macro_csv(Path(args.csv).read_text(encoding="utf-8"))
                source = "csv"
            else:
                book = fetch_macro_book()
                source = "live"
            daily_n, gate_n = write_macro(book, source)
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info("宏观日频 %s 行，factor_macro_gate v0.1 %s 行", daily_n, gate_n)
    elif args.command == "sox-channel-backtest":
        from dataclasses import replace
        from datetime import datetime
        from decimal import Decimal

        from dataprice.strategy.sox_channel.backtest import parse_time, run_stored_sox_channel
        from dataprice.strategy.sox_channel.params import evaluated_params as sox_evaluated_params
        from dataprice.strategy.sox_channel.report import format_sox_channel_report
        from dataprice.timeutil import UTC

        try:
            start_at = parse_time(args.start)
            end_at = parse_time(args.end) if args.end else datetime.now(UTC)
            if start_at >= end_at:
                raise ValueError("start 必须早于 end")
        except ValueError as exc:
            parser.error(str(exc))
        overrides: dict = {"equity": Decimal(str(args.equity))}
        if args.fee_maker is not None:
            overrides["fee_maker"] = args.fee_maker
        if args.fee_taker is not None:
            overrides["fee_taker"] = args.fee_taker
        if args.slippage_bps is not None:
            overrides["slippage_bps"] = args.slippage_bps
        sox_params = replace(sox_evaluated_params(), **overrides)
        try:
            sox_result = run_stored_sox_channel(
                symbol=args.symbol,
                start=start_at,
                end=end_at,
                freq=args.freq,
                params=sox_params,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        for line in format_sox_channel_report(sox_result, sox_params, freq=args.freq).splitlines():
            logging.info("%s", line)
    elif args.command == "sox-grid-backtest":
        from dataclasses import replace
        from datetime import datetime
        from decimal import Decimal

        from dataprice.strategy.sox_grid.backtest import parse_time, run_stored_sox_grid
        from dataprice.strategy.sox_grid.params import evaluated_params as grid_evaluated_params
        from dataprice.strategy.sox_grid.params import v01_params as grid_v01_params
        from dataprice.strategy.sox_grid.report import format_sox_grid_report
        from dataprice.timeutil import UTC

        try:
            start_at = parse_time(args.start)
            end_at = parse_time(args.end) if args.end else datetime.now(UTC)
            if start_at >= end_at:
                raise ValueError("start 必须早于 end")
        except ValueError as exc:
            parser.error(str(exc))
        grid_overrides: dict = {"equity": Decimal(str(args.equity))}
        if args.slope_max is not None:
            grid_overrides["slope_max"] = args.slope_max
        if args.fee_maker is not None:
            grid_overrides["fee_maker"] = args.fee_maker
        if args.fee_taker is not None:
            grid_overrides["fee_taker"] = args.fee_taker
        if args.slippage_bps is not None:
            grid_overrides["slippage_bps"] = args.slippage_bps
        grid_base = grid_v01_params() if args.version == "v0.1" else grid_evaluated_params()
        grid_params = replace(grid_base, **grid_overrides)
        try:
            grid_result = run_stored_sox_grid(
                symbol=args.symbol,
                start=start_at,
                end=end_at,
                params=grid_params,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        for line in format_sox_grid_report(grid_result, grid_params).splitlines():
            logging.info("%s", line)
    elif args.command == "sox-martin-backtest":
        from dataclasses import replace
        from datetime import datetime
        from decimal import Decimal

        from dataprice.strategy.sox_martin.backtest import parse_time, run_stored_sox_martin
        from dataprice.strategy.sox_martin.params import evaluated_params as martin_evaluated_params
        from dataprice.strategy.sox_martin.params import v01_params as martin_v01_params
        from dataprice.strategy.sox_martin.params import v02_params as martin_v02_params
        from dataprice.strategy.sox_martin.params import v03_params as martin_v03_params
        from dataprice.strategy.sox_martin.params import v04_params as martin_v04_params
        from dataprice.strategy.sox_martin.params import v05_params as martin_v05_params
        from dataprice.strategy.sox_martin.params import v06_params as martin_v06_params
        from dataprice.strategy.sox_martin.report import format_sox_martin_report
        from dataprice.timeutil import UTC

        try:
            start_at = parse_time(args.start)
            end_at = parse_time(args.end) if args.end else datetime.now(UTC)
            if start_at >= end_at:
                raise ValueError("start 必须早于 end")
        except ValueError as exc:
            parser.error(str(exc))
        martin_overrides: dict = {"equity": Decimal(str(args.equity))}
        if args.tp_pct is not None:
            martin_overrides["tp_pct"] = args.tp_pct
        if args.tp_widths is not None:
            martin_overrides["tp_widths"] = args.tp_widths
        if args.max_leverage is not None:
            martin_overrides["max_total_leverage"] = args.max_leverage
        if args.martin_mult is not None:
            martin_overrides["martin_mult"] = args.martin_mult
        if args.mmr is not None:
            martin_overrides["mmr"] = args.mmr
        if args.fee_maker is not None:
            martin_overrides["fee_maker"] = args.fee_maker
        if args.fee_taker is not None:
            martin_overrides["fee_taker"] = args.fee_taker
        if args.slippage_bps is not None:
            martin_overrides["slippage_bps"] = args.slippage_bps
        if args.kelly_fraction is not None:
            martin_overrides["kelly_fraction"] = args.kelly_fraction
        if args.weight_decay is not None:
            martin_overrides["weight_decay"] = args.weight_decay
        if args.gate_mode is not None:
            martin_overrides["gate_mode"] = args.gate_mode
        if args.reanchor is not None:
            martin_overrides["reanchor"] = args.reanchor
        if args.tp_mode is not None:
            martin_overrides["tp_mode"] = args.tp_mode
        if args.warmup_pct is not None:
            martin_overrides["warmup_pct"] = args.warmup_pct
        if args.min_samples is not None:
            martin_overrides["min_samples"] = args.min_samples
        if args.atr_tp_mult is not None:
            martin_overrides["atr_tp_mult"] = args.atr_tp_mult
        if args.probe_pct is not None:
            martin_overrides["probe_pct"] = args.probe_pct
        if args.exposure_floor is not None:
            martin_overrides["exposure_floor"] = args.exposure_floor
        if args.sample_interval is not None:
            martin_overrides["sample_interval_bars"] = args.sample_interval
        if args.kelly_window is not None:
            martin_overrides["kelly_window"] = args.kelly_window
        if args.kelly_ema_lambda is not None:
            martin_overrides["kelly_ema_lambda"] = args.kelly_ema_lambda
        if args.version == "v0.1":
            martin_base = martin_v01_params()
        elif args.version == "v0.2":
            martin_base = martin_v02_params()
        elif args.version == "v0.3":
            martin_base = martin_v03_params()
        elif args.version == "v0.4":
            martin_base = martin_v04_params()
        elif args.version == "v0.5":
            martin_base = martin_v05_params()
        elif args.version == "v0.6":
            martin_base = martin_v06_params()
        else:
            martin_base = martin_evaluated_params()
        martin_params = replace(martin_base, **martin_overrides)
        try:
            martin_result = run_stored_sox_martin(
                symbol=args.symbol,
                start=start_at,
                end=end_at,
                params=martin_params,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        for line in format_sox_martin_report(martin_result, martin_params).splitlines():
            logging.info("%s", line)
    elif args.command == "sox-regime-backtest":
        from dataclasses import replace
        from datetime import datetime
        from decimal import Decimal

        from dataprice.strategy.sox_channel.backtest import parse_time
        from dataprice.strategy.sox_regime.backtest import run_stored_sox_regime
        from dataprice.strategy.sox_regime.params import evaluated_params as regime_evaluated_params
        from dataprice.strategy.sox_regime.report import format_sox_regime_report
        from dataprice.timeutil import UTC

        try:
            start_at = parse_time(args.start)
            end_at = parse_time(args.end) if args.end else datetime.now(UTC)
            if start_at >= end_at:
                raise ValueError("start 必须早于 end")
        except ValueError as exc:
            parser.error(str(exc))
        regime_overrides: dict = {
            "equity": Decimal(str(args.equity)),
            "ar_window": args.ar_window,
            "phi_thresh": args.phi_thresh,
            "trend_sma": args.trend_sma,
            "leverage": args.leverage,
        }
        if args.fee_taker is not None:
            regime_overrides["fee_taker"] = args.fee_taker
        if args.slippage_bps is not None:
            regime_overrides["slippage_bps"] = args.slippage_bps
        try:
            regime_params = replace(regime_evaluated_params(), **regime_overrides)
            regime_result = run_stored_sox_regime(
                symbol=args.symbol,
                start=start_at,
                end=end_at,
                params=regime_params,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        logging.info("%s 10m→日线", args.symbol)
        for line in format_sox_regime_report(regime_result, regime_params).splitlines():
            logging.info("%s", line)
    elif args.command == "sox-index-arb":
        from datetime import datetime

        from dataprice.strategy.sox_index.analysis import format_index_arb, run_index_arb
        from dataprice.strategy.sox_channel.backtest import parse_time as regime_parse_time
        from dataprice.timeutil import UTC

        try:
            start_at = regime_parse_time(args.start)
            end_at = regime_parse_time(args.end) if args.end else datetime.now(UTC)
            out = run_index_arb(
                start=start_at,
                end=end_at,
                ar_window=args.ar_window,
                borrow_annual=args.borrow_annual,
                fee=args.fee,
                slip=args.slippage_bps / 10_000.0,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        for line in format_index_arb(out).splitlines():
            logging.info("%s", line)
    elif args.command == "sox-unlev-backtest":
        from dataclasses import replace
        from datetime import datetime
        from decimal import Decimal

        from dataprice.strategy.sox_channel.backtest import parse_time
        from dataprice.strategy.sox_unlev.backtest import run_sox_unlev
        from dataprice.strategy.sox_unlev.params import evaluated_params as unlev_evaluated_params
        from dataprice.strategy.sox_unlev.report import format_sox_unlev_report
        from dataprice.timeutil import UTC

        try:
            start_at = parse_time(args.start)
            end_at = parse_time(args.end) if args.end else datetime.now(UTC)
            if start_at >= end_at:
                raise ValueError("start 必须早于 end")
        except ValueError as exc:
            parser.error(str(exc))
        try:
            unlev_params = replace(
                unlev_evaluated_params(),
                ar_window=args.ar_window,
                phi_thresh=args.phi_thresh,
                sma_n=args.sma_n,
                target_vol=args.target_vol,
                vol_window=args.vol_window,
                days_per_year=args.days_per_year,
                fee_taker=args.fee,
                slippage_bps=args.slippage_bps,
                equity=Decimal(str(args.equity)),
            )
            unlev_result = run_sox_unlev(
                args.asset,
                args.variant,
                start=start_at,
                end=end_at,
                params=unlev_params,
            )
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        for line in format_sox_unlev_report(unlev_result, unlev_params).splitlines():
            logging.info("%s", line)
    else:
        parser.error(args.command)


def _freq(value: str) -> str:
    key = value.strip().lower()
    if key in {"1h", "60m", "1hr"}:
        return "60m"
    if key == "30m":
        return "30m"
    raise SystemExit(f"只支持 30m 和 60m（1h），收到 {value}")
