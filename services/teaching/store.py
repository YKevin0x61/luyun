"""菜品教学视频：条目与版本的读写口（元数据那一半）。

写入口只有这一处（`services/teaching/store.py`），路由不直接拼 SQL。播放会话与统计
在 `watch.py`，转码队列在 `transcode.py`。

几条口径（ADR 0160 / 0161）：

* **一条视频 = 一道菜的一个做法**，`dish_name` 是自由文本，员工端按它分组。
* **换文件 = 加一个版本**，不新建视频；`current_version_id` 指向员工实际会看到的那一版。
* 整条视频只能**下架**（`status=archived`），不提供物理删除 —— 观看数据要留着。
* 单个旧版本可以**删文件**（`status=file_removed`，行留墓碑），当前版本不许删。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

from db_core.utils import CHINA_TZ

from . import paths as teaching_paths
from .intervals import is_completed, merge_intervals, total_ms

ACTIVE = "active"
ARCHIVED = "archived"

V_UPLOADING = "uploading"
V_TRANSCODING = "transcoding"
V_READY = "ready"
V_FAILED = "failed"
V_FILE_REMOVED = "file_removed"
VERSION_STATUSES = (V_UPLOADING, V_TRANSCODING, V_READY, V_FAILED, V_FILE_REMOVED)

STATE_UNTOUCHED = "untouched"
STATE_PARTIAL = "partial"
STATE_LEARNED = "learned"

DISH_NAME_MAX_LEN = 40
TITLE_MAX_LEN = 80
SUMMARY_MAX_LEN = 500
TAGS_MAX_COUNT = 12
TAG_MAX_LEN = 16
STATIONS_MAX_COUNT = 12
QUERY_MAX_LEN = 60
LIKE_ESCAPE_CHAR = "!"

_DEFAULT_TENANT = 1

VIDEO_FIELDS = (
    "id", "dish_name", "title", "summary", "station_slugs", "tags", "status",
    "current_version_id", "sort_weight", "created_by", "created_at", "updated_at",
)
VERSION_FIELDS = (
    "id", "video_id", "version_no", "status", "file_rel_path", "original_rel_path",
    "cover_rel_path", "file_sha256", "size_bytes", "duration_ms", "progress", "error",
    "original_purge_at", "created_at", "ready_at",
)


class TeachingError(Exception):
    """业务错误；路由按 `code` 映射 HTTP 状态（与配方 / 损耗同一套写法）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    try:
        return dict(row)
    except (TypeError, ValueError):
        keys = getattr(row, "keys", lambda: [])()
        return {key: row[key] for key in keys}


def _clean_text(value: Any, *, limit: int) -> str:
    text = "" if value is None else str(value)
    return text.strip()[:limit]


def _clean_list(value: Any, *, limit: int, item_limit: int) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    out: List[str] = []
    for item in value:
        text = _clean_text(item, limit=item_limit)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _decode_covered(value: Any) -> List[List[int]]:
    """PG 的 JSONB 可能以 str 回来，也可能已经是 list；两种都吃。"""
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


def _escape_like(text: str) -> str:
    return (
        (text or "")
        .replace(LIKE_ESCAPE_CHAR, LIKE_ESCAPE_CHAR + LIKE_ESCAPE_CHAR)
        .replace("%", LIKE_ESCAPE_CHAR + "%")
        .replace("_", LIKE_ESCAPE_CHAR + "_")
    )


def watch_state(*, covered_ms: int, duration_ms: int, position_ms: int = 0) -> str:
    """三态（ADR 0161）：未播放 / 看了没学完 / 已学习。"""
    duration = int(duration_ms or 0)
    covered = int(covered_ms or 0)
    if duration > 0 and covered >= duration * 0.9:
        return STATE_LEARNED
    if covered > 0 or int(position_ms or 0) > 0:
        return STATE_PARTIAL
    return STATE_UNTOUCHED


class TeachingStore:
    """视频与版本的读写口。构造收一个已打开的库连接或 `DatabaseManager`。"""

    def __init__(self, conn_or_db, *, root=None, now=None):
        conn = getattr(conn_or_db, "_conn", conn_or_db)
        if conn is None:
            raise RuntimeError("TeachingStore 需要已打开的数据库连接")
        self._conn = conn
        self._root = root
        self._now = now or (lambda: datetime.now(CHINA_TZ))

    # ── 连接小工具 ────────────────────────────────────────────────
    @property
    def conn(self):
        return self._conn

    def _base(self):
        return self._root if self._root is not None else None

    async def _all(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        cur = await self._conn.execute(sql, tuple(params))
        return [_dict(row) for row in await cur.fetchall()]

    async def _one(self, sql: str, params: Sequence[Any] = ()) -> Dict[str, Any]:
        cur = await self._conn.execute(sql, tuple(params))
        return _dict(await cur.fetchone())

    async def _write(self, sql: str, params: Sequence[Any] = ()) -> None:
        await self._conn.execute(sql, tuple(params))
        await self._conn.commit()

    # ── 读：列表与详情 ────────────────────────────────────────────
    async def list_videos(
        self,
        *,
        q: str = "",
        stations: Optional[Iterable[str]] = None,
        tags: Optional[Iterable[str]] = None,
        include_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        station_list = [item for item in (stations or []) if item]
        tag_list = [item for item in (tags or []) if item]
        search = _clean_text(q, limit=QUERY_MAX_LEN)
        sql = """
            SELECT v.id, v.dish_name, v.title, v.summary, v.station_slugs, v.tags,
                   v.status, v.current_version_id, v.sort_weight, v.created_at, v.updated_at,
                   ver.id AS ver_id, ver.version_no, ver.status AS ver_status,
                   ver.duration_ms, ver.cover_rel_path, ver.size_bytes, ver.error,
                   (SELECT COUNT(DISTINCT c.id)
                      FROM training_chapters ch
                      JOIN training_courses c ON c.current_version_id = ch.version_id
                     WHERE ch.video_id = v.id AND c.status = 'published') AS course_count,
                   (SELECT COUNT(DISTINCT s.employee_id) FROM teaching_watch_sessions s
                     WHERE s.video_id = v.id) AS viewer_count,
                   (SELECT COALESCE(ROUND(AVG(LEAST(100.0, s.covered_ms * 100.0 / NULLIF(ver2.duration_ms, 0)))), 0)
                      FROM teaching_watch_sessions s
                      JOIN teaching_video_versions ver2 ON ver2.id = s.version_id
                     WHERE s.video_id = v.id) AS average_coverage
              FROM teaching_videos v
              LEFT JOIN teaching_video_versions ver ON ver.id = v.current_version_id
             WHERE v.tenant_id = ?
               AND (v.status = ? OR ? = 1)
               AND (? = '' OR v.dish_name ILIKE ? ESCAPE '!'
                    OR v.title ILIKE ? ESCAPE '!' OR v.summary ILIKE ? ESCAPE '!')
               AND (cardinality(?::text[]) = 0 OR v.station_slugs && ?::text[])
               AND (cardinality(?::text[]) = 0 OR v.tags && ?::text[])
             ORDER BY v.sort_weight DESC, v.dish_name ASC, v.title ASC, v.id ASC
        """
        like = f"%{_escape_like(search)}%"
        rows = await self._all(
            sql,
            (
                _DEFAULT_TENANT,
                ACTIVE,
                1 if include_archived else 0,
                search, like, like, like,
                station_list, station_list,
                tag_list, tag_list,
            ),
        )
        return [self._shape_video_row(row) for row in rows]

    async def get_video(self, video_id: int, *, with_versions: bool = False) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM teaching_videos WHERE id = ? AND tenant_id = ?",
            (int(video_id), _DEFAULT_TENANT),
        )
        if not row:
            raise TeachingError("not_found", "这条视频不存在")
        video = self._shape_video(row)
        if with_versions:
            video["versions"] = await self.versions_of(video_id)
        return video

    async def versions_of(self, video_id: int) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT * FROM teaching_video_versions WHERE video_id = ? AND tenant_id = ? "
            "ORDER BY version_no DESC",
            (int(video_id), _DEFAULT_TENANT),
        )
        return [self._shape_version(row) for row in rows]

    async def get_version(self, version_id: int) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM teaching_video_versions WHERE id = ? AND tenant_id = ?",
            (int(version_id), _DEFAULT_TENANT),
        )
        if not row:
            raise TeachingError("not_found", "这个版本不存在")
        return self._shape_version(row)

    async def my_states(self, employee_id: Optional[int], version_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        """这个员工在这些版本上的累计（覆盖毫秒、上次位置、是否已学）。

        覆盖毫秒是**各次播放会话区间的并集**，不是把每会话的 covered_ms 相加 ——
        同一段反复看只算一次，否则覆盖率会超过 100%（ADR 0161）。
        """
        ids = [int(v) for v in version_ids if v]
        if not employee_id or not ids:
            return {}
        rows = await self._all(
            """
            SELECT s.version_id, s.covered, s.position_ms, s.completed, s.last_event_at,
                   v.duration_ms
              FROM teaching_watch_sessions s
              JOIN teaching_video_versions v ON v.id = s.version_id
             WHERE s.employee_id = ? AND s.version_id = ANY(?::bigint[])
             ORDER BY s.last_event_at ASC NULLS FIRST
            """,
            (int(employee_id), ids),
        )
        acc: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            version_id = int(row["version_id"])
            duration = int(row.get("duration_ms") or 0)
            entry = acc.get(version_id)
            if entry is None:
                entry = {
                    "intervals": [],
                    "position_ms": 0,
                    "last_at": None,
                    "completed": False,
                    "duration_ms": duration,
                }
                acc[version_id] = entry
            entry["intervals"] = merge_intervals(
                entry["intervals"],
                _decode_covered(row.get("covered")),
                duration_ms=duration,
            )
            # ORDER BY last_event_at ASC：后面的行更新，位置取最近一次会话的。
            entry["position_ms"] = int(row.get("position_ms") or 0)
            entry["last_at"] = row.get("last_event_at") or entry["last_at"]
            entry["completed"] = entry["completed"] or bool(row.get("completed"))
        out: Dict[int, Dict[str, Any]] = {}
        for version_id, entry in acc.items():
            out[version_id] = {
                "covered_ms": total_ms(entry["intervals"]),
                "position_ms": entry["position_ms"],
                "last_at": entry["last_at"],
                "completed": entry["completed"] or is_completed(entry["intervals"], entry["duration_ms"]),
            }
        return out

    # ── 写：条目 ──────────────────────────────────────────────────
    async def create_video(
        self,
        *,
        dish_name: str,
        title: str,
        summary: str = "",
        station_slugs: Optional[Iterable[str]] = None,
        tags: Optional[Iterable[str]] = None,
        created_by: str = "",
    ) -> Dict[str, Any]:
        dish = _clean_text(dish_name, limit=DISH_NAME_MAX_LEN)
        name = _clean_text(title, limit=TITLE_MAX_LEN)
        if not name:
            raise TeachingError("invalid", "标题不能为空")
        stations = await self._validate_stations(station_slugs)
        tag_list = _clean_list(tags, limit=TAGS_MAX_COUNT, item_limit=TAG_MAX_LEN)
        cur = await self._conn.execute(
            """
            INSERT INTO teaching_videos
                (tenant_id, dish_name, title, summary, station_slugs, tags, status, created_by)
            VALUES (?, ?, ?, ?, ?::text[], ?::text[], ?, ?)
            RETURNING id
            """,
            (
                _DEFAULT_TENANT, dish, name,
                _clean_text(summary, limit=SUMMARY_MAX_LEN),
                stations, tag_list, ACTIVE,
                _clean_text(created_by, limit=40),
            ),
        )
        row = await cur.fetchone()
        await self._conn.commit()
        return await self.get_video(int(row[0]))

    async def update_video(
        self,
        video_id: int,
        *,
        dish_name: Optional[str] = None,
        title: Optional[str] = None,
        summary: Optional[str] = None,
        station_slugs: Optional[Iterable[str]] = None,
        tags: Optional[Iterable[str]] = None,
        sort_weight: Optional[int] = None,
    ) -> Dict[str, Any]:
        await self.get_video(video_id)
        sets: List[str] = []
        params: List[Any] = []
        if dish_name is not None:
            sets.append("dish_name = ?")
            params.append(_clean_text(dish_name, limit=DISH_NAME_MAX_LEN))
        if title is not None:
            name = _clean_text(title, limit=TITLE_MAX_LEN)
            if not name:
                raise TeachingError("invalid", "标题不能为空")
            sets.append("title = ?")
            params.append(name)
        if summary is not None:
            sets.append("summary = ?")
            params.append(_clean_text(summary, limit=SUMMARY_MAX_LEN))
        if station_slugs is not None:
            sets.append("station_slugs = ?::text[]")
            params.append(await self._validate_stations(station_slugs))
        if tags is not None:
            sets.append("tags = ?::text[]")
            params.append(_clean_list(tags, limit=TAGS_MAX_COUNT, item_limit=TAG_MAX_LEN))
        if sort_weight is not None:
            sets.append("sort_weight = ?")
            params.append(int(sort_weight))
        if not sets:
            return await self.get_video(video_id)
        sets.append("updated_at = NOW()")
        params.append(int(video_id))
        await self._write(
            f"UPDATE teaching_videos SET {', '.join(sets)} WHERE id = ? AND tenant_id = ?",
            params + [_DEFAULT_TENANT],
        )
        return await self.get_video(video_id)

    async def set_archived(self, video_id: int, archived: bool) -> Dict[str, Any]:
        await self.get_video(video_id)
        await self._write(
            "UPDATE teaching_videos SET status = ?, updated_at = NOW() "
            "WHERE id = ? AND tenant_id = ?",
            (ARCHIVED if archived else ACTIVE, int(video_id), _DEFAULT_TENANT),
        )
        return await self.get_video(video_id)

    # ── 写：版本 ──────────────────────────────────────────────────
    async def add_version(self, video_id: int, *, status: str = V_UPLOADING) -> Dict[str, Any]:
        if status not in VERSION_STATUSES:
            raise TeachingError("invalid", "版本状态不合法")
        await self.get_video(video_id)
        row = await self._one(
            "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no FROM teaching_video_versions "
            "WHERE video_id = ? AND tenant_id = ?",
            (int(video_id), _DEFAULT_TENANT),
        )
        next_no = int(row.get("next_no") or 1)
        cur = await self._conn.execute(
            """
            INSERT INTO teaching_video_versions (tenant_id, video_id, version_no, status)
            VALUES (?, ?, ?, ?) RETURNING id
            """,
            (_DEFAULT_TENANT, int(video_id), next_no, status),
        )
        created = await cur.fetchone()
        await self._conn.commit()
        return await self.get_version(int(created[0]))

    async def update_version(self, version_id: int, **fields: Any) -> Dict[str, Any]:
        allowed = {
            "status", "file_rel_path", "original_rel_path", "cover_rel_path",
            "file_sha256", "size_bytes", "duration_ms", "progress", "error",
            "original_purge_at", "ready_at",
        }
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise TeachingError("invalid", f"版本字段不可改：{key}")
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return await self.get_version(version_id)
        params.append(int(version_id))
        await self._write(
            f"UPDATE teaching_video_versions SET {', '.join(sets)} WHERE id = ? AND tenant_id = ?",
            params + [_DEFAULT_TENANT],
        )
        return await self.get_version(version_id)

    async def set_current_version(self, video_id: int, version_id: int) -> None:
        await self._write(
            "UPDATE teaching_videos SET current_version_id = ?, updated_at = NOW() "
            "WHERE id = ? AND tenant_id = ?",
            (int(version_id), int(video_id), _DEFAULT_TENANT),
        )

    # ── 辅助 ──────────────────────────────────────────────────────
    async def _validate_stations(self, slugs: Optional[Iterable[str]]) -> List[str]:
        wanted = _clean_list(slugs, limit=STATIONS_MAX_COUNT, item_limit=40)
        if not wanted:
            return []
        rows = await self._all("SELECT slug FROM sop_stations")
        known = {str(row.get("slug")) for row in rows}
        unknown = [slug for slug in wanted if slug not in known]
        if unknown:
            raise TeachingError("invalid", f"没有这个配方岗位：{'、'.join(unknown)}")
        return wanted

    async def meta_options(self) -> Dict[str, Any]:
        """上传表单的建议值：已有菜品名、已用标签、配方岗位。"""
        dishes = await self._all(
            "SELECT dish_name, COUNT(*) AS n FROM teaching_videos "
            "WHERE tenant_id = ? AND dish_name <> '' GROUP BY dish_name "
            "ORDER BY n DESC, dish_name ASC LIMIT 200",
            (_DEFAULT_TENANT,),
        )
        tags = await self._all(
            "SELECT tag, COUNT(*) AS n FROM teaching_videos, unnest(tags) AS tag "
            "WHERE tenant_id = ? GROUP BY tag ORDER BY n DESC, tag ASC LIMIT 60",
            (_DEFAULT_TENANT,),
        )
        stations = await self._all(
            "SELECT slug, title FROM sop_stations ORDER BY title ASC"
        )
        return {
            "dishes": [row["dish_name"] for row in dishes if row.get("dish_name")],
            "tags": [row["tag"] for row in tags if row.get("tag")],
            "stations": [
                {"slug": row.get("slug"), "title": row.get("title")} for row in stations
            ],
        }

    async def library_stats(self) -> Dict[str, Any]:
        row = await self._one(
            """
            SELECT COUNT(*) FILTER (WHERE status = ?) AS ready_versions,
                   COALESCE(SUM(size_bytes) FILTER (WHERE status = ?), 0) AS ready_bytes,
                   COALESCE(SUM(size_bytes) FILTER (WHERE status = ?), 0) AS transcoding_bytes
              FROM teaching_video_versions WHERE tenant_id = ?
            """,
            (V_READY, V_READY, V_TRANSCODING, _DEFAULT_TENANT),
        )
        videos = await self._one(
            "SELECT COUNT(*) AS n FROM teaching_videos WHERE tenant_id = ?",
            (_DEFAULT_TENANT,),
        )
        by_station = await self._all(
            "SELECT station_slug, COUNT(*) AS n FROM teaching_videos, "
            "unnest(station_slugs) AS station_slug WHERE tenant_id = ? "
            "GROUP BY station_slug ORDER BY n DESC",
            (_DEFAULT_TENANT,),
        )
        return {
            "videos": int(videos.get("n") or 0),
            "ready_versions": int(row.get("ready_versions") or 0),
            "ready_bytes": int(row.get("ready_bytes") or 0),
            "transcoding_bytes": int(row.get("transcoding_bytes") or 0),
            "disk_free_bytes": teaching_paths.disk_free_bytes(),
            "by_station": [
                {"slug": item.get("station_slug"), "videos": int(item.get("n") or 0)}
                for item in by_station
            ],
        }

    async def ready_versions_for_export(self) -> List[Dict[str, Any]]:
        """「导出视频库」的清单：所有可播版本（含旧版本）+ 它挂在哪个视频下。

        导出只打 ready 版本的文件（原片不进包，spec §9）：转码失败 / 上传中的版本
        没有可用的成品文件，留在清单里只会在 tar 里指向空气。
        """
        rows = await self._all(
            """
            SELECT ver.id AS version_id, ver.video_id, ver.version_no, ver.duration_ms,
                   ver.size_bytes, ver.file_rel_path, ver.created_at, ver.ready_at,
                   v.dish_name, v.title, v.summary, v.station_slugs, v.tags, v.status AS video_status
              FROM teaching_video_versions ver
              JOIN teaching_videos v ON v.id = ver.video_id
             WHERE ver.tenant_id = ? AND ver.status = ?
             ORDER BY v.dish_name ASC, v.title ASC, ver.version_no ASC
            """,
            (_DEFAULT_TENANT, V_READY),
        )
        return [
            {
                "version_id": int(row["version_id"]),
                "video_id": int(row["video_id"]),
                "version_no": int(row.get("version_no") or 0),
                "duration_ms": int(row.get("duration_ms") or 0),
                "size_bytes": int(row.get("size_bytes") or 0),
                "file_rel_path": row.get("file_rel_path") or "",
                "created_at": row.get("created_at"),
                "ready_at": row.get("ready_at"),
                "dish_name": row.get("dish_name") or "",
                "title": row.get("title") or "",
                "summary": row.get("summary") or "",
                "station_slugs": list(row.get("station_slugs") or []),
                "tags": list(row.get("tags") or []),
                "video_status": row.get("video_status"),
            }
            for row in rows
        ]

    # ── 形状 ──────────────────────────────────────────────────────
    def _shape_video_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """列表查询的行 → 视频 + 当前版本摘要（版本列前缀是 ver_）。"""
        version = None
        if row.get("ver_id"):
            version = {
                "id": int(row["ver_id"]),
                "version_no": int(row.get("version_no") or 0),
                "status": row.get("ver_status"),
                "duration_ms": int(row.get("duration_ms") or 0),
                "cover_rel_path": row.get("cover_rel_path") or "",
                "size_bytes": int(row.get("size_bytes") or 0),
                "error": row.get("error") or "",
            }
        return {
            "id": int(row["id"]),
            "dish_name": row.get("dish_name") or "",
            "title": row.get("title") or "",
            "summary": row.get("summary") or "",
            "station_slugs": list(row.get("station_slugs") or []),
            "tags": list(row.get("tags") or []),
            "status": row.get("status") or ACTIVE,
            "current_version_id": (
                int(row["current_version_id"]) if row.get("current_version_id") else None
            ),
            "sort_weight": int(row.get("sort_weight") or 0),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "course_count": int(row.get("course_count") or 0),
            "viewer_count": int(row.get("viewer_count") or 0),
            "average_coverage": int(row.get("average_coverage") or 0),
            "version": version,
        }

    def _shape_video(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "dish_name": row.get("dish_name") or "",
            "title": row.get("title") or "",
            "summary": row.get("summary") or "",
            "station_slugs": list(row.get("station_slugs") or []),
            "tags": list(row.get("tags") or []),
            "status": row.get("status") or ACTIVE,
            "current_version_id": (
                int(row["current_version_id"]) if row.get("current_version_id") else None
            ),
            "sort_weight": int(row.get("sort_weight") or 0),
            "created_by": row.get("created_by") or "",
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def _shape_version(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "video_id": int(row["video_id"]),
            "version_no": int(row.get("version_no") or 0),
            "status": row.get("status") or V_UPLOADING,
            "file_rel_path": row.get("file_rel_path") or "",
            "original_rel_path": row.get("original_rel_path") or "",
            "cover_rel_path": row.get("cover_rel_path") or "",
            "file_sha256": row.get("file_sha256") or "",
            "size_bytes": int(row.get("size_bytes") or 0),
            "duration_ms": int(row.get("duration_ms") or 0),
            "progress": int(row.get("progress") or 0),
            "error": row.get("error") or "",
            "original_purge_at": row.get("original_purge_at"),
            "created_at": row.get("created_at"),
            "ready_at": row.get("ready_at"),
        }
