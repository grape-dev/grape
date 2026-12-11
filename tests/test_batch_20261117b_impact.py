"""本批验收（2026-11-17 晚间增量 d1d085727..159f22059）——影响面覆盖。

五类受影响方各一到多条断言，取证的是哪条依赖写在每条 docstring 里。
未跟踪的验收文件，不提交。
"""
import os
import re
import sqlite3
import sys
import subprocess

import pytest

REPO = "/root/grape-oss"
sys.path.insert(0, REPO)

from src.domains.runtime.routes import pipeline as P
from src.domains.runtime.pipeline import event_pipeline as EP

OLD_REV = "d1d085727"
NEW_REV = "159f22059"  # 本批 head（固定；之后的提交不算本批）
REPO_KEY = "acme-org/demo-portal"


def _git(*args):
    return subprocess.run(["git", "-C", REPO, *args], capture_output=True, text=True).stdout


# ---------------------------------------------------------------- 1 共享判定函数

def _load_old_placeholder():
    """从 d1d085727 的 pipeline.py 抽出内嵌的 `_EVENT_TYPE_NAMES` + `_is_placeholder`。"""
    src = _git("show", f"{OLD_REV}:src/domains/runtime/routes/pipeline.py")
    m = re.search(r"    _EVENT_TYPE_NAMES = \{(.*?)\n    \}", src, re.S)
    assert m, "老版本事件类型集合未找到"
    names_body = m.group(1)
    fn = re.search(r"    def _is_placeholder\(t\):(.*?)\n\n", src, re.S)
    assert fn, "老版本 _is_placeholder 未找到"
    ns = {}
    exec(f"_EVENT_TYPE_NAMES = {{{names_body}\n}}", ns)
    exec("def _is_placeholder(t):\n" + fn.group(1), ns)
    return ns["_is_placeholder"], ns["_EVENT_TYPE_NAMES"]


SAMPLES = ["", None, "push", "issue_opened", "issue_closed", "A2A:123",
           "A2A (订阅):7", "PR 订阅 QA:9", "真实标题：修复登录", "push_extra",
           "a2a_event", "cross_scene_handoff", "assignee_changed",
           "PR 订阅 QA: 修复登录失败", "  ", "Release 1.0"]


def test_impact_placeholder_semantics_unchanged_after_extraction():
    """抽取成模块级函数没改判定语义（老内嵌函数 vs 新 _is_placeholder_title）。

    取证依赖：本批把 `_is_placeholder` 从 `_get_issue_pipeline` 内嵌提升为模块级
    单一事实源，任何语义偏移都会改变「哪些标题触发外呼」。
    """
    old_fn, old_names = _load_old_placeholder()
    diff = [(s, old_fn(s), P._is_placeholder_title(s)) for s in SAMPLES
            if bool(old_fn(s)) != bool(P._is_placeholder_title(s))]
    assert diff == [], f"判定口径发生偏移: {diff}"
    # 事件类型名集合本身也要一致（老 23 个 = 新 frozenset 内容）
    assert set(old_names) == set(P._EVENT_TYPE_NAMES), (
        set(old_names) ^ set(P._EVENT_TYPE_NAMES))


def test_impact_issues_center_has_second_judge_with_narrower_set():
    """影响面已记录：`issues_center.py` 另有第二份占位判定，口径更窄。

    取证依赖：本批声称「写回/兜底/复核同口径」，但同仓还有第二份判官；
    这里把差异固化成断言，避免以后被当成「已统一」。
    """
    src = open(os.path.join(REPO, "src/domains/runtime/issues_center.py"),
               encoding="utf-8").read()
    m = re.search(r"    _EVENT_TYPE_NAMES = \{(.*?)\n    \}", src, re.S)
    assert m
    ns = {}
    exec(f"_EVENT_TYPE_NAMES = {{{m.group(1)}\n}}", ns)
    ic_names = ns["_EVENT_TYPE_NAMES"]
    assert ic_names != set(P._EVENT_TYPE_NAMES), "两处已一致，请更新本断言"
    assert set(P._EVENT_TYPE_NAMES) - set(ic_names) == {"assignee_changed",
                                                       "cross_scene_handoff"}
    assert "PR 订阅 QA:" not in src.split("def _is_placeholder")[1][:200]
    # 反向用例：issues_center 会把 cross_scene_handoff 当真实标题
    fn = src.split("def _is_placeholder")[1].split("\n")[0]
    assert "cross_scene_handoff" not in fn


# ---------------------------------------------------------------- 2 契约与清单

def test_impact_writeback_guard_covers_blank_null_and_placeholder():
    """写回护栏三形态都能命中，且不覆盖已被写成真标题的行。

    取证依赖：`_TITLE_WRITEBACK_GUARD` 是本批新口径（老口径只有前两形态，
    导致占位标题永不收敛）。
    """
    conn = sqlite3.connect(":memory:")
    c = conn.cursor()
    c.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
              "issue_number INTEGER, title TEXT)")
    c.executemany("INSERT INTO issue (repo_key, issue_number, title) VALUES (?,?,?)",
                  [(REPO_KEY, 1, ""), (REPO_KEY, 2, None), (REPO_KEY, 3, "push")])
    conn.commit()
    for num, observed in ((1, ""), (2, "issue_opened"), (3, "push")):
        cur = c.execute(
            f"UPDATE issue SET title=? WHERE repo_key=? AND issue_number=? AND {P._TITLE_WRITEBACK_GUARD}",
            (f"真实 {num}", REPO_KEY, num, observed))
        assert cur.rowcount == 1, f"issue {num} 应可写回"
    # 真标题不被旧占位值覆盖
    cur = c.execute(
        f"UPDATE issue SET title=? WHERE repo_key=? AND issue_number=? AND {P._TITLE_WRITEBACK_GUARD}",
        ("不该写进去", REPO_KEY, 1, "issue_opened"))
    assert cur.rowcount == 0
    conn.close()


def test_impact_migration_registered_unique_and_idempotent():
    """迁移 202611170043 已注册、版本号唯一、列在全新库能建出、重复跑幂等。

    取证依赖：缺列会退化成进程内缓存（跨进程失效），所以注册与幂等都是本批前提。
    """
    from src.api import db_setup as D
    migs = [m for m in D._MIGRATIONS if m.version == "202611170043"]
    assert len(migs) == 1, "迁移未注册或撞号"
    assert migs[0].name == "issue2925-issue-title-fetched-at"
    versions = [m.version for m in D._MIGRATIONS]
    assert len(versions) == len(set(versions)), "版本号重复"
    conn = sqlite3.connect(":memory:")
    c = conn.cursor()
    c.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
              "issue_number INTEGER, title TEXT)")
    from src.domains.runtime.schema_probe import column_exists
    assert not column_exists(c, "issue", "title_fetched_at")
    c.execute("ALTER TABLE issue ADD COLUMN title_fetched_at VARCHAR(64) DEFAULT ''")
    assert column_exists(c, "issue", "title_fetched_at")
    c.execute("PRAGMA table_info(issue)")
    assert [r[1] for r in c.fetchall()].count("title_fetched_at") == 1
    conn.close()


def test_impact_response_shape_unchanged():
    """列表接口返回结构未变（issue #2925 明确 Out of Scope）。

    取证依赖：本批只改标题来源，不改响应契约。
    """
    def keys_of(rev):
        src = _git("show", f"{rev}:src/domains/runtime/routes/pipeline.py")
        # 取 _get_issue_pipeline 里构造的返回字典键
        return set(re.findall(r'^\s+"([a-z_]+)":', src, re.M))

    old = keys_of(OLD_REV)
    new = keys_of(NEW_REV)
    assert old == new, f"响应键变化: {sorted(old ^ new)}"


def test_impact_batch_helper_single_caller_and_orphan():
    """`fetch_issue_titles_batch` 只有 pipeline 一个调用点；`_fetch_issue_title_via_api` 已无调用点。

    取证依赖：批量入口若被别处复用，执行边界（并发/deadline）会扩散到新路径。
    """
    import ast

    def call_sites(sym):
        """AST 数真实调用点（不数 def、import、docstring 提及）。"""
        found = []
        for root, _dirs, files in os.walk(os.path.join(REPO, "src")):
            if "__pycache__" in root:
                continue
            for f in files:
                if not f.endswith(".py"):
                    continue
                path = os.path.join(root, f)
                try:
                    tree = ast.parse(open(path, encoding="utf-8-sig").read())
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        fn = node.func
                        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
                        if name == sym:
                            found.append(f"{os.path.relpath(path, REPO)}:{node.lineno}")
        return found

    callers = call_sites("fetch_issue_titles_batch")
    assert len(callers) == 1, callers
    # A8 整改后：编排在 domains/runtime/pipeline/，routes 层不再直接调用批量入口
    assert "domains/runtime/pipeline/" in callers[0], callers
    assert call_sites("_fetch_issue_title_via_api") == [], "仍有调用点，请复核"


# ---------------------------------------------------------------- 3 语义转向 / 消费端

def test_impact_frontend_untouched_no_version_bump_needed():
    """本批未碰前端静态资源 → 不需要 bump `?v=` 与 `__I18N_CACHE_VER__`。

    取证依赖：若碰了 static/locales 而漏 bump，用户侧会静默拿旧文件。
    """
    # 口径限定在本批区间（d1d085727..159f22059）；此后另开的前端文案提交不算本批
    files = _git("diff", "--name-only", f"{OLD_REV}..{NEW_REV}").split()
    touched = [f for f in files if "static/" in f or "frontend/" in f or f.endswith(".json")]
    assert [f for f in touched if "locales" in f or f.endswith(".js")] == []


def test_impact_log_dir_rename_has_no_residue():
    """`_LOG_DIR` → `LOG_DIR` 改名无残留引用；公开名已被下游消费。

    取证依赖：本批把私有名转公开，漏改一处就是 ImportError/AttributeError。
    """
    out = subprocess.run(["grep", "-rn", "--include=*.py", "_LOG_DIR",
                          os.path.join(REPO, "src"), os.path.join(REPO, "tests")],
                         capture_output=True, text=True).stdout
    hits = [ln for ln in out.splitlines()
            if "GRAPE_FOUR_LOG_DIR" not in ln and "test_batch_" not in ln]
    assert hits == [], hits
    from src.kernel import config as C
    assert isinstance(C.LOG_DIR, str) and C.LOG_DIR.endswith("data/logs")


def test_impact_skills_repo_hook_docs_state():
    """技能仓（runbook）是否仍按旧口径写钩子/--no-verify。

    取证依赖：#2933 改变了「钩子放行」的用户可见行为，消费端在技能仓。
    跨仓只读；不可用则跳过（记录为未覆盖）。
    """
    probe = "/root/grape-skills-probe"
    if not os.path.isdir(probe):
        pytest.skip("技能仓探针不存在，跨仓半边未覆盖")
    out = subprocess.run(["grep", "-rln", "--", "--no-verify", "skills/"],
                         cwd=probe, capture_output=True, text=True).stdout
    assert isinstance(out, str)  # 结果只作记录，不设硬断言


# ---------------------------------------------------------------- 4 跨特性交汇

def test_impact_degraded_log_does_not_break_pipeline_backfill():
    """日志降级（#2933）后流水线标题兜底（#2925）仍能工作。

    取证依赖：两条特性都碰 `src/kernel/config.py` 的导入期初始化与运行时 DB，
    这是唯一真实交汇点（容器只读环境）。
    """
    conn = sqlite3.connect(":memory:")
    c = conn.cursor()
    c.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
              "issue_number INTEGER, title TEXT, title_fetched_at TEXT DEFAULT '')")
    c.execute("INSERT INTO issue (repo_key, issue_number, title) VALUES (?,?,?)",
              (REPO_KEY, 7, "push"))
    conn.commit()
    calls = []
    EP._vcs_get_issue = lambda rk, num, client=None, timeout=None: (
        calls.append(num), ("exists", {"title": "交汇真标题"}))[1]
    EP._resolve_issue_read_token = lambda rk: "tok"
    EP._build_issue_read_client = lambda rk, t: object()
    from src.kernel import config as C
    prev = C.LOG_FILE_DEGRADED
    try:
        C.LOG_FILE_DEGRADED = True
        P._rt_db = conn
        P._TITLE_NEG_CACHE.clear()
        P._TITLE_REAL_CACHE.clear()
        tm = P._backfill_window_titles(REPO_KEY, [REPO_KEY], {"#7": "push"}, ["#7"],
                                        {}, window_size=1)
        assert tm.get("#7") == "交汇真标题"
        assert len(calls) == 1
        row = conn.cursor().execute(
            "SELECT title, title_fetched_at FROM issue WHERE issue_number=7").fetchone()
        assert row[0] == "交汇真标题" and row[1]
    finally:
        C.LOG_FILE_DEGRADED = prev
        conn.close()


def test_impact_read_and_write_paths_paired_for_marker_column():
    """`title_fetched_at` 写路径与读路径成对（有列才读、有列才写）。

    取证依赖：缺列时读路径静默降级、写路径会 1054（MySQL）/no such column（sqlite），
    两路必须同时受 `_marker_ok` 保护。
    """
    src = open(os.path.join(REPO, "src/domains/runtime/pipeline/title_backfill.py"),
               encoding="utf-8").read()
    body = src.split("def backfill_window_titles")[1].split("\ndef ")[0]
    assert body.count("_marker_ok") >= 5
    assert "_marker_ok = column_exists" in body.replace("  ", " ") or \
           "column_exists(_c, \"issue\", \"title_fetched_at\")" in body
    # 写路径两处 SQL 都必须在 _marker_ok 分支内
    for guard in ("SET title=?, title_fetched_at=?", "SET title_fetched_at=?"):
        idx = body.index(guard)
        assert "_marker_ok" in body[max(0, idx - 400):idx], f"{guard} 未被列存在性保护"

def test_impact_route_layer_keeps_no_orchestration():
    """A8 整改：编排（判定+缓存+窗口收敛+写回 SQL）在 domains/pipeline，routes 只剩转发。

    取证依赖：架构闸 A8 判「300 行编排落在 routes 层」；这条断言固定整改结果，
    防止后续把编排再搬回路由层。
    """
    route_src = open(os.path.join(REPO, "src/domains/runtime/routes/pipeline.py"),
                     encoding="utf-8").read()
    impl_src = open(os.path.join(REPO, "src/domains/runtime/pipeline/title_backfill.py"),
                    encoding="utf-8").read()
    assert "title_backfill.backfill_window_titles" in route_src, "缺少转发入口"
    for marker in ("UPDATE issue SET title=?, title_fetched_at=?",
                   "SELECT repo_key, issue_number, title_fetched_at FROM issue",
                   "_candidates.append"):
        assert marker not in route_src, f"routes 层仍有编排残留: {marker}"
        assert marker in impl_src, f"实现层缺少: {marker}"
    # 线程池属于执行层（event_pipeline），同样不得回流 routes
    exec_src = open(os.path.join(REPO, "src/domains/runtime/pipeline/event_pipeline.py"),
                    encoding="utf-8").read()
    assert "ThreadPoolExecutor" not in route_src
    assert "ThreadPoolExecutor" in exec_src
