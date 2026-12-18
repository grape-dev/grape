"""发布门禁（scripts/verify_frontend_release.py）三断言用例（Issue #7036）。

门禁在出包前必须拦下：
① 键与产物内容摘要绑定（壳页面键 / 产物内注入键）；
② 产物 manifest 的 build_commit 不旧于源码 HEAD；
③ 产物目录无 `.bak-*` 备份残留。

范式对齐 tests/api/test_deploy_preflight.py：subprocess 真跑脚本，按退出码断言
（0=可发布，1=断言未过，2=环境/参数错）。
"""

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
OLD_A_BODY = b"console.log('a-view old');"  # 旧 bundle：同引用键、不同内容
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

    # 产物内注入块：href=`/static-vue/assets/`+e+`?v=K`（esbuild 压缩形态）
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

    # 两个提交：HEAD~1 是真实存在的旧 commit，供「产物旧于源码」负向用例使用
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
    """验收②：产物换了内容或键仍是人工整数（未跑生成器）→ page_key_binding 红。"""
    dist, shell, repo = _build_tree(tmp_path, **{reason: True})
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL  page_key_binding" in r.stdout
    assert "处键未绑定产物内容" in r.stdout


def test_gate_fails_on_stale_inject_key(tmp_path):
    """产物内注入 CSS 键未绑定注入组摘要（旧 CSS 或手写）→ 红。"""
    dist, shell, repo = _build_tree(tmp_path, inject_bad=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL  inject_key_binding" in r.stdout


def test_gate_fails_when_build_commit_is_older_than_head(tmp_path):
    """断言②：产物 build_commit 是 HEAD 的祖先（旧产物出包）→ 红。"""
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
    """直接拿门禁函数的引用做单元断言（绕开 CLI 的 exit code 组合）。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("verify_frontend_release", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_page_key_check_fails_when_nothing_matches(tmp_path):
    """零匹配必须红：匹配规则失效时「没发现问题」等于门禁没跑（fail-open）。"""
    dist, shell, repo = _build_tree(tmp_path)
    for page in shell.glob("*.html"):
        page.write_text("<html><body>no viewjs refs here</body></html>", encoding="utf-8")
    gate = _load_gate()
    c = gate.check_page_keys(dist, shell)
    assert c.ok is False, c.detail
    assert "匹配到任何 viewjs 键" in c.detail


def test_inject_key_check_fails_when_nothing_checked(tmp_path):
    """产物里一处注入键都没校验到 → 红，而不是空跑即通过。"""
    dist, shell, repo = _build_tree(tmp_path)
    for chunk in (dist / "viewjs").glob("*.js"):
        chunk.write_text("console.log('no inject here');", encoding="utf-8")
    gate = _load_gate()
    c = gate.check_inject_keys(dist)
    assert c.ok is False, c.detail
    assert "校验到任何注入键" in c.detail


def test_gate_exit2_when_git_unavailable(tmp_path):
    """git 不可用是环境错误（exit 2），不是断言失败。"""
    dist, shell, repo = _build_tree(tmp_path)
    r = _run(dist, shell, repo, env={**os.environ, "PATH": ""})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "git 不可用" in r.stdout
