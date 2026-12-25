import os
import sys

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import pytest

from atom_selfcheck import PATH_ENV_KEYS, REPO_ROOT, anchor_env, run_case

pytestmark = pytest.mark.atomic


class TestAnchorEnv:

    def test_non_path_env_passthrough(self):
        env = anchor_env({"GITCODE_OWNER": "stub", "SOME_FLAG": "1"})
        assert env["GITCODE_OWNER"] == "stub"
        assert env["SOME_FLAG"] == "1"

    def test_url_env_passthrough(self):
        env = anchor_env({"ENDPOINT": "https://gitcode.com", "GRAPE_SRC_DIR": "src"})
        assert env["ENDPOINT"] == "https://gitcode.com"

    def test_absolute_env_passthrough(self):
        env = anchor_env({"GRAPE_SRC_DIR": "/tmp/abs"})
        assert env["GRAPE_SRC_DIR"] == "/tmp/abs"

    def test_whitelist_path_env_anchored(self):
        env = anchor_env({"GRAPE_SRC_DIR": "src"})
        assert env["GRAPE_SRC_DIR"] == os.path.join(REPO_ROOT, "src")

    def test_whitelist_includes_grape_src_dir(self):
        assert "GRAPE_SRC_DIR" in PATH_ENV_KEYS

    def test_probe_fallback_anchors_existing_relpath(self):
        env = anchor_env({"SOME_DIR": "scripts"})
        assert env["SOME_DIR"] == os.path.join(REPO_ROOT, "scripts")

    def test_probe_fallback_not_triggered_for_missing_value(self):
        env = anchor_env({"GITCODE_OWNER": "stub"})
        assert env["GITCODE_OWNER"] == "stub"

    def test_none_and_empty_env(self):
        assert anchor_env(None) == {}
        assert anchor_env({}) == {}

    def test_non_string_value_passthrough(self):
        env = anchor_env({"COUNT": 3, "FLAG": True})
        assert env["COUNT"] == 3
        assert env["FLAG"] is True


class TestRunCaseEnvPassThrough:

    def _probe_env(self, extra_env):
        script = (
            "import os,sys;"
            "sys.stdout.write(os.environ.get('GITCODE_OWNER','<unset>')+'|'"
            "+os.environ.get('GRAPE_SRC_DIR','<unset>'))"
        )
        result = run_case("probe", [sys.executable, "-c", script], extra_env=extra_env)
        assert result["passed"], result["stderr"]
        return result["stdout"].split("|")

    def test_run_case_scalar_env_verbatim(self):
        owner, _ = self._probe_env({"GITCODE_OWNER": "stub"})
        assert owner == "stub"

    def test_run_case_path_env_anchored(self):
        _, src = self._probe_env({"GRAPE_SRC_DIR": "src"})
        assert src == os.path.join(REPO_ROOT, "src")
        assert os.path.isdir(src)

    def test_run_case_failure_reported_not_green(self):
        result = run_case("must-fail", [sys.executable, "-c", "raise SystemExit(3)"])
        assert not result["passed"]
        assert result["returncode"] == 3
