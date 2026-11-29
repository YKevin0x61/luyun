#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""教学视频的观看覆盖区间（ADR 0161）：合并、裁剪、90% 判定、段数上限。

纯函数，不碰数据库。服务端的准数全在这一层——前端那份只负责即时显示，
所以这里的边界（相邻算不算合并、90.0% 算不算学完）必须钉死。
"""

from services.teaching.intervals import (
    MAX_INTERVALS,
    is_completed,
    merge_intervals,
    normalize_intervals,
    total_ms,
)


def test_normalize_drops_illegal_and_empty_spans():
    assert normalize_intervals([[5, 5], [9, 3], [12], [], ["a", "b"], [0, 0]]) == []
    # 负数起点裁到 0，其余保留原样（排序与合并是下一步的事）
    assert normalize_intervals([[-40, 200]]) == [[0, 200]]


def test_merge_joins_touching_and_overlapping_spans():
    merged = merge_intervals([[0, 1000], [3000, 4000]], [[1000, 2500], [3900, 5000]])
    assert merged == [[0, 2500], [3000, 5000]]
    assert total_ms(merged) == 4500


def test_clip_to_duration_and_drop_beyond_end():
    merged = merge_intervals([[0, 5000], [9000, 12000]], None, duration_ms=10000)
    assert merged == [[0, 5000], [9000, 10000]]
    # 整段都在结尾之后的直接丢掉
    assert merge_intervals([[10000, 12000]], None, duration_ms=10000) == []


def test_unknown_duration_keeps_spans_unchanged():
    assert merge_intervals([[0, 10_000]], None, duration_ms=0) == [[0, 10_000]]


def test_completion_boundary_is_ninety_percent():
    # 9000 / 10000 正好 90%：算学完；少 1ms 不算
    assert is_completed([[0, 9000]], 10000) is True
    assert is_completed([[0, 8999]], 10000) is False
    # 时长未知时永远判不出「已学习」
    assert is_completed([[0, 5000]], 0) is False


def test_span_count_is_capped_by_keeping_longest():
    spans = [[i * 2000, i * 2000 + 1000] for i in range(MAX_INTERVALS + 6)]
    merged = merge_intervals(spans, None, duration_ms=140000)
    assert len(merged) == MAX_INTERVALS
    assert total_ms(merged) == MAX_INTERVALS * 1000
