"""Issue #6896：并行任务临时目录隔离。

根因：worker 只注入 TASK_TMPDIR/SESSION_DIR，标准 `TMPDIR` 仍指向共享 `/tmp`，
同主机并行任务的 `mktemp`/`tempfile` 落到同一路径互相覆写，导致 A 单评论正文被
B 单读取后误发。本用例覆盖：任务临时目录同时写进标准 `TMPDIR`（含回退档）；
进程级并发写入同名文件互不污染；清理时标准变量一并移除。
"""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from src.domains.runtime.engine import session_tmpdir as st


def _env(task_id, root):
    return st.inject_session_tmpdir_env({}, task_id, root=str(root))


def test_inject_sets_standard_tmpdir(tmp_path):
    env = _env("t_iso_a", tmp_path)
    assert env[st.ENV_TMPDIR] == env[st.ENV_TASK_TMPDIR]
    assert env[st.ENV_TMP_WIN] == env[st.ENV_TASK_TMPDIR]
    assert env[st.ENV_TEMP_WIN] == env[st.ENV_TASK_TMPDIR]


def test_fallback_keeps_standard_tmpdir_in_sync(tmp_path):
    # 缺省变量走 worker-local 回退档，标准 TMPDIR 仍必须跟随实际落盘目录
    out = st.ensure_session_tmpdir({}, "t_iso_missing", root=str(tmp_path))
    assert out[st.ENV_TMPDIR] == out[st.ENV_TASK_TMPDIR]
    assert out[st.ENV_TMPDIR] == os.path.join(str(tmp_path), "opencode", "t_iso_missing")


def test_cleanup_drops_standard_tmpdir(tmp_path):
    env = st.ensure_session_tmpdir(_env("t_iso_clean", tmp_path), "t_iso_clean", root=str(tmp_path))
    assert st.ENV_TMPDIR in env
    st.cleanup_session_tmpdir(env, root=str(tmp_path))
    assert st.ENV_TMPDIR not in env
    assert st.ENV_TASK_TMPDIR not in env


_WRITER = (
    "import os, sys, time\n"
    "path = os.path.join(os.environ['TMPDIR'], 'comment.json')\n"
    "body = sys.argv[1]\n"
    "with open(path, 'w', encoding='utf-8') as fh:\n"
    "    fh.write(body)\n"
    "time.sleep(0.2)\n"
    "with open(path, 'w', encoding='utf-8') as fh:\n"
    "    fh.write(body)\n"
)


def test_concurrent_processes_do_not_overwrite(tmp_path):
    # ≥8 个任务进程并行写同一文件名，各自只读回自己的正文（AC1 进程级验证）
    tasks = {}
    for i in range(8):
        tid = f"t_iso_proc_{i}"
        env = st.ensure_session_tmpdir(_env(tid, tmp_path), tid, root=str(tmp_path))
        tasks[tid] = (env, f"issue-{i}")

    def run(item):
        env, body = item
        # 模拟 executor 在 env_extra 合并后交给 agent CLI：把整份注入 env 合进子进程环境，
        # 子进程按标准键 `TMPDIR` 实读，验证合并后仍落在本任务目录。
        proc_env = {**os.environ, **env}
        return subprocess.run(
            [sys.executable, "-c", _WRITER, body],
            env=proc_env, capture_output=True, text=True, timeout=30, check=False)

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        results = list(pool.map(run, tasks.values()))
    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]

    for tid, (env, body) in tasks.items():
        with open(os.path.join(env[st.ENV_TMPDIR], "comment.json"), encoding="utf-8") as f:
            assert f.read() == body, f"task {tid} saw another task body"
