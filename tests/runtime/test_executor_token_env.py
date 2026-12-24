import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest import mock


class _FakeStd:
    def readline(self):
        return b""

    def read(self):
        return b""

    def settimeout(self, *a):
        pass


class _FakePopen:

    def __init__(self):
        self.captured = {}

    def __call__(self, *args, **kwargs):
        self.captured = dict(kwargs.get("env") or {})
        return _FakeProcHandle(self.captured)


class _FakeProcHandle:
    returncode = 0

    def __init__(self, env):
        self.stdout = _FakeStd()
        self.stderr = _FakeStd()
        self.stdin = None

    def poll(self):
        return 0

    def wait(self, *a, **kw):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


class _FakeBackend:
    name = "fake"
    binary = "true"
    prompt_via_stdin = False

    def get_env(self, account="", user_id=0):
        return {}

    def build_args(self, prompt, session_id):
        return []

    def parse_output(self, line):
        return None


_PLATFORM_TOKEN_ENVS = (
    "BOT_GITCODE_TOKEN", "BOT_GITHUB_TOKEN",
    "USER_GITCODE_TOKEN", "USER_GITHUB_TOKEN", "BOT_TOKEN",
)


def _assert_no_platform_tokens(env):
    for k in _PLATFORM_TOKEN_ENVS:
        assert k not in env, f"P2: {k} must NOT be injected into agent env"


def _run_stream(user_token="", bot_token="", user_id=0, db_user_token="", event_type="chat",
                repo_key="gitcode:owner/repo"):
    from src.domains.runtime.engine.executor import stream_agent

    fake_popen = _FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=_FakeBackend()), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]), \
         mock.patch("src.domains.mgmt.user.db.get_user_gitcode_token", return_value=db_user_token):
        list(stream_agent(
            prompt="hi", cwd="/tmp", session_id="", event_type=event_type,
            backend_name="fake", account="u", user_id=user_id,
            user_token=user_token, bot_token=bot_token, max_exec_seconds=60,
            repo_key=repo_key,
        ))
    return fake_popen.captured


def test_no_platform_tokens_chat_with_user_token():
    env = _run_stream(user_token="USR", bot_token="BOT")
    _assert_no_platform_tokens(env)


def test_no_platform_tokens_chat_without_identity():
    env = _run_stream(user_token="", bot_token="BOT1", user_id=0)
    _assert_no_platform_tokens(env)


def test_no_platform_tokens_chat_db_user_token():
    env = _run_stream(user_token="", bot_token="", user_id=3, db_user_token="DBUSR")
    _assert_no_platform_tokens(env)


def test_no_platform_tokens_devops_event():
    env = _run_stream(user_token="", bot_token="BOT_EVT", user_id=7,
                      db_user_token="DBUSR", event_type="issue_opened")
    _assert_no_platform_tokens(env)


def test_vcs_api_base_still_injected():
    env = _run_stream(user_token="USR", repo_key="github:owner/repo")
    _assert_no_platform_tokens(env)
    assert env["VCS_API_BASE"] == "https://api.github.com"
    assert env["VCS_NAME"] == "GitHub"


def test_mechanism_metadata_kept():
    env = _run_stream(user_token="", bot_token="BOT_EVT", user_id=7,
                      event_type="issue_opened")
    assert env["DEVOPS_EVENT_TYPE"] == "issue_opened"
    _assert_no_platform_tokens(env)



def _run_chat_fn(user_token="", bot_token="", user_id=0):
    from src.domains.runtime.engine.executor import stream_chat_agent

    fake_popen = _FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=_FakeBackend()), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]), \
         mock.patch("src.domains.mgmt.user.db.get_user_gitcode_token", return_value="DBUSR"):
        list(stream_chat_agent(
            prompt="hi", cwd="/tmp", session_id="", backend_name="fake",
            account="u", user_id=user_id, user_token=user_token, max_exec_seconds=60,
            repo_key="gitcode:owner/repo",
        ))
    return fake_popen.captured


def _run_devops_fn(bot_token="", user_token="", repo_user_id=0):
    from src.domains.runtime.engine.executor import stream_devops_agent

    fake_popen = _FakePopen()
    with mock.patch("src.domains.runtime.agents.executor.get_backend", return_value=_FakeBackend()), \
         mock.patch("src.domains.runtime.agents.executor.subprocess.Popen", fake_popen), \
         mock.patch("src.domains.runtime.engine.os_adapter.find_cli", return_value="/usr/bin/fake"), \
         mock.patch("src.domains.runtime.agents.executor._track_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.runtime.agents.executor._untrack_proc", lambda *a, **kw: None), \
         mock.patch("src.domains.mgmt.user.db.get_credentials", return_value=[]), \
         mock.patch("src.domains.mgmt.user.db.get_user_gitcode_token", return_value="DBUSR"):
        list(stream_devops_agent(
            prompt="hi", cwd="/tmp", session_id="", event_type="issue_opened",
            backend_name="fake", account="u", repo_user_id=repo_user_id,
            bot_token=bot_token, max_exec_seconds=60,
            repo_key="gitcode:owner/repo",
        ))
    return fake_popen.captured


def test_chat_fn_injects_no_platform_token():
    env = _run_chat_fn(user_token="USR", user_id=3)
    _assert_no_platform_tokens(env)
    assert env["VCS_API_BASE"] == "https://gitcode.com/api/v5"


def test_devops_fn_injects_no_platform_token():
    env = _run_devops_fn(bot_token="BOT_EVT", repo_user_id=7)
    _assert_no_platform_tokens(env)
    assert env["DEVOPS_EVENT_TYPE"] == "issue_opened"
