#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PWA static routes and cache headers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


class PwaStaticRouteTest(unittest.TestCase):
    def test_auth_exemptions_cover_pwa_entrypoints(self):
        import main as main_module

        for path in (
            "/index.html",
            "/sw.js",
            # 票 09：工作台自己的 worker 从工作台路径下提供（脚本要落在 `/workbench/` 下，
            # 才够得着 scope `/workbench`）。
            "/workbench/sw.js",
            "/pwa/manifests/admin.webmanifest",
            "/pwa/manifests/workbench.webmanifest",
            "/pwa/icons/admin-192.png",
            "/pwa/icons/workbench-192.png",
            "/kds/sw.js",
            "/kds/manifest.webmanifest",
        ):
            self.assertTrue(main_module._is_html_auth_exempt(path), path)

    def test_flutter_entry_is_not_served_by_this_branch(self):
        import main as main_module

        # Flutter 客户端在 feat/app-client 分支（ADR 0171 的落地留到发行包能带
        # app/build/web 时）。main 这一版不服务 /app，也不许它出现在免墙表里 ——
        # 否则会出现「豁免了一个 404」的假契约。
        self.assertNotIn("/app", main_module.HTML_AUTH_PREFIXES)
        self.assertFalse(main_module._is_html_auth_exempt("/app/workbench/staff/today"))

    def test_static_files_use_pwa_cache_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spa = root / "dist"
            kds = root / "public" / "kds"
            (spa / "pwa" / "manifests").mkdir(parents=True)
            (spa / "pwa" / "icons").mkdir(parents=True)
            (spa / "workbench").mkdir(parents=True)
            kds.mkdir(parents=True)
            (spa / "sw.js").write_text("self.addEventListener('fetch',()=>{})", encoding="utf-8")
            (spa / "workbench" / "sw.js").write_text(
                "self.addEventListener('fetch',()=>{})",
                encoding="utf-8",
            )
            (spa / "pwa" / "manifests" / "admin.webmanifest").write_text(
                '{"name":"禄云管理"}',
                encoding="utf-8",
            )
            (spa / "pwa" / "manifests" / "workbench.webmanifest").write_text(
                '{"name":"厨务管家工作台","scope":"/workbench"}',
                encoding="utf-8",
            )
            (spa / "pwa" / "icons" / "admin-192.png").write_bytes(b"png")
            (spa / "pwa" / "icons" / "workbench-192.png").write_bytes(b"png")
            (kds / "sw.js").write_text("self.addEventListener('fetch',()=>{})", encoding="utf-8")
            (kds / "manifest.webmanifest").write_text(
                '{"name":"禄云 KDS"}',
                encoding="utf-8",
            )
            (spa / "index.html").write_text("<html></html>", encoding="utf-8")

            import main as main_module

            old_spa = main_module.spa_dir
            old_spa_index = main_module.spa_index_path
            old_public = main_module.public_dir
            main_module.spa_dir = str(spa)
            main_module.spa_index_path = str(spa / "index.html")
            main_module.public_dir = str(root / "public")
            try:
                client = TestClient(main_module.app)
                expected = {
                    "/index.html": ("text/html", "no-cache"),
                    "/sw.js": ("application/javascript", "no-cache"),
                    "/workbench/sw.js": ("application/javascript", "no-cache"),
                    "/pwa/manifests/admin.webmanifest": (
                        "application/manifest+json",
                        "no-cache",
                    ),
                    "/pwa/manifests/workbench.webmanifest": (
                        "application/manifest+json",
                        "no-cache",
                    ),
                    "/pwa/icons/admin-192.png": (
                        "image/png",
                        "public, max-age=86400",
                    ),
                    "/pwa/icons/workbench-192.png": (
                        "image/png",
                        "public, max-age=86400",
                    ),
                    "/kds/sw.js": ("application/javascript", "no-cache"),
                    "/kds/manifest.webmanifest": (
                        "application/manifest+json",
                        "no-cache",
                    ),
                }
                for path, (content_type, cache_control) in expected.items():
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200, path)
                    self.assertTrue(
                        response.headers["content-type"].startswith(content_type),
                        path,
                    )
                    self.assertEqual(
                        response.headers.get("cache-control"),
                        cache_control,
                        path,
                    )

                # 工作台 worker 的放宽头：脚本在 `/workbench/` 目录下时浏览器给的默认最大
                # scope 是 `/workbench/`，而 `/workbench`（首页与 start_url）不在其下 ——
                # 少了这个头，注册 scope `/workbench` 会被 SecurityError 拒掉。
                response = client.get("/workbench/sw.js")
                self.assertEqual(
                    response.headers.get("service-worker-allowed"),
                    "/workbench",
                )
            finally:
                main_module.spa_dir = old_spa
                main_module.spa_index_path = old_spa_index
                main_module.public_dir = old_public

    def test_rejects_unknown_and_retired_admin_pwa_manifests(self):
        import main as main_module

        client = TestClient(main_module.app)
        self.assertEqual(
            client.get("/pwa/manifests/unknown.webmanifest").status_code,
            404,
        )
        # 票 09 删掉的两份：它们的 start_url（`/staff/today`、`/recipe`）早已随票 03 / 07
        # 作废，还挂着的旧图标不该再拿到一份清单。工作台与管理端那两份仍然在发（真实
        # dist 里就有），所以这里只断旧名字。
        for retired in ("hygiene.webmanifest", "recipe.webmanifest"):
            self.assertEqual(
                client.get(f"/pwa/manifests/{retired}").status_code,
                404,
                retired,
            )

    def test_root_static_fallback_covers_dist_root_files(self):
        """dist 根下的文件不再靠手写路由；白名单外的路径仍然 404。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spa = root / "dist"
            spa.mkdir()
            (spa / "teaching.css").write_text(".teaching{}", encoding="utf-8")
            (spa / "index.html").write_text(
                "<!doctype html><title>spa</title>", encoding="utf-8"
            )
            (spa / "private.json").write_text("{}", encoding="utf-8")

            import main as main_module

            old_spa = main_module.spa_dir
            old_spa_index = main_module.spa_index_path
            main_module.spa_dir = str(spa)
            main_module.spa_index_path = str(spa / "index.html")
            try:
                client = TestClient(main_module.app)
                response = client.get("/teaching.css")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(
                    response.headers["content-type"].startswith("text/css")
                )
                self.assertEqual(response.text, ".teaching{}")

                # 白名单外（JSON / HTML）不进入兜底；页面路由仍然优先。
                self.assertEqual(client.get("/private.json").status_code, 404)
                login = client.get("/login")
                self.assertEqual(login.status_code, 200)
                self.assertTrue(
                    login.headers["content-type"].startswith("text/html")
                )
                self.assertEqual(client.get("/api").json()["status"], "running")
            finally:
                main_module.spa_dir = old_spa
                main_module.spa_index_path = old_spa_index

    def test_public_root_assets_have_server_routes(self):
        """admin-web/public 根下每个可服务文件都必须真的能 GET 到。

        这是不依赖 dist 的源级守卫：teaching.css 当年就是 public 里有、服务端没路由，
        构建和 CI 全绿，线上 SW 却装不上。以后新增根级 CSS/图标也会在这里被拦住。
        """
        import main as main_module

        public = Path(__file__).resolve().parents[1] / "admin-web" / "public"
        if not public.is_dir():
            self.skipTest("admin-web/public 不存在")
        files = sorted(
            path
            for path in public.iterdir()
            if path.is_file()
            and path.suffix.lower() in main_module.SPA_ROOT_STATIC_SUFFIXES
        )
        self.assertTrue(files, "admin-web/public 根下没有可服务的静态文件")

        old_spa = main_module.spa_dir
        old_spa_index = main_module.spa_index_path
        main_module.spa_dir = str(public)
        main_module.spa_index_path = str(public / "index.html")
        try:
            client = TestClient(main_module.app)
            for path in files:
                response = client.get(f"/{path.name}")
                self.assertEqual(response.status_code, 200, path.name)
        finally:
            main_module.spa_dir = old_spa
            main_module.spa_index_path = old_spa_index

    def test_service_worker_precache_urls_are_served(self):
        """构建出的 SW 预缓存清单里每一条 URL 都必须 200（有 dist 时才跑）。"""
        import re

        import main as main_module

        dist = Path(__file__).resolve().parents[1] / "admin-web" / "dist"
        sw = dist / "sw.js"
        if not sw.is_file():
            self.skipTest("admin-web/dist/sw.js 不存在（前端未构建）")
        urls = re.findall(r'\{url:"([^"]+)",revision:', sw.read_text(encoding="utf-8"))
        self.assertGreater(len(urls), 100)

        old_spa = main_module.spa_dir
        old_spa_index = main_module.spa_index_path
        main_module.spa_dir = str(dist)
        main_module.spa_index_path = str(dist / "index.html")
        try:
            client = TestClient(main_module.app)
            for url in urls:
                path = "/" + url.lstrip("/")
                response = client.get(path)
                self.assertEqual(response.status_code, 200, path)
        finally:
            main_module.spa_dir = old_spa
            main_module.spa_index_path = old_spa_index


if __name__ == "__main__":
    unittest.main()
