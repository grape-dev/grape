import ast
import os
import sys
from typing import ClassVar

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

REPO_KEY = "gitcode:prio/repo"
UID = "prio-uid-1"
PERSONAL_CTX_FILES = {
    "src/kernel/session_manager.py",
    "src/domains/mgmt/routes/skills.py",
}


def _iter_py(root):
    for base, _dirs, files in os.walk(root):
        for fn in files:
            if fn.endswith(".py"):
                yield os.path.join(base, fn)


def _call_kwargs(path):
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute):
            name = fn.attr
        elif isinstance(fn, ast.Name):
            name = fn.id
        else:
            continue
        kws = {k.arg for k in node.keywords if k.arg}
        out.append((name, node.lineno, kws))
    return out


class TestCallSiteGuard:

    RESOLVERS: ClassVar[frozenset[str]] = frozenset({
        "resolve_skill_id",
        "resolve_skill_dispatch",
        "build_skill_display_map",
        "resolve_skill_display_name",
        "resolve_node_skill_display",
    })

    def test_user_id_calls_declare_allow_user(self):
        src_root = os.path.join(os.path.dirname(__file__), "..", "..", "src")
        offenders = []
        for path in _iter_py(os.path.normpath(src_root)):
            for name, lineno, kws in _call_kwargs(path):
                if name not in self.RESOLVERS:
                    continue
                if "user_id" in kws and "allow_user" not in kws:
                    offenders.append(f"{os.path.relpath(path, os.path.normpath(src_root))}:{lineno} {name}")
        assert not offenders, (
            "以下调用点传了 user_id 却没声明 allow_user——默认 False 下个人上下文会"
            "查不到自己的技能，或共享通道被个人档污染（按需显式传 True/False）：\n"
            + "\n".join(offenders))

    def test_personal_context_sites_pass_true(self):
        repo = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
        for rel in sorted(PERSONAL_CTX_FILES):
            hits = [kws for name, _ln, kws in _call_kwargs(os.path.join(repo, rel))
                    if name in ("resolve_skill_id", "resolve_skill_dispatch")
                    and "allow_user" in kws]
            assert hits, f"{rel}: 未找到显式 allow_user 的解析调用"
            assert any("user_id" in kws for kws in hits), (
                f"{rel}: 个人上下文的解析调用必须同时传 user_id + allow_user=True")


def _seed_skill(skill_name, display_name, scope, owner_id=""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO skill (skill_name, display_name, scope, owner_id, is_active)"
            " VALUES (?,?,?,?,1)",
            (skill_name, display_name, scope, owner_id))
        db.commit()


@pytest.fixture()
def clean_skills():
    from src.kernel.session_manager import db, db_lock

    def _wipe():
        with db_lock:
            db.cursor().execute("DELETE FROM skill WHERE skill_name LIKE 'prio-%'")
            db.commit()

    _wipe()
    yield
    _wipe()


class TestResolveDefaultSafe:
    SN = "prio-dup-cli"

    def test_default_prefers_repo_over_personal(self, clean_skills):
        from src.domains.mgmt.user import db as udb
        _seed_skill(self.SN, "官方", "official")
        _seed_skill(self.SN, "仓库", "repo", REPO_KEY)
        _seed_skill(self.SN, "个人", "user", UID)
        repo_row = udb.resolve_skill_id(self.SN, repo_key=REPO_KEY, user_id=UID)
        assert repo_row, "默认必须命中 repo 档"
        assert udb.get_skill_by_id(repo_row)["scope"] == "repo"

    def test_explicit_true_restores_personal_priority(self, clean_skills):
        from src.domains.mgmt.user import db as udb
        _seed_skill(self.SN, "官方", "official")
        _seed_skill(self.SN, "仓库", "repo", REPO_KEY)
        _seed_skill(self.SN, "个人", "user", UID)
        sid = udb.resolve_skill_id(self.SN, repo_key=REPO_KEY, user_id=UID,
                                   allow_user=True)
        assert sid and udb.get_skill_by_id(sid)["scope"] == "user"

    def test_personal_only_name_not_resolved_by_default(self, clean_skills):
        from src.domains.mgmt.user import db as udb
        _seed_skill(self.SN, "个人", "user", UID)
        assert udb.resolve_skill_id(self.SN, repo_key=REPO_KEY, user_id=UID) == 0
        assert udb.resolve_skill_id(self.SN, repo_key=REPO_KEY, user_id=UID,
                                    allow_user=True)


class TestDisplayParityWithDispatch:
    SN = "prio-dup-cli"

    def test_display_map_default_ignores_personal(self, clean_skills):
        from src.api.skill_display import build_skill_display_map
        _seed_skill(self.SN, "官方-名", "official")
        _seed_skill(self.SN, "仓库-名", "repo", REPO_KEY)
        _seed_skill(self.SN, "个人-名", "user", UID)
        assert build_skill_display_map(REPO_KEY, UID)[self.SN] == "仓库-名"
        assert build_skill_display_map(REPO_KEY, UID, allow_user=True)[self.SN] == "个人-名"

    def test_display_name_without_skill_id_follows_dispatch(self, clean_skills):
        from src.api.skill_display import resolve_skill_display_name
        _seed_skill(self.SN, "官方-名", "official")
        _seed_skill(self.SN, "仓库-名", "repo", REPO_KEY)
        _seed_skill(self.SN, "个人-名", "user", UID)
        assert resolve_skill_display_name(
            self.SN, repo_key=REPO_KEY, user_id=UID) == "仓库-名"
        assert resolve_skill_display_name(
            self.SN, repo_key=REPO_KEY, user_id=UID, allow_user=True) == "个人-名"

class TestTaskAllowUserDefaultSafe:

    def test_missing_task_or_column_defaults_false(self):
        from src.domains.runtime.engine.service import task_skill_allow_user
        assert task_skill_allow_user(None) is False
        assert task_skill_allow_user({}) is False
        assert task_skill_allow_user({"skill_allow_user": None}) is False

    def test_persisted_values_wins(self):
        from src.domains.runtime.engine.service import task_skill_allow_user
        assert task_skill_allow_user({"skill_allow_user": 1}) is True
        assert task_skill_allow_user({"skill_allow_user": 0}) is False
        assert task_skill_allow_user({"skill_allow_user": "false"}) is False
