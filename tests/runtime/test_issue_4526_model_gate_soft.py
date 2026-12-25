import os
import pathlib
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.domains.runtime.engine import engine_model

SH = ROOT / "scripts" / "install-worker.sh"
SYS = pathlib.Path(__file__).parent.parent
if str(SYS) not in sys.path:
    sys.path.insert(0, str(SYS))
import install_worker_harness as harness



def test_cli_escape_hatch_prints_explicit_skip(monkeypatch, capsys):
    monkeypatch.setenv(engine_model.MODEL_CHECK_DISABLED_ENV, "1")
    rc = engine_model.main(["--check", "--hermes-home", "/nonexistent-will-not-be-read"])
    out = capsys.readouterr().out
    assert rc == 0, "逃生门命中必须放行（return 0）"
    assert engine_model.MODEL_CHECK_SKIPPED_MARKER in out, "跳过必须显式打印固定文案"
    assert "SKIPPED" in out and engine_model.MODEL_CHECK_DISABLED_ENV in out


def test_cli_escape_hatch_not_set_still_validates(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv(engine_model.MODEL_CHECK_DISABLED_ENV, raising=False)
    rc = engine_model.main(["--check", "--hermes-home", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert engine_model.MODEL_CHECK_SKIPPED_MARKER not in out


def test_misaligned_failure_text_states_scope_and_bypass(tmp_path, capsys):
    cfg = {"config_path": str(tmp_path / "config.yaml")}
    result = {"status": "misaligned", "warnings": [], "detail": [{
        "base_url": "http://gw/v1", "status": "misaligned",
        "configured": ["glm-5.3", "dead-model"], "available": ["glm-5.3"],
        "missing": ["dead-model"]}]}
    rc = engine_model._print_check_result(cfg, result)
    out = capsys.readouterr().out
    assert rc == 1, "显式自检（exit 1）语义保持不变，安装脚本侧另有非阻断接线"
    assert "仅影响 hermes 引擎" in out
    assert engine_model.MODEL_CHECK_DISABLED_ENV in out
    assert "docs/deployment/model-gateway-alignment.md" in out



def _gate_script(tmp_path, python_body: str, runs: int = 1) -> pathlib.Path:
    fn = harness.extract_function("hermes_model_gate", SH.read_text(encoding="utf-8"))
    venv = tmp_path / ".venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    py = venv / "bin" / "python"
    py.write_text("#!/usr/bin/env bash\n" + python_body + "\n", encoding="utf-8")
    py.chmod(0o755)
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir(exist_ok=True)
    (hermes_home / "config.yaml").write_text("model:\n  default: glm-5.3\n", encoding="utf-8")
    (tmp_path / "etc").mkdir(exist_ok=True)
    log = tmp_path / "install.log"
    body = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"INSTALL_DIR={shlex.quote(str(tmp_path))}",
        f"VENV={shlex.quote(str(venv))}",
        f"CFG_DIR={shlex.quote(str(tmp_path / 'etc'))}",
        f"HERMES_HOME={shlex.quote(str(hermes_home))}",
        f"MODEL_GATE_STATE_FILE={shlex.quote(str(tmp_path / 'etc' / 'model_gate_failures'))}",
        "MODEL_GATE_ALERT_THRESHOLD=3",
        f"LOG={shlex.quote(str(log))}",
        'log() { echo "[install-worker] $*" >> "$LOG"; }',
        fn,
        f"for _i in $(seq 1 {runs}); do hermes_model_gate; done",
        'echo "GATE_RC=0" >> "$LOG"',
    ]
    script = tmp_path / "gate.sh"
    script.write_text("\n".join(body) + "\n", encoding="utf-8")
    return script


def _run(script: pathlib.Path, log: pathlib.Path, env_extra=None):
    env = dict(os.environ)
    env.pop("GRAPE_MODEL_CHECK_DISABLED", None)
    env.update(env_extra or {})
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=60)
    out = log.read_text(encoding="utf-8") if log.exists() else ""
    return r, out


MISALIGNED = (
    'echo "[model-check] MISALIGNED at http://gw/v1"\n'
    'echo "[model-check]   configured model(s): glm-5.3, deepseek-v4-flash-0731"\n'
    'echo "[model-check]   missing from gateway: deepseek-v4-flash-0731"\n'
    'echo "[model-check] Scope: 仅影响 hermes 引擎 this config belongs to"\n'
    'echo "[model-check] FAILED"\n'
    'exit 1'
)
SKIPPED = (
    'echo "[model-check] SKIPPED: 模型检查已跳过（人工指定） - GRAPE_MODEL_CHECK_DISABLED=1"\n'
    'exit 0'
)
ALIGNED = 'echo "[model-check] OK: gateway http://gw/v1 has all configured models: glm-5.3"\nexit 0'


@pytest.mark.skipif(shutil.which("bash") is None, reason="POSIX shell required")
def test_gate_warns_and_never_aborts_install(tmp_path):
    script = _gate_script(tmp_path, MISALIGNED)
    log = tmp_path / "install.log"
    r, out = _run(script, log)
    assert r.returncode == 0, f"模型门不得中止安装：{r.stderr}"
    assert "GATE_RC=0" in out, "函数返回 0，安装继续走停旧起新"
    assert "Warning: hermes model config validation FAILED" in out
    assert "non-blocking, install continues" in out
    assert "hermes engine only" in out
    assert "仅影响 hermes 引擎" in out
    assert "GRAPE_MODEL_CHECK_DISABLED=1" in out
    assert "docs/deployment/model-gateway-alignment.md" in out
    state = (tmp_path / "etc" / "model_gate_failures").read_text(encoding="utf-8")
    assert state.startswith("1\t"), f"状态文件应记录连续次数与原因: {state!r}"
    assert "deepseek-v4-flash-0731" in state


@pytest.mark.skipif(shutil.which("bash") is None, reason="POSIX shell required")
def test_gate_alerts_on_third_consecutive_same_cause(tmp_path):
    script = _gate_script(tmp_path, MISALIGNED, runs=3)
    log = tmp_path / "install.log"
    r, out = _run(script, log)
    assert r.returncode == 0
    assert out.count("Warning: hermes model config validation FAILED") == 3
    assert out.count("[model-gate] ALERT:") == 1, "只在达到阈值的那一轮告警"
    assert "consecutive installs" in out
    state = (tmp_path / "etc" / "model_gate_failures").read_text(encoding="utf-8")
    assert state.startswith("3\t")


@pytest.mark.skipif(shutil.which("bash") is None, reason="POSIX shell required")
def test_gate_resets_streak_on_aligned_run(tmp_path):
    script = _gate_script(tmp_path, MISALIGNED, runs=2)
    log = tmp_path / "install.log"
    _run(script, log)
    assert (tmp_path / "etc" / "model_gate_failures").read_text(encoding="utf-8").startswith("2\t")
    py = tmp_path / ".venv" / "bin" / "python"
    py.write_text("#!/usr/bin/env bash\n" + ALIGNED + "\n", encoding="utf-8")
    script2 = _gate_script(tmp_path, ALIGNED, runs=1)
    _run(script2, log)
    assert not (tmp_path / "etc" / "model_gate_failures").exists(), "对齐后必须清空计数"


@pytest.mark.skipif(shutil.which("bash") is None, reason="POSIX shell required")
def test_gate_logs_explicit_skip_when_escape_hatch_hit(tmp_path):
    script = _gate_script(tmp_path, SKIPPED)
    log = tmp_path / "install.log"
    r, out = _run(script, log)
    assert r.returncode == 0
    assert "SKIPPED by GRAPE_MODEL_CHECK_DISABLED" in out
    assert "validation passed" not in out, "跳过不得被记成通过（不得静默）"
    state = (tmp_path / "etc" / "model_gate_failures").read_text(encoding="utf-8")
    assert state.startswith("0\tskipped")


@pytest.mark.skipif(shutil.which("bash") is None, reason="POSIX shell required")
def test_gate_skips_without_hermes_config(tmp_path):
    script = _gate_script(tmp_path, MISALIGNED)
    (tmp_path / "hermes-home" / "config.yaml").unlink()
    log = tmp_path / "install.log"
    r, out = _run(script, log)
    assert r.returncode == 0
    assert "skipping model validation" in out
