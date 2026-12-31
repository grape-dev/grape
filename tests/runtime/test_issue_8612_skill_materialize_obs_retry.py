import asyncio
import json

import pytest

from src.domains.runtime.agents.common.skill_obs import is_retryable_obs_upload_error
from src.domains.runtime.agents.materializer import skill as skill_mod
from src.domains.runtime.agents.materializer.skill import (
    SKILL_MATERIALIZE_FAILED,
    SkillMaterializeError,
    SkillMaterializer,
)


class _RetrySink:

    def __init__(self, *, failures=None, asset_dir="/home/user/.grape-assets"):
        self.repo_dir = "/home/user/repo"
        self.skill_dir = ""
        self.asset_dir = asset_dir
        self.uploads = []
        self._failures = list(failures or [])
        self._files = {}

    def upload_skill(self, obs_url):
        self.uploads.append(obs_url)
        if self._failures:
            outcome = self._failures.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
        self._files[f"{self.asset_dir}/skills/demo/SKILL.md"] = "# demo"

    def write_file(self, dest_dir, rel, content):
        self._files[f"{dest_dir}/{rel}"] = content

    def read_file(self, path):
        if path in self._files:
            return self._files[path]
        raise FileNotFoundError(path)


def _run(mat, task, prompt="dir={{SKILL_DIR}}"):
    return asyncio.run(mat.materialize(task, prompt))


def _no_sleep(monkeypatch):
    delays = []

    async def _sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(skill_mod.asyncio, "sleep", _sleep)
    return delays


@pytest.mark.parametrize("rc", [7, 28])
def test_obs_upload_retries_network_failure_with_http_code_000(monkeypatch, rc):
    delays = _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[
        RuntimeError(
            f"upload_skill failed url=https://obs.example/a.zip (exit={rc}): "
            f"curl: ({rc}) network failure\nhttp_code=000\ncurl_rc={rc}"),
    ])
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs.example/a.zip"})
    task = {"skill": "demo"}

    out = _run(mat, task)

    assert len(sink.uploads) == 2
    assert delays == [0.2]
    assert "dir=/home/user/.grape-assets/skills" == out


@pytest.mark.parametrize("text,expected", [
    ("http_code=000 curl_rc=7", True),
    ("http_code=000\ncurl_rc=28", True),
    ("http_code=000\ncurl_rc=22", False),
    ("http_code=403", False),
    ("http_code=404", False),
    ("http_code=503", True),
])
def test_is_retryable_obs_upload_error_http_code_classification(text, expected):
    assert is_retryable_obs_upload_error(RuntimeError(text)) is expected


def test_obs_upload_retries_once_and_succeeds(monkeypatch):
    delays = _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[RuntimeError("curl_rc=7 transient connect failure")])
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs.example/a.zip?token=secret"})
    task = {"skill": "demo"}

    out = _run(mat, task)

    assert len(sink.uploads) == 2
    assert delays == [0.2]
    assert "_skill_materialize" not in task
    assert "dir=/home/user/.grape-assets/skills" == out


def test_obs_upload_normal_success_uploads_only_once(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink()
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs.example/a.zip"})
    task = {"skill": "demo"}

    _run(mat, task)

    assert sink.uploads == ["https://obs.example/a.zip"]


def test_obs_upload_retry_exhaustion_raises_independent_code_with_redacted_reason(monkeypatch):
    delays = _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[
        RuntimeError(
            "upload_skill failed url=https://obs.example/a.zip (exit=22): "
            "http_code=503 curl_rc=22 token=topsecret signature=sigvalue "
            "access_key=AK123"),
    ] * 6)
    mat = SkillMaterializer(
        sink,
        env={"SKILL_OBS_URL": "https://obs.example/a.zip?token=topsecret&signature=sigvalue"},
    )
    task = {"skill": "demo"}

    with pytest.raises(SkillMaterializeError) as exc:
        _run(mat, task)

    reason = str(exc.value)
    assert exc.value.error_code == SKILL_MATERIALIZE_FAILED
    assert len(sink.uploads) == 3
    assert delays == [0.2, 0.4]
    assert "503" in reason
    assert "curl_rc=22" in reason.lower()
    assert "topsecret" not in reason
    assert "sigvalue" not in reason
    assert "AK123" not in reason
    assert "https://obs.example/a.zip" in reason
    assert "?token" not in reason


def test_obs_upload_permanent_4xx_switches_candidate_without_retry(monkeypatch):
    delays = _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[
        RuntimeError(
            "upload_skill failed url=https://obs.example/primary.zip (exit=22): "
            "http_code=403 curl_rc=22"),
    ])
    env = {
        "SKILL_OBS_URL": "https://obs.example/primary.zip",
        "SKILL_OBS_URL_CANDIDATES": "https://obs.example/backup.zip",
    }
    mat = SkillMaterializer(sink, env=env)

    out = _run(mat, {"skill": "demo"})

    assert sink.uploads == [
        "https://obs.example/primary.zip",
        "https://obs.example/backup.zip",
    ]
    assert delays == []
    assert "dir=/home/user/.grape-assets/skills" == out


def test_obs_upload_retries_and_candidate_count_are_clamped(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[
        RuntimeError("curl_rc=28 timeout"),
    ] * 30)
    env = {
        "SKILL_OBS_URL": "https://obs.example/primary.zip",
        "SKILL_OBS_URL_CANDIDATES": (
            "https://obs.example/backup1.zip; https://obs.example/primary.zip\n"
            "https://obs.example/backup2.zip, https://obs.example/backup3.zip"),
        "SKILL_OBS_UPLOAD_RETRIES": "99",
    }
    mat = SkillMaterializer(sink, env=env)

    with pytest.raises(SkillMaterializeError):
        _run(mat, {"skill": "demo"})

    assert sink.uploads == [
        "https://obs.example/primary.zip",
        "https://obs.example/primary.zip",
        "https://obs.example/primary.zip",
        "https://obs.example/primary.zip",
        "https://obs.example/primary.zip",
        "https://obs.example/backup1.zip",
        "https://obs.example/backup1.zip",
        "https://obs.example/backup1.zip",
        "https://obs.example/backup1.zip",
        "https://obs.example/backup1.zip",
        "https://obs.example/backup2.zip",
        "https://obs.example/backup2.zip",
        "https://obs.example/backup2.zip",
        "https://obs.example/backup2.zip",
        "https://obs.example/backup2.zip",
    ]


def test_obs_upload_switches_to_backup_candidate(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[
        RuntimeError("curl_rc=7 primary down"),
        RuntimeError("curl_rc=7 primary down"),
        RuntimeError("curl_rc=7 primary down"),
    ])
    env = {
        "SKILL_OBS_URL": "https://obs.example/primary.zip",
        "SKILL_OBS_URL_CANDIDATES": "https://obs.example/backup.zip",
    }
    mat = SkillMaterializer(sink, env=env)
    task = {"skill": "demo"}

    out = _run(mat, task)

    assert sink.uploads == [
        "https://obs.example/primary.zip",
        "https://obs.example/primary.zip",
        "https://obs.example/primary.zip",
        "https://obs.example/backup.zip",
    ]
    assert "dir=/home/user/.grape-assets/skills" == out


def test_obs_upload_backoff_is_bounded(monkeypatch):
    delays = _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[RuntimeError("curl_rc=28 timeout")] * 10)
    env = {
        "SKILL_OBS_URL": "https://obs.example/a.zip",
        "SKILL_OBS_UPLOAD_RETRIES": "3",
        "SKILL_OBS_UPLOAD_RETRY_BASE_S": "1.0",
        "SKILL_OBS_UPLOAD_RETRY_MAX_S": "1.5",
    }
    mat = SkillMaterializer(sink, env=env)

    with pytest.raises(SkillMaterializeError):
        _run(mat, {"skill": "demo"})

    assert delays == [1.0, 1.5, 1.5]


def test_obs_upload_retry_config_rejects_non_finite_values(monkeypatch):
    delays = _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[RuntimeError("curl_rc=28 timeout")] * 10)
    env = {
        "SKILL_OBS_URL": "https://obs.example/a.zip",
        "SKILL_OBS_UPLOAD_RETRY_BASE_S": "inf",
        "SKILL_OBS_UPLOAD_RETRY_MAX_S": "nan",
    }
    mat = SkillMaterializer(sink, env=env)

    with pytest.raises(SkillMaterializeError):
        _run(mat, {"skill": "demo"})

    assert delays == [0.2, 0.4]


def test_obs_upload_zero_retries_tries_once(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[RuntimeError("curl_rc=7")])
    mat = SkillMaterializer(sink, env={
        "SKILL_OBS_URL": "https://obs.example/a.zip",
        "SKILL_OBS_UPLOAD_RETRIES": "0",
    })

    with pytest.raises(SkillMaterializeError):
        _run(mat, {"skill": "demo"})

    assert len(sink.uploads) == 1


def test_obs_upload_rejects_disallowed_candidate_schemes(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink()
    env = {
        "SKILL_OBS_URL": "https://obs.example/a.zip",
        "SKILL_OBS_URL_CANDIDATES": (
            "file:///etc/passwd,http://obs.example/b.zip,ftp://obs.example/c.zip"),
    }
    mat = SkillMaterializer(sink, env=env)

    _run(mat, {"skill": "demo"})

    assert sink.uploads == ["https://obs.example/a.zip"]

    sink_primary = _RetrySink()
    mat_primary = SkillMaterializer(
        sink_primary, env={"SKILL_OBS_URL": "file:///etc/passwd"})
    with pytest.raises(SkillMaterializeError):
        _run(mat_primary, {"skill": "demo"})
    assert sink_primary.uploads == []


def test_obs_upload_skips_malformed_candidate_urls(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[RuntimeError("http_code=403 curl_rc=22")])
    env = {
        "SKILL_OBS_URL": "https://obs.example/primary.zip",
        "SKILL_OBS_URL_CANDIDATES": (
            "https://[::1/bad.zip;https://obs.example:99999/port.zip,"
            "https://obs.example:abc/host.zip,https://obs.example/backup.zip"),
    }
    mat = SkillMaterializer(sink, env=env)

    out = _run(mat, {"skill": "demo"})

    assert sink.uploads == [
        "https://obs.example/primary.zip",
        "https://obs.example/backup.zip",
    ]
    assert "dir=/home/user/.grape-assets/skills" == out

    sink_bad_primary = _RetrySink()
    mat_bad_primary = SkillMaterializer(
        sink_bad_primary,
        env={"SKILL_OBS_URL": "https://obs.example:99999/bad.zip"},
    )
    with pytest.raises(SkillMaterializeError):
        _run(mat_bad_primary, {"skill": "demo"})
    assert sink_bad_primary.uploads == []


def test_obs_upload_reason_is_kept_when_inline_skill_files_incomplete(monkeypatch):
    _no_sleep(monkeypatch)
    sink = _RetrySink(failures=[
        RuntimeError("curl_rc=28 timeout http_code=503 token=secret")] * 6)
    mat = SkillMaterializer(
        sink, env={"SKILL_OBS_URL": "https://obs.example/a.zip?token=secret"})
    task = {
        "skill": "demo",
        "skill_files": json.dumps({
            "demo": {"SKILL.md": "# demo\n\nSee references/missing.md"},
        }),
    }

    with pytest.raises(SkillMaterializeError) as exc:
        _run(mat, task)

    reason = str(exc.value)
    assert "OBS upload failed" in reason
    assert "http_code=503" in reason
    assert "curl_rc=28" in reason
    assert "secret" not in reason
    assert "references/missing.md" in reason


def test_cloud_worker_skill_materialize_failure_result_is_structured_and_redacted():
    from src.domains.runtime.engine import cloud_worker as cw
    from src.domains.runtime.agents.failure_info import finalize_failure_info

    exc = SkillMaterializeError(
        "skill materialize failed: OBS upload failed: "
        "https://obs.example/a.zip?token=secret&signature=sig curl_rc=22 http_code=503",
        error_code=SKILL_MATERIALIZE_FAILED,
    )
    task = {}
    result = cw._build_skill_materialize_failure_result(exc)
    task["_skill_materialize"] = {
        "status": "failed",
        "error_code": result["_error_code"],
        "detail": result["diagnostics"][0]["message"],
    }
    result = cw.merge_skill_materialize_status(result, task)
    body = json.dumps(result, ensure_ascii=False)

    assert result["_error_code"] == SKILL_MATERIALIZE_FAILED
    assert "SKILL_MATERIALIZE_FAILED" in result["_error"]
    assert result["error_frames"][0]["error_code"] == SKILL_MATERIALIZE_FAILED
    assert result["error_frames"][0]["error_type"] == "SkillMaterializeError"
    assert result["error_frames"][0]["phase"] == "workspace"
    assert result["error_frames"][0]["error_kind"] == "skill_materialize_failed"
    assert result["diagnostics"][0]["error_code"] == SKILL_MATERIALIZE_FAILED
    assert result["skill_materialize_status"] == "failed"
    assert result["skill_materialize"]["error_code"] == SKILL_MATERIALIZE_FAILED
    assert "secret" not in body
    assert "sig" not in body.split("https://obs.example/a.zip")[-1]
    assert "token=" not in body

    info = finalize_failure_info(
        {}, result=result["_error"],
        errors=result["diagnostics"], error_frames=result["error_frames"])
    assert info["error_code"] == SKILL_MATERIALIZE_FAILED
    assert info["failure_layer"] == "egress"


def test_cloud_worker_maps_task_skill_obs_url_candidates():
    from src.domains.runtime.engine import cloud_worker as cw

    env = {}
    cw._apply_task_skill_obs_candidates(env, {
        "skill_obs_url_candidates": ["https://obs.example/b.zip", "https://obs.example/c.zip"],
    })
    assert env["SKILL_OBS_URL_CANDIDATES"] == (
        "https://obs.example/b.zip,https://obs.example/c.zip")

    env_existing = {"SKILL_OBS_URL_CANDIDATES": "https://env.example/x.zip"}
    cw._apply_task_skill_obs_candidates(env_existing, {
        "skill_obs_url_candidates": "https://obs.example/b.zip",
    })
    assert env_existing["SKILL_OBS_URL_CANDIDATES"] == "https://env.example/x.zip"


def test_result_flags_reserve_skill_materialize_failed_semantics():
    from src.domains.runtime.engine.result_flags import engine_error_frame_hints

    hints = engine_error_frame_hints("skill_materialize_failed", "")
    assert hints["error_type"] == "SkillMaterializeError"
    assert hints["phase"] == "workspace"
    assert hints["retriable"] is False


class _MockResult:
    def __init__(self, exit_code, stdout):
        self.exit_code = exit_code
        self.stdout = stdout


def _attach_cube_sandbox(inst):
    from unittest.mock import MagicMock

    sdk = MagicMock()
    sdk.commands.run = MagicMock(return_value=_MockResult(0, ""))
    inst._sandbox = sdk
    return sdk


def test_cubesandbox_upload_skill_runs_download_and_redacts_failure():
    from unittest.mock import MagicMock
    from src.domains.runtime.agents.sandbox.backends.cubesandbox import CubeSandboxInstance

    inst = CubeSandboxInstance(
        issue_id="1", repo_key="gitcode:o/r", user_id=1,
        config={"name": "cubesandbox"}, template_id="tpl")
    sdk = _attach_cube_sandbox(inst)
    inst._REPO_DIR = "/home/user/repo"
    inst._SKILL_DIR = "/home/user/.grape-assets/skills"

    inst.upload_skill("https://obs.example/a.zip?token=secret&signature=sig")
    assert sdk.commands.run.call_count == 1

    sdk.commands.run = MagicMock(return_value=_MockResult(
        22, "http_code=403\ncurl_rc=22\ncurl: (22) response code 403"))
    with pytest.raises(RuntimeError) as exc:
        inst.upload_skill("https://obs.example/a.zip?token=secret&signature=sig")
    msg = str(exc.value)
    assert "403" in msg
    assert "curl_rc=22" in msg
    assert "secret" not in msg
    assert "signature" not in msg
    assert "https://obs.example/a.zip" in msg


def test_devbox_upload_skill_redacts_failure():
    from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxSandbox

    inst = DevBoxSandbox(issue_id="1", repo_key="gitcode:o/r", devbox_client=object())
    inst._sandbox = object()
    calls = []

    def _run_cmd(cmd, timeout=60, envs=None):
        calls.append(cmd)
        if "obs.example" in cmd:
            return 22, "http_code=403\ncurl_rc=22\ncurl: (22) response code 403"
        return 0, ""

    inst.run_cmd = _run_cmd
    with pytest.raises(RuntimeError) as exc:
        inst.upload_skill("https://obs.example/a.zip?token=secret&signature=sig")
    msg = str(exc.value)
    assert "403" in msg
    assert "curl_rc=22" in msg
    assert "secret" not in msg
    assert "signature" not in msg
    assert "https://obs.example/a.zip" in msg
    assert calls


def test_skill_upload_shell_command_extracts_valid_zip_and_rejects_unsafe_entries(tmp_path):
    import os
    import subprocess
    import zipfile
    from src.domains.runtime.agents.sandbox.backends._skill_upload import (
        skill_upload_shell_command,
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    curl = fake_bin / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        "out=\"\"\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-o\" ]; then out=\"$2\"; shift 2; else shift; fi\n"
        "done\n"
        "cp \"$FAKE_ZIP\" \"$out\"\n")
    curl.chmod(0o755)

    zip_path = tmp_path / "skill.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("SKILL.md", "# demo")

    skill_dir = tmp_path / "skills"
    tmp_zip = tmp_path / "download.zip"
    cmd = skill_upload_shell_command(
        obs_url="https://obs.example/a.zip", tmp_zip=str(tmp_zip),
        skill_dir=str(skill_dir))
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "FAKE_ZIP": str(zip_path),
    }
    done = subprocess.run(
        ["bash", "-c", cmd], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert (skill_dir / "SKILL.md").read_text() == "# demo"
    assert not tmp_zip.exists()

    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "bad")
    env["FAKE_ZIP"] = str(bad_zip)
    bad = subprocess.run(
        ["bash", "-c", cmd], env=env, capture_output=True, text=True)
    assert bad.returncode != 0
    assert not (tmp_path / "escape.txt").exists()
    assert (skill_dir / "SKILL.md").read_text() == "# demo"
    assert not tmp_zip.exists()


def test_skill_upload_error_sanitizer_fails_closed_when_redact_unavailable(monkeypatch):
    import src.domains.runtime.engine.payload_guard as pg
    from src.domains.runtime.agents.sandbox.backends._skill_upload import (
        sanitize_skill_upload_error,
    )

    def _boom(_text):
        raise RuntimeError("redactor unavailable")

    monkeypatch.setattr(pg, "redact", _boom)
    msg = sanitize_skill_upload_error(
        "https://obs.example/a.zip?token=urlsecret",
        22,
        'password="hunter2" Authorization: Bearer bearer123 token=aaa',
    )
    assert "urlsecret" not in msg
    assert "hunter2" not in msg
    assert "bearer123" not in msg
    assert "token=aaa" not in msg
    assert "https://obs.example/a.zip" in msg