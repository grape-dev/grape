
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify_frontend_release.py"

A_BODY = b"console.log('a-view');"
B_BODY = b"console.log('b-view');"
OLD_A_BODY = b"console.log('a-view old');"
BRIDGE_CSS = b".bridge{color:red}"

CHECKS = [
    "page_key_binding",
    "inject_key_binding",
    "manifest_commit",
    "no_bak_residue",
]


def _digest8(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:8]


def _git(tmp_path: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(tmp_path), *args], capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _build_tree(
    tmp_path: Path,
    *,
    stale_bundle: bool = False,
    inject_bad: bool = False,
    bak: bool = False,
    old_build_commit: bool = False,
    drop_manifest: bool = False,
    numeric_key: bool = False,
) -> tuple[Path, Path, Path]:
    dist = tmp_path / "dist"
    (dist / "viewjs").mkdir(parents=True)
    (dist / "assets").mkdir()
    a_body = OLD_A_BODY if stale_bundle else A_BODY
    (dist / "viewjs" / "a-view.js").write_bytes(a_body)
    (dist / "viewjs" / "b-view.js").write_bytes(B_BODY)
    (dist / "assets" / "bridge.css").write_bytes(BRIDGE_CSS)
    if bak:
        (dist / "viewjs" / "a-view.js.bak-20261216-1040").write_bytes(OLD_A_BODY)

    inject_ok = _digest8(BRIDGE_CSS + b"\0")
    inject_key = "0badf00d" if inject_bad else inject_ok
    c_body = (
        "(function(){[`bridge.css`].forEach(function(e){var t=document.createElement(`link`);"
        f"t.rel=`stylesheet`,t.href=`/static-vue/assets/`+e+`?v={inject_key}`"
        "})})()"
    ).encode()
    (dist / "viewjs" / "c-view.js").write_bytes(c_body)

    shell = tmp_path / "shell"
    shell.mkdir()
    key_a = "00000000" if numeric_key else _digest8(A_BODY)
    (shell / "index.html").write_text(
        f'<script type="module" src="/static-vue/viewjs/a-view.js?v={key_a}"></script>\n'
        f'<script type="module" src="/static-vue/viewjs/b-view.js?v={_digest8(B_BODY)}"></script>\n'
        f'<script type="module" src="/static-vue/viewjs/c-view.js?v={_digest8(c_body)}"></script>\n',
        encoding="utf-8",
    )

    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "base.txt").write_text("x")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    old_commit = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "src.txt").write_text("y")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "src")
    head = _git(tmp_path, "rev-parse", "HEAD")

    if not drop_manifest:
        (dist / "bundle-manifest.json").write_text(
            json.dumps(
                {
                    "build_commit": old_commit if old_build_commit else head,
                    "built_at": "2026-12-16T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
    return dist, shell, tmp_path


def _run(
    dist: Path, shell: Path, repo: Path, *, json_out: bool = False, env: dict | None = None
) -> subprocess.CompletedProcess:
    cmd = [
        sys.executable,
        str(SCRIPT),
        "--dist-root",
        str(dist),
        "--shell-root",
        str(shell),
        "--repo-root",
        str(repo),
    ]
    if json_out:
        cmd.append("--json")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env)


def test_gate_passes_on_healthy_tree(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    r = _run(dist, shell, repo, json_out=True)
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(r.stdout)
    assert data["pass"] is True
    assert all(c["ok"] for c in data["checks"])
    assert [c["check"] for c in data["checks"]] == CHECKS


@pytest.mark.parametrize("reason", ["stale_bundle", "numeric_key"])
def test_gate_fails_when_page_key_not_bound_to_bundle(tmp_path, reason):
    dist, shell, repo = _build_tree(tmp_path, **{reason: True})
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL  page_key_binding" in r.stdout
    assert "处键未绑定产物内容" in r.stdout


def test_gate_fails_on_stale_inject_key(tmp_path):
    dist, shell, repo = _build_tree(tmp_path, inject_bad=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL  inject_key_binding" in r.stdout


def test_gate_fails_when_build_commit_is_older_than_head(tmp_path):
    dist, shell, repo = _build_tree(tmp_path, old_build_commit=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL  manifest_commit" in r.stdout
    assert "早于 HEAD" in r.stdout


def test_gate_fails_on_missing_manifest(tmp_path):
    dist, shell, repo = _build_tree(tmp_path, drop_manifest=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "bundle-manifest.json" in r.stdout


def test_gate_fails_on_bak_residue(tmp_path):
    dist, shell, repo = _build_tree(tmp_path, bak=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL  no_bak_residue" in r.stdout
    assert ".bak-" in r.stdout


def test_gate_exit2_on_missing_dist_root(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    r = _run(tmp_path / "nope", shell, repo)
    assert r.returncode == 2, r.stdout + r.stderr


def _load_gate():
    import importlib.util

    spec = importlib.util.spec_from_file_location("verify_frontend_release", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_page_key_check_fails_when_nothing_matches(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    for page in shell.glob("*.html"):
        page.write_text("<html><body>no viewjs refs here</body></html>", encoding="utf-8")
    gate = _load_gate()
    c = gate.check_page_keys(dist, shell)
    assert c.ok is False, c.detail
    assert "匹配到任何 viewjs 键" in c.detail


def test_inject_key_check_fails_when_nothing_checked(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    for chunk in (dist / "viewjs").glob("*.js"):
        chunk.write_text("console.log('no inject here');", encoding="utf-8")
    gate = _load_gate()
    c = gate.check_inject_keys(dist)
    assert c.ok is False, c.detail
    assert "校验到任何注入键" in c.detail


def test_gate_exit2_when_git_unavailable(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    r = _run(dist, shell, repo, env={**os.environ, "PATH": ""})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "git 不可用" in r.stdout
