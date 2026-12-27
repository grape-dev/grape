"""个人 Loop 仓库在默认市场列表里的可见性（QA A9 / PR #4659）。

规则：默认 `GET /api/scenes/market`（不传 scope）只返回公共市场内容——
`official` / `repo`，**不包含** `scope='org'` 的模板与 `scope='user'` 的个人 Loop。
个人 Loop 只能由属主通过 `scope=user` 查询（按 `source_user_id` 归属过滤）。

这里直接打 DB 层（`list_scene_market`），与路由默认参数口径一致；
逐 id 入口的属主隔离见 `tests/mgmt/test_scene_personal_loop.py::PersonalSceneVisibilityTest`。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

OWNER_A = "d19c6643-d7db-41cd-84b1-07d59ccae889"
OWNER_B = "e28b7754-e8ec-42de-95c2-18e60ddbf990"
NAME_A = "qa4659-a-personal"
NAME_B = "qa4659-b-personal"
REPO_NAME = "qa4659-repo-scene"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


@pytest.fixture()
def seeded():
    """两条不同属主的个人 Loop + 一条仓库 Loop。"""
    from src.domains.mgmt.user.db import create_scene_market, delete_scene_market

    ids = {}
    for name, owner in ((NAME_A, OWNER_A), (NAME_B, OWNER_B)):
        try:
            ids[name] = create_scene_market(
                name=name, display_name=name, description="qa", scope="user",
                source_user_id=owner, created_by="qa4659")
        except Exception:  # 已存在（重复运行时）→ 取不到 id 也不影响列表断言
            ids[name] = 0
    try:
        ids[REPO_NAME] = create_scene_market(
            name=REPO_NAME, display_name="qa repo scene", description="qa", scope="repo",
            repo_key="gitcode:qa4659/repo", created_by="qa4659")
    except Exception:
        ids[REPO_NAME] = 0
    yield ids
    for name, mid in ids.items():
        if mid:
            try:
                delete_scene_market(int(mid))
            except Exception:  # noqa: BLE001 - 清理失败不影响断言结果
                pass


def _names(scenes):
    return {s.get("name") for s in scenes}


def test_default_market_list_excludes_personal_loops(seeded):
    from src.domains.mgmt.user.db import list_scene_market

    scenes, _total = list_scene_market(page=1, page_size=200)
    names = _names(scenes)
    assert NAME_A not in names, "默认市场列表不能出现别人的个人 Loop"
    assert NAME_B not in names
    assert all(s.get("scope") != "user" for s in scenes), "默认列表不得返回任何个人 Loop 行"
    assert REPO_NAME in names, "仓库 Loop 仍应出现在默认列表"


def test_scope_user_returns_only_owner_rows(seeded):
    from src.domains.mgmt.user.db import list_scene_market

    scenes_a, _ = list_scene_market(scope="user", user_id=OWNER_A, page=1, page_size=200)
    names_a = _names(scenes_a)
    assert NAME_A in names_a
    assert NAME_B not in names_a, "属主过滤：A 不能看到 B 的个人 Loop"

    scenes_b, _ = list_scene_market(scope="user", user_id=OWNER_B, page=1, page_size=200)
    names_b = _names(scenes_b)
    assert NAME_B in names_b
    assert NAME_A not in names_b

    scenes_anon, _ = list_scene_market(scope="user", user_id="", page=1, page_size=200)
    assert NAME_A not in _names(scenes_anon)
    assert NAME_B not in _names(scenes_anon)