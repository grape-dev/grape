"""Issue #6112：pulls files 每项回填 canonical ``status``（上游仅新增文件带 status）。

上游 GitCode v5 对修改/删除/重命名文件省略 ``status``，仅新增文件返回 ``added``。
本用例锁定 mgmt 投影层按「权威布尔位 → 显式 status → 改名标记 → diff 头」回填，
覆盖 added/modified/removed/renamed 四类；无 diff 时保守回填 modified，并保留上游显式
unchanged/copied。
"""
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key

UID = "u6112"
OWNER = "o6112"
REPO = "r6112"
BOT = "bot_tok_6112"


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    yield TestClient(app)
    app.dependency_overrides.clear()


def _fetch_files(_client, upstream, monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _client.get(f"/api/git-repo/{OWNER}/{REPO}/pulls/9/files")
    assert r.status_code == 200, r.text
    body = r.json()
    return body["files"] if isinstance(body, dict) else body


def test_pull_files_status_backfilled_for_all_change_types(monkeypatch, _client):
    """四类变更类型全部可用：added（显式）、modified（diff hunk）、removed（hunk 新起始 0）、
    renamed（previous_filename / rename from-to）。"""
    upstream = [
        # 新增：上游显式 status + 典型新增 hunk
        {"filename": "docs/new.md", "status": "added", "additions": 3, "deletions": 0,
         "patch": {"diff": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}},
        # 修改：上游无 status，hunk 老/新起始行非 0（生产 PR #3074 形态）
        {"filename": "README.md", "additions": 16, "deletions": 0,
         "patch": {"diff": "@@ -162,6 +162,22 @@\n+added lines"}},
        # 删除：上游无 status，新文件行号起始为 0
        {"filename": "src/gone.py", "additions": 0, "deletions": 4,
         "patch": {"diff": "@@ -1,4 +0,0 @@\n-a\n-b\n-c\n-d"}},
        # 重命名：显式 previous_filename（纯改名可能无内容 hunk）
        {"filename": "src/new_name.py", "previous_filename": "src/old_name.py",
         "additions": 0, "deletions": 0,
         "patch": {"diff": ""}},
        # 重命名：无 previous_filename，但 diff 头带 rename from/to
        {"filename": "src/another.py", "additions": 1, "deletions": 1,
         "patch": {"diff": "rename from src/before.py\nrename to src/another.py\n"
                            "@@ -1 +1 @@\n-x\n+y"}},
        # 删除：diff 带 deleted file mode
        {"filename": "legacy.txt", "additions": 0, "deletions": 2,
         "patch": {"diff": "deleted file mode 100644\n@@ -1,2 +0,0 @@\n-a\n-b"}},
    ]

    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["docs/new.md"]["status"] == "added"
    assert files["README.md"]["status"] == "modified"
    assert files["src/gone.py"]["status"] == "removed"
    assert files["src/new_name.py"]["status"] == "renamed"
    assert files["src/another.py"]["status"] == "renamed"
    assert files["legacy.txt"]["status"] == "removed"

    # 每个条目都有 status（出参契约：不再有 null）
    for f in files.values():
        assert f.get("status")


def test_pull_files_status_no_diff_is_never_unchanged(monkeypatch, _client):
    """F2：PR 变更文件列表里的条目即已变更，无 diff/行数证据时也不得回填 unchanged。"""
    upstream = [
        # 无 diff、无 status，行数均零：仍是列表内变更条目，保守判 modified
        {"filename": "empty_or_stale.txt", "additions": 0, "deletions": 0},
        # 无 diff、无 status，但行数证明内容有变更 → modified
        {"filename": "assets/logo.png", "additions": 5, "deletions": 2},
        # 行数字段缺失：未知，也不得 unchanged
        {"filename": "unknown.bin"},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    for name in ("empty_or_stale.txt", "assets/logo.png", "unknown.bin"):
        assert files[name]["status"] == "modified"
        assert files[name]["status"] != "unchanged"


def test_pull_files_status_binary_without_diff_is_modified(monkeypatch, _client):
    """F2：真实二进制条目（无 diff、0/0 行、patch.binary=true）判 modified，
    且 diff_unavailable_reason=binary 与 status 不再自相矛盾。"""
    upstream = [
        {"filename": "assets/photo.png", "additions": 0, "deletions": 0,
         "patch": {"diff": "", "binary": True}},
        {"filename": "assets/huge.bin", "additions": 0, "deletions": 0,
         "patch": {"diff": "", "too_large": True}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["assets/photo.png"]["status"] == "modified"
    assert files["assets/photo.png"]["diff_unavailable_reason"] == "binary"
    assert files["assets/huge.bin"]["status"] == "modified"
    assert files["assets/huge.bin"]["diff_unavailable_reason"] == "too_large"


def test_pull_files_status_keeps_existing_fields_intact(monkeypatch, _client):
    """回归：#6112 只新增 status，filename/additions/deletions/patch.diff/diff 别名不变。"""
    upstream = [
        {"filename": "README.md", "additions": 16, "deletions": 0,
         "patch": {"diff": "@@ -1 +1 @@\n+hello"}},
    ]
    files = _fetch_files(_client, upstream, monkeypatch)
    f = files[0]
    assert f["status"] == "modified"
    assert f["filename"] == "README.md"
    assert f["additions"] == 16 and f["deletions"] == 0
    assert f["patch"] == {"diff": "@@ -1 +1 @@\n+hello"}
    assert f["diff"] == f["patch"]["diff"] == "@@ -1 +1 @@\n+hello"
    assert "diff_unavailable_reason" not in f

def test_pull_files_status_ignores_markers_inside_modified_body(monkeypatch, _client):
    """F1：修改文件正文里的 +--- /dev/null、+new file mode、+rename from 等字面量，
    出现在首个 @@ 之后，不得被当作头标记而误判 added/removed/renamed。"""
    upstream = [
        {"filename": "src/literal.py", "additions": 4, "deletions": 0,
         "patch": {"diff": "@@ -10,3 +10,7 @@\n keep\n"
                            "+--- /dev/null\n"
                            "+new file mode 100644\n"
                            "+deleted file mode 100644\n"
                            "+rename from old.py\n"
                            "+rename to new.py"}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["src/literal.py"]["status"] == "modified"


def test_pull_files_status_reads_anchored_git_headers(monkeypatch, _client):
    """F1：带真实 git 头部的 added/removed/renamed 仍按行首锚定标记正确回填。"""
    upstream = [
        {"filename": "new.txt", "additions": 2, "deletions": 0,
         "patch": {"diff": "diff --git a/new.txt b/new.txt\nnew file mode 100644\n"
                            "index 0000000..1111111\n--- /dev/null\n+++ b/new.txt\n"
                            "@@ -0,0 +1,2 @@\n+a\n+b"}},
        {"filename": "gone.txt", "additions": 0, "deletions": 2,
         "patch": {"diff": "diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\n"
                            "index 1111111..0000000\n--- a/gone.txt\n+++ /dev/null\n"
                            "@@ -1,2 +0,0 @@\n-a\n-b"}},
        {"filename": "new_name.py", "additions": 1, "deletions": 1,
         "patch": {"diff": "diff --git a/old_name.py b/new_name.py\nsimilarity index 90%\n"
                            "rename from old_name.py\nrename to new_name.py\n"
                            "@@ -1 +1 @@\n-x\n+y"}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["new.txt"]["status"] == "added"
    assert files["gone.txt"]["status"] == "removed"
    assert files["new_name.py"]["status"] == "renamed"


def test_pull_files_status_without_header_prefers_modified(monkeypatch, _client):
    """F2：无头部（纯 hunk）的 @@ -0,0 +1,N 存在歧义（新文件 vs 空文件追加），
    无头部时优先判 modified；只有显式 status 或 new file mode 头部才判 added。"""
    upstream = [
        # 无头部、无 status：歧义样本，保守判 modified
        {"filename": "ambiguous.txt", "additions": 5, "deletions": 0,
         "patch": {"diff": "@@ -0,0 +1,5 @@\n+a\n+b\n+c\n+d\n+e"}},
        # 显式 status 优先，仍是 added
        {"filename": "explicit.txt", "status": "added", "additions": 5, "deletions": 0,
         "patch": {"diff": "@@ -0,0 +1,5 @@\n+a\n+b\n+c\n+d\n+e"}},
        # 带 new file mode 头部：可证新增
        {"filename": "headered.txt", "additions": 1, "deletions": 0,
         "patch": {"diff": "new file mode 100644\n--- /dev/null\n+++ b/headered.txt\n"
                            "@@ -0,0 +1 @@\n+a"}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["ambiguous.txt"]["status"] == "modified"
    assert files["explicit.txt"]["status"] == "added"
    assert files["headered.txt"]["status"] == "added"


def test_pull_files_status_consumes_patch_authoritative_flags(monkeypatch, _client):
    """F1：GitCode 在 patch.new_file/deleted_file/renamed_file 给权威真值，
    必须优先于 diff 文本/行数消费（真实 PR #3074 形态：patch 带全部三键）。"""
    upstream = [
        # 真实改名：patch.renamed_file=true + 纯内容 hunk（无 rename from/to 文本）→ renamed
        {"filename": "src/after.py", "additions": 1, "deletions": 1,
         "patch": {"diff": "@@ -1 +1 @@\n-x\n+y",
                   "new_file": False, "deleted_file": False, "renamed_file": True,
                   "old_path": "src/before.py", "new_path": "src/after.py"}},
        # 真实新增：patch.new_file=true（即使 hunk 无 new file mode 头）→ added
        {"filename": "src/fresh.py", "additions": 2, "deletions": 0,
         "patch": {"diff": "@@ -0,0 +1,2 @@\n+a\n+b",
                   "new_file": True, "deleted_file": False, "renamed_file": False,
                   "old_path": "src/fresh.py", "new_path": "src/fresh.py"}},
        # 真实删除：patch.deleted_file=true → removed
        {"filename": "src/gone.py", "additions": 0, "deletions": 3,
         "patch": {"diff": "@@ -1,3 +0,0 @@\n-a\n-b\n-c",
                   "new_file": False, "deleted_file": True, "renamed_file": False,
                   "old_path": "src/gone.py", "new_path": "src/gone.py"}},
        # 清空但未删除：patch.deleted_file=false，hunk 新起始 0 不得误判 removed → modified
        {"filename": "src/emptied.py", "additions": 0, "deletions": 4,
         "patch": {"diff": "@@ -1,4 +0,0 @@\n-a\n-b\n-c\n-d",
                   "new_file": False, "deleted_file": False, "renamed_file": False,
                   "old_path": "src/emptied.py", "new_path": "src/emptied.py"}},
        # 二进制且无 diff：三键均 false → modified（与 F2 一致的权威路径）
        {"filename": "assets/logo.png", "additions": 0, "deletions": 0,
         "patch": {"diff": "", "binary": True,
                   "new_file": False, "deleted_file": False, "renamed_file": False,
                   "old_path": "assets/logo.png", "new_path": "assets/logo.png"}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["src/after.py"]["status"] == "renamed"
    assert files["src/fresh.py"]["status"] == "added"
    assert files["src/gone.py"]["status"] == "removed"
    assert files["src/emptied.py"]["status"] == "modified"
    assert files["assets/logo.png"]["status"] == "modified"


def test_pull_files_status_preserves_explicit_provider_values(monkeypatch, _client):
    """A14：provider 显式 status 是权威值，不得被 old_path 真值或改名推断改写。

    GitLab `/changes` 的普通修改条目也带 ``old_path``（与 filename 相等）；只有旧路径
    确实变化才是改名。``unchanged``/``copied`` 原样保留，且 unchanged 的零行条目
    ``diff_unavailable_reason`` 仍是 empty_file（reason 在 status 投影前计算）。
    """
    upstream = [
        # 普通修改：old_path 与 filename 相等，显式 added 应保留
        {"filename": "src/a.py", "old_path": "src/a.py", "status": "added",
         "new_file": False, "deleted_file": False, "renamed_file": False,
         "additions": 0, "deletions": 0, "patch": {"diff": ""}},
        # 零行未变更：显式 unchanged 保留，reason 仍为 empty_file
        {"filename": "same.txt", "old_path": "same.txt", "status": "unchanged",
         "additions": 0, "deletions": 0, "patch": {"diff": ""}},
        # 复制：保留 copied 语义，不改写成 added
        {"filename": "copy.py", "old_path": "source.py", "status": "copied",
         "additions": 0, "deletions": 0, "patch": {"diff": ""}},
        # 真实改名：旧路径不同，显式 renamed 保留
        {"filename": "src/new_name.py", "old_path": "src/old_name.py", "status": "renamed",
         "additions": 0, "deletions": 0, "patch": {"diff": ""}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["src/a.py"]["status"] == "added"
    assert files["same.txt"]["status"] == "unchanged"
    assert files["same.txt"]["diff_unavailable_reason"] == "empty_file"
    assert files["copy.py"]["status"] == "copied"
    assert files["src/new_name.py"]["status"] == "renamed"


def test_pull_files_status_old_path_equal_is_not_rename(monkeypatch, _client):
    """F1：没有显式 status 时，old_path == filename 的普通修改不得判 renamed。"""
    upstream = [
        {"filename": "src/plain.py", "old_path": "src/plain.py",
         "additions": 1, "deletions": 0,
         "patch": {"diff": "@@ -1 +1,2 @@\n a\n+b"}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["src/plain.py"]["status"] == "modified"


def test_pull_files_status_header_only_diffs(monkeypatch, _client):
    """F2：无 hunk 的纯头部 diff（空文件新增/删除、100% 改名）仍按标记判定。"""
    upstream = [
        {"filename": "empty_new.txt", "additions": 0, "deletions": 0,
         "patch": {"diff": "new file mode 100644\n--- /dev/null\n+++ b/empty_new.txt\n"}},
        {"filename": "empty_gone.txt", "additions": 0, "deletions": 0,
         "patch": {"diff": "deleted file mode 100644\n--- a/empty_gone.txt\n+++ /dev/null\n"}},
        {"filename": "renamed_only.py", "additions": 0, "deletions": 0,
         "patch": {"diff": "similarity index 100%\nrename from old_only.py\n"
                            "rename to renamed_only.py\n"}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["empty_new.txt"]["status"] == "added"
    assert files["empty_gone.txt"]["status"] == "removed"
    assert files["renamed_only.py"]["status"] == "renamed"


def test_pull_files_status_consumes_item_level_flags(monkeypatch, _client):
    """F1：GitLab 归一后的布尔位在 item 级（无 patch 子对象）也要消费。"""
    upstream = [
        {"filename": "src/fresh.py", "new_file": True, "deleted_file": False,
         "renamed_file": False, "additions": 1, "deletions": 0},
        {"filename": "src/gone.py", "new_file": False, "deleted_file": True,
         "renamed_file": False, "additions": 0, "deletions": 1},
        {"filename": "src/after.py", "new_file": False, "deleted_file": False,
         "renamed_file": True, "old_path": "src/before.py", "additions": 0, "deletions": 0},
        {"filename": "src/plain.py", "new_file": False, "deleted_file": False,
         "renamed_file": False, "additions": 0, "deletions": 0},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["src/fresh.py"]["status"] == "added"
    assert files["src/gone.py"]["status"] == "removed"
    assert files["src/after.py"]["status"] == "renamed"
    assert files["src/plain.py"]["status"] == "modified"


def test_fetch_all_applies_status_projection(monkeypatch):
    """CS8-02：分页全量出口（files_enrich / merge gate 入口）也必须回填 status。"""
    import src.domains.runtime.vcs.git_repo_support as gr
    upstream = [
        {"filename": "a.py", "additions": 1, "deletions": 0,
         "patch": {"diff": "@@ -1 +1,2 @@\n a\n+b"}},
        {"filename": "b.py", "status": "added", "additions": 1, "deletions": 0},
        {"filename": "c.py", "additions": 0, "deletions": 1,
         "patch": {"diff": "@@ -1 +0,0 @@\n-a"}},
        {"filename": "d.py", "old_path": "old_d.py", "additions": 0, "deletions": 0,
         "patch": {"diff": ""}},
    ]
    monkeypatch.setattr(gr, "_vcs_req", lambda *a, **k: upstream)
    files, _hint, _complete = gr._pull_files_fetch_all("o6112", "r6112", 9, "gitcode", "tok")
    got = {f["filename"]: f["status"] for f in files}
    assert got == {"a.py": "modified", "b.py": "added", "c.py": "removed", "d.py": "renamed"}

def test_flags_priority_is_global_across_sources(monkeypatch, _client):
    """CS2-05：跨 item/patch 来源也必须按 renamed > new_file > deleted_file 统一判定。"""
    upstream = [
        {"filename": "src/both.py", "new_file": True, "deleted_file": False,
         "renamed_file": False, "additions": 1, "deletions": 0,
         "patch": {"diff": "@@ -0,0 +1 @@\n+a",
                   "new_file": False, "deleted_file": False, "renamed_file": True}},
    ]
    files = {f["filename"]: f for f in _fetch_files(_client, upstream, monkeypatch)}
    assert files["src/both.py"]["status"] == "renamed"
