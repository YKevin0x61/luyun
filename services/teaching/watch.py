"""播放会话与观看统计（ADR 0161）。

一行 `teaching_watch_sessions` = 一次播放。手机看视频时接个电话再回来，不该涨一次
「观看次数」，所以**同一员工、同一版本、距上次事件 ≤30 分钟**的会话直接复用；
判据是 `last_event_at`，不是 `started_at`。

上报协议（前端每 15 秒一次，**上报累计区间而不是增量**）：

* `intervals` 是这个会话已经看过的全部区间 `[[起毫秒, 止毫秒], ...]`，服务端与库里
  已有的做并集 —— 重发、乱序、丢一次包都不会把覆盖算多。
* 完播判据 = 合并后覆盖 ≥ 版本时长的 90%（`intervals.COMPLETE_RATIO`），**只升不降**：
  用户来回拖动也不会把「已学习」洗掉。
* `covered_ms` 每次上报由服务端重算，统计只读这一列，不反复 unnest JSONB。

统计口径（ADR 0161）：

* 次数 = 会话数；时长 = Σ`covered_ms`（媒体时间，不是墙钟）。
* 完播率 = 已学人数 ÷ 看过人数（分母是「看过」的人，不是全店）。
* 人群 = `hygiene_employees` 里 approved = 1 且 disabled = 0 的在册员工；
  管理端是共享账号（没有 employee_id），本来就不落行，所以天然不计入。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import intervals as iv
from .store import (
    ACTIVE,
    TeachingError,
    TeachingStore,
    V_READY,
    watch_state,
)

RESUME_GAP_MINUTES = 30
SESSION_LIST_LIMIT = 200
HEAT_SEGMENTS = 20

# 参数走 text 再转日期：调用方传的是 ISO 字符串（date.isoformat()），而 ?::date
# 会让 asyncpg 把参数声明成 date 类型、拒绝字符串（DataError: 'str' object has no
# attribute 'toordinal'）。多包一层 ::text，PG 侧类型推导就按文本收。
_DAY_START = "(((?::text)::date)::timestamp AT TIME ZONE 'Asia/Shanghai')"
_DAY_END = "((((?::text)::date) + 1)::timestamp AT TIME ZONE 'Asia/Shanghai')"


def _decode_covered(value: Any) -> List[List[int]]:
    if value is None:
        return []
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
    if not isinstance(value, (list, tuple)):
        return []
    out: List[List[int]] = []
    for item in value:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                out.append([int(item[0]), int(item[1])])
            except (TypeError, ValueError):
                continue
    return out


def _parse_day(value: Any, *, fallback: Optional[date] = None) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        if fallback is not None:
            return fallback
        raise TeachingError("invalid", "日期不能为空")
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError as exc:
        raise TeachingError("invalid", "日期格式应为 YYYY-MM-DD") from exc


def resolve_range(start: Any, end: Any) -> Tuple[date, date]:
    """把接口上的两个日期参数收成 (起, 止) 含首尾；止早于起时对调。"""
    today = date.today()
    start_day = _parse_day(start, fallback=today)
    end_day = _parse_day(end, fallback=start_day)
    if end_day < start_day:
        start_day, end_day = end_day, start_day
    return start_day, end_day


def _session_shape(row: Dict[str, Any], duration_ms: int) -> Dict[str, Any]:
    covered_ms = int(row.get("covered_ms") or 0)
    position_ms = int(row.get("position_ms") or 0)
    return {
        "session_id": int(row["id"]),
        "video_id": int(row["video_id"]),
        "version_id": int(row["version_id"]),
        "started_at": row.get("started_at"),
        "last_event_at": row.get("last_event_at"),
        "ended_at": row.get("ended_at"),
        "covered_ms": covered_ms,
        "duration_ms": int(duration_ms or 0),
        "position_ms": position_ms,
        "completed": bool(row.get("completed")),
        "wall_seconds": int(row.get("wall_seconds") or 0),
        "state": watch_state(
            covered_ms=covered_ms, duration_ms=duration_ms, position_ms=position_ms
        ),
    }


async def _load_duration(store: TeachingStore, version_id: int) -> int:
    version = await store.get_version(version_id)
    return int(version.get("duration_ms") or 0)


async def _fetch_session(
    store: TeachingStore, *, session_id: int, employee_id: int
) -> Dict[str, Any]:
    row = await store._one(
        "SELECT * FROM teaching_watch_sessions WHERE id = ? AND employee_id = ?",
        (int(session_id), int(employee_id)),
    )
    if not row:
        raise TeachingError("not_found", "没有这次播放记录")
    return row


def _video_head(video: Dict[str, Any], version: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": video["id"],
        "title": video.get("title") or "",
        "dish_name": video.get("dish_name") or "",
        "summary": video.get("summary") or "",
        "version_id": version["id"],
        "version_no": version.get("version_no") or 0,
        "duration_ms": int(version.get("duration_ms") or 0),
        "cover_rel_path": version.get("cover_rel_path") or "",
    }


async def start_watch(
    store: TeachingStore,
    *,
    video_id: int,
    employee_id: int,
    version_id: Optional[int] = None,
) -> Dict[str, Any]:
    """开始（或续上）一次播放。返回会话现状 + 续播位置。

    `version_id` 只给培训章节用：课程冻结在某个旧版本时，观看数据必须记在那
    个版本上，否则培训进度永远对不上（视频换版不会影响已发布的课程）。
    """
    if not employee_id:
        raise TeachingError("invalid", "只有员工账号会记录观看数据")

    video = await store.get_video(video_id)
    if video.get("status") != ACTIVE:
        raise TeachingError("not_found", "这条视频已下架")
    if version_id:
        version = await store.get_version(int(version_id))
        if int(version.get("video_id") or 0) != int(video_id):
            raise TeachingError("invalid", "这个版本不属于这条视频")
    else:
        version_id = video.get("current_version_id")
        if not version_id:
            raise TeachingError("no_video", "这条视频还没有可看的版本")
        version = await store.get_version(int(version_id))
    if version.get("status") != V_READY:
        raise TeachingError("not_ready", "这个版本还在处理中，稍后再看")
    duration_ms = int(version.get("duration_ms") or 0)

    existing = await store._one(
        f"""
        SELECT * FROM teaching_watch_sessions
         WHERE employee_id = ? AND version_id = ?
           AND ended_at IS NULL
           AND last_event_at > NOW() - INTERVAL '{int(RESUME_GAP_MINUTES)} minutes'
         ORDER BY last_event_at DESC
         LIMIT 1
        """,
        (int(employee_id), int(version_id)),
    )
    if existing:
        await store._write(
            "UPDATE teaching_watch_sessions SET last_event_at = NOW() WHERE id = ?",
            (int(existing["id"]),),
        )
        existing["last_event_at"] = await _now(store)
        payload = _session_shape(existing, duration_ms)
        payload["resume"] = True
        payload["video"] = _video_head(video, version)
        payload["my"] = await _my_shape(store, employee_id, int(version_id), duration_ms)
        return payload

    cur = await store._conn.execute(
        """
        INSERT INTO teaching_watch_sessions
            (tenant_id, video_id, version_id, employee_id, started_at, last_event_at)
        VALUES (1, ?, ?, ?, NOW(), NOW())
        RETURNING *
        """,
        (int(video_id), int(version_id), int(employee_id)),
    )
    created = dict(await cur.fetchone())
    await store._conn.commit()
    payload = _session_shape(created, duration_ms)
    payload["resume"] = False
    payload["video"] = _video_head(video, version)
    payload["my"] = await _my_shape(store, employee_id, int(version_id), duration_ms)
    return payload


async def _my_shape(
    store: TeachingStore, employee_id: int, version_id: int, duration_ms: int
) -> Dict[str, Any]:
    """员工在这个版本上的**视频级**累计，形状与详情接口的 `my` 一致。

    播放器拿它刷新「已看 / 已学完」，这样新会话从 0 起也不会把旧进度盖掉。
    """
    states = await store.my_states(int(employee_id), [int(version_id)])
    state = states.get(int(version_id)) or {}
    covered_ms = int(state.get("covered_ms") or 0)
    completed = bool(state.get("completed"))
    return {
        "covered_ms": covered_ms,
        "position_ms": int(state.get("position_ms") or 0),
        "completed": completed,
        "last_at": state.get("last_at"),
        "state": (
            "learned" if completed else ("partial" if covered_ms > 0 else "untouched")
        ),
        "coverage": round(covered_ms / duration_ms, 4) if duration_ms else 0.0,
    }


async def _now(store: TeachingStore) -> Any:
    row = await store._one("SELECT NOW() AS now")
    return row.get("now")


async def report_watch(
    store: TeachingStore,
    *,
    session_id: int,
    employee_id: int,
    covered: Optional[Iterable[Any]] = None,
    position_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """累计区间上报；覆盖只增不减，「已学习」一旦达成就不会再掉。"""
    row = await _fetch_session(store, session_id=session_id, employee_id=employee_id)
    duration_ms = await _load_duration(store, int(row["version_id"]))

    if row.get("ended_at") is not None:
        gap = await store._one(
            f"SELECT (NOW() - last_event_at) < INTERVAL '{int(RESUME_GAP_MINUTES)} minutes' AS fresh "
            "FROM teaching_watch_sessions WHERE id = ?",
            (int(session_id),),
        )
        if not gap.get("fresh"):
            raise TeachingError("session_closed", "这次播放已结束，请重新打开视频")
        await store._write(
            "UPDATE teaching_watch_sessions SET ended_at = NULL WHERE id = ?", (int(session_id),)
        )

    existing = _decode_covered(row.get("covered"))
    merged = iv.merge_intervals(existing, list(covered or []), duration_ms=duration_ms)
    covered_ms = iv.total_ms(merged)
    completed = bool(row.get("completed")) or iv.is_completed(merged, duration_ms)
    new_position = (
        int(row.get("position_ms") or 0) if position_ms is None else max(0, int(position_ms))
    )

    await store._write(
        """
        UPDATE teaching_watch_sessions
           SET covered = ?::jsonb,
               covered_ms = ?,
               position_ms = ?,
               completed = ?,
               last_event_at = NOW(),
               wall_seconds = GREATEST(
                   wall_seconds,
                   EXTRACT(EPOCH FROM (NOW() - started_at))::int
               )
         WHERE id = ?
        """,
        (json.dumps(merged), covered_ms, new_position, completed, int(session_id)),
    )
    fresh = await _fetch_session(store, session_id=session_id, employee_id=employee_id)
    payload = _session_shape(fresh, duration_ms)
    payload["my"] = await _my_shape(
        store, int(employee_id), int(fresh["version_id"]), duration_ms
    )
    return payload


async def end_watch(
    store: TeachingStore,
    *,
    session_id: int,
    employee_id: int,
    covered: Optional[Iterable[Any]] = None,
    position_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """闭合并结束一次播放；已结束的直接回现状（重复关闭不算新会话）。"""
    row = await _fetch_session(store, session_id=session_id, employee_id=employee_id)
    duration_ms = await _load_duration(store, int(row["version_id"]))

    if row.get("ended_at") is None:
        existing = _decode_covered(row.get("covered"))
        merged = iv.merge_intervals(existing, list(covered or []), duration_ms=duration_ms)
        covered_ms = iv.total_ms(merged)
        completed = bool(row.get("completed")) or iv.is_completed(merged, duration_ms)
        new_position = (
            int(row.get("position_ms") or 0) if position_ms is None else max(0, int(position_ms))
        )
        await store._write(
            """
            UPDATE teaching_watch_sessions
               SET covered = ?::jsonb,
                   covered_ms = ?,
                   position_ms = ?,
                   completed = ?,
                   ended_at = NOW(),
                   last_event_at = NOW(),
                   wall_seconds = GREATEST(
                       wall_seconds,
                       EXTRACT(EPOCH FROM (NOW() - started_at))::int
                   )
             WHERE id = ?
            """,
            (json.dumps(merged), covered_ms, new_position, completed, int(session_id)),
        )
        row = await _fetch_session(store, session_id=session_id, employee_id=employee_id)
    return _session_shape(row, duration_ms)


# ── 统计（管理端「数据记录」页） ─────────────────────────────────

async def summary(store: TeachingStore, *, start: Any, end: Any) -> Dict[str, Any]:
    start_day, end_day = resolve_range(start, end)
    args = (start_day.isoformat(), end_day.isoformat())
    totals = await store._one(
        f"""
        SELECT COUNT(*) AS sessions,
               COUNT(DISTINCT employee_id) AS viewers,
               COUNT(DISTINCT employee_id) FILTER (WHERE completed) AS learners,
               COALESCE(SUM(covered_ms), 0) AS covered_ms,
               COALESCE(SUM(wall_seconds), 0) AS wall_seconds
          FROM teaching_watch_sessions
         WHERE started_at >= {_DAY_START} AND started_at < {_DAY_END}
        """,
        args,
    )
    roster = await store._one(
        "SELECT COUNT(*) AS n FROM hygiene_employees WHERE approved = 1 AND disabled = 0"
    )
    videos = await store._one(
        "SELECT COUNT(*) AS n FROM teaching_videos WHERE tenant_id = 1 AND status = ?",
        (ACTIVE,),
    )
    daily = await store._all(
        f"""
        SELECT to_char((started_at AT TIME ZONE 'Asia/Shanghai')::date, 'YYYY-MM-DD') AS day,
               COUNT(*) AS sessions,
               COUNT(DISTINCT employee_id) AS viewers,
               COALESCE(SUM(covered_ms), 0) AS covered_ms
          FROM teaching_watch_sessions
         WHERE started_at >= {_DAY_START} AND started_at < {_DAY_END}
         GROUP BY 1
         ORDER BY 1
        """,
        args,
    )
    viewers = int(totals.get("viewers") or 0)
    learners = int(totals.get("learners") or 0)
    return {
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
        "sessions": int(totals.get("sessions") or 0),
        "viewers": viewers,
        "learners": learners,
        "completion_rate": round(learners / viewers, 4) if viewers else 0.0,
        "covered_ms": int(totals.get("covered_ms") or 0),
        "wall_seconds": int(totals.get("wall_seconds") or 0),
        "roster": int(roster.get("n") or 0),
        "videos": int(videos.get("n") or 0),
        "daily": [
            {
                "day": item.get("day"),
                "sessions": int(item.get("sessions") or 0),
                "viewers": int(item.get("viewers") or 0),
                "covered_ms": int(item.get("covered_ms") or 0),
            }
            for item in daily
        ],
    }


async def by_video(store: TeachingStore, *, start: Any, end: Any) -> List[Dict[str, Any]]:
    start_day, end_day = resolve_range(start, end)
    rows = await store._all(
        f"""
        WITH agg AS (
            SELECT video_id,
                   COUNT(*) AS sessions,
                   COUNT(DISTINCT employee_id) AS viewers,
                   COUNT(DISTINCT employee_id) FILTER (WHERE completed) AS learners,
                   COALESCE(SUM(covered_ms), 0) AS covered_ms
              FROM teaching_watch_sessions
             WHERE started_at >= {_DAY_START} AND started_at < {_DAY_END}
             GROUP BY video_id
        )
        SELECT v.id, v.dish_name, v.title, v.status, v.station_slugs, v.tags,
               ver.id AS ver_id, ver.version_no, ver.duration_ms, ver.status AS ver_status,
               COALESCE(agg.sessions, 0) AS sessions,
               COALESCE(agg.viewers, 0) AS viewers,
               COALESCE(agg.learners, 0) AS learners,
               COALESCE(agg.covered_ms, 0) AS covered_ms
          FROM teaching_videos v
          LEFT JOIN agg ON agg.video_id = v.id
          LEFT JOIN teaching_video_versions ver ON ver.id = v.current_version_id
         WHERE v.tenant_id = 1
         ORDER BY COALESCE(agg.covered_ms, 0) DESC, v.dish_name ASC, v.title ASC
        """,
        (start_day.isoformat(), end_day.isoformat()),
    )
    # 平均覆盖 = 每个看过当前版本的人，把各次会话的区间并起来算覆盖率，再取平均。
    # 不能拿「总覆盖毫秒 / (人数 × 时长)」——同一个人反复看会把比率推到 100% 以上。
    sessions = await store._all(
        f"""
        SELECT video_id, employee_id, version_id, covered
          FROM teaching_watch_sessions
         WHERE started_at >= {_DAY_START} AND started_at < {_DAY_END}
        """,
        (start_day.isoformat(), end_day.isoformat()),
    )
    current = {
        int(row["id"]): (
            int(row["ver_id"]) if row.get("ver_id") else None,
            int(row.get("duration_ms") or 0),
        )
        for row in rows
    }
    merged: Dict[int, Dict[int, List[List[int]]]] = {}
    for row in sessions:
        video_id = int(row["video_id"])
        ver_id, duration = current.get(video_id, (None, 0))
        if not ver_id or int(row.get("version_id") or 0) != ver_id:
            continue
        bucket = merged.setdefault(video_id, {})
        employee_id = int(row.get("employee_id") or 0)
        bucket[employee_id] = iv.merge_intervals(
            bucket.get(employee_id, []),
            _decode_covered(row.get("covered")),
            duration_ms=duration,
        )

    out: List[Dict[str, Any]] = []
    for row in rows:
        viewers = int(row.get("viewers") or 0)
        learners = int(row.get("learners") or 0)
        duration_ms = int(row.get("duration_ms") or 0)
        covered_ms = int(row.get("covered_ms") or 0)
        per_viewer = merged.get(int(row["id"])) or {}
        if per_viewer and duration_ms > 0:
            rates = [
                min(1.0, iv.total_ms(pair) / duration_ms)
                for pair in per_viewer.values()
            ]
            avg_covered_rate = round(sum(rates) / len(rates), 4)
        else:
            avg_covered_rate = 0.0
        out.append(
            {
                "video_id": int(row["id"]),
                "dish_name": row.get("dish_name") or "",
                "title": row.get("title") or "",
                "status": row.get("status") or "",
                "station_slugs": list(row.get("station_slugs") or []),
                "tags": list(row.get("tags") or []),
                "version_id": int(row["ver_id"]) if row.get("ver_id") else None,
                "version_no": int(row.get("version_no") or 0),
                "version_status": row.get("ver_status") or "",
                "duration_ms": duration_ms,
                "sessions": int(row.get("sessions") or 0),
                "viewers": viewers,
                "learners": learners,
                "completion_rate": round(learners / viewers, 4) if viewers else 0.0,
                "covered_ms": covered_ms,
                "avg_covered_rate": avg_covered_rate,
            }
        )
    return out


async def by_people(store: TeachingStore, *, start: Any, end: Any) -> List[Dict[str, Any]]:
    """按人：时间段内看了多少 + 至今已学的条数（按当前版本算）。"""
    start_day, end_day = resolve_range(start, end)
    rows = await store._all(
        f"""
        WITH cur AS (
            SELECT id AS video_id, current_version_id AS version_id
              FROM teaching_videos
             WHERE tenant_id = 1 AND status = ? AND current_version_id IS NOT NULL
        ),
        learned AS (
            SELECT s.employee_id, COUNT(DISTINCT s.video_id) AS learned
              FROM teaching_watch_sessions s
              JOIN cur ON cur.video_id = s.video_id AND cur.version_id = s.version_id
             WHERE s.completed
             GROUP BY s.employee_id
        ),
        act AS (
            SELECT employee_id,
                   COUNT(*) AS sessions,
                   COUNT(DISTINCT video_id) AS videos,
                   COALESCE(SUM(covered_ms), 0) AS covered_ms,
                   MAX(last_event_at) AS last_at
              FROM teaching_watch_sessions
             WHERE started_at >= {_DAY_START} AND started_at < {_DAY_END}
             GROUP BY employee_id
        )
        SELECT e.id, e.name, e.job_title, e.job_rank,
               COALESCE(act.sessions, 0) AS sessions,
               COALESCE(act.videos, 0) AS videos,
               COALESCE(act.covered_ms, 0) AS covered_ms,
               act.last_at,
               COALESCE(learned.learned, 0) AS learned
          FROM hygiene_employees e
          LEFT JOIN act ON act.employee_id = e.id
          LEFT JOIN learned ON learned.employee_id = e.id
         WHERE e.approved = 1 AND e.disabled = 0
         ORDER BY COALESCE(act.covered_ms, 0) DESC, e.name ASC
        """,
        (ACTIVE, start_day.isoformat(), end_day.isoformat()),
    )
    total_videos = await store._one(
        "SELECT COUNT(*) AS n FROM teaching_videos WHERE tenant_id = 1 AND status = ?",
        (ACTIVE,),
    )
    total = int(total_videos.get("n") or 0)
    out: List[Dict[str, Any]] = []
    for row in rows:
        learned = int(row.get("learned") or 0)
        out.append(
            {
                "employee_id": int(row["id"]),
                "name": row.get("name") or "",
                "job_title": row.get("job_title") or "",
                "job_rank": row.get("job_rank") or "",
                "sessions": int(row.get("sessions") or 0),
                "videos": int(row.get("videos") or 0),
                "covered_ms": int(row.get("covered_ms") or 0),
                "last_at": row.get("last_at"),
                "learned": learned,
                "pending": max(0, total - learned),
            }
        )
    return out


async def video_heat(
    store: TeachingStore, *, video_id: int, start: Any, end: Any
) -> Dict[str, Any]:
    """把这条视频的版本时长切 20 段，算每段平均被看得多全（1 = 每次都看全）。"""
    start_day, end_day = resolve_range(start, end)
    video = await store.get_video(video_id)
    versions = {
        int(v["id"]): int(v.get("duration_ms") or 0) for v in await store.versions_of(video_id)
    }
    rows = await store._all(
        f"""
        SELECT version_id, covered FROM teaching_watch_sessions
         WHERE video_id = ? AND started_at >= {_DAY_START} AND started_at < {_DAY_END}
        """,
        (int(video_id), start_day.isoformat(), end_day.isoformat()),
    )
    duration_ms = int(versions.get(int(video.get("current_version_id") or 0)) or 0)
    if not duration_ms and versions:
        duration_ms = max(list(versions.values()) or [0])

    buckets = [0.0] * HEAT_SEGMENTS
    counted = 0
    if duration_ms > 0:
        seg_ms = duration_ms / HEAT_SEGMENTS
        for row in rows:
            spans = iv.merge_intervals(
                [], _decode_covered(row.get("covered")), duration_ms=duration_ms
            )
            if not spans:
                continue
            counted += 1
            for left, right in spans:
                first = int(left // seg_ms)
                last = int((right - 1) // seg_ms) if right > left else first
                if last > HEAT_SEGMENTS - 1:
                    last = HEAT_SEGMENTS - 1
                for idx in range(max(0, first), min(HEAT_SEGMENTS - 1, last) + 1):
                    lo = idx * seg_ms
                    hi = min(duration_ms, lo + seg_ms)
                    overlap = max(0.0, min(right, hi) - max(left, lo))
                    if seg_ms > 0:
                        buckets[idx] += overlap / seg_ms
        buckets = (
            [round(min(1.0, value / counted), 4) for value in buckets]
            if counted
            else [0.0] * HEAT_SEGMENTS
        )

    segments = []
    if duration_ms > 0:
        seg_ms = duration_ms / HEAT_SEGMENTS
        for idx, ratio in enumerate(buckets):
            segments.append(
                {
                    "index": idx,
                    "from_ms": int(round(idx * seg_ms)),
                    "to_ms": int(round(min(duration_ms, (idx + 1) * seg_ms))),
                    "ratio": ratio,
                }
            )
    return {
        "video_id": int(video_id),
        "title": video.get("title") or "",
        "dish_name": video.get("dish_name") or "",
        "duration_ms": duration_ms,
        "segments": segments,
        "sessions": counted,
    }


async def video_sessions(
    store: TeachingStore,
    *,
    video_id: int,
    start: Any,
    end: Any,
    limit: int = SESSION_LIST_LIMIT,
) -> List[Dict[str, Any]]:
    start_day, end_day = resolve_range(start, end)
    rows = await store._all(
        f"""
        SELECT s.id, s.employee_id, s.version_id, s.started_at, s.last_event_at, s.ended_at,
               s.covered_ms, s.position_ms, s.completed, s.wall_seconds,
               e.name AS employee_name, e.job_title, e.job_rank,
               ver.version_no, ver.duration_ms
          FROM teaching_watch_sessions s
          LEFT JOIN hygiene_employees e ON e.id = s.employee_id
          LEFT JOIN teaching_video_versions ver ON ver.id = s.version_id
         WHERE s.video_id = ?
           AND s.started_at >= {_DAY_START} AND s.started_at < {_DAY_END}
         ORDER BY s.started_at DESC
         LIMIT ?
        """,
        (int(video_id), start_day.isoformat(), end_day.isoformat(), int(limit)),
    )
    out: List[Dict[str, Any]] = []
    for row in rows:
        duration_ms = int(row.get("duration_ms") or 0)
        covered_ms = int(row.get("covered_ms") or 0)
        out.append(
            {
                "session_id": int(row["id"]),
                "employee_id": int(row["employee_id"]),
                "employee_name": row.get("employee_name") or "",
                "job_title": row.get("job_title") or "",
                "job_rank": row.get("job_rank") or "",
                "version_id": int(row["version_id"]),
                "version_no": int(row.get("version_no") or 0),
                "started_at": row.get("started_at"),
                "last_event_at": row.get("last_event_at"),
                "ended_at": row.get("ended_at"),
                "covered_ms": covered_ms,
                "duration_ms": duration_ms,
                "coverage": round(covered_ms / duration_ms, 4) if duration_ms else 0.0,
                "position_ms": int(row.get("position_ms") or 0),
                "completed": bool(row.get("completed")),
                "wall_seconds": int(row.get("wall_seconds") or 0),
            }
        )
    return out


async def person_detail(
    store: TeachingStore, *, employee_id: int, start: Any, end: Any
) -> Dict[str, Any]:
    start_day, end_day = resolve_range(start, end)
    employee = await store._one(
        "SELECT id, name, job_title, job_rank FROM hygiene_employees WHERE id = ?",
        (int(employee_id),),
    )
    if not employee:
        raise TeachingError("not_found", "没有这名员工")

    rows = await store._all(
        f"""
        SELECT s.video_id, s.version_id, COUNT(*) AS sessions,
               COALESCE(SUM(s.covered_ms), 0) AS covered_ms,
               BOOL_OR(s.completed) AS completed,
               MAX(s.position_ms) AS position_ms,
               MAX(s.last_event_at) AS last_at
          FROM teaching_watch_sessions s
         WHERE s.employee_id = ?
           AND s.started_at >= {_DAY_START} AND s.started_at < {_DAY_END}
         GROUP BY s.video_id, s.version_id
         ORDER BY MAX(s.last_event_at) DESC
        """,
        (int(employee_id), start_day.isoformat(), end_day.isoformat()),
    )
    videos = {int(v["id"]): v for v in await store.list_videos(include_archived=True)}
    items = []
    for row in rows:
        video = videos.get(int(row["video_id"])) or {}
        version = video.get("version") or {}
        duration_ms = int(version.get("duration_ms") or 0)
        items.append(
            {
                "video_id": int(row["video_id"]),
                "version_id": int(row["version_id"]),
                "title": video.get("title") or "",
                "dish_name": video.get("dish_name") or "",
                "duration_ms": duration_ms,
                "sessions": int(row.get("sessions") or 0),
                "covered_ms": int(row.get("covered_ms") or 0),
                "completed": bool(row.get("completed")),
                "state": "learned" if row.get("completed") else "partial",
                "last_at": row.get("last_at"),
            }
        )
    return {
        "employee_id": int(employee["id"]),
        "name": employee.get("name") or "",
        "job_title": employee.get("job_title") or "",
        "job_rank": employee.get("job_rank") or "",
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
        "sessions": sum(item["sessions"] for item in items),
        "covered_ms": sum(item["covered_ms"] for item in items),
        "videos": items,
    }


async def learning_overview(
    store: TeachingStore, *, employee_id: int, start: Any, end: Any
) -> Dict[str, Any]:
    """员工「我的」那张窄卡片：本月学了几条 / 至今还欠几条 / 最近学的三条。"""
    start_day, end_day = resolve_range(start, end)
    args = (int(employee_id), start_day.isoformat(), end_day.isoformat())
    month = await store._one(
        f"""
        SELECT COUNT(DISTINCT video_id) AS videos,
               COUNT(*) AS sessions,
               COALESCE(SUM(covered_ms), 0) AS covered_ms
          FROM teaching_watch_sessions
         WHERE employee_id = ? AND completed
           AND started_at >= {_DAY_START} AND started_at < {_DAY_END}
        """,
        args,
    )
    learned_row = await store._one(
        """
        SELECT COUNT(DISTINCT s.video_id) AS n
          FROM teaching_watch_sessions s
          JOIN teaching_videos v ON v.id = s.video_id
         WHERE s.employee_id = ?
           AND s.completed
           AND v.status = ?
           AND v.current_version_id = s.version_id
        """,
        (int(employee_id), ACTIVE),
    )
    total_row = await store._one(
        "SELECT COUNT(*) AS n FROM teaching_videos WHERE tenant_id = 1 AND status = ?",
        (ACTIVE,),
    )
    recent = await store._all(
        f"""
        SELECT s.video_id, MAX(s.last_event_at) AS last_at,
               BOOL_OR(s.completed) AS completed,
               COALESCE(SUM(s.covered_ms), 0) AS covered_ms
          FROM teaching_watch_sessions s
         WHERE s.employee_id = ?
           AND s.started_at >= {_DAY_START} AND s.started_at < {_DAY_END}
         GROUP BY s.video_id
         ORDER BY MAX(s.last_event_at) DESC
         LIMIT 3
        """,
        args,
    )
    videos = {int(v["id"]): v for v in await store.list_videos()}
    recent_items = []
    for row in recent:
        video = videos.get(int(row["video_id"])) or {}
        recent_items.append(
            {
                "video_id": int(row["video_id"]),
                "title": video.get("title") or "",
                "dish_name": video.get("dish_name") or "",
                "completed": bool(row.get("completed")),
                "last_at": row.get("last_at"),
            }
        )
    total = int(total_row.get("n") or 0)
    learned = int(learned_row.get("n") or 0)
    return {
        "employee_id": int(employee_id),
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
        "month_videos": int(month.get("videos") or 0),
        "month_sessions": int(month.get("sessions") or 0),
        "month_covered_ms": int(month.get("covered_ms") or 0),
        "learned": learned,
        "total": total,
        "pending": max(0, total - learned),
        "recent": recent_items,
    }


__all__ = [
    "by_people",
    "by_video",
    "learning_overview",
    "end_watch",
    "person_detail",
    "report_watch",
    "resolve_range",
    "start_watch",
    "summary",
    "video_heat",
    "video_sessions",
    "RESUME_GAP_MINUTES",
    "HEAT_SEGMENTS",
]
