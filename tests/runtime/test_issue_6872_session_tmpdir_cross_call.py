import os
import shlex
import subprocess
import time

from src.domains.runtime.engine import session_tmpdir as st
from src.domains.runtime.engine import task_env_file as tef


def _dirs(tmp_path):
    root = tmp_path / "tmp"
    root.mkdir()
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    return root, workspace


def _expected_workspace_tmp(workspace, task_id):
    return os.path.join(str(workspace), ".tmp", st._safe_name(task_id))


def _source_env_file(path, extra_script="", path_prefix=""):
    script = ". %s; %s" % (path, extra_script)
    env = dict(os.environ)
    env.pop("BASH_ENV", None)
    env.pop("ENV", None)
    if path_prefix:
        env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "")
    return subprocess.run(
        ["/bin/sh", "-c", script], capture_output=True, text=True, timeout=20, env=env)


def _fake_tmpfs_stat(tmp_path):
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    stat = bindir / "stat"
    stat.write_text("#!/bin/sh\necho tmpfs\n", encoding="utf-8")
    stat.chmod(0o755)
    return bindir


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_inject_uses_worker_temp_root_not_hardcoded_tmp(tmp_path, monkeypatch):
    named = tmp_path / "worker-tmp"
    named.mkdir()
    monkeypatch.setattr(st, "_worker_temp_root", lambda root=None: str(named))

    env = st.inject_session_tmpdir_env({}, "t_6872_root")

    assert env[st.ENV_TASK_TMPDIR] == os.path.join(str(named), "opencode", "t_6872_root")
    assert env[st.ENV_SCOPE] == "declared"
    assert env[st.ENV_FALLBACK] == "0"


def test_fact_items_and_env_file_carry_decision(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_fact", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6872_fact", workspace=str(workspace))

    items = st.session_tmpdir_fact_items(out)
    assert items[st.ENV_TASK_TMPDIR] == out[st.ENV_TASK_TMPDIR]
    assert items[st.ENV_SESSION_DIR] == out[st.ENV_SESSION_DIR]
    assert items[st.ENV_SCOPE] == "declared"
    assert items[st.ENV_FALLBACK] == "0"
    assert os.path.isdir(items[st.ENV_TASK_TMPDIR])

    path = tef.apply_task_env_channel(out, str(workspace), {})
    assert path and os.path.isfile(path)
    assert out[tef.ENV_FILE_VAR] == path
    body = _read(path)
    assert "export TASK_TMPDIR=" in body
    assert "export SESSION_DIR=" in body
    assert "GRAPE_SESSION_TMPDIR_SCOPE" in body
    assert "GRAPE_SESSION_TMPDIR_FALLBACK" in body
    assert "re-verify session tmpdir before every shell tool call" in body

    assert out.get("BASH_ENV") == path


def test_aishell_prepare_env_wires_guard_without_sensitive_env(tmp_path, monkeypatch):
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_wire", root=str(root))
    st.ensure_session_tmpdir(env, "t_6872_wire", workspace=str(workspace))

    AishellDshACPBackend().prepare_env(env, str(workspace), None)

    path = env.get(tef.ENV_FILE_VAR) or env.get("BASH_ENV")
    assert path and os.path.isfile(path)
    body = _read(path)
    assert "export TASK_TMPDIR=" in body
    assert "re-verify session tmpdir before every shell tool call" in body


class _FakeFileChannelBackend:

    name = "aishell-dsh"
    task_env_file_channel = True

    def __init__(self):
        self.captured_env = {}
        self.file_content_in_run = ""

    def acp_backend(self):
        return self

    def get_env(self, account="", user_id=0):
        return {"PATH": "/usr/bin"}

    def prepare_env(self, env, cwd="", task_env=None):
        return tef.apply_task_env_channel(env, cwd, task_env or {})

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        self.captured_env = dict(env or {})
        path = self.captured_env.get(tef.ENV_FILE_VAR) or ""
        if path and os.path.isfile(path):
            self.file_content_in_run = _read(path)
        yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                        "errors": [], "stderr": ""})


def test_stream_acp_merges_session_tmpdir_facts_into_env_file(tmp_path, monkeypatch):
    from src.domains.runtime.agents import executor as ex

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_acp", root=str(root))
    st.ensure_session_tmpdir(env, "t_6872_acp", workspace=str(workspace))

    backend = _FakeFileChannelBackend()
    monkeypatch.setattr(ex, "_assemble_env", lambda *a, **k: None)
    list(ex._stream_acp(
        prompt="hi", cwd=str(workspace), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra=dict(env),
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key=""))

    assert backend.captured_env["BASH_ENV"] == backend.captured_env[tef.ENV_FILE_VAR]
    assert "export TASK_TMPDIR=" in backend.file_content_in_run
    assert "GRAPE_SESSION_TMPDIR_SCOPE" in backend.file_content_in_run
    assert "re-verify session tmpdir before every shell tool call" in backend.file_content_in_run


def test_guard_switches_and_warns_after_declared_cleared(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_switch", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6872_switch", workspace=str(workspace))
    declared = out[st.ENV_TASK_TMPDIR]
    path = tef.apply_task_env_channel(out, str(workspace), {})

    import shutil
    shutil.rmtree(declared)

    proc = _source_env_file(path, 'printf "%s\\n%s\\n" "$TASK_TMPDIR" "$SESSION_DIR"')
    expected = _expected_workspace_tmp(workspace, "t_6872_switch")
    assert proc.returncode == 0
    lines = proc.stdout.splitlines()
    assert lines[0] == expected
    assert lines[1] == expected
    assert "session tmpdir" not in proc.stderr
    events = _read(st.session_tmpdir_events_path(out))
    assert "session tmpdir switched" in events
    assert "t_6872_switch" in events
    assert declared in events
    assert expected in events
    assert "cleared-between-calls" in events
    state = os.path.join(expected, st._STATE_NAME)
    assert os.path.isfile(state)
    assert ("TASK_TMPDIR=%s" % expected) in _read(state)


def test_bash_env_sources_guard_on_each_call(tmp_path, monkeypatch):
    import shutil

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_bashenv", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6872_bashenv", workspace=str(workspace))
    declared = out[st.ENV_TASK_TMPDIR]
    path = tef.apply_task_env_channel(out, str(workspace), {})
    assert out["BASH_ENV"] == path

    shutil.rmtree(declared)
    proc = subprocess.run(
        ["bash", "-c", 'printf "%s\\n" "$TASK_TMPDIR"'],
        capture_output=True, text=True, timeout=20,
        env=dict(os.environ, BASH_ENV=path))
    expected = _expected_workspace_tmp(workspace, "t_6872_bashenv")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == expected
    assert "session tmpdir" not in proc.stderr
    assert "session tmpdir switched" in _read(st.session_tmpdir_events_path(out))


def test_guard_warns_when_fallback_not_creatable(tmp_path, monkeypatch):
    import shutil

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_nofb", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6872_nofb", workspace=str(workspace))
    declared = out[st.ENV_TASK_TMPDIR]
    path = tef.apply_task_env_channel(out, str(workspace), {})

    shutil.rmtree(declared)
    ws_tmp = os.path.join(str(workspace), st.WORKSPACE_TMP_DIR_NAME)
    shutil.rmtree(ws_tmp, ignore_errors=True)
    with open(ws_tmp, "w", encoding="utf-8") as fh:
        fh.write("not a dir")

    proc = _source_env_file(path, 'printf "%s" "$TASK_TMPDIR"')
    assert proc.returncode == 0, proc.stderr
    assert "session tmpdir switch failed" in proc.stderr
    assert "t_6872_nofb" in proc.stderr
    assert declared in proc.stderr
    assert "cleared-between-calls" in proc.stderr


def test_guard_detects_tmpfs_without_sandbox_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_tmpfs", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6872_tmpfs", workspace=str(workspace))
    declared = out[st.ENV_TASK_TMPDIR]
    assert os.path.isfile(os.path.join(declared, st._PERSIST_PROBE_NAME))
    path = tef.apply_task_env_channel(out, str(workspace), {})

    bindir = _fake_tmpfs_stat(tmp_path)
    proc = _source_env_file(
        path, 'printf "%s\\n" "$TASK_TMPDIR"', path_prefix=str(bindir))
    expected = _expected_workspace_tmp(workspace, "t_6872_tmpfs")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == expected
    assert "session tmpdir" not in proc.stderr
    assert "sandbox-tmpfs" in _read(st.session_tmpdir_events_path(out))


def test_three_calls_plus_background_share_persistent_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    root, workspace = _dirs(tmp_path)
    env = st.inject_session_tmpdir_env({}, "t_6872_multi", root=str(root))
    out = st.ensure_session_tmpdir(env, "t_6872_multi", workspace=str(workspace))
    path = tef.apply_task_env_channel(out, str(workspace), {})
    import shutil
    shutil.rmtree(out[st.ENV_TASK_TMPDIR])

    anchor = "coding-46/anchor.txt"
    _source_env_file(path, 'mkdir -p "$TASK_TMPDIR/coding-46" && printf A > "$TASK_TMPDIR/%s"' % anchor)
    expected = _expected_workspace_tmp(workspace, "t_6872_multi")
    bg_script = tmp_path / "bg.sh"
    bg_script.write_text('printf B > "$TASK_TMPDIR/coding-46/bg.txt"\n', encoding="utf-8")
    _source_env_file(
        path, "nohup /bin/sh %s >/dev/null 2>&1 &" % shlex.quote(str(bg_script)))
    bg_path = os.path.join(expected, "coding-46", "bg.txt")
    deadline = time.time() + 5
    while time.time() < deadline and not os.path.exists(bg_path):
        time.sleep(0.05)

    for _ in range(2):
        proc = _source_env_file(
            path,
            'cat "$TASK_TMPDIR/' + anchor + '"; printf "\\n%s\\n" "$TASK_TMPDIR"')
        lines = proc.stdout.splitlines()
        assert lines[0] == "A"
        assert lines[1] == expected
        assert "session tmpdir switched" not in proc.stderr
    assert _read(st.session_tmpdir_events_path(out)).count("session tmpdir switched") == 1

    assert _read(os.path.join(expected, "coding-46", "bg.txt")) == "B"

    assert st.cleanup_session_tmpdir(out, root=str(root)) is True
    assert not os.path.exists(expected)


def test_suite_is_registered_in_ci_workflow():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "tests/runtime/test_issue_6872_session_tmpdir_cross_call.py" in wf, (
        "本套件未登记进 .github/workflows/lint.yml（CI 逐文件白名单，无目录级兜底）")
