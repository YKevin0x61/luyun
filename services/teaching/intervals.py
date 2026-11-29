"""观看覆盖区间：合并、裁剪、求和、判「已学习」。

服务端与前端各有一份同样的规则（ADR 0161）—— 前端那份只用来即时显示进度条与角标，
**准数在服务端**：每次上报都由这里重新合并、裁剪到 [0, 时长]，再落库。

区间是半开的 `[start, end)`，单位毫秒。规则：

* 只并「播放中真实经过」的段（暂停、切后台、拖动跳过都不算）—— 顺序由客户端保证；
* 相邻即合并（`end == next.start`），重叠当然也合并；
* 越界裁剪到 `[0, duration_ms]`；时长未知（0）时不裁剪；
* 一次最多存 `MAX_INTERVALS` 段，超了保留覆盖最长的那些段之后再合并。
"""

from __future__ import annotations

from typing import Iterable, List, Sequence

MAX_INTERVALS = 64
COMPLETE_RATIO = 0.9


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def normalize_intervals(raw: Iterable[Sequence[int]] | None) -> List[List[int]]:
    """丢掉非法 / 空段，统一成 `[[start, end], ...]`（不排序、不合并）。"""
    out: List[List[int]] = []
    for item in raw or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        start, end = _as_int(item[0]), _as_int(item[1])
        if end <= start:
            continue
        out.append([max(0, start), end])
    return out


def merge_intervals(
    existing: Iterable[Sequence[int]] | None,
    incoming: Iterable[Sequence[int]] | None = None,
    *,
    duration_ms: int = 0,
) -> List[List[int]]:
    """把两批区间并成一份：「排序 → 裁到 [0, 时长] → 相邻 / 重叠合并」。"""
    merged = normalize_intervals(existing) + normalize_intervals(incoming)
    limit = _as_int(duration_ms)
    if limit > 0:
        clipped: List[List[int]] = []
        for start, end in merged:
            if start >= limit:
                continue
            clipped.append([start, min(end, limit)])
        merged = [pair for pair in clipped if pair[1] > pair[0]]
    if not merged:
        return []
    merged.sort(key=lambda pair: (pair[0], pair[1]))
    out: List[List[int]] = [merged[0]]
    for start, end in merged[1:]:
        last = out[-1]
        if start <= last[1]:
            if end > last[1]:
                last[1] = end
        else:
            out.append([start, end])
    if len(out) > MAX_INTERVALS:
        # 段数超上限时保留覆盖最长的那些段，再按时间顺序合并 —— 宁可少几段零碎，
        # 也不要让一次恶意上报把 JSONB 撑大。
        keep = sorted(out, key=lambda pair: pair[1] - pair[0], reverse=True)[:MAX_INTERVALS]
        keep.sort(key=lambda pair: pair[0])
        return merge_intervals(keep, None, duration_ms=limit)
    return out


def total_ms(intervals: Iterable[Sequence[int]] | None) -> int:
    return sum(max(0, _as_int(end) - _as_int(start)) for start, end in normalize_intervals(intervals))


def coverage_ratio(intervals: Iterable[Sequence[int]] | None, duration_ms: int) -> float:
    limit = _as_int(duration_ms)
    if limit <= 0:
        return 0.0
    return min(1.0, total_ms(intervals) / float(limit))


def is_completed(intervals: Iterable[Sequence[int]] | None, duration_ms: int) -> bool:
    """已学习 = 覆盖 ≥ 90% 时长。89.9% 不算，90.0% 算（边界由测试钉住）。"""
    limit = _as_int(duration_ms)
    if limit <= 0:
        return False
    return total_ms(intervals) >= limit * COMPLETE_RATIO
