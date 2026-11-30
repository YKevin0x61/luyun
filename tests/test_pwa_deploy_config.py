#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PWA 部署面：反代直出 SPA 壳、iOS 主屏幕声明与两份清单的落点。

这里只读配置文件与静态源，不启动应用；运行时行为由
tests/test_pwa_static.py 覆盖。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PwaReverseProxyTest(unittest.TestCase):
    """反代必须把工作台首页当 SPA 壳直出，且壳不许被缓存。"""

    def setUp(self):
        self.nginx = (ROOT / "deploy/nginx.conf").read_text(encoding="utf-8")
        self.caddy = (ROOT / "deploy/Caddyfile").read_text(encoding="utf-8")

    def test_nginx_serves_workbench_root_from_spa_shell(self):
        # dist/workbench/ 只因 workbench/sw.js 存在、里面没有 index.html；交给
        # 目录 try_files 会命中目录后 403/404，工作台 PWA 的 start_url 打不开。
        for marker in ("location = /workbench {", "location = /workbench/ {"):
            self.assertIn(marker, self.nginx)
        block = self.nginx.split("location = /workbench {", 1)[1].split("}", 1)[0]
        self.assertIn("try_files /index.html =404;", block)
        self.assertIn('add_header Cache-Control "no-cache" always;', block)

    def test_caddy_serves_workbench_root_from_spa_shell(self):
        self.assertIn("@workbench_index path /workbench /workbench/", self.caddy)
        block = self.caddy.split("handle @workbench_index {", 1)[1].split("}", 1)[0]
        self.assertIn("rewrite * /index.html", block)
        self.assertIn('header Cache-Control "no-cache"', block)

    def test_spa_shells_are_not_cached(self):
        # Caddy 块内有 try_files {path}，按 } 截断会切在占位符里，直接看
        # @spa 之后的尾部（它是文件最后一个 handle）。
        spa_tail = self.caddy.split("handle @spa {", 1)[1]
        self.assertIn('header Cache-Control "no-cache"', spa_tail)
        self.assertIn(
            'add_header Cache-Control "no-cache" always;',
            self.nginx.split("location ~ ^/(admin|sales-report|logs|wecom-push|workbench)", 1)[1],
        )


class PwaIosStandaloneTest(unittest.TestCase):
    """iOS 从主屏幕打开时按独立 App 运行，标题要跟当前页面所属 App 走。"""

    def test_pages_declare_ios_standalone_metas(self):
        # public/kds/ 被 .gitignore 排除（发布时由 build_kds.sh 重新生成），
        # CI 上不一定存在；源模板 kds/index.html 才是必须带声明的那一份。
        pages = ["admin-web/index.html", "kds/index.html"]
        build_output = ROOT / "public/kds/index.html"
        if build_output.exists():
            pages.append("public/kds/index.html")
        for page in pages:
            html = (ROOT / page).read_text(encoding="utf-8")
            self.assertIn('name="apple-mobile-web-app-capable" content="yes"', html, page)
            self.assertIn('name="apple-mobile-web-app-status-bar-style"', html, page)
            self.assertIn('name="apple-mobile-web-app-title"', html, page)

    def test_kds_build_output_keeps_the_app_title(self):
        build_output = ROOT / "public/kds/index.html"
        if not build_output.exists():
            self.skipTest("KDS 构建产物未生成（public/kds/ 被 gitignore）")
        html = build_output.read_text(encoding="utf-8")
        self.assertIn('content="厨务管家 KDS"', html)


class PwaManifestContentTest(unittest.TestCase):
    """两份清单各管一段路径；工作台清单的 start_url/scope 锁在工作台根。"""

    def test_workbench_manifest_starts_at_workbench(self):
        manifest = json.loads(
            (ROOT / "admin-web/public/pwa/manifests/workbench.webmanifest").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["start_url"], "/workbench")
        self.assertEqual(manifest["scope"], "/workbench")
        self.assertEqual(manifest["id"], "/workbench/")
        self.assertEqual(manifest["display"], "standalone")

    def test_admin_manifest_stays_root_scoped(self):
        manifest = json.loads(
            (ROOT / "admin-web/public/pwa/manifests/admin.webmanifest").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["start_url"], "/")
        self.assertEqual(manifest["scope"], "/")


if __name__ == "__main__":
    unittest.main()
