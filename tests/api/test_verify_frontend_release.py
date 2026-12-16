"""发布门禁（scripts/verify_frontend_release.py）三断言用例（Issue #7036）。

实弹背景：`repos-view.js?v=90` 同号下发过两份不同内容（单文件替换 + 手写整数键 +
`.bak-*` 残留），合入 dev 的修复线上等于未发布。门禁在出包前必须拦下：
① 键与产物内容摘要绑定（壳页面键 / 产物内注入键）；
② 产物 manifest 的 build_commit 不旧于源码 HEAD；
③ 产物目录无 `.bak-*` 备份残留。

范式对齐 tests/api/test_deploy_preflight.py：subprocess 真跑脚本，按退出码断言
（0=可发布，1=断言未过，2=环境/参数错）。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify_frontend_release.py"

A_BODY = b"console.log('a-view');"
B_BODY = b"console.log('b-view');"
OLD_A_BODY = b"console.log('a-view old');"  # 旧 bundle：同引用键、不同内容
BRIDGE_CSS = b".bridge{color:red}"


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
    stale_commit: bool = False,
    drop_manifest: bool = False,
    numeric_key: bool = False,
) -> tuple[Path]:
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

    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "m.txt").write_text("x")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    head = _git(tmp_path, "rev-parse", "HEAD")
    if not drop_manifest:
        (dist / "bundle-manifest.json").write_text(
            json.dumps(
                {
                    "build_commit": "0" * 40 if stale_commit else head,
                    "chunks": {
                        "a-view.js": _digest8(a_body),
                        "b-view.js": _digest8(B_BODY),
                        "c-view.js": _digest8(c_body),
                    },
                    "inject_css": {"c-view.js": inject_ok},
                }
            ),
            encoding="utf-8",
        )
    return dist, shell, tmp_path


def _run(
    dist: Path, shell: Path, repo: Path, *, json_out: bool = False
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
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180)


def test_gate_passes_on_healthy_tree(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    r = _run(dist, shell, repo, json_out=True)
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(r.stdout)
    assert data["pass"] is True
    assert all(c["ok"] for c in data["checks"])
    assert [c["check"] for c in data["checks"]] == [
        "page_key_binding",
        "inject_key_binding",
        "manifest_commit",
        "no_bak_residue",
    ]


def test_gate_fails_on_stale_bundle(tmp_path):
    """验收③：把 bundle 换成旧版本（内容变、引用键不变）→ 非 0 退出。"""
    dist, shell, repo = _build_tree(tmp_path, stale_bundle=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "page_key_binding" in r.stdout
    assert "旧 bundle" in r.stdout


def test_gate_fails_on_numeric_key_not_regenerated(tmp_path):
    """壳页键仍是人工整数（未跑生成器）→ 键未绑定产物摘要即红。"""
    dist, shell, repo = _build_tree(tmp_path, numeric_key=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr


def test_gate_fails_on_stale_inject_key(tmp_path):
    """产物内注入 CSS 键未绑定注入组摘要（旧 CSS 或手写）→ 红。"""
    dist, shell, repo = _build_tree(tmp_path, inject_bad=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "inject_key_binding" in r.stdout


def test_gate_fails_on_stale_manifest_commit(tmp_path):
    """产物 build_commit 不在源码历史内（产物旧于源码）→ 红。"""
    dist, shell, repo = _build_tree(tmp_path, stale_commit=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "manifest_commit" in r.stdout


def test_gate_fails_on_missing_manifest(tmp_path):
    dist, shell, repo = _build_tree(tmp_path, drop_manifest=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "bundle-manifest.json" in r.stdout


def test_gate_fails_on_bak_residue(tmp_path):
    dist, shell, repo = _build_tree(tmp_path, bak=True)
    r = _run(dist, shell, repo)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "no_bak_residue" in r.stdout
    assert ".bak-" in r.stdout


def test_gate_exit2_on_missing_dist_root(tmp_path):
    dist, shell, repo = _build_tree(tmp_path)
    r = _run(tmp_path / "nope", shell, repo)
    assert r.returncode == 2, r.stdout + r.stderr
