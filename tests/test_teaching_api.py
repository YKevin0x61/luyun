#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""菜品教学视频（ADR 0160 / 0161）的 HTTP 面。

主缝在 services/teaching/（store / watch / intervals），这里只回答用户真会撞上的事：

1. 权限：匿名 401；员工读得到列表与播放，管理端接口只认管理端会话；下架对员工是 404；
2. 上传：原片落盘、版本进队列（stub 队列记下 version_id）、扩展名与磁盘预检分别 400 / 507；
3. 播放：Range 206 / 越界 416 / 无 Range 200；转码中的版本是 409 而不是「文件不存在」；
4. 埋点：一次播放一行会话、区间累计到 ≥90% 自动「已学习」、30 分钟内重进是同一个会话续播、
   管理端预览不落数据；
5. 数据记录：summary / 按视频 / 按人 / 热度 20 段 / 单次下钻都能读到刚产生的这一次观看。
"""

import asyncio
from datetime import date

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import api.auth as auth_module
import api.teaching as teaching_module
import main as main_module
from api.security import verify_admin_token
from config import settings
from database import DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts
from services.teaching import paths as teaching_paths
from services.teaching import transcode as teaching_transcode
from services.teaching.store import TeachingStore

PASSWORD = "password123"
ADMIN = {"username": "admin", "password": PASSWORD, "confirm_password": PASSWORD}
PHONE = "13700137000"
NAME = "王五"


def _get_loop():
    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


def _run(coro):
    return _get_loop().run_until_complete(coro)


class _StubQueue:
    """替掉真的 TranscodeQueue：测试只关心「谁被排进了队列」。"""

    def __init__(self):
        self.enqueued = []

    def enqueue(self, version_id):
        self.enqueued.append(int(version_id))


@pytest.fixture
def teaching_http(tmp_path, monkeypatch):
    old_database_dir = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db)
    monkeypatch.setattr(main_module, "employee_accounts", accounts)
    # 上传前的两道预检：CI/开发机不一定装了 ffmpeg，也不该按真磁盘剩余判 507
    monkeypatch.setattr(teaching_transcode, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(teaching_paths, "check_disk_room", lambda declared: True)
    queue = _StubQueue()
    monkeypatch.setattr(main_module, "teaching_queue", queue, raising=False)

    app = FastAPI()
    app.include_router(auth_module.router)
    app.include_router(teaching_module.reader_router)
    app.include_router(
        teaching_module.admin_router, dependencies=[Depends(verify_admin_token)]
    )
    with TestClient(app) as client:
        init = client.post("/api/auth/init", json=ADMIN)
        assert init.status_code == 200, init.text
        login = client.post(
            "/api/auth/login",
            json={"username": ADMIN["username"], "password": ADMIN["password"]},
        )
        assert login.status_code == 200, login.text
        yield client, db, accounts, queue
    _run(db.close())
    set_runtime(None)
    settings.DATABASE_DIR = old_database_dir


# ── 夹具 helper ─────────────────────────────────────────────────────────────


def _admin_cookie(client):
    client.cookies.clear()
    login = client.post(
        "/api/auth/login",
        json={"username": ADMIN["username"], "password": ADMIN["password"]},
    )
    assert login.status_code == 200, login.text


def _employee(accounts, phone=PHONE, name=NAME):
    employee = _run(accounts.register(phone, PASSWORD, name))
    _run(accounts.approve(employee["id"]))
    return int(employee["id"])


def _staff_cookie(client, accounts, phone=PHONE):
    session_id = _run(accounts.login(phone, PASSWORD))["session_id"]
    client.cookies.clear()
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, session_id)


def _create_video(client, title="宫保鸡丁", dish_name="宫保鸡丁", **extra):
    _admin_cookie(client)
    payload = {"title": title, "dish_name": dish_name}
    payload.update(extra)
    resp = client.post("/api/teaching/admin/videos", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _seed_version(
    db,
    video_id,
    *,
    status="ready",
    payload=b"0123456789abcdef",
    duration_ms=10000,
):
    """手工造一条「转码完成」的版本：写成品文件 + 行内落路径 + 顶到当前版本。"""
    store = TeachingStore(db)
    version = _run(store.add_version(int(video_id), status=status))
    version_id = int(version["id"])
    directory = teaching_paths.ensure_version_dir(int(video_id), version_id)
    target = directory / teaching_paths.VIDEO_FILE_NAME
    target.write_bytes(payload)
    rel = teaching_paths.rel_path(target)
    _run(
        store.update_version(
            version_id,
            status=status,
            file_rel_path=rel,
            size_bytes=len(payload),
            duration_ms=duration_ms,
            progress=100,
        )
    )
    _run(store.set_current_version(int(video_id), version_id))
    return version_id


def _watch_to_learned(client, video_id, covered_ms=9100):
    started = client.post("/api/teaching/watch/start", json={"video_id": video_id})
    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    progress = client.post(
        "/api/teaching/watch/progress",
        json={
            "session_id": session_id,
            "intervals": [[0, covered_ms]],
            "position_ms": covered_ms,
        },
    )
    assert progress.status_code == 200, progress.text
    return session_id, started.json(), progress.json()


# ── 权限 ────────────────────────────────────────────────────────────────────


def test_anonymous_is_rejected(teaching_http):
    client, *_ = teaching_http
    client.cookies.clear()
    assert client.get("/api/teaching/videos").status_code == 401
    assert client.post("/api/teaching/admin/videos", json={"title": "x"}).status_code == 401


def test_admin_creates_video_and_staff_sees_it(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client, title="宫保鸡丁", dish_name="宫保鸡丁", tags=["热菜"])
    assert video["id"] > 0
    assert video["status"] == "active"
    assert queue.enqueued == []

    employee_id = _employee(accounts)
    _staff_cookie(client, accounts)
    listing = client.get("/api/teaching/videos").json()
    assert listing["total"] == 1
    assert listing["can_manage"] is False
    assert listing["viewer"] == {"kind": "staff", "employee_id": employee_id}
    item = listing["items"][0]
    assert item["title"] == "宫保鸡丁"
    assert item["my"]["state"] == "untouched"
    assert item["my"]["coverage"] == 0.0

    detail = client.get(f"/api/teaching/videos/{video['id']}")
    assert detail.status_code == 200
    assert detail.json()["video"]["versions"] == []
    assert detail.json()["can_manage"] is False


def test_archived_video_is_hidden_from_staff_only(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    _admin_cookie(client)
    archived = client.post(f"/api/teaching/admin/videos/{video['id']}/archive")
    assert archived.status_code == 200, archived.text
    assert archived.json()["status"] == "archived"

    _employee(accounts)
    _staff_cookie(client, accounts)
    assert client.get("/api/teaching/videos").json()["total"] == 0
    hidden = client.get(f"/api/teaching/videos/{video['id']}")
    assert hidden.status_code == 404
    assert "下架" in hidden.json()["detail"]

    _admin_cookie(client)
    items = client.get("/api/teaching/admin/videos").json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "archived"


# ── 上传 ────────────────────────────────────────────────────────────────────


def test_upload_writes_original_and_enqueues_transcode(teaching_http):
    client, db, accounts, queue = teaching_http
    _admin_cookie(client)
    resp = client.post(
        "/api/teaching/admin/videos/upload",
        data={"dish_name": "扬州炒饭", "tags": "炒锅,午市"},
        files={"file": ("炒饭.mp4", b"fake-video-bytes", "video/mp4")},
    )
    assert resp.status_code == 200, resp.text
    video = resp.json()["video"]
    assert video["title"] == "炒饭"  # 没填标题时取文件名
    assert video["dish_name"] == "扬州炒饭"
    version = video["versions"][0]
    assert version["status"] == "transcoding"
    assert queue.enqueued == [version["id"]]
    original = teaching_paths.resolve_rel(version["original_rel_path"])
    assert original is not None
    assert original.read_bytes() == b"fake-video-bytes"

    bad = client.post(
        "/api/teaching/admin/videos/upload",
        data={},
        files={"file": ("说明.txt", b"text", "text/plain")},
    )
    assert bad.status_code == 400


def test_disk_full_blocks_upload_with_507(teaching_http, monkeypatch):
    client, *_ = teaching_http
    monkeypatch.setattr(teaching_paths, "check_disk_room", lambda declared: False)
    _admin_cookie(client)
    resp = client.post(
        "/api/teaching/admin/videos/upload",
        data={},
        files={"file": ("炒饭.mp4", b"x", "video/mp4")},
    )
    assert resp.status_code == 507
    assert "磁盘" in resp.json()["detail"]


# ── 播放（Range） ───────────────────────────────────────────────────────────


def test_stream_supports_range_and_rejects_beyond_end(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    payload = b"0123456789abcdef"
    _seed_version(db, video["id"], payload=payload)
    _employee(accounts)
    _staff_cookie(client, accounts)

    whole = client.get(f"/api/teaching/videos/{video['id']}/stream")
    assert whole.status_code == 200
    assert whole.content == payload
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["content-length"] == "16"

    part = client.get(
        f"/api/teaching/videos/{video['id']}/stream", headers={"Range": "bytes=2-5"}
    )
    assert part.status_code == 206
    assert part.content == payload[2:6]
    assert part.headers["content-range"] == "bytes 2-5/16"

    beyond = client.get(
        f"/api/teaching/videos/{video['id']}/stream", headers={"Range": "bytes=99-"}
    )
    assert beyond.status_code == 416
    assert beyond.headers["content-range"] == "bytes */16"


def test_stream_says_transcoding_instead_of_file_missing(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    _seed_version(db, video["id"], status="transcoding")
    _employee(accounts)
    _staff_cookie(client, accounts)
    resp = client.get(f"/api/teaching/videos/{video['id']}/stream")
    assert resp.status_code == 409
    assert "处理中" in resp.json()["detail"]


# ── 埋点与「已学习」 ────────────────────────────────────────────────────────


def test_watch_flow_marks_learned_and_resumes(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    _seed_version(db, video["id"], duration_ms=10000)
    _employee(accounts)
    _staff_cookie(client, accounts)

    session_id, started, progress = _watch_to_learned(client, video["id"])
    assert started["resume"] is False
    assert progress["covered_ms"] == 9100
    assert progress["completed"] is True
    assert progress["state"] == "learned"
    # 同一条响应里还带**视频级**累计；播放器用它刷新「已看」，不是会话外的 0
    assert progress["my"]["state"] == "learned"
    assert progress["my"]["coverage"] == 0.91

    # 30 分钟内再进 = 同一个会话续播（不会因为切页多算一次观看）
    again = client.post("/api/teaching/watch/start", json={"video_id": video["id"]})
    assert again.status_code == 200
    assert again.json()["resume"] is True
    assert again.json()["session_id"] == session_id

    listing = client.get("/api/teaching/videos").json()
    assert listing["items"][0]["my"]["state"] == "learned"
    assert listing["items"][0]["my"]["coverage"] == 0.91

    overview = client.get("/api/teaching/me/overview").json()
    assert overview["employee"] is True
    assert overview["month_videos"] == 1
    assert overview["learned"] == 1
    assert overview["total"] == 1
    assert overview["pending"] == 0

    ended = client.post(
        "/api/teaching/watch/end", json={"session_id": session_id, "position_ms": 9100}
    )
    assert ended.status_code == 200
    assert ended.json()["ended_at"]


def test_second_session_unions_coverage_instead_of_double_counting(teaching_http):
    """同一段看第二遍：视频级覆盖仍是并集（91%），不是把两次的 covered_ms 相加（182%）。"""
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    _seed_version(db, video["id"], duration_ms=10000)
    _employee(accounts)
    _staff_cookie(client, accounts)

    first, _started, _progress = _watch_to_learned(client, video["id"], covered_ms=9100)
    ended = client.post(
        "/api/teaching/watch/end", json={"session_id": first, "position_ms": 9100}
    )
    assert ended.status_code == 200

    # 把上一条会话推到 31 分钟前，下一次打开就是新会话而不是续播
    store = TeachingStore(db)
    _run(
        store._write(
            "UPDATE teaching_watch_sessions "
            "SET last_event_at = NOW() - INTERVAL '31 minutes'",
            (),
        )
    )
    again = client.post("/api/teaching/watch/start", json={"video_id": video["id"]})
    assert again.status_code == 200, again.text
    assert again.json()["resume"] is False
    second = again.json()["session_id"]
    progress = client.post(
        "/api/teaching/watch/progress",
        json={"session_id": second, "intervals": [[0, 9100]], "position_ms": 9100},
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["my"]["coverage"] == 0.91
    assert progress.json()["my"]["state"] == "learned"

    detail = client.get(f"/api/teaching/videos/{video['id']}").json()
    assert detail["my"]["coverage"] == 0.91
    assert detail["my"]["covered_ms"] == 9100

    _admin_cookie(client)
    today = date.today().isoformat()
    params = {"start": today, "end": today}
    videos = client.get("/api/teaching/admin/stats/videos", params=params).json()["items"]
    assert videos[0]["sessions"] == 2
    # 平均覆盖按人算并集，必须落在 0–100% 内
    assert videos[0]["avg_covered_rate"] == 0.91


def test_admin_preview_is_not_recorded(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    _seed_version(db, video["id"])
    _admin_cookie(client)
    resp = client.post("/api/teaching/watch/start", json={"video_id": video["id"]})
    assert resp.status_code == 403
    assert "管理端预览" in resp.json()["detail"]


def test_progress_rejects_absurd_interval_count(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client)
    _seed_version(db, video["id"])
    _employee(accounts)
    _staff_cookie(client, accounts)
    session_id = client.post(
        "/api/teaching/watch/start", json={"video_id": video["id"]}
    ).json()["session_id"]
    too_many = [[i, i + 1] for i in range(513)]
    resp = client.post(
        "/api/teaching/watch/progress",
        json={"session_id": session_id, "intervals": too_many},
    )
    assert resp.status_code == 400
    assert "区间" in resp.json()["detail"]


# ── 数据记录 ────────────────────────────────────────────────────────────────


def test_stats_read_back_the_watch(teaching_http):
    client, db, accounts, queue = teaching_http
    video = _create_video(client, title="水煮牛肉", dish_name="水煮牛肉")
    _seed_version(db, video["id"], duration_ms=10000)
    employee_id = _employee(accounts)
    _staff_cookie(client, accounts)
    _watch_to_learned(client, video["id"], covered_ms=9500)

    _admin_cookie(client)
    today = date.today().isoformat()
    params = {"start": today, "end": today}
    summary = client.get("/api/teaching/admin/stats/summary", params=params).json()
    assert summary["sessions"] == 1
    assert summary["viewers"] == 1
    assert summary["learners"] == 1
    assert summary["videos"] == 1
    assert summary["covered_ms"] == 9500

    videos = client.get("/api/teaching/admin/stats/videos", params=params).json()["items"]
    assert len(videos) == 1
    assert videos[0]["video_id"] == video["id"]
    assert videos[0]["sessions"] == 1
    assert videos[0]["learners"] == 1
    assert videos[0]["duration_ms"] == 10000

    people = client.get("/api/teaching/admin/stats/people", params=params).json()["items"]
    assert people[0]["employee_id"] == employee_id
    assert people[0]["sessions"] == 1
    assert people[0]["learned"] == 1

    heat = client.get(
        f"/api/teaching/admin/stats/video/{video['id']}/heat", params=params
    ).json()
    assert heat["duration_ms"] == 10000
    assert len(heat["segments"]) == 20
    assert heat["sessions"] == 1
    assert heat["segments"][0]["ratio"] == 1.0

    sessions = client.get(
        f"/api/teaching/admin/stats/video/{video['id']}/sessions", params=params
    ).json()["items"]
    assert len(sessions) == 1

    person = client.get(
        f"/api/teaching/admin/stats/person/{employee_id}", params=params
    ).json()
    assert person["employee_id"] == employee_id
    assert person["sessions"] == 1
    assert len(person["videos"]) == 1
    assert person["videos"][0]["state"] == "learned"
