#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""培训系统（spec §5–§15）的 HTTP 纵切。

先钉住最要紧的一条链路：管理端建课 → 挂岗位 → 发章节 → 发布 → 岗位自动报名 →
员工在「我的培训」看到 → 打开章节 → 点已读 → 课程完成；顺带守住权限边界。

主缝在 services/training/（courses / exams / practical / reports），后面再加题库、
考试、实操和报表用例；这里只回答用户真会撞上的事，先让 SQL 与鉴权跑通。
"""

import asyncio
import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.auth as auth_module
import api.training as training_module
import main as main_module
from config import settings
from database import DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.hygiene.accounts import EmployeeAccounts
from services.training.common import StoreBase

PASSWORD = "password123"
ADMIN = {"username": "admin", "password": PASSWORD, "confirm_password": PASSWORD}
PHONE = "13700137001"
NAME = "赵六"
STATION = "炉灶档"


def _get_loop():
    try:
        return asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop


def _run(coro):
    return _get_loop().run_until_complete(coro)


@pytest.fixture
def training_http(tmp_path, monkeypatch):
    old_database_dir = settings.DATABASE_DIR
    settings.DATABASE_DIR = str(tmp_path)
    db = DatabaseManager()
    _run(db.connect())
    set_runtime(AppRuntime(db=db))
    accounts = EmployeeAccounts(db)
    monkeypatch.setattr(main_module, "employee_accounts", accounts)
    monkeypatch.setattr(main_module, "training_transcode_queue", None, raising=False)

    app = FastAPI()
    app.include_router(auth_module.router)
    app.include_router(training_module.router)
    app.include_router(training_module.admin_router)
    with TestClient(app) as client:
        init = client.post("/api/auth/init", json=ADMIN)
        assert init.status_code == 200, init.text
        login = client.post(
            "/api/auth/login",
            json={"username": ADMIN["username"], "password": ADMIN["password"]},
        )
        assert login.status_code == 200, login.text
        _run(_seed_station(db))
        yield client, db, accounts
    _run(db.close())
    set_runtime(None)
    settings.DATABASE_DIR = old_database_dir


async def _seed_station(db):
    await db._conn.execute(
        "INSERT INTO sop_stations (tenant_id, slug, title, updated_at)"
        " VALUES (1, ?, ?, NOW()) ON CONFLICT DO NOTHING",
        (STATION, STATION),
    )
    await db._conn.commit()


def _admin_cookie(client):
    client.cookies.clear()
    login = client.post(
        "/api/auth/login",
        json={"username": ADMIN["username"], "password": ADMIN["password"]},
    )
    assert login.status_code == 200, login.text


def _employee(accounts):
    employee = _run(accounts.register(PHONE, PASSWORD, NAME))
    _run(accounts.approve(employee["id"]))
    return int(employee["id"])


def _staff_cookie(client, accounts):
    session_id = _run(accounts.login(PHONE, PASSWORD))["session_id"]
    client.cookies.clear()
    client.cookies.set(settings.STAFF_SESSION_COOKIE_NAME, session_id)


def _rows(db, sql, params=()):
    async def run():
        cursor = await db._conn.execute(sql, params)
        return await cursor.fetchall()

    return _run(run())


def _create_course(client, *, title="食品安全与卫生规范", stations=(STATION,), due_days=7):
    _admin_cookie(client)
    resp = client.post(
        "/api/training/admin/courses",
        json={
            "title": title,
            "summary": "上岗前必须掌握。",
            "station_slugs": list(stations),
            "due_days": due_days,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _write_and_publish(client, version_id):
    _admin_cookie(client)
    saved = client.put(
        f"/api/training/admin/versions/{version_id}/chapters",
        json={
            "chapters": [
                {
                    "kind": "richtext",
                    "title": "为什么洗手比消毒更重要",
                    "body_html": "<p>先洗手，再消毒；流水搓洗 20 秒。</p>",
                },
                {
                    "kind": "richtext",
                    "title": "冷菜间的温度与时限",
                    "body_html": "<p>冷菜间保持 0–5℃。</p>",
                },
            ]
        },
    )
    assert saved.status_code == 200, saved.text
    published = client.post(
        f"/api/training/admin/versions/{version_id}/publish", json={}
    )
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "published"
    return published.json()


def test_course_publish_enrolls_station_and_staff_can_learn(training_http):
    client, db, accounts = training_http
    employee_id = _employee(accounts)
    # 员工先挂到炉灶档，发布时按岗位自动报名
    _admin_cookie(client)
    got = client.put(
        f"/api/training/admin/employees/{employee_id}/stations",
        json={"station_slugs": [STATION], "primary_slug": STATION},
    )
    assert got.status_code == 200, got.text

    course = _create_course(client)
    version = _write_and_publish(client, course["id"])

    # 管理端看：已发布、有 2 章
    detail = client.get(f"/api/training/admin/courses/{course['id']}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["status"] == "published"
    assert body["current_version_id"] == version["id"]
    assert len(body["chapters"]) == 2
    assert body["editor"]["chapters"][0]["kind"] == "richtext"

    # 员工看：报名、待学、下一章
    _staff_cookie(client, accounts)
    home = client.get("/api/training/home")
    assert home.status_code == 200, home.text
    home_body = home.json()
    assert home_body["stats"]["active"] == 1
    item = home_body["items"][0]
    assert item["course_id"] == course["id"]
    assert item["progress"] == 0

    listing = client.get("/api/training/courses")
    assert listing.status_code == 200, listing.text
    assert [c["id"] for c in listing.json()["items"]] == [course["id"]]

    course_view = client.get(f"/api/training/courses/{course['id']}")
    assert course_view.status_code == 200, course_view.text
    chapters = course_view.json()["chapters"]
    assert [c["progress"]["status"] for c in chapters] == ["unlocked", "locked"]

    first = client.get(f"/api/training/chapters/{chapters[0]['id']}")
    assert first.status_code == 200, first.text
    assert "先洗手" in first.json()["chapter"]["body_html"]

    # 顺序锁：第二章还没解锁
    blocked = client.get(f"/api/training/chapters/{chapters[1]['id']}")
    assert blocked.status_code == 409, blocked.text

    read = client.post(f"/api/training/chapters/{chapters[0]['id']}/read")
    assert read.status_code == 200, read.text
    assert read.json()["progress"]["status"] == "completed"

    # 第一章完成 → 第二章解锁；再读完 → 课程完成
    second = client.get(f"/api/training/chapters/{chapters[1]['id']}")
    assert second.status_code == 200, second.text
    assert client.post(f"/api/training/chapters/{chapters[1]['id']}/read").status_code == 200

    home_after = client.get("/api/training/home").json()
    assert home_after["stats"]["active"] == 0
    assert home_after["stats"]["completed"] == 1
    archive = client.get("/api/training/me/archive")
    assert archive.status_code == 200, archive.text
    assert archive.json()["stats"]["completed_courses"] == 1


def test_permissions_are_separate_for_staff_and_admin(training_http):
    client, db, accounts = training_http
    _employee(accounts)
    anonymous = TestClient(client.app)
    assert anonymous.get("/api/training/home").status_code == 401

    _staff_cookie(client, accounts)
    denied = client.get("/api/training/admin/overview")
    assert denied.status_code == 403, denied.text

    _admin_cookie(client)
    overview = client.get("/api/training/admin/overview")
    assert overview.status_code == 200, overview.text


def test_editing_published_course_clones_a_draft(training_http):
    client, db, accounts = training_http
    course = _create_course(client)
    v1 = _write_and_publish(client, course["id"])

    _admin_cookie(client)
    patched = client.patch(
        f"/api/training/admin/courses/{course['id']}",
        json={"title": "食品安全与卫生规范（2026 版）"},
    )
    assert patched.status_code == 200, patched.text
    editor = patched.json()["editor"]
    assert editor["id"] != v1["id"]
    assert editor["version_no"] == 2
    assert editor["status"] == "draft"
    assert editor["title"] == "食品安全与卫生规范（2026 版）"
    # 章节 key 保留，视频/图文引用不丢
    assert len(editor["chapters"]) == 2
    assert editor["chapters"][0]["chapter_key"] == v1["chapters"][0]["chapter_key"]

    # 已发布版本仍然在线
    online = client.get(f"/api/training/admin/courses/{course['id']}")
    assert online.status_code == 200, online.text
    assert online.json()["status"] == "published"
    assert online.json()["current_version_id"] == v1["id"]


def test_independent_exam_assignment_can_start_and_pass(training_http):
    client, db, accounts = training_http
    employee_id = _employee(accounts)
    _admin_cookie(client)

    single = client.post(
        "/api/training/admin/questions",
        json={
            "kind": "single",
            "stem": "冷藏柜温度应保持在哪个区间？",
            "options": ["-18℃ 以下", "0–5℃", "5–10℃", "常温即可"],
            "correct": [1],
            "explanation": "0–5℃。",
            "tags": ["食品安全"],
        },
    )
    assert single.status_code == 200, single.text
    judge = client.post(
        "/api/training/admin/questions",
        json={
            "kind": "truefalse",
            "stem": "手上有伤口时，只要戴手套就可以继续上岗。",
            "options": ["正确", "错误"],
            "correct": [1],
            "tags": ["食品安全"],
        },
    )
    assert judge.status_code == 200, judge.text

    exam = client.post(
        "/api/training/admin/exams",
        json={
            "title": "食品安全 · 独立考试",
            "status": "published",
            "rules": [
                {"kind": "single", "count": 1, "points": 2},
                {"kind": "truefalse", "count": 1, "points": 2},
            ],
            "pass_score": 50,
            "duration_minutes": 30,
            "max_attempts": 2,
            "retry_gap_minutes": 0,
        },
    )
    assert exam.status_code == 200, exam.text
    exam_id = exam.json()["id"]

    assigned = client.post(
        f"/api/training/admin/exams/{exam_id}/assignments",
        json={"target_kind": "employee", "target_value": str(employee_id), "due_days": 7},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["employees"] == 1

    _staff_cookie(client, accounts)
    tasks = client.get("/api/training/exams/tasks")
    assert tasks.status_code == 200, tasks.text
    task_rows = tasks.json()["items"]
    assert len(task_rows) == 1
    task_id = task_rows[0]["id"]
    assert task_rows[0]["source"] == "assigned"

    started = client.post(f"/api/training/exams/tasks/{task_id}/start")
    assert started.status_code == 200, started.text
    attempt = started.json()
    assert attempt["status"] == "in_progress"
    assert len(attempt["questions"]) == 2
    assert all("correct" not in q for q in attempt["questions"])

    snapshot = _run(StoreBase(db)._one(
        "SELECT question_snapshot FROM training_exam_attempts WHERE id = ?",
        (attempt["attempt_id"],),
    ))["question_snapshot"]
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    answers = {str(item["question_id"]): item["correct"] for item in snapshot}

    saved = client.patch(
        f"/api/training/exams/attempts/{attempt['attempt_id']}/answers",
        json={"answers": answers},
    )
    assert saved.status_code == 200, saved.text

    submitted = client.post(f"/api/training/exams/attempts/{attempt['attempt_id']}/submit", json={})
    assert submitted.status_code == 200, submitted.text
    result = submitted.json()["result"]
    assert result["score"] == 4
    assert result["passed"] is True

    after = client.get("/api/training/exams/tasks").json()["items"]
    assert after[0]["status"] == "passed"
    assert after[0]["best_score"] == 4

    # 派考试与交卷各落一条站内通知（票 10）
    inbox = _rows(
        db,
        "SELECT kind, title, dedupe_key FROM app_notifications"
        " WHERE employee_id = ? ORDER BY id",
        (employee_id,),
    )
    assert [row["kind"] for row in inbox] == ["training_assigned", "exam_result"]
    assert "独立考试" in inbox[0]["title"]
    assert "通过" in inbox[1]["title"]
    assert inbox[1]["dedupe_key"].startswith("training:exam:")


def test_zero_retry_gap_allows_immediate_retake(training_http):
    """补考间隔配成 0 就该立刻能再考。

    任务行原来没带 retry_gap_minutes，服务层 `_int(None, 10)` 会退回默认
    10 分钟冷却，于是店长把间隔改成 0 也不生效。
    """
    client, db, accounts = training_http
    employee_id = _employee(accounts)
    _admin_cookie(client)
    created = client.post(
        "/api/training/admin/questions",
        json={
            "kind": "single",
            "stem": "切配前先做什么？",
            "options": ["洗手", "看手机"],
            "correct": [0],
            "tags": ["基础"],
        },
    )
    assert created.status_code == 200, created.text
    exam = client.post(
        "/api/training/admin/exams",
        json={
            "title": "补考间隔测试",
            "status": "published",
            "rules": [{"kind": "single", "count": 1, "points": 10}],
            "pass_score": 80,
            "duration_minutes": 30,
            "max_attempts": 2,
            "retry_gap_minutes": 0,
        },
    )
    assert exam.status_code == 200, exam.text
    exam_id = exam.json()["id"]
    assigned = client.post(
        f"/api/training/admin/exams/{exam_id}/assignments",
        json={"target_kind": "employee", "target_value": str(employee_id), "due_days": 7},
    )
    assert assigned.status_code == 200, assigned.text

    _staff_cookie(client, accounts)
    task_id = client.get("/api/training/exams/tasks").json()["items"][0]["id"]
    first = client.post(f"/api/training/exams/tasks/{task_id}/start")
    assert first.status_code == 200, first.text
    attempt_id = first.json()["attempt_id"]
    failed = client.post(f"/api/training/exams/attempts/{attempt_id}/submit", json={"answers": {}})
    assert failed.status_code == 200, failed.text
    assert failed.json()["result"]["passed"] is False

    retake = client.post(f"/api/training/exams/tasks/{task_id}/start")
    assert retake.status_code == 200, retake.text
    assert retake.json()["attempt_id"] != attempt_id

def test_practical_photo_submission_can_be_approved(training_http):
    from PIL import Image

    client, db, accounts = training_http
    employee_id = _employee(accounts)
    _admin_cookie(client)
    got = client.put(
        f"/api/training/admin/employees/{employee_id}/stations",
        json={"station_slugs": [STATION], "primary_slug": STATION},
    )
    assert got.status_code == 200, got.text

    version = _create_course(client, title="冷藏柜温度记录")
    course_id = version["course_id"]
    _admin_cookie(client)
    saved = client.put(
        f"/api/training/admin/versions/{version['id']}/chapters",
        json={
            "chapters": [
                {
                    "kind": "practical",
                    "title": "冷藏柜温度记录",
                    "practical_instructions": "拍一张温度计和温度记录表的照片。",
                }
            ]
        },
    )
    assert saved.status_code == 200, saved.text
    published = client.post(
        f"/api/training/admin/versions/{version['id']}/publish", json={}
    )
    assert published.status_code == 200, published.text

    _staff_cookie(client, accounts)
    view = client.get(f"/api/training/courses/{course_id}")
    assert view.status_code == 200, view.text
    chapter = view.json()["chapters"][0]
    assert chapter["kind"] == "practical"
    assert chapter["progress"]["status"] == "unlocked"

    buf = io.BytesIO()
    Image.new("RGB", (800, 600), (16, 96, 80)).save(buf, format="JPEG")
    upload = client.post(
        f"/api/training/chapters/{chapter['id']}/practical",
        files=[("photos", ("photo.jpg", buf.getvalue(), "image/jpeg"))],
        data={"note": "今天 09:12，0–5℃。"},
    )
    assert upload.status_code == 200, upload.text
    submission = upload.json()
    assert submission["status"] == "pending"
    assert len(submission["photo_urls"]) == 1

    _admin_cookie(client)
    pending = client.get("/api/training/admin/practical?status_value=pending")
    assert pending.status_code == 200, pending.text
    assert [row["id"] for row in pending.json()["items"]] == [submission["id"]]

    approved = client.post(f"/api/training/admin/practical/{submission['id']}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"

    _staff_cookie(client, accounts)
    done = client.get(f"/api/training/courses/{course_id}")
    assert done.status_code == 200, done.text
    assert done.json()["chapters"][0]["progress"]["status"] == "completed"
    archive = client.get("/api/training/me/archive").json()
    assert archive["stats"]["completed_courses"] == 1

    _admin_cookie(client)
    summary = client.get("/api/training/admin/stats/summary")
    assert summary.status_code == 200, summary.text
    assert summary.json()["required"] >= 1
    assert summary.json()["completed"] >= 1



def test_manager_pending_list_and_one_tap_reminder(training_http):
    client, db, accounts = training_http
    employee_id = _employee(accounts)
    _admin_cookie(client)
    got = client.put(
        f"/api/training/admin/employees/{employee_id}/stations",
        json={"station_slugs": [STATION], "primary_slug": STATION},
    )
    assert got.status_code == 200, got.text
    course = _create_course(client)
    _write_and_publish(client, course["id"])

    pending = client.get("/api/training/admin/pending")
    assert pending.status_code == 200, pending.text
    rows = pending.json()["items"]
    assert len(rows) == 1
    assert rows[0]["employee_id"] == employee_id
    assert rows[0]["course_id"] == course["id"]
    assert rows[0]["progress"] == 0
    assert rows[0]["overdue"] is False

    payload = {"employee_ids": [employee_id], "course_id": course["id"]}
    first = client.post("/api/training/admin/remind", json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["sent"] == 1

    # 同一门课每人每天只提醒一次（去重键）；重复点不再灌第二条
    again = client.post("/api/training/admin/remind", json=payload)
    assert again.json()["sent"] == 0
    inbox = _rows(
        db,
        "SELECT kind, title, body FROM app_notifications"
        " WHERE employee_id = ? ORDER BY id",
        (employee_id,),
    )
    assert [row["kind"] for row in inbox] == ["training_reminder"]
    assert inbox[0]["title"] == "店长提醒你完成培训"
    assert course["title"] in inbox[0]["body"]


def test_course_assignment_notifies_the_employee(training_http):
    client, db, accounts = training_http
    employee_id = _employee(accounts)
    # 不绑岗位，避免发布时自动报名；只验证「手动指派」那条通知
    course = _create_course(client, title="刀工基础", stations=())
    _write_and_publish(client, course["id"])

    assigned = client.post(
        f"/api/training/admin/courses/{course['id']}/assign",
        json={"employee_ids": [employee_id], "due_days": 3},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["created"] == 1

    inbox = _rows(
        db,
        "SELECT kind, title, dedupe_key FROM app_notifications"
        " WHERE employee_id = ? ORDER BY id",
        (employee_id,),
    )
    assert len(inbox) == 1
    assert inbox[0]["kind"] == "training_assigned"
    assert "刀工基础" in inbox[0]["title"]
    assert inbox[0]["dedupe_key"] == f"training:course:{course['id']}:assigned"

