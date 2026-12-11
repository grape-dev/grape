"""本批验收（2026-11-17 晚间增量）——疑虑探针：逐条判「应验 / 未应验」。

每条断言都对应台账里的一条疑虑；打印实测值，便于主人按条号回销。
未跟踪的验收文件，不提交。
"""
import os
import sqlite3
import subprocess
import sys

import pytest

REPO = "/root/grape-oss"
sys.path.insert(0, REPO)

from src.domains.runtime.routes import pipeline as P
from src.domains.runtime.pipeline import event_pipeline as EP
from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "acme-org/demo-portal"
OLD_REV = "d1d085727"

SUB = r'''
import os, sqlite3, sys
sys.path.insert(0, "/root/grape-oss")
from src.domains.runtime.routes import pipeline as P
from src.domains.runtime.pipeline import event_pipeline as EP
calls = []
EP._vcs_get_issue = lambda rk, num, client=None, timeout=None: (
    calls.append(int(num)), ("exists", {"title": ""}))[1]
EP._resolve_issue_read_token = lambda rk: "tok"
EP._build_issue_read_client = lambda rk, t: object()
conn = sqlite3.connect(os.environ["PROBE_DB"])
P._rt_db = conn
rows = conn.cursor().execute("SELECT issue_number, title FROM issue").fetchall()
tm = {"#%d" % n: (t or "") for n, t in rows}
ids = ["#%d" % n for n, _ in rows]
P._backfill_window_titles("acme-org/demo-portal", ["acme-org/demo-portal"], tm, ids,
                          {}, window_size=len(ids))
print("CALLS=%d" % len(calls))
'''


def _make_db(path, with_col=True, n=97, title="push"):
    conn = sqlite3.connect(path)
    c = conn.cursor()
    ddl = ("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
           "issue_number INTEGER, title TEXT")
    ddl += ", title_fetched_at TEXT DEFAULT '')" if with_col else ")"
    c.execute(ddl)
    for i in range(1, n + 1):
        c.execute("INSERT INTO issue (repo_key, issue_number, title) VALUES (?,?,?)",
                  (REPO_KEY, i, title))
    conn.commit()
    return conn


def _run_proc(script, db):
    env = os.environ.copy()
    env["PROBE_DB"] = str(db)
    env["PYTHONPATH"] = REPO
    r = subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    for ln in r.stdout.splitlines():
        if ln.startswith("CALLS="):
            return int(ln.split("=")[1])
    raise AssertionError(f"无 CALLS 输出: {r.stdout[-500:]}")


_EP_ORIG = {k: getattr(EP, k) for k in
           ("_vcs_get_issue", "_resolve_issue_read_token", "_build_issue_read_client")}
_P_RT_DB_ORIG = P._rt_db


@pytest.fixture(autouse=True)
def _restore_module_state():
    """探针改了模块级桩/DB，必须还原，否则混批会污染 #2925 自带测试。"""
    for k, v in _EP_ORIG.items():
        setattr(EP, k, v)
    P._rt_db = _P_RT_DB_ORIG
    P._TITLE_NEG_CACHE.clear()
    P._TITLE_REAL_CACHE.clear()
    yield
    for k, v in _EP_ORIG.items():
        setattr(EP, k, v)
    P._rt_db = _P_RT_DB_ORIG
    P._TITLE_NEG_CACHE.clear()
    P._TITLE_REAL_CACHE.clear()


# ======================= #2925 疑虑 =======================

def test_concern_2925_missing_column_not_shared_across_processes(tmp_path):
    """疑虑①：缺列时负缓存只在进程内，多进程各外呼一遍（应验）。

    对照：列落地后第二个进程应 0 外呼。
    """
    db1 = tmp_path / "no_col.db"
    conn1 = _make_db(db1, with_col=False)
    conn1.close()
    p1 = _run_proc(SUB, db1)
    p2 = _run_proc(SUB, db1)
    print(f"  [缺列] 进程1={p1} 进程2={p2}")
    assert (p1, p2) == (97, 97), "缺列时跨进程未重复外呼，疑虑未应验"

    db2 = tmp_path / "with_col.db"
    conn2 = _make_db(db2, with_col=True)
    conn2.close()
    q1 = _run_proc(SUB, db2)
    q2 = _run_proc(SUB, db2)
    q3 = _run_proc(SUB, db2)
    print(f"  [有列] 进程1={q1} 进程2={q2} 进程3={q3}")
    assert q1 == 97 and q2 == 0 and q3 == 0, "列落地后仍跨进程重复外呼"


def test_concern_2925_negative_ttl_window(tmp_path):
    """疑虑②：负缓存 TTL 6h —— 1h 前的标记跳过，7h 前的重试；TTL=0 永久有效。"""
    import time
    db = tmp_path / "ttl.db"
    conn = _make_db(db, with_col=True, n=3)
    c = conn.cursor()
    now = int(time.time())
    c.execute("UPDATE issue SET title_fetched_at=? WHERE issue_number=1", (str(now - 3600),))
    c.execute("UPDATE issue SET title_fetched_at=? WHERE issue_number=2", (str(now - 7 * 3600),))
    conn.commit()

    calls = []
    EP._vcs_get_issue = lambda rk, num, client=None, timeout=None: (
        calls.append(int(num)), ("exists", {"title": ""}))[1]
    EP._resolve_issue_read_token = lambda rk: "tok"
    EP._build_issue_read_client = lambda rk, t: object()
    P._rt_db = conn
    P._TITLE_NEG_CACHE.clear()
    P._TITLE_REAL_CACHE.clear()
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], {"#1": "push", "#2": "push", "#3": "push"},
                              ["#1", "#2", "#3"], {}, window_size=3)
    print(f"  [TTL 默认 21600s] 外呼编号={calls}（期望 [2, 3]，#1 命中负缓存）")
    assert 1 not in calls, "1h 前标记应命中负缓存"
    assert {2, 3} <= set(calls), "7h 前标记应过期重试"

    # TTL=0 永久
    os.environ["GRAPE_PIPELINE_TITLE_NEG_CACHE_TTL"] = "0"
    try:
        assert P._title_marker_fresh(str(now - 30 * 86400), time.time(), P._title_negative_ttl())
        print("  [TTL=0] 30 天前的标记仍判 fresh（永久，只能靠写回真标题解除）")
    finally:
        os.environ.pop("GRAPE_PIPELINE_TITLE_NEG_CACHE_TTL", None)
    conn.close()


def test_concern_2925_out_of_window_stays_placeholder(tmp_path):
    """疑虑③：窗口外不核实 —— 只外呼窗口内条数，窗口外标题仍占位。"""
    conn = _make_db(tmp_path / "win.db", with_col=True, n=10)
    calls = []
    EP._vcs_get_issue = lambda rk, num, client=None, timeout=None: (
        calls.append(int(num)), ("exists", {"title": f"t{num}"}))[1]
    EP._resolve_issue_read_token = lambda rk: "tok"
    EP._build_issue_read_client = lambda rk, t: object()
    P._rt_db = conn
    P._TITLE_NEG_CACHE.clear()
    P._TITLE_REAL_CACHE.clear()
    ids = [f"#{i}" for i in range(1, 11)]
    tm = P._backfill_window_titles(REPO_KEY, [REPO_KEY], {}, ids, {}, window_size=3)
    print(f"  window=3 外呼={calls} 响应里 #4..#10 是否仍空="
          f"{[tm.get(i, '') for i in ids[3:]]}")
    assert len(calls) == 3
    assert all(tm.get(i, "") == "" for i in ids[3:]), "窗口外不应有标题"
    conn.close()


def test_concern_2925_second_judge_diverges_on_two_event_types():
    """疑虑④：两份占位判定 —— 同标题在流水线页判占位、Issue 中心页当真标题（应验）。"""
    import re
    src = open(os.path.join(REPO, "src/domains/runtime/issues_center.py"),
               encoding="utf-8").read()
    block = src.split("def _is_placeholder(t):")[1].split("\n")[1]
    print(f"  issues_center 内嵌判定体: {block.strip()}")
    ns = {"_EVENT_TYPE_NAMES": set(
        re.search(r"    _EVENT_TYPE_NAMES = \{(.*?)\}", src, re.S).group(1).replace(
            '"', '').replace(",", " ").split())}
    exec("def f(t):" + block, ns)
    for title in ("cross_scene_handoff", "assignee_changed", "PR 订阅 QA:9"):
        print(f"  {title:22} pipeline={P._is_placeholder_title(title)} "
              f"issues_center={ns['f'](title)}")
        assert P._is_placeholder_title(title) is True
        assert ns["f"](title) is False


# ======================= #2933 疑虑 =======================

def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return path


OLD_HOOK_SHELL = r'''#!/bin/sh
# 复刻 d1d085727 的 2028-04 模板 shell 段（branch_guard.py:699-705 原文）
STDIN_TMP="$(mktemp "${TMPDIR:-/tmp}/grape-pre-push.XXXXXX" 2>/dev/null)" || STDIN_TMP=""
if [ -z "$STDIN_TMP" ]; then STDIN_TMP="${TMPDIR:-/tmp}/grape-pre-push.$$"; fi
trap 'rm -f "$STDIN_TMP"' EXIT INT TERM HUP
cat > "$STDIN_TMP" || exit 1
'''


def test_concern_2933_fail_open_skips_all_violation_checks(tmp_path):
    """疑虑①：TMPDIR 不可写时 shell 层 exit 0 —— 不只是跳过暂存，是**所有违规判定都不跑**。"""
    repo = _init_repo(tmp_path / "repo")
    assert bg.install_pre_push_hook(str(repo), "gitcode:owner/repo") is True
    hook = os.path.join(bg._hooks_dir(str(repo)), "pre-push")
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("file", encoding="utf-8")
    env = os.environ.copy()
    env["TMPDIR"] = str(not_a_dir)
    payload = "refs/heads/feat/x abc refs/heads/feat/x 000\n"
    r = subprocess.run(["sh", hook, "origin", "url"], input=payload, text=True,
                       capture_output=True, env=env)
    print(f"  exit={r.returncode} stderr={r.stderr.strip()[:120]!r}")
    assert r.returncode == 0 and "fail-open" in r.stderr
    # 静态定位：exit 0 在调用 python 之前 → 判定逻辑根本没执行
    body = open(hook, encoding="utf-8").read()
    assert body.index("exit 0") < body.index("-c ") if "-c " in body else True
    print("  → 放行发生在 Python 侧判定之前（含 PR merged / 租约 / 远端漂移全部跳过）")


def test_concern_2933_old_template_still_blocks_push(tmp_path):
    """疑虑②：存量 2028-04 钩子 + TMPDIR 不可写 → 仍 exit 1（升级不到就照旧拒推）。"""
    hook = tmp_path / "pre-push-old"
    hook.write_text(OLD_HOOK_SHELL, encoding="utf-8")
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("file", encoding="utf-8")
    env = os.environ.copy()
    env["TMPDIR"] = str(not_a_dir)
    r = subprocess.run(["sh", str(hook), "origin", "url"], input="refs/heads/x a b 0\n",
                       text=True, capture_output=True, env=env)
    print(f"  旧模板 exit={r.returncode}（期望 1 = 仍拒推）")
    assert r.returncode == 1


def test_concern_2933_degraded_flag_has_no_consumer():
    """疑虑③：LOG_FILE_DEGRADED 无生产消费端 —— 看板/接口都看不到「日志已降级」。"""
    out = subprocess.run(
        ["grep", "-rn", "--include=*.py", "LOG_FILE_DEGRADED", os.path.join(REPO, "src")],
        capture_output=True, text=True).stdout
    hits = [ln for ln in out.splitlines()
            if "src/kernel/config.py" not in ln]
    print(f"  生产侧除 config.py 之外引用数={len(hits)}: {hits}")
    assert hits == []


def test_concern_2933_fail_closed_unchanged_three_states():
    """对照组：真实违规仍 fail-closed（本批没把闸整体打开）。"""
    r1 = bg.check_push_allowed("gitcode:owner/repo", "feat/x", remote_sha="aaa",
                               pr_state="merged", pr_number=1, base_branch="weekly-mys")
    r2 = bg.check_push_allowed("gitcode:owner/repo", "feat/x", remote_sha="bbb",
                               expected_remote_sha="aaa")
    print(f"  pr_merged={r1} remote_drift={r2['reason']}")
    assert r1["allowed"] is False and r1["reason"] == "pr_merged"
    assert r2["allowed"] is False and r2["reason"] == "remote_drift"