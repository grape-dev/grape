import os
import sys

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

from unittest.mock import patch

from src.domains.runtime.engine.hermes import HermesRuntime
from src.domains.runtime.engine.agent import _backend_for_engine
from src.domains.runtime.agents.executor import _BACKENDS, get_backend, discover_backends


class TestHermesRuntime:
    def setup_method(self):
        self.backend = HermesRuntime()

    def test_build_args_basic(self):
        with patch.object(self.backend, "_probe_cli_flag", return_value=True):
            args = self.backend.build_args("hello world")
        assert "-z" in args
        assert "hello world" in args
        assert "--yolo" in args
        assert "--cli" in args
        assert "--continue" not in args

    def test_build_args_old_cli_without_flag(self):
        with patch.object(self.backend, "_probe_cli_flag", return_value=False):
            args = self.backend.build_args("hello")
        assert "--cli" not in args
        assert "-z" in args

    def test_build_args_with_session(self):
        args = self.backend.build_args("test prompt", "sess_abc")
        assert "--continue" in args

    def test_parse_output_text(self):
        evt = self.backend.parse_output("reply line one\n")
        assert evt == {"type": "text", "text": "reply line one", "sessionID": ""}

    def test_parse_output_blank(self):
        assert self.backend.parse_output("\n") is None
        assert self.backend.parse_output("   ") is None

    def test_parse_output_preserves_json_like_text(self):
        evt = self.backend.parse_output('{"type": "text"}')
        assert evt is not None
        assert evt["type"] == "text"
        assert evt["text"] == '{"type": "text"}'

    def test_get_env(self):
        _saved = os.environ.pop("DEVOPS_EVENT_TYPE", None)
        try:
            env = self.backend.get_env()
        finally:
            if _saved is not None:
                os.environ["DEVOPS_EVENT_TYPE"] = _saved
        assert env.get("DEVOPS_SKILLS_DIR")
        assert "DEVOPS_EVENT_TYPE" not in env

    def test_registered_in_backends(self):
        assert "hermes" in _BACKENDS
        assert get_backend("hermes").__class__.__name__ == "HermesRuntime"

    def test_discover_backends_includes_hermes(self):
        names = [b["name"] for b in discover_backends()]
        assert "hermes" in names


class TestBackendForEngine:
    def test_hermes_engine(self):
        assert _backend_for_engine("hermes-local-dev") == "hermes"
        assert _backend_for_engine("hermes") == "hermes"

    def test_opencode_engine(self):
        assert _backend_for_engine("opencode-local-dev") == "opencode"
        assert _backend_for_engine("opencode-worker-123") == "opencode"

    def test_codearts_engine(self):
        assert _backend_for_engine("codearts-x") == "codearts"

    def test_codex_engine(self):
        assert _backend_for_engine("codex-worker-ecs-grape-git-9ad") == "codex"
        assert _backend_for_engine("codex") == "codex"
        assert _backend_for_engine("CODEX-worker-1") == "codex"

    def test_unknown_defaults_to_opencode(self):
        assert _backend_for_engine("") == "opencode"
        assert _backend_for_engine("some-engine") == "opencode"
        assert _backend_for_engine(None) == "opencode"
