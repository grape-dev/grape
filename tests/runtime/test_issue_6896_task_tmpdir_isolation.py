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
    tasks = {}
    for i in range(8):
        tid = f"t_iso_proc_{i}"
        env = st.ensure_session_tmpdir(_env(tid, tmp_path), tid, root=str(tmp_path))
        tasks[tid] = (env, f"issue-{i}")

    def run(item):
        env, body = item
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
