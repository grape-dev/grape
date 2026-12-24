"""Issue #7912：worker 部署单元/启动路径不得向进程环境注入 JWT_SECRET。"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_worker_static_unit_unsets_jwt_secret():
    unit = _read("deploy/systemd/grape-worker-server.service")
    assert "UnsetEnvironment=JWT_SECRET" in unit.splitlines()


def test_grape_at_worker_runner_unsets_jwt_secret():
    script = _read("scripts/grape-systemd-run.sh")
    branch = script.split('if [ "$role" = "worker" ]', 1)[1].split("\nfi", 1)[0]
    assert "unset JWT_SECRET" in branch
    assert branch.index("unset JWT_SECRET") < branch.index('exec "$PY" "$REPO_ROOT/scripts/start-worker.py"')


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
