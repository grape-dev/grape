"""Issue #7912：四进程部署单元/启动路径不得向进程环境注入 JWT_SECRET。"""
import os
import stat
import subprocess
import time
from pathlib import Path

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

_STATIC_UNITS = (
    "deploy/systemd/grape-server.service",
    "deploy/systemd/grape-event-server.service",
    "deploy/systemd/grape-worker-server.service",
    "deploy/systemd/grape-insight-server.service",
)


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_static_units_jwt_secret_follows_role():
    for rel in _STATIC_UNITS:
        lines = _read(rel).splitlines()
        assert not any(l.strip().startswith("Environment=JWT_SECRET=") for l in lines), rel
        if rel == "deploy/systemd/grape-worker-server.service":
            assert "UnsetEnvironment=JWT_SECRET" in [l.strip() for l in lines], rel
        else:
            assert "UnsetEnvironment=JWT_SECRET" not in [l.strip() for l in lines], rel
            assert "EnvironmentFile=/etc/grape/grape.env" in [l.strip() for l in lines], rel


def test_compose_does_not_inject_jwt_secret():
    compose = _read("deploy/docker-compose.yml")
    assert not any(l.strip().startswith("- JWT_SECRET=") for l in compose.splitlines())


def _run_systemd_runner(tmp_path, role):
    import shutil

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(Path(ROOT) / "scripts" / "grape-systemd-run.sh",
                    repo / "scripts" / "grape-systemd-run.sh")
    _probe_py(repo / "venv" / "bin" / "python")
    sink = tmp_path / f"probe-{role}.out"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "GRAPE_DOMAIN_DB_PASSWORD": "test-password",
        "JWT_SECRET": "from-env-file",
        "PROBE_OUT": str(sink),
    }
    proc = subprocess.run(
        ["bash", str(repo / "scripts" / "grape-systemd-run.sh"), role],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert sink.exists(), f"{role} 启动器未执行到 venv python: {proc.stdout}\n{proc.stderr}"
    return sink.read_text(encoding="utf-8").split()


def test_grape_systemd_runner_only_worker_loses_jwt_secret(tmp_path):
    # 行为断言：worker 必须 CLEAN；mgmt/event/insight 必须 LEAK。
    # 反例：把 unset 放在角色分支外（#7912 事故写法）时，mgmt/event/insight 会变 CLEAN → 红。
    assert _run_systemd_runner(tmp_path / "worker", "worker") == ["CLEAN"]
    for role in ("mgmt", "event", "insight"):
        assert _run_systemd_runner(tmp_path / role, role) == ["LEAK"], f"{role} 不应丢失 JWT_SECRET"


def test_install_worker_unit_unsets_jwt_secret_and_does_not_persist_it():
    installer = _read("scripts/install-worker.sh")
    assert "UnsetEnvironment=PYTHONHOME PYTHONPATH JWT_SECRET" in installer
    assert "grep -vE '^[[:space:]]*(export[[:space:]]+)?JWT_SECRET='" in installer


def test_edge_worker_launchers_clear_jwt_secret():
    sh = _read("scripts/start-worker.sh")
    assert sh.index("set -a; . \"$ENV_FILE\"; set +a") < sh.index("unset JWT_SECRET")
    ps1 = _read("scripts/start-worker.ps1")
    assert "[Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')" in ps1
    assert ps1.rindex("Remove-Item Env:JWT_SECRET") > ps1.index("SetEnvironmentVariable($Matches[1]")


ENTRYPOINT = Path(ROOT) / "deploy" / "hosted" / "entrypoint.sh"


def _entrypoint_env(tmp_path, **overrides):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "GRAPE_HOSTED_BOOTSTRAP": "1",
        "GRAPE_HOSTNAME": "test-host",
        "GRAPE_ENGINE_HOME": str(tmp_path / "home"),
        "DEVOPS_DATA_DIR": str(tmp_path / "data"),
        "GRAPE_CONFIGS_DIR": str(tmp_path / "configs"),
        "GRAPE_EXAMPLES_DIR": str(tmp_path / "examples"),
        "GRAPE_CONFIG_RAW_BASE": str(tmp_path / "raw-seeds"),
        "SERVER_BASE_URL": "https://example.test",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def _run_entrypoint(env):
    return subprocess.run(
        ["bash", str(ENTRYPOINT), "bash", "-c",
         'if [ -n "${JWT_SECRET:-}" ]; then echo LEAK; else echo CLEAN; fi'],
        env=env, capture_output=True, text=True, timeout=120,
    )


def _seed_configs(tmp_path):
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "configs" / "project-templates.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "examples" / "demo").mkdir(parents=True, exist_ok=True)


def test_hosted_entrypoint_worker_exec_env_has_no_jwt_secret(tmp_path):
    env = _entrypoint_env(tmp_path, GRAPE_PROCESS_ROLE="worker", JWT_SECRET="from-env-file")
    proc = _run_entrypoint(env)
    assert proc.returncode == 0, proc.stderr
    assert "CLEAN" in proc.stdout, "worker 进程环境仍携带 JWT_SECRET"
    assert not (tmp_path / "data" / ".jwt_secret").exists(), "worker 不应生成 JWT_SECRET"

    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / ".jwt_secret").write_text("volume-secret", encoding="utf-8")
    proc = _run_entrypoint(_entrypoint_env(tmp_path, GRAPE_PROCESS_ROLE="worker"))
    assert proc.returncode == 0, proc.stderr
    assert "CLEAN" in proc.stdout, "worker 不应从卷读取 JWT_SECRET"


def test_hosted_entrypoint_master_role_still_exports_jwt_secret(tmp_path):
    _seed_configs(tmp_path)
    env = _entrypoint_env(tmp_path, GRAPE_PROCESS_ROLE="server")
    proc = _run_entrypoint(env)
    assert proc.returncode == 0, proc.stderr
    assert "LEAK" in proc.stdout, "server 角色仍需 JWT_SECRET"
    assert (tmp_path / "data" / ".jwt_secret").exists()


def _extract_function(text, name):
    marker = f"{name}() {{"
    start = text.find(marker)
    assert start != -1, f"缺少 {name}()"
    depth = 0
    for i in range(start + len(marker) - 1, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"{name}() 未闭合")


def _probe_py(path, sink_env="PROBE_OUT"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "${JWT_SECRET:-}" ]; then echo "LEAK" >> "$' + sink_env + '"; '
        'else echo "CLEAN" >> "$' + sink_env + '"; fi\n'
        'echo "MARKER=${JWT_SECRET_MARKER:-none}"\n',
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_install_worker_generated_launcher_clears_jwt_secret(tmp_path):
    lines = _read("scripts/install-worker.sh").splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip() == 'cat > "$START_SCRIPT" <<EOF')
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "EOF")
    heredoc = "\n".join(lines[start:end + 1]) + "\n"

    install_dir = tmp_path / "worker"
    _probe_py(install_dir / ".venv" / "bin" / "python", sink_env="PROBE_OUT")
    env_file = tmp_path / "runtime.env"
    env_file.write_text("JWT_SECRET=env-file-secret\nJWT_SECRET_MARKER=sourced\n", encoding="utf-8")

    start_script = tmp_path / "start-worker.sh"
    telemetry = tmp_path / "probe.out"
    render = "\n".join([
        "set -euo pipefail",
        f"INSTALL_DIR={str(install_dir)!r}",
        f"START_SCRIPT={str(start_script)!r}",
        f"VENV={str(install_dir / '.venv')!r}",
        "WORKER_MODULE=src.domains.runtime.engine.agent",
        f"ENV_FILE={str(env_file)!r}",
        'CFG_DIR=""',
        '_FACT_EXPORT_LINE=""',
        heredoc,
    ])
    proc = subprocess.run(["bash", "-c", render], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert start_script.exists(), "生成脚本未落盘"

    run = subprocess.run(
        ["bash", str(start_script), "--no-daemon"],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"),
             "JWT_SECRET": "parent-secret", "PROBE_OUT": str(telemetry)},
        capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
    assert telemetry.read_text(encoding="utf-8").split() == ["CLEAN"], "worker 继承父环境 JWT_SECRET"
    assert "MARKER=sourced" in run.stdout, "ENV_FILE 未被加载，unset 断言失去意义"


DOCKER_ENTRYPOINT = Path(ROOT) / "docker" / "entrypoint.sh"


def _docker_entrypoint(tmp_path, **overrides):
    app = tmp_path / "app"
    for sub in ("data", "configs"):
        (app / sub).mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "uvicorn"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "${JWT_SECRET:-}" ]; then echo LEAK; else echo CLEAN; fi\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    script = tmp_path / "entrypoint.sh"
    script.write_text(
        DOCKER_ENTRYPOINT.read_text(encoding="utf-8").replace("/app", str(app)),
        encoding="utf-8",
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "DEVOPS_DB_BACKEND": "sqlite",
        "GRAPE_PROCESS_ROLE": "worker",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return script, env


def test_docker_entrypoint_worker_exec_env_has_no_jwt_secret(tmp_path):
    script, env = _docker_entrypoint(tmp_path, JWT_SECRET="from-env-file")
    proc = subprocess.run(["bash", str(script)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "CLEAN" in proc.stdout, "worker 进程环境仍携带 JWT_SECRET"

    script, env = _docker_entrypoint(tmp_path)
    proc = subprocess.run(["bash", str(script)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "CLEAN" in proc.stdout


def test_docker_entrypoint_non_worker_still_requires_jwt_secret(tmp_path):
    script, env = _docker_entrypoint(tmp_path, GRAPE_PROCESS_ROLE="mgmt")
    proc = subprocess.run(["bash", str(script)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 3, proc.stderr

    script, env = _docker_entrypoint(
        tmp_path, GRAPE_PROCESS_ROLE="mgmt", JWT_SECRET="from-env-file")
    proc = subprocess.run(["bash", str(script)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "LEAK" in proc.stdout


def test_restart_four_process_worker_env_has_no_jwt_secret(tmp_path):
    fn = _extract_function(_read("scripts/restart-four-process.sh"), "start_one")
    stub_py = tmp_path / "python"
    _probe_py(stub_py)
    telemetry = tmp_path / "probe.out"
    harness = "\n".join([
        "set -uo pipefail",
        f"PY={str(stub_py)!r}",
        f"LOG_PREFIX={str(tmp_path / 'grape')!r}",
        fn,
        "start_one worker src.api.grape_worker_server 38083 39083 worker",
        "start_one mgmt src.api.grape_server 38081 39081 mgmt",
    ])
    proc = subprocess.run(
        ["bash", "-c", harness],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"),
             "JWT_SECRET": "env-file-secret", "PROBE_OUT": str(telemetry)},
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr

    deadline = time.time() + 10
    lines = []
    while time.time() < deadline:
        if telemetry.exists():
            lines = telemetry.read_text(encoding="utf-8").split()
            if len(lines) >= 2:
                break
        time.sleep(0.2)
    assert sorted(lines) == ["CLEAN", "LEAK"], f"worker 应无 JWT_SECRET、mgmt 保留: {lines}"
