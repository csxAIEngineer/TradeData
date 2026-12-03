"""Price Channel from High-Low Difference Channels r2.

Import ``price_channel`` for strategies and research. Run this file to refresh
the BTC 5-minute canvas from local Binance futures candles.

Defaults match the TradingView script: SMA, length 50, multiplier 1, five
bands on each side. With SMA and multiplier 1, the center edges are SMA(high)
and SMA(low). Outer band k sits ``k`` full widths away from the midline.

算法来自 [High-Low Difference Channels r2](https://cn.tradingview.com/script/640I9w6M-High-Low-Difference-Channels-r2/)，
默认 SMA、长度 50、乘数 1，上下各 5 档。原脚本主要在 1 小时及以上试用；
5 分钟上同样的长度大约覆盖 4 小时，宽度接近单根 5 分钟振幅的平均，所以趋势里价格会很快走出外档。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

MA_TYPES = ("SMA", "EMA", "WMA", "VWMA", "SMMA", "DEMA", "HullMA", "LSMA")

_MA_ALIASES = {
    "SMA": "SMA",
    "EMA": "EMA",
    "WMA": "WMA",
    "VWMA": "VWMA",
    "SMMA": "SMMA",
    "RMA": "SMMA",
    "DEMA": "DEMA",
    "HULLMA": "HullMA",
    "HULL": "HullMA",
    "LSMA": "LSMA",
}

_REPO = Path(__file__).resolve().parents[3]
_DEFAULT_DATA = _REPO / "user_data" / "data" / "binance" / "futures"
_CANVAS_NAME = "btc-5m-price-channel.canvas.tsx"
_BLOCK_RE = re.compile(r"// @price-channel-data:start\n.*?// @price-channel-data:end\n", re.S)
_BARS_RE = re.compile(r"const BARS: Raw\[\] = \[\n.*?\n\];\n?", re.S)


def _seeded(values: np.ndarray, length: int, step) -> np.ndarray:
    """Recursive average seeded by the first full simple average, as in Pine."""
    out = np.full(len(values), np.nan)
    seed_at = None
    for i in range(length - 1, len(values)):
        window = values[i - length + 1 : i + 1]
        if not np.isnan(window).any():
            seed_at = i
            out[i] = float(window.mean())
            break
    if seed_at is None:
        return out
    prev = out[seed_at]
    for i in range(seed_at + 1, len(values)):
        value = values[i]
        if np.isnan(value) or np.isnan(prev):
            window = values[max(0, i - length + 1) : i + 1]
            prev = np.nan if len(window) < length or np.isnan(window).any() else float(window.mean())
        else:
            prev = step(prev, float(value), length)
        out[i] = prev
    return out


def _ema(values: np.ndarray, length: int) -> np.ndarray:
    alpha = 2.0 / (length + 1.0)
    return _seeded(values, length, lambda prev, value, _length: alpha * value + (1.0 - alpha) * prev)


def _smma(values: np.ndarray, length: int) -> np.ndarray:
    return _seeded(
        values,
        length,
        lambda prev, value, lookback: (prev * (lookback - 1) + value) / lookback,
    )


def _wma(series: pd.Series, length: int) -> pd.Series:
    if length <= 1:
        return series.astype(float)
    weights = np.arange(1, length + 1, dtype=float)
    denom = float(weights.sum())
    return series.rolling(length).apply(lambda window: float(np.dot(window, weights) / denom), raw=True)


def _vwma(series: pd.Series, volume: pd.Series, length: int) -> pd.Series:
    weighted = series.astype(float) * volume.astype(float)
    denom = volume.astype(float).rolling(length).sum()
    out = weighted.rolling(length).sum() / denom.replace(0, np.nan)
    return out


def _linreg(series: pd.Series, length: int, offset: int) -> pd.Series:
    """Pine ``linreg(source, length, offset)`` at the current bar."""

    def endpoint(window: np.ndarray) -> float:
        x_axis = np.arange(length, dtype=float)
        slope, intercept = np.polyfit(x_axis, window, 1)
        return float(intercept + slope * (length - 1 - offset))

    return series.rolling(length).apply(endpoint, raw=True)


def moving_average(
    source: pd.Series,
    length: int,
    ma: str = "SMA",
    volume: pd.Series | None = None,
    lsma_offset: int = 0,
) -> pd.Series:
    """One moving average from the r2 script. ``ma`` is case-insensitive."""
    if length < 1:
        raise ValueError("length must be at least 1")
    kind = _MA_ALIASES.get(ma.upper())
    if kind is None:
        known = ", ".join(MA_TYPES)
        raise ValueError(f"unknown ma {ma!r}; choose from {known}")
    values = source.astype(float)
    if kind == "SMA":
        return values.rolling(length).mean()
    if kind == "EMA":
        return pd.Series(_ema(values.to_numpy(), length), index=source.index)
    if kind == "WMA":
        return _wma(values, length)
    if kind == "VWMA":
        if volume is None:
            raise ValueError("VWMA needs a volume series")
        return _vwma(values, volume, length)
    if kind == "SMMA":
        return pd.Series(_smma(values.to_numpy(), length), index=source.index)
    if kind == "DEMA":
        once = _ema(values.to_numpy(), length)
        twice = _ema(once, length)
        return pd.Series(2.0 * once - twice, index=source.index)
    if kind == "HullMA":
        half = max(1, int(length / 2))
        hull_length = max(1, int(round(length**0.5)))
        raw = 2.0 * _wma(values, half) - _wma(values, length)
        return _wma(raw, hull_length)
    return _linreg(values, length, lsma_offset)


def price_channel(
    data: pd.DataFrame,
    length: int = 50,
    multiplier: float = 1.0,
    ma: str = "SMA",
    bands: int = 5,
    lsma_offset: int = 0,
) -> pd.DataFrame:
    """High-Low Difference Channels on an OHLC frame.

    ``data`` needs ``high`` and ``low``. ``volume`` is required for VWMA.
    The result keeps ``data``'s index and has ``mid``, ``width``,
    ``center_upper``, ``center_lower``, then ``up_1``..``up_n`` and
    ``down_1``..``down_n``.
    """
    if multiplier < 0:
        raise ValueError("multiplier must be >= 0")
    if bands < 0:
        raise ValueError("bands must be >= 0")
    for column in ("high", "low"):
        if column not in data.columns:
            raise ValueError(f"data is missing {column}")
    volume = data["volume"] if "volume" in data.columns else None
    high_ma = moving_average(data["high"], length, ma, volume, lsma_offset)
    low_ma = moving_average(data["low"], length, ma, volume, lsma_offset)
    hl2 = (data["high"].astype(float) + data["low"].astype(float)) / 2.0
    mid = moving_average(hl2, length, ma, volume, lsma_offset)
    width = (high_ma - low_ma) * float(multiplier)
    out = pd.DataFrame(
        {
            "mid": mid,
            "width": width,
            "center_upper": mid + width / 2.0,
            "center_lower": mid - width / 2.0,
        },
        index=data.index,
    )
    for band in range(1, bands + 1):
        out[f"up_{band}"] = mid + width * band
        out[f"down_{band}"] = mid - width * band
    return out


def futures_feather(data_dir: Path, pair: str, timeframe: str) -> Path:
    """Map ``BTC`` or ``BTC/USDT:USDT`` onto freqtrade's futures feather name."""
    token = pair.upper().replace(":USDT", "").replace("/", "_")
    if token.count("_") == 0:
        token = f"{token}_USDT_USDT"
    elif token.count("_") == 1:
        token = f"{token}_USDT"
    return data_dir / f"{token}-{timeframe}-futures.feather"


def load_ohlcv(pair: str = "BTC", timeframe: str = "5m", data_dir: Path | None = None) -> pd.DataFrame:
    path = futures_feather(data_dir or _DEFAULT_DATA, pair, timeframe)
    if not path.is_file():
        raise FileNotFoundError(path)
    frame = pd.read_feather(path)
    return frame.sort_values("date").reset_index(drop=True)


def canvas_window(
    frame: pd.DataFrame,
    days: int = 5,
    max_length: int = 200,
    start: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, int, str]:
    """OHLC rows for the canvas, including warmup so the longest SMA is valid.

    Returns the sliced frame, the warmup row count, and the display span label.
    """
    if "date" not in frame.columns:
        raise ValueError("candles need a date column")
    if days < 1:
        raise ValueError("days must be at least 1")
    if max_length < 1:
        raise ValueError("max_length must be at least 1")
    dates = pd.to_datetime(frame["date"], utc=True)
    if start is None:
        start = dates.iloc[-1].floor("D") - pd.Timedelta(days=days - 1)
    else:
        start = pd.Timestamp(start)
        if start.tzinfo is None:
            start = start.tz_localize("UTC")
        else:
            start = start.tz_convert("UTC")
    pos = int(dates.searchsorted(start))
    begin = pos - (max_length - 1)
    if pos >= len(frame) or begin < 0:
        raise ValueError(f"not enough candles before {start} for max_length={max_length}")
    sliced = frame.iloc[begin:].copy()
    warm = pos - begin
    display = sliced.iloc[warm:]
    span = (
        f"{pd.Timestamp(display['date'].iloc[0]).strftime('%Y-%m-%d %H:%M')} – "
        f"{pd.Timestamp(display['date'].iloc[-1]).strftime('%Y-%m-%d %H:%M')} UTC"
    )
    return sliced, warm, span


def format_pack(frame: pd.DataFrame) -> str:
    """Delta-encoded OHLC in tenths of a USDT, continuous 5-minute bars only."""
    dates = pd.to_datetime(frame["date"], utc=True)
    steps = dates.diff().dt.total_seconds().iloc[1:]
    if len(steps) and not bool((steps == 300).all()):
        raise ValueError("canvas pack expects uninterrupted 5-minute bars")
    pieces: list[str] = []
    prev: tuple[int, int, int, int] | None = None
    for row in frame.itertuples(index=False):
        cur = (
            int(round(float(row.open) * 10)),
            int(round(float(row.high) * 10)),
            int(round(float(row.low) * 10)),
            int(round(float(row.close) * 10)),
        )
        if prev is None:
            pieces.append(f"{cur[0]},{cur[1]},{cur[2]},{cur[3]}")
        else:
            pieces.append(
                f"{cur[0] - prev[0]},{cur[1] - prev[1]},{cur[2] - prev[2]},{cur[3] - prev[3]}"
            )
        prev = cur
    body = ";".join(pieces)
    literals = [json.dumps(body[i : i + 120]) for i in range(0, len(body), 120)]
    # An array, not a long `+` chain. A chain of this size overflows the canvas compiler.
    return "const PACK_PARTS = [\n  " + ",\n  ".join(literals) + ",\n];"


def render_data_block(frame: pd.DataFrame, warm: int, span: str) -> str:
    opened = pd.Timestamp(frame.iloc[0]["date"])
    if opened.tzinfo is None:
        opened = opened.tz_localize("UTC")
    else:
        opened = opened.tz_convert("UTC")
    return (
        "// @price-channel-data:start\n"
        "// K 线由 user_data/strategies/ChannelDetect/_gen_price_channel.py 写入。\n"
        f'const T0 = "{opened.strftime("%Y-%m-%dT%H:%M:%SZ")}";\n'
        "const STEP_MIN = 5;\n"
        f"const WARM = {warm};\n"
        f'const SPAN = "{span}";\n'
        f"{format_pack(frame)}\n"
        "// @price-channel-data:end\n"
    )


def default_canvas() -> Path:
    name = _CANVAS_NAME
    candidates = [
        Path("/canvases") / name,
        Path.home()
        / ".cursor/projects/Users-shaneson-Github-trade-freqtrade/canvases"
        / name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return candidates[-1]


def update_canvas(canvas_path: Path, frame: pd.DataFrame, warm: int, span: str) -> None:
    """Replace the generated candle block in the existing price-channel canvas."""
    block = render_data_block(frame, warm, span)
    text = canvas_path.read_text()
    if _BLOCK_RE.search(text):
        text = _BLOCK_RE.sub(lambda _match: block, text, count=1)
    else:
        text = re.sub(r"type Raw = \[string, number, number, number, number\];\n\n", "", text, count=1)
        text = re.sub(
            r"// K 线由 user_data/strategies/ChannelDetect/_gen_price_channel.py 写入。\n",
            "",
            text,
            count=1,
        )
        text = re.sub(r"const WARM = \d+;\n", "", text, count=1)
        text = re.sub(r'const SPAN = ".*?";\n', "", text, count=1)
        if not _BARS_RE.search(text):
            raise ValueError(f"{canvas_path} is missing the price-channel data block")
        text = _BARS_RE.sub("", text, count=1)
        needle = "const OPEN_BARS = 144;\n"
        if needle not in text:
            raise ValueError(f"{canvas_path} is missing OPEN_BARS")
        text = text.replace(needle, block + "\n" + needle, 1)
    canvas_path.write_text(text)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Refresh the BTC Price Channel canvas, or print channel levels.")
    parser.add_argument("--pair", default="BTC")
    parser.add_argument("--timeframe", default="5m")
    parser.add_argument("--days", type=int, default=5, help="Calendar days ending at the last candle. 730 is two years.")
    parser.add_argument("--start", default=None, help="UTC start of the display window, e.g. 2026-09-19.")
    parser.add_argument("--max-length", type=int, default=200, help="Warmup bars kept before the window.")
    parser.add_argument("--length", type=int, default=50)
    parser.add_argument("--multiplier", type=float, default=1.0)
    parser.add_argument("--ma", default="SMA", choices=sorted(_MA_ALIASES))
    parser.add_argument("--data-dir", type=Path, default=_DEFAULT_DATA)
    parser.add_argument("--canvas", type=Path, default=None)
    parser.add_argument("--no-canvas", action="store_true", help="Print the latest levels and skip the canvas.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    frame = load_ohlcv(args.pair, args.timeframe, args.data_dir)
    levels = price_channel(frame, length=args.length, multiplier=args.multiplier, ma=args.ma)
    last = levels.dropna().iloc[-1]
    candle = frame.loc[last.name]
    print(
        f"{args.pair} {args.timeframe} {args.ma} length={args.length} multiplier={args.multiplier}"
    )
    print(
        f"last {pd.Timestamp(candle['date'])} close={float(candle['close']):.1f} "
        f"mid={float(last['mid']):.1f} width={float(last['width']):.1f} "
        f"center={float(last['center_lower']):.1f}..{float(last['center_upper']):.1f}"
    )
    if args.no_canvas:
        return 0
    start = pd.Timestamp(args.start) if args.start else None
    window, warm, span = canvas_window(frame, days=args.days, max_length=args.max_length, start=start)
    canvas_path = args.canvas or default_canvas()
    update_canvas(canvas_path, window, warm, span)
    print(f"canvas {canvas_path} warm={warm} {span} rows={len(window)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
