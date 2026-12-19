import io
import os
import subprocess
from unittest.mock import Mock, patch

import pytest

import quickstart as qs
from scripts.sync_templates import sync_templates


def test_frontend_cache_tracks_sources_dependencies_and_chunks(tmp_path, monkeypatch):
    frontend = tmp_path / "src/api/frontend"
    app = frontend / "app"
    app.mkdir(parents=True)
    monkeypatch.setattr(qs, "HERE", tmp_path)
    monkeypatch.setattr(qs, "VENV", tmp_path)
    monkeypatch.setattr(qs, "ensure_npm_toolchain", lambda: "npm")
    lock = app / "package-lock.json"
    lock.write_text("v1")
    (app / "package.json").write_text("{}")
    chunk = frontend / "static-dist/shared.js"
    calls = []

    def run(args, cwd):
        calls.append(args[1:3])
        if args[1] == "ci":
            vite = cwd / "node_modules/.bin" / ("vite.cmd" if qs.IS_WIN else "vite")
            vite.parent.mkdir(parents=True, exist_ok=True)
            vite.touch()
        else:
            for name in ("static-dist/bundle-manifest.json", "static-dist/viewjs/login-view.js",
                         "static-dist/assets/css/app.css", "shell-dist/js/api.js"):
                path = frontend / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            chunk.write_text("built")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(qs.subprocess, "run", run)
    qs.prepare_frontend(False)
    install = ["ci", "--no-audit"]
    build = ["run", "build"]
    assert calls == [install, build]
    qs.prepare_frontend(True)
    assert calls == [install, build]

    timestamp = chunk.stat().st_mtime - 60
    os.utime(chunk, (timestamp, timestamp))
    qs.prepare_frontend(True)
    assert chunk.read_text() == "built"
    assert calls == [install, build]

    chunk.write_text("stale")
    qs.prepare_frontend(True)
    assert chunk.read_text() == "built"
    assert calls == [install, build, build]
    (app / "index.html").touch()
    qs.prepare_frontend(True)
    assert calls == [install, build, build, build]
    lock.write_text("v2")
    with pytest.raises(SystemExit):
        qs.prepare_frontend(True)
    qs.prepare_frontend(False)
    assert calls[-2:] == [install, build]


def test_dependency_cache_detects_removed_package(tmp_path, monkeypatch):
    monkeypatch.setattr(qs, "HERE", tmp_path)
    monkeypatch.setattr(qs, "VENV", tmp_path)
    (tmp_path / "requirements.txt").write_text("sample")
    site = "Lib/site-packages" if qs.IS_WIN else "lib/python3.11/site-packages"
    metadata = tmp_path / site / "sample.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)

    def install(args, cwd):
        metadata.write_text("Name: sample")
        return subprocess.CompletedProcess(args, 0)

    with patch.object(qs.subprocess, "run", side_effect=install) as pip, patch.object(
        qs.subprocess, "check_output", side_effect=[b"sample", b"", b"sample"]
    ) as packages:
        qs.install_deps(qs.venv_python(), False)
        qs.install_deps(qs.venv_python(), False)
        assert packages.call_count == pip.call_count == 1
        metadata.unlink()
        qs.install_deps(qs.venv_python(), False)
        assert pip.call_count == 2


@pytest.mark.parametrize("invalid", ["bad", "0", "-1", "nan", "inf"])
def test_invalid_stop_timeout_rejected_before_launch(monkeypatch, capsys, invalid):
    monkeypatch.setenv("GRAPE_QUICKSTART_STOP_TIMEOUT", invalid)
    with patch.object(qs.subprocess, "Popen") as launch, pytest.raises(SystemExit) as error:
        qs.start_native(qs.venv_python(), production=True, foreground=True)
    launch.assert_not_called()
    assert error.value.code == 1
    assert "GRAPE_QUICKSTART_STOP_TIMEOUT" in capsys.readouterr().err


def test_wait_health_caps_probes_and_retry_delay_to_remaining_budget(monkeypatch):
    monkeypatch.setenv("GRAPE_QUICKSTART_PROBE_TIMEOUT", "2.5")
    monkeypatch.setenv("GRAPE_QUICKSTART_POLL_INTERVAL", "2")
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0, 2, 2.75, 3]
    monkeypatch.setattr(qs, "time", clock)
    with patch.object(qs, "healthy", side_effect=[True, False]) as probe:
        assert not qs.wait_health(["main", "webhook"], 3)
    assert [call.args for call in probe.call_args_list] == [("main", 2.5), ("webhook", 1)]
    clock.sleep.assert_called_once_with(0.25)


def test_wait_health_requires_both_services_and_live_process(monkeypatch):
    urls = ["http://localhost/api/health", "http://localhost/health"]
    replies = iter([b"invalid", b'{"server":"ok"}', b'{"server":"ok"}',
                    b'{"server":"ok"}', b'{"service":"webhook","status":"ok"}'])

    def open_url(url, timeout):
        response = io.BytesIO(next(replies))
        response.status = 200
        return response

    monkeypatch.setattr(qs.urllib.request, "urlopen", open_url)
    monkeypatch.setattr(qs.time, "sleep", lambda seconds: None)
    proc = Mock()
    proc.poll.return_value = None
    assert qs.wait_health(urls, 5, proc)
    assert list(replies) == []
    proc.poll.return_value = 1
    assert not qs.wait_health(urls, 5, proc)


@pytest.mark.parametrize(("name", "mapping", "entry"), [
    ("compose.yaml", "0.0.0.0:80", "http://localhost"),
    ("compose.yaml", "127.0.0.1:9080", "http://127.0.0.1:9080"),
    ("compose.yml", "0.0.0.0:9080", "http://localhost:9080"),
    ("compose.dev.yaml", "[::]:80", "http://localhost"),
    ("deploy/docker-compose.yml", "0.0.0.0:80", "http://localhost"),
    ("docker-compose.yml", "", "http://localhost:8080"),
])
def test_docker_probes_selected_compose_entry(tmp_path, monkeypatch, capsys, name, mapping, entry):
    monkeypatch.setattr(qs, "HERE", tmp_path)
    cf = tmp_path / name
    cf.parent.mkdir(exist_ok=True)
    cf.touch()
    if name.startswith("deploy/"):
        (tmp_path / "compose.yaml").touch()

    def compose(args, cwd, **kwargs):
        assert args[:4] == ["docker", "compose", "-f", str(cf)]
        if "port" in args:
            service = "nginx" if name.startswith("deploy/") else "gateway"
            assert args[-3:] == ["port", service, "80"]
        return subprocess.CompletedProcess(args, 0, stdout=mapping)

    with patch.object(qs.subprocess, "run", side_effect=compose) as run, patch.object(
        qs, "healthy", return_value=True
    ) as probe:
        qs.start_docker(["docker", "compose"])
    assert run.call_args_list[0].args[0][-3:] == ["up", "-d", "--build"]
    assert run.call_count == (2 if mapping else 1)
    assert probe.call_args.args[0] == entry + "/api/health"
    output = capsys.readouterr().out
    assert entry in output
    assert ("nginx" in output) == (name != "docker-compose.yml")


@pytest.mark.parametrize(("code", "output", "stderr", "expected"), [
    (1, "", "gateway unavailable", "gateway unavailable"),
    (0, "  ", "", "未返回端口映射"),
    (0, "localhost:invalid", "", "localhost:invalid"),
])
def test_gateway_lookup_failure_stops_before_health_check(tmp_path, monkeypatch, capsys,
                                                          code, output, stderr, expected):
    monkeypatch.setattr(qs, "HERE", tmp_path)
    (tmp_path / "compose.yaml").touch()
    responses = [subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], code, stdout=output, stderr=stderr)]
    with patch.object(qs.subprocess, "run", side_effect=responses), patch.object(
        qs, "wait_health"
    ) as wait, pytest.raises(SystemExit) as error:
        qs.start_docker(["docker", "compose"])
    assert error.value.code == 1
    wait.assert_not_called()
    message = capsys.readouterr().err
    assert "port gateway 80" in message and expected in message


def test_sync_templates_branch_pinned_commit_and_invalid_registry(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", *args], cwd=repo, text=True).strip()

    git("init", "-b", "main")
    registry = repo / "project-templates.json"
    registry.write_text("{}")
    template = repo / "sample/file"
    template.parent.mkdir()
    template.write_text("old")
    git("add", ".")
    git("commit", "-m", "initial")
    pinned = git("rev-parse", "HEAD")
    template.write_text("new")
    git("commit", "-am", "update")
    monkeypatch.setenv("TEMPLATES_REPO", str(repo))
    installed = tmp_path / "examples/sample/file"
    for ref, expected in (("main", "new"), (pinned, "old")):
        monkeypatch.setenv("TEMPLATES_REF", ref)
        sync_templates(tmp_path)
        assert installed.read_text() == expected

    registry.write_text("invalid")
    git("commit", "-am", "invalid registry")
    monkeypatch.setenv("TEMPLATES_REF", "main")
    with pytest.raises(ValueError):
        sync_templates(tmp_path)
    assert installed.read_text() == "old"
    assert (tmp_path / "configs/project-templates.json").read_text() == "{}"
