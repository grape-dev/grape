"""Issue #7912：四进程部署单元/启动路径不得向进程环境注入 JWT_SECRET。"""
import os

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


def test_static_units_unset_jwt_secret():
    for rel in _STATIC_UNITS:
        unit = _read(rel)
        assert "UnsetEnvironment=JWT_SECRET" in unit.splitlines(), rel
        assert not any(l.strip().startswith("Environment=JWT_SECRET=") for l in unit.splitlines()), rel


def test_compose_does_not_inject_jwt_secret():
    compose = _read("deploy/docker-compose.yml")
    assert not any(l.strip().startswith("- JWT_SECRET=") for l in compose.splitlines())


def test_grape_systemd_runner_unsets_jwt_secret():
    script = _read("scripts/grape-systemd-run.sh")
    assert script.index("unset JWT_SECRET") < script.index('if [ "$role" = "worker" ]')
    assert script.index("unset JWT_SECRET") < script.index('exec "$PY" "$REPO_ROOT/scripts/start-worker.py"')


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
