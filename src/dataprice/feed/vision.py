"""data.binance.vision 归档下载：月文件优先，月文件缺失回退日文件，校验和验证。

现货 BTC、任意现货标的、USD-M 主动成交三条回补共用这一层。

vision 的月文件有时延迟发布（实测 2026-11 月文件在 12-03 仍 404，而日文件齐全）。
月文件 404 时自动改拉该月的日文件（裁剪到窗口内）：

- 日文件补回了数据 → 月文件不算缺失，仍缺的日文件逐个记入跳过名单；
- 日文件也全缺（典型是新标的上市前的月份）→ 只记月文件名，不刷 30 条日文件噪声。

校验和不匹配仍然致命，不把坏包交给解析层。
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from dataprice.feed.binance_flow import archive_requests, vision_kline_url
from dataprice.timeutil import UTC, ensure_aware

log = logging.getLogger(__name__)

GetBytes = Callable[[str], bytes | None]
_MONTHLY_RE = re.compile(r"/monthly/klines/[^/]+/[^/]+/[^/]+-(\d{4})-(\d{2})\.zip$")


def fetch_archives(
    inst_id: str,
    freq: str,
    start: datetime,
    end: datetime,
    *,
    root: str,
    get_bytes: GetBytes,
    sleep_s: float = 0.05,
) -> tuple[list[tuple[str, bytes]], tuple[str, ...]]:
    """下载 ``[start, end)`` 的归档。返回 ``(url, blob)`` 列表和缺失文件名单。"""
    start = ensure_aware(start).astimezone(UTC)
    end = ensure_aware(end).astimezone(UTC)
    requests = archive_requests(inst_id, freq, start, end, root=root)
    blobs: list[tuple[str, bytes]] = []
    skipped: list[str] = []
    for index, (url, _required) in enumerate(requests):
        name = url.rsplit("/", 1)[-1]
        blob = get_bytes(url)
        if blob is None:
            match = _MONTHLY_RE.search(url)
            if match is not None:
                recovered, missed = _daily_fallback(
                    inst_id,
                    freq,
                    year=int(match.group(1)),
                    month=int(match.group(2)),
                    start=start,
                    end=end,
                    root=root,
                    get_bytes=get_bytes,
                    sleep_s=sleep_s,
                )
                if recovered:
                    log.info("%s 缺失，已用 %s 个日文件回补", name, len(recovered))
                    blobs.extend(recovered)
                    skipped.extend(missed)
                else:
                    skipped.append(name)
                    log.info("跳过缺失的 %s（日文件也没有）", name)
            else:
                skipped.append(name)
                log.info("跳过缺失的 %s", name)
        else:
            check_sha256(url, blob, get_bytes)
            blobs.append((url, blob))
            log.info("已读 %s (%s/%s)", name, index + 1, len(requests))
        if sleep_s > 0 and index + 1 < len(requests):
            time.sleep(sleep_s)
    return blobs, tuple(skipped)


def check_sha256(url: str, blob: bytes, get_bytes: GetBytes) -> None:
    """校验和文件缺失只记日志；不匹配则抛错，坏包不进解析层。"""
    checksum = get_bytes(url + ".CHECKSUM")
    if not checksum:
        log.info("没有校验文件，仍使用 %s", url.rsplit("/", 1)[-1])
        return
    expected = _checksum_hex(checksum)
    if expected is None:
        raise ValueError(f"无法读取校验和: {url}.CHECKSUM")
    actual = hashlib.sha256(blob).hexdigest()
    if actual != expected:
        raise ValueError(f"校验和不匹配: {url}")


def _daily_fallback(
    inst_id: str,
    freq: str,
    *,
    year: int,
    month: int,
    start: datetime,
    end: datetime,
    root: str,
    get_bytes: GetBytes,
    sleep_s: float,
) -> tuple[list[tuple[str, bytes]], list[str]]:
    month_start = datetime(year, month, 1, tzinfo=UTC)
    nxt = (
        month_start.replace(year=year + 1, month=1)
        if month == 12
        else month_start.replace(month=month + 1)
    )
    day = max(month_start, start.replace(hour=0, minute=0, second=0, microsecond=0))
    stop = min(nxt, end)
    recovered: list[tuple[str, bytes]] = []
    missed: list[str] = []
    while day < stop:
        url = vision_kline_url(inst_id, freq, day, monthly=False, root=root)
        name = url.rsplit("/", 1)[-1]
        blob = get_bytes(url)
        if blob is None:
            missed.append(name)
        else:
            check_sha256(url, blob, get_bytes)
            recovered.append((url, blob))
        if sleep_s > 0:
            time.sleep(sleep_s)
        day = day + timedelta(days=1)
    return recovered, missed


def _checksum_hex(payload: bytes) -> str | None:
    text = payload.decode("utf-8", errors="replace")
    for token in text.replace("\n", " ").split():
        if len(token) == 64 and all(char in "0123456789abcdefABCDEF" for char in token):
            return token.lower()
    return None
