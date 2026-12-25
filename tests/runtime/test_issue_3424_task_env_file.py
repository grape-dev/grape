from __future__ import annotations

import os
import subprocess
import time

import pytest

from src.domains.runtime.engine import task_env_file as tef



@pytest.mark.parametrize("name", [
    "VOD_API_TOKEN",
    "DB_PASSWORD",
    "APP_SECRET",
    "OPENAI_KEY",
    "any_token",
    "TOKEN",
])
def test_sensitive_name_matches_dsh_pattern(name):
    assert tef.is_sensitive_name(name) is True


@pytest.mark.parametrize("name", ["VOD_API_CRED", "REPO_OWNER", "", "GRAPE_TASK_ENV_FILE"])
def test_sensitive_name_non_matching(name):
    assert tef.is_sensitive_name(name) is False


def test_sensitive_name_is_substring_match_like_dsh():
    assert tef.is_sensitive_name("KEYRING_PATH2") is True



def test_split_task_env_separates_and_keeps_session_token():
    env_extra = {
        "VOD_API_TOKEN": "vod-token-value",
        "DB_PASSWORD": "p@ss word",
        "REPO_OWNER": "grape-dev",
        "ISSUE_NUMBER": "3424",
        "GRAPE_SESSION_TOKEN": "tk_keep_me",
    }
    plain, sensitive = tef.split_task_env(env_extra)
    assert sensitive == {"VOD_API_TOKEN": "vod-token-value", "DB_PASSWORD": "p@ss word"}
    assert plain == {"REPO_OWNER": "grape-dev", "ISSUE_NUMBER": "3424",
                     "GRAPE_SESSION_TOKEN": "tk_keep_me"}
    assert env_extra["VOD_API_TOKEN"] == "vod-token-value"


def test_split_task_env_handles_none_and_empty():
    assert tef.split_task_env(None) == ({}, {})
    assert tef.split_task_env({}) == ({}, {})


def test_split_task_env_coerces_non_str_values():
    _, sensitive = tef.split_task_env({"RETRY_TOKEN": 3, "FLAG_SECRET": None})
    assert sensitive == {"RETRY_TOKEN": "3", "FLAG_SECRET": ""}



def test_write_task_env_file_in_cwd_0600(tmp_path):
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "vod-token-value"})
    assert path
    assert os.path.dirname(path) == str(tmp_path)
    assert os.path.basename(path).startswith(".grape-task-")
    assert os.path.basename(path).endswith(".env")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert tef.parse_env_lines(open(path, encoding="utf-8").read()) == {
        "VOD_API_TOKEN": "vod-token-value"}


def test_write_task_env_file_fallback_dir_keeps_prefix_for_cleanup(tmp_path):
    path = tef.write_task_env_file(None, {"VOD_API_TOKEN": "***"})
    assert path
    assert os.path.basename(path).startswith(tef.ENV_FILE_PREFIX)
    from src.domains.runtime.agents.executor import _cleanup_session_auth_file
    _cleanup_session_auth_file(None, None, None, path)
    assert not os.path.exists(path)


def test_render_env_lines_is_shell_sourceable(tmp_path):
    items = {"VOD_API_TOKEN": "vod-token-value", "DB_PASSWORD": "p@ss 'w ord'", "MULTI_SECRET": "a\nb"}
    path = tef.write_task_env_file(str(tmp_path), items)
    assert path
    script = '. "%s"; printf "%%s|%%s|%%s" "$VOD_API_TOKEN" "$DB_PASSWORD" "$MULTI_SECRET"' % path
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-value|p@ss 'w ord'|a\nb"


def test_write_task_env_file_skips_non_posix_names(tmp_path):
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "v", "1BAD-NAME": "x"})
    assert path
    parsed = tef.parse_env_lines(open(path, encoding="utf-8").read())
    assert parsed == {"VOD_API_TOKEN": "v"}


def test_write_task_env_file_returns_none_without_items(tmp_path):
    assert tef.write_task_env_file(str(tmp_path), {}) is None


def test_parse_env_lines_roundtrip_and_tolerates_garbage():
    items = {"VOD_API_TOKEN": "a b", "DB_PASSWORD": "", "APP_SECRET": "x'y"}
    text = tef.render_env_lines(items) + "not a kv line\n# comment\nBAD-NAME='x'\n"
    assert tef.parse_env_lines(text) == items



def test_write_task_env_file_registers_git_exclude(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "v"})
    assert path
    excl = tmp_path / ".git" / "info" / "exclude"
    assert excl.is_file()
    assert tef.ENV_FILE_GLOB in excl.read_text(encoding="utf-8").splitlines()

    tef.write_task_env_file(str(tmp_path), {"APP_SECRET": "v2"})
    lines = excl.read_text(encoding="utf-8").splitlines()
    assert lines.count(tef.ENV_FILE_GLOB) == 1

    status = subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain"],
                            capture_output=True, text=True, timeout=30).stdout
    assert ".grape-task-" not in status


def test_register_git_exclude_no_git_repo_is_non_blocking(tmp_path):
    assert tef.register_git_exclude(str(tmp_path), [tef.ENV_FILE_GLOB]) is False



def test_apply_task_env_channel_sets_entrypoints(tmp_path):
    env = {}
    path = tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "vod-token-x"})
    assert path and env[tef.ENV_FILE_VAR] == path
    assert tef.is_sensitive_name(tef.ENV_FILE_VAR) is False
    assert env["BASH_ENV"] == path
    assert tef.parse_env_lines(open(path, encoding="utf-8").read())["VOD_API_TOKEN"] == "vod-token-x"


def test_apply_task_env_channel_respects_existing_bash_env(tmp_path):
    env = {"BASH_ENV": "/opt/user/startup.sh"}
    tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "v"})
    assert env["BASH_ENV"] == "/opt/user/startup.sh"
    assert env[tef.ENV_FILE_VAR]


def test_apply_task_env_channel_falls_back_to_env_on_write_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(tef, "write_task_env_file", lambda *a, **kw: None)
    env = {}
    assert tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "v"}) is None
    assert env["VOD_API_TOKEN"] == "v"
    assert tef.ENV_FILE_VAR not in env



def _executor_cleanup(cwd, auth_file=None, started_at=None, task_env_file=None):
    from src.domains.runtime.agents.executor import _cleanup_session_auth_file
    _cleanup_session_auth_file(str(cwd), auth_file, started_at, task_env_file)


def test_cleanup_removes_this_task_env_file(tmp_path):
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "***"})
    assert path and os.path.isfile(path)
    _executor_cleanup(tmp_path, task_env_file=path)
    assert not os.path.exists(path)


def test_cleanup_keeps_active_concurrent_task_files(tmp_path):
    other = tef.write_task_env_file(str(tmp_path), {"APP_SECRET": "***"})
    assert other
    _executor_cleanup(tmp_path)
    assert os.path.exists(other)


def test_cleanup_sweeps_stale_task_files(tmp_path):
    stale = tef.write_task_env_file(str(tmp_path), {"APP_SECRET": "***"})
    assert stale
    keep = tmp_path / "keep.txt"
    keep.write_text("x", encoding="utf-8")
    old = time.time() - 7 * 60 * 60
    os.utime(stale, (old, old))
    _executor_cleanup(tmp_path)
    assert not os.path.exists(stale)
    assert keep.exists()



def test_call_prepare_env_does_not_pass_task_env_to_old_signature():
    from src.domains.runtime.agents.executor import _call_prepare_env

    seen = {}

    def old_prepare_env(env, cwd=""):
        seen["cwd"] = cwd
        return "auth-file"

    assert _call_prepare_env(old_prepare_env, {}, "/w", {"VOD_API_TOKEN": "***"}) == "auth-file"
    assert seen == {"cwd": "/w"}


def test_call_prepare_env_passes_task_env_when_accepted():
    from src.domains.runtime.agents.executor import _call_prepare_env

    def new_prepare_env(env, cwd="", task_env=None):
        return dict(task_env or {})

    assert _call_prepare_env(new_prepare_env, {}, "/w", {"VOD_API_TOKEN": "***"}) == \
        {"VOD_API_TOKEN": "***"}



def test_prepare_env_writes_task_env_file(tmp_path):
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    backend = AishellDshACPBackend()
    env = {}
    backend.prepare_env(env, cwd=str(tmp_path),
                        task_env={"VOD_API_TOKEN": "vod-token-value"})
    path = env.get(tef.ENV_FILE_VAR)
    assert path and os.path.dirname(path) == str(tmp_path)
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert tef.parse_env_lines(open(path, encoding="utf-8").read()) == {
        "VOD_API_TOKEN": "vod-token-value"}


def test_prepare_env_session_token_chain_unchanged(tmp_path):
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    backend = AishellDshACPBackend()
    env = {"GRAPE_SESSION_TOKEN": "tk_regression"}
    auth_path = backend.prepare_env(env, cwd=str(tmp_path),
                                    task_env={"VOD_API_TOKEN": "vod-token-1"})
    assert auth_path == env["GRAPE_AUTH_FILE"]
    assert os.path.basename(auth_path).startswith(".grape-sess-")
    with open(auth_path, encoding="utf-8") as fh:
        assert fh.read() == "tk_regression"
    assert "GRAPE_SESSION_TOKEN" not in tef.parse_env_lines(
        open(env[tef.ENV_FILE_VAR], encoding="utf-8").read())


def test_prepare_env_without_task_env_is_noop(tmp_path):
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    env = {}
    assert AishellDshACPBackend().prepare_env(env, cwd=str(tmp_path)) is None
    assert tef.ENV_FILE_VAR not in env


def test_prepare_env_task_env_failure_is_non_blocking(tmp_path, monkeypatch):
    from src.domains.runtime.agents import aishell_acp

    monkeypatch.setattr(tef, "write_task_env_file", lambda *a, **kw: None)
    env = {}
    aishell_acp.AishellDshACPBackend().prepare_env(
        env, cwd=str(tmp_path), task_env={"VOD_API_TOKEN": "v"})
    assert env["VOD_API_TOKEN"] == "v"



class _FakeAishellBackend:

    name = "aishell-dsh"
    task_env_file_channel = True

    def __init__(self):
        self.captured_env: dict = {}
        self.prepared_task_env: dict = {}
        self.file_content_in_run: dict = {}

    def acp_backend(self):
        return self

    def get_env(self, account="", user_id=0):
        return {"PATH": "/usr/bin"}

    def prepare_env(self, env, cwd="", task_env=None):
        from src.domains.runtime.engine.task_env_file import apply_task_env_channel

        self.prepared_task_env = dict(task_env or {})
        return apply_task_env_channel(env, cwd, task_env or {})

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        from src.domains.runtime.engine.task_env_file import parse_env_lines

        self.captured_env = dict(env or {})
        _path = self.captured_env.get("GRAPE_TASK_ENV_FILE") or ""
        if _path and os.path.isfile(_path):
            with open(_path, encoding="utf-8") as fh:
                self.file_content_in_run = parse_env_lines(fh.read())
        yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                        "errors": [], "stderr": ""})


def _run_aishell_stream(monkeypatch, tmp_path, env_extra):
    from src.domains.runtime.agents import executor as ex

    monkeypatch.setattr("src.domains.runtime.agents.aishell_acp.AishellDshACPBackend",
                        _FakeAishellBackend)
    backend = _FakeAishellBackend()
    events = list(ex._stream_acp(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra=env_extra,
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="",
    ))
    return events, backend


def test_executor_moves_sensitive_env_extra_to_file(monkeypatch, tmp_path):
    _, backend = _run_aishell_stream(monkeypatch, tmp_path, {
        "VOD_API_TOKEN": "vod-token-value",
        "REPO_OWNER": "grape-dev",
    })
    env = backend.captured_env
    assert "VOD_API_TOKEN" not in env
    assert env["REPO_OWNER"] == "grape-dev"
    assert backend.prepared_task_env == {"VOD_API_TOKEN": "vod-token-value"}
    assert env[tef.ENV_FILE_VAR].startswith(str(tmp_path))
    assert backend.file_content_in_run == {"VOD_API_TOKEN": "vod-token-value"}


def test_executor_keeps_session_token_in_env(monkeypatch, tmp_path):
    _, backend = _run_aishell_stream(monkeypatch, tmp_path,
                                     {"GRAPE_SESSION_TOKEN": "tk_x", "VOD_API_TOKEN": "vod-token-1"})
    assert backend.captured_env["GRAPE_SESSION_TOKEN"] == "tk_x"
    assert backend.prepared_task_env == {"VOD_API_TOKEN": "vod-token-1"}


def test_executor_cleans_task_env_file_after_run(monkeypatch, tmp_path):
    _run_aishell_stream(monkeypatch, tmp_path, {"VOD_API_TOKEN": "vod-token-1"})
    leftovers = [p for p in os.listdir(tmp_path) if p.startswith(".grape-task-")]
    assert leftovers == []


def test_executor_does_not_split_without_prepare_env(monkeypatch, tmp_path):
    from src.domains.runtime.agents import executor as ex

    class _NoPrepareEnv:
        name = "aishell-dsh"
        task_env_file_channel = True

        def __init__(self):
            self.captured_env: dict = {}

        def acp_backend(self):
            return self

        def get_env(self, account="", user_id=0):
            return {"PATH": "/usr/bin"}

        def stream_execute(self, prompt, cwd, session_id="", env=None,
                           max_exec_seconds=600, agent_label=""):
            self.captured_env = dict(env or {})
            yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                            "errors": [], "stderr": ""})

    backend = _NoPrepareEnv()
    list(ex._stream_acp(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra={"VOD_API_TOKEN": "v"},
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="",
    ))
    assert backend.captured_env["VOD_API_TOKEN"] == "v"


def _dsh_scrubbed_parent_env(env: dict) -> dict:
    return {k: v for k, v in env.items()
            if not tef.is_sensitive_name(k) and not k.upper().startswith("DSH_")}


def test_scrubbed_parent_env_loses_token_without_file_channel():
    scrubbed = _dsh_scrubbed_parent_env({"VOD_API_TOKEN": "vod-token-x", "REPO_OWNER": "grape-dev"})
    assert "VOD_API_TOKEN" not in scrubbed
    assert scrubbed["REPO_OWNER"] == "grape-dev"


def test_skill_bash_reads_value_after_dsh_scrub(tmp_path):
    env = {}
    tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "vod-token-value"})
    assert tef.is_sensitive_name("BASH_ENV") is False
    assert tef.is_sensitive_name(tef.ENV_FILE_VAR) is False

    scrubbed = _dsh_scrubbed_parent_env(dict(env, VOD_API_TOKEN="would-be-scrubbed"))
    assert "VOD_API_TOKEN" not in scrubbed
    assert scrubbed[tef.ENV_FILE_VAR] == env[tef.ENV_FILE_VAR]
    assert scrubbed["BASH_ENV"] == env["BASH_ENV"]

    script = 'printf "%s" "${VOD_API_TOKEN:-MISSING}"'
    out = subprocess.run(["bash", "-c", script], env=dict(scrubbed, PATH="/usr/bin:/bin"),
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-value"


def test_skill_bash_explicit_source_when_bash_env_ignored(tmp_path):
    env = {}
    tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "vod-token-2"})
    scrubbed = _dsh_scrubbed_parent_env(env)
    scrubbed.pop("BASH_ENV", None)
    script = '. "$GRAPE_TASK_ENV_FILE"; printf "%s" "${VOD_API_TOKEN:-MISSING}"'
    out = subprocess.run(["bash", "-c", script], env=dict(scrubbed, PATH="/usr/bin:/bin"),
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-2"


def test_multiline_value_roundtrip_between_render_and_parse():
    from src.domains.runtime.engine import task_env_file as tef
    items = {
        "PEM_KEY": "-----BEGIN KEY-----\nline-a\nline-b\n-----END KEY-----",
        "QUOTED": "it's \"quoted\" and\nspans lines",
        "PLAIN": "single",
    }
    text = tef.render_env_lines(items)
    assert tef.parse_env_lines(text) == items
    import os
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as fh:
        fh.write(text)
        path = fh.name
    try:
        out = subprocess.run(
            ["bash", "-c", '. "$1"; printf "%s" "${PEM_KEY}"', "bash", path],
            capture_output=True, text=True, timeout=10,
            env=dict(os.environ, PATH="/usr/bin:/bin"))
    finally:
        os.unlink(path)
    assert out.returncode == 0, out.stderr
    assert out.stdout == items["PEM_KEY"]


def test_parse_env_lines_drops_truncated_multiline_block():
    from src.domains.runtime.engine import task_env_file as tef
    text = "export OK='1'\nexport BAD='unclosed\nstill-open\n"
    parsed = tef.parse_env_lines(text)
    assert parsed.get("OK") == "1"
    assert "BAD" not in parsed


def test_suite_is_registered_in_ci_workflow():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "tests/runtime/test_issue_3424_task_env_file.py" in wf, (
        "本套件未登记进 .github/workflows/lint.yml（CI 逐文件白名单，无目录级兜底）")


def test_split_task_env_non_posix_sensitive_key_stays_in_env():
    env_extra = {"VOD-API-TOKEN": "dash-key-secret", "VOD_API_TOKEN": "ok-token"}
    plain, sensitive = tef.split_task_env(env_extra)
    assert sensitive == {"VOD_API_TOKEN": "ok-token"}
    assert plain["VOD-API-TOKEN"] == "dash-key-secret"
