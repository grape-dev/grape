import inspect
import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, SRC)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC, "data", "test_sessions.db"))

import src.domains.runtime.engine.agent
from src.domains.runtime.agents.executor import _assemble_env


def _read(rel_path: str) -> str:
    with open(os.path.join(SRC, rel_path), encoding="utf-8") as f:
        return f.read()


class TestChatEnvSingleHelperPath:
    def test_no_naked_env_extra_dict(self):
        src = _read("src/domains/runtime/routes/chat.py")
        assert 'env_extra={"USER_ID"' not in src

    def test_all_chat_sites_use_helper(self):
        src = _read("src/domains/runtime/routes/chat.py")
        assert src.count("chat_session_env_extra(") >= 8

    def test_helper_call_sites_pass_runtime_and_issue(self):
        src = _read("src/domains/runtime/routes/chat.py")
        call_sites = src.split("chat_session_env_extra(")[1:]
        assert len(call_sites) >= 8
        for tail in call_sites:
            block = tail[:300]
            assert "runtime_id=" in block
            assert "issue_number=" in block


class TestAssembleEnvChatFallback:
    def test_chat_fallback_fills_repo_vars_and_server_url(self):
        env = {}
        _assemble_env(env, kind="chat", repo_key="gitcode:o/r")
        assert env["REPO_FULL_NAME"] == "o/r"
        assert env["REPO_OWNER"] == "o"
        assert env["REPO_NAME"] == "r"
        assert env["GRAPE_SERVER_URL"].startswith("http://127.0.0.1:")

    def test_chat_fallback_does_not_override_explicit_repo(self):
        env = {"REPO_OWNER": "explicit"}
        _assemble_env(env, kind="chat", repo_key="gitcode:o/r")
        assert env["REPO_OWNER"] == "explicit"

    def test_chat_fallback_does_not_override_explicit_url(self):
        env = {"GRAPE_SERVER_URL": "https://worker.example"}
        _assemble_env(env, kind="chat", repo_key="gitcode:o/r")
        assert env["GRAPE_SERVER_URL"] == "https://worker.example"

    def test_chat_pseudo_repo_no_repo_fallback(self):
        env = {}
        _assemble_env(env, kind="chat", repo_key="chat:123")
        assert "REPO_OWNER" not in env
        assert "REPO_FULL_NAME" not in env
        assert env["GRAPE_SERVER_URL"].startswith("http://127.0.0.1:")


class TestAssembleEnvDevopsUnchanged:
    def test_devops_branch_no_chat_env_added(self):
        env = {}
        _assemble_env(env, kind="devops", repo_key="gitcode:o/r")
        assert set(env) == {"VCS_API_BASE", "VCS_NAME"}
        assert "REPO_OWNER" not in env
        assert "GRAPE_SERVER_URL" not in env

    def test_chat_fallback_confined_to_chat_branch(self):
        src = inspect.getsource(_assemble_env)
        chat_idx = src.index('if kind == "chat":')
        devops_idx = src.index("elif bot_token:")
        fallback_idx = src.index("chat env 兜底")
        assert chat_idx < fallback_idx < devops_idx
