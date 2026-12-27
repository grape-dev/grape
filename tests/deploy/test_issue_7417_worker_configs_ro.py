import os
import stat
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "deploy" / "hosted" / "entrypoint.sh"
DOCKER_ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"

COMPOSE_SPECS = (
    (
        ROOT / "deploy" / "docker-compose.yml",
        "grape-worker-server",
        ("grape-server", "grape-event-server", "grape-insight-server"),
        "../configs",
    ),
    (
        ROOT / "compose.yaml",
        "worker",
        ("mgmt", "event", "insight"),
        "grape-configs",
    ),
    (
        ROOT / "compose.dev.yaml",
        "worker",
        ("mgmt", "event", "insight"),
        "grape-dev-configs",
    ),
)


def _services(compose: Path) -> dict:
    return yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]


def _configs_mount(spec: dict):
    for entry in spec.get("volumes") or []:
        parts = str(entry).split(":")
        if len(parts) >= 2 and parts[1] == "/app/configs":
            return parts
    return None


def test_worker_configs_mount_is_read_only_in_every_compose():
    for compose, worker, master_side, source in COMPOSE_SPECS:
        services = _services(compose)
        mount = _configs_mount(services[worker])
        assert mount is not None, f"{compose.name}: {worker} 必须挂载 /app/configs（只读）"
        assert mount[0] == source, f"{compose.name}: configs 卷源应为 {source}，实际 {mount}"
        assert mount[2:] == ["ro"], (
            f"{compose.name}: worker 的 configs 挂载必须只读，实际 {mount}")

        for name in master_side:
            other = _configs_mount(services[name])
            assert other is not None, f"{compose.name}: {name} 必须继续挂载 /app/configs"
            assert "ro" not in other[2:], (
                f"{compose.name}: {name} 是 master 侧，configs 挂载不应转只读，实际 {other}")


def test_docker_entrypoint_checks_configs_writable_only_for_mgmt():
    code = "\n".join(
        line for line in DOCKER_ENTRYPOINT.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    unconditional, sep, guarded = code.partition('if [ "$ROLE" = "mgmt" ]')
    assert sep, "docker entrypoint 需要按 mgmt 角色收口 configs 可写检查"
    assert "/app/configs" not in unconditional, (
        "worker 的 configs 是只读挂载，可写检查不能无条件覆盖 /app/configs")
    assert "/app/configs" in guarded, (
        "mgmt 仍需校验 configs 可写（server-config.json 写盘）")


def _entrypoint_env(tmp_path: Path, **overrides) -> dict:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "GRAPE_HOSTED_BOOTSTRAP": "1",
        "GRAPE_PROCESS_ROLE": "",
        "GRAPE_HOSTNAME": "test-host",
        "GRAPE_ENGINE_HOME": str(tmp_path / "home"),
        "DEVOPS_DATA_DIR": str(tmp_path / "data"),
        "GRAPE_CONFIGS_DIR": str(tmp_path / "configs"),
        "GRAPE_EXAMPLES_DIR": str(tmp_path / "examples"),
        "GRAPE_CONFIG_RAW_BASE": str(tmp_path / "raw-seeds"),
        "JWT_SECRET": "test-secret",
        "SERVER_BASE_URL": "https://example.test",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def _curl_stub(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "curl.log"
    stub = bin_dir / "curl"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexit 1\n')
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return log


def _run_entrypoint(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(ENTRYPOINT), "bash", "-c", "printf 'EXECED-OK'"],
        env=env, capture_output=True, text=True, timeout=60,
    )


def test_worker_skips_all_configs_writes(tmp_path):
    log = _curl_stub(tmp_path)
    env = _entrypoint_env(tmp_path)
    env["GRAPE_PROCESS_ROLE"] = "worker"
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"

    proc = _run_entrypoint(env)

    assert proc.returncode == 0, proc.stderr
    assert "EXECED-OK" in proc.stdout, "worker 分支必须仍 exec 原始 CMD，容器才能启动"
    assert not (tmp_path / "configs").exists(), (
        "worker 对 /app/configs 只读，entrypoint 不应创建或写入该目录")
    assert not (tmp_path / "configs" / "server-config.json").exists()
    assert not log.exists(), "worker 不应触发 configs 种子下载"


def test_master_still_writes_server_config(tmp_path):
    _curl_stub(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "project-templates.json").write_text("{}")
    (tmp_path / "examples" / "demo").mkdir(parents=True)
    env = _entrypoint_env(tmp_path)
    env["GRAPE_PROCESS_ROLE"] = "server"
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"

    proc = _run_entrypoint(env)

    assert proc.returncode == 0, proc.stderr
    written = (tmp_path / "configs" / "server-config.json").read_text()
    assert "https://example.test" in written, "server 角色仍应生成 server-config.json"


def test_single_container_defaults_to_single_and_writes_configs(tmp_path):
    _curl_stub(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "project-templates.json").write_text("{}")
    (tmp_path / "examples" / "demo").mkdir(parents=True)
    env = _entrypoint_env(tmp_path)
    env["GRAPE_PROCESS_ROLE"] = ""
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"

    proc = _run_entrypoint(env)

    assert proc.returncode == 0, proc.stderr
    assert "EXECED-OK" in proc.stdout, "单容器入口缺省角色后仍须 exec main:app"
    written = (tmp_path / "configs" / "server-config.json").read_text()
    assert "https://example.test" in written, "single 角色承载 mgmt 写盘，须生成 server-config.json"


def test_invalid_role_fails_loudly(tmp_path):
    env = _entrypoint_env(tmp_path)
    env["GRAPE_PROCESS_ROLE"] = "bogus"

    proc = _run_entrypoint(env)

    assert proc.returncode != 0, "非法角色必须显式报错，不能静默继续"
    assert "GRAPE_PROCESS_ROLE" in proc.stderr
    assert "EXECED-OK" not in proc.stdout, "报错后不得继续 exec 原始 CMD"
