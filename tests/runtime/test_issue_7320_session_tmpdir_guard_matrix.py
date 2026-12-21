"""Issue #7320：临时根中途消失时每个引擎都要在工具调用前复校验并切到持久目录。

缺陷来自两条链路：guard 只在 dsh 的 file-channel 下发（其余引擎 prepare 只校验一次），
以及 BASH_ENV 只覆盖 bash——`sh`/`dash` 工具调用绕过复校验。本套件按引擎矩阵证明：
连续三次调用锚点可回读；块间删除声明目录后自动切换并产生可检索的结构化事件；
回退失败不再是静默 `cannot stat`；初始化事件带 worker_version/engine/scope/fallback。
"""
import json
import logging
import os
import shutil
import subprocess

import pytest

from src.domains.runtime.engine import session_tmpdir as st
from src.domains.runtime.engine import task_env_file as tef

ENGINES = ("opencode", "hermes", "codex", "atomcode", "codearts", "aishell-dsh")
SH_ENGINES = ("aishell-dsh",)
SHELLS = ("sh", "dash", "zsh", "ksh")


def _workspace(tmp_path, name):
    root = tmp_path / ("tmp-" + name)
    root.mkdir()
    workspace = tmp_path / ("ws-" + name)
    workspace.mkdir()
    return root, workspace


def _prepare(tmp_path, engine, task_id):
    root, workspace = _workspace(tmp_path, task_id)
    env = st.inject_session_tmpdir_env(
        {"PATH": os.environ.get("PATH", "")}, task_id, root=str(root))
    env[st.ENV_ENGINE] = engine
    st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))
    guard = tef.apply_task_env_channel(env, str(workspace), {})
    assert guard and os.path.isfile(guard)
    st.install_shell_guards(env, workspace=str(workspace))
    return env, str(workspace), guard


def _run(engine, env, script):
    shell = "sh" if engine in SH_ENGINES else "bash"
    return subprocess.run([shell, "-c", script], capture_output=True, text=True,
                          timeout=30, env=env)


def _event_from_stderr(stderr):
    for line in (stderr or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if str(payload.get("event", "")).startswith("session tmpdir"):
            return payload
    return {}


@pytest.mark.parametrize("engine", ENGINES)
def test_three_consecutive_calls_keep_anchor(tmp_path, engine):
    task_id = "t_7320_" + engine.replace("-", "_")
    env, _workspace_path, _guard = _prepare(tmp_path, engine, task_id)
    # 声明根落在 tmpfs（如 /tmp）时，guard 首调即按 #6285 设计切到工作区持久目录，
    # 因此以首调选定的路径为稳定锚点，不假定它一定是声明根——这样断言在任何
    # 文件系统上都成立，不随 runner 的 /tmp 类型漂移。
    first = _run(
        engine, env,
        'mkdir -p "$TASK_TMPDIR/anchor" && printf A > "$TASK_TMPDIR/anchor/a.txt"; '
        'printf "\\n%s\\n" "$TASK_TMPDIR"')
    assert first.returncode == 0, first.stderr
    anchor_path = first.stdout.splitlines()[-1]
    assert anchor_path

    for _ in range(2):
        proc = _run(
            engine, env,
            'cat "$TASK_TMPDIR/anchor/a.txt"; printf "\\n%s\\n" "$TASK_TMPDIR"')
        assert proc.returncode == 0, proc.stderr
        lines = proc.stdout.splitlines()
        assert lines[0] == "A"
        assert lines[1] == anchor_path


@pytest.mark.parametrize("engine", ENGINES)
def test_block_between_deletes_declared_switches_to_workspace(tmp_path, engine):
    task_id = "t_7320_switch_" + engine.replace("-", "_")
    env, workspace, _guard = _prepare(tmp_path, engine, task_id)
    declared = env[st.ENV_TASK_TMPDIR]
    expected = st.workspace_session_tmpdir(workspace, task_id)

    shutil.rmtree(declared)
    proc = _run(
        engine, env,
        'cat "$TASK_TMPDIR/anchor/a.txt" 2>/dev/null; printf "\\n%s\\n" "$TASK_TMPDIR"')
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[-1] == expected

    event = _event_from_stderr(proc.stderr)
    assert event.get("event") == "session tmpdir switched"
    assert event.get("class") == st.FAILURE_DECLARED_RECLAIMED
    assert event.get("task_id") == task_id
    assert event.get("task_key") == task_id
    assert event.get("original") == declared
    assert event.get("new") == expected
    assert event.get("component") == "worker"
    assert event.get("engine") == engine

    # 切换后锚点落在持久目录，后续调用继续读到同一路径。
    _run(engine, env, 'mkdir -p "$TASK_TMPDIR/anchor" && printf B > "$TASK_TMPDIR/anchor/b.txt"')
    again = _run(
        engine, env,
        'cat "$TASK_TMPDIR/anchor/b.txt"; printf "\\n%s\\n" "$TASK_TMPDIR"')
    lines = again.stdout.splitlines()
    assert lines[0] == "B"
    assert lines[1] == expected


@pytest.mark.parametrize("shell", SHELLS)
def test_non_bash_shell_shims_reverify_before_call(tmp_path, shell):
    """sh/dash/zsh/ksh 的 PATH 垫片在每次调用前 source 复校验尾段并切换声明根。"""
    if shutil.which(shell) is None:
        pytest.skip("%s not installed" % shell)
    task_id = "t_7320_sh_" + shell
    env, workspace, _guard = _prepare(tmp_path, "aishell-dsh", task_id)
    declared = env[st.ENV_TASK_TMPDIR]
    expected = st.workspace_session_tmpdir(workspace, task_id)

    # 删除声明根：垫片 source 复校验尾段后应切到工作区持久目录并输出结构化事件。
    shutil.rmtree(declared, ignore_errors=True)
    proc = subprocess.run([shell, "-c", 'printf "%s" "$TASK_TMPDIR"'],
                          capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == expected
    event = _event_from_stderr(proc.stderr)
    assert event.get("event") == "session tmpdir switched"
    assert event.get("task_id") == task_id
    assert event.get("original") == declared
    assert event.get("new") == expected


def test_guard_events_are_structured_and_searchable(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(st, "_worker_version", lambda: "h-7320test")
    task_id = "t_7320_events"
    root, workspace = _workspace(tmp_path, task_id)
    env = st.inject_session_tmpdir_env({"PATH": os.environ.get("PATH", "")},
                                       task_id, root=str(root))
    env[st.ENV_ENGINE] = "hermes"
    st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))

    ready = [json.loads(r.message.split("session tmpdir ready", 1)[1].strip())
             for r in caplog.records if "session tmpdir ready" in r.message]
    assert ready and ready[0]["worker_version"] == "h-7320test"
    assert ready[0]["engine"] == "hermes"
    assert ready[0]["scope"] == "declared"
    assert ready[0]["fallback"] == "0"

    declared = env[st.ENV_TASK_TMPDIR]
    shutil.rmtree(declared)
    env[st.ENV_ENGINE] = "hermes"
    st.verify_session_tmpdir(env, workspace=str(workspace))
    switched = [json.loads(r.message.split("session tmpdir switched", 1)[1].strip())
                for r in caplog.records if "session tmpdir switched" in r.message]
    assert switched and switched[-1]["class"] == st.FAILURE_DECLARED_RECLAIMED
    assert switched[-1]["task_id"] == task_id
    assert switched[-1]["original"] == declared
    assert switched[-1]["engine"] == "hermes"
    assert switched[-1]["worker_version"] == "h-7320test"


def test_workspace_fallback_failure_raises_explicit_error(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    task_id = "t_7320_nofb"
    root, workspace = _workspace(tmp_path, task_id)
    env = st.inject_session_tmpdir_env({"PATH": os.environ.get("PATH", "")},
                                       task_id, root=str(root))
    st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))
    declared = env[st.ENV_TASK_TMPDIR]

    # 声明目录变成普通文件（不可建/不可写）；工作区 `.tmp` 同样占成普通文件。
    shutil.rmtree(declared)
    with open(declared, "w", encoding="utf-8") as fh:
        fh.write("not a dir")
    ws_tmp = os.path.join(workspace, st.WORKSPACE_TMP_DIR_NAME)
    shutil.rmtree(ws_tmp, ignore_errors=True)
    with open(ws_tmp, "w", encoding="utf-8") as fh:
        fh.write("not a dir")
    monkeypatch.setattr(st, "platform_tmpdir", lambda *a, **k: "")

    def _mkdtemp(*_a, **_k):
        raise OSError("no temp root")

    monkeypatch.setattr(st.tempfile, "mkdtemp", _mkdtemp)

    with pytest.raises(st.SessionTmpdirFallbackError) as excinfo:
        st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))
    assert excinfo.value.reason == st.FAILURE_FALLBACK_FAILED
    assert any(st.FAILURE_FALLBACK_FAILED in r.message for r in caplog.records)


def test_bash_env_chain_preserves_engine_script(tmp_path):
    task_id = "t_7320_chain"
    root, workspace = _workspace(tmp_path, task_id)
    original = tmp_path / "engine-startup.sh"
    original.write_text("export ENGINE_MARKER=kept\n", encoding="utf-8")

    env = st.inject_session_tmpdir_env({"PATH": os.environ.get("PATH", "")},
                                       task_id, root=str(root))
    env["BASH_ENV"] = str(original)
    st.ensure_session_tmpdir(env, task_id, workspace=str(workspace))
    guard = tef.apply_task_env_channel(env, str(workspace), {})
    assert guard and env["BASH_ENV"] == guard
    assert env["BASH_ENV"] != str(original)
    assert original.read_text(encoding="utf-8") == "export ENGINE_MARKER=kept\n"
    body = open(guard, encoding="utf-8").read()
    assert ". %s" % str(original) in body or '. "%s"' % str(original) in body

    proc = subprocess.run(
        ["bash", "-c", 'printf "%s\\n%s\\n" "$ENGINE_MARKER" "$TASK_TMPDIR"'],
        capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == "kept"
    # 声明根在 tmpfs 上时复校验尾段会切到工作区持久目录（#6285 设计），两种落点都合法。
    workspace_expected = st.workspace_session_tmpdir(str(workspace), task_id)
    assert lines[1] in (env[st.ENV_TASK_TMPDIR], workspace_expected)
    assert os.path.isdir(lines[1])


def test_suite_is_registered_in_ci_workflow():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "tests/runtime/test_issue_7320_session_tmpdir_guard_matrix.py" in wf
