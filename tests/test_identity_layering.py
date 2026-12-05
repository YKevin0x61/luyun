#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""身份值类型的分层守卫（ADR 0170 §6）。

三条静态断言，不是行为单测：

1. 非工作台路由模块不得再按 dict 键读身份（`identity["kind"]` / `identity.get(...)`）——
   一律走 `SessionIdentity` 的属性与 `has_cap()`。`api/hygiene.py` 是另一条 dict 链
   （ADR 0170 §5 明确不进本票），单独豁免。
2. `services/identity/*.py` 不得 import fastapi / starlette / `main` —— 公共层零框架、
   零装配，否则服务层就无法脱离 HTTP 测试。
3. `SessionIdentity(...)` / 别名 `WorkbenchActor(...)` 的直接构造只允许出现在
   `api/security.py`、`api/workbench_boundary.py`、`services/identity/session.py`；
   其余地方走 `admin()` / `staff()` 类方法。
"""

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
API = REPO / "api"
IDENTITY = REPO / "services" / "identity"

# api/hygiene.py 自带同名 require_staff_session 并返回 dict；ADR 0170 §5 划出本票。
DICT_READ_EXEMPT = {"hygiene.py"}

CONSTRUCTORS = {"SessionIdentity", "WorkbenchActor"}
CONSTRUCTOR_FILES = {
    "api/security.py",
    "api/workbench_boundary.py",
    "services/identity/session.py",
}
FORBIDDEN_IDENTITY_IMPORTS = {"fastapi", "starlette", "main"}


def _relative(path):
    return path.relative_to(REPO).as_posix()


def _parse(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _dict_identity_reads(tree):
    """返回 (行号, 写法) 列表：identity[...] 与 identity.get(...)。"""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            if node.value.id == "identity":
                found.append((node.lineno, "identity[...]"))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "identity"
            ):
                found.append((node.lineno, "identity.get(...)"))
    return found


def test_route_modules_read_identity_through_the_value_type():
    offenders = []
    for path in sorted(API.glob("*.py")):
        if path.name in DICT_READ_EXEMPT:
            continue
        for lineno, form in _dict_identity_reads(_parse(path)):
            offenders.append("%s:%d %s" % (_relative(path), lineno, form))
    assert offenders == [], offenders


def test_identity_layer_has_no_framework_or_composition_root_imports():
    offenders = []
    for path in sorted(IDENTITY.glob("*.py")):
        tree = _parse(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in FORBIDDEN_IDENTITY_IMPORTS:
                        offenders.append("%s:%d import %s" % (_relative(path), node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                if root in FORBIDDEN_IDENTITY_IMPORTS:
                    offenders.append(
                        "%s:%d from %s" % (_relative(path), node.lineno, node.module)
                    )
    assert offenders == [], offenders


def test_identity_value_is_constructed_only_in_producers():
    offenders = []
    for path in sorted(list(API.glob("*.py")) + list(IDENTITY.glob("*.py"))):
        for node in ast.walk(_parse(path)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in CONSTRUCTORS
            ):
                rel = _relative(path)
                if rel not in CONSTRUCTOR_FILES:
                    offenders.append("%s:%d %s(...)" % (rel, node.lineno, node.func.id))
    assert offenders == [], offenders
