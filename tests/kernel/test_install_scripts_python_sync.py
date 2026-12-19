"""[安装脚本 python 发现语义同步 12-07] install-worker.sh 与 install-pull.sh 各有一份
「找 Python>=3.10」的硬拷贝——两份脚本都是单文件 HTTP 下发（/api/runtime/install 与
/api/runtime/install-pull），机器上 curl|bash，没有仓库目录可 source，所以暂时无法单一源。

代价已经发生过一次：bundled-first（#515，2026-11-20）只修了 install-worker.sh，
12-05 新写的 install-pull.sh 只 `command -v python3`，于是「系统 python3 = 3.9.9」的
安装机直接死在 "Python>=3.10 not found"，包内 python-aarch64/ 白带。

源级守卫（与本目录 test_worker_deps_lists_sync.py 同款思路）：比对两份脚本的
① 系统解释器候选顺序 ② >=3.10 门禁 ③ 包内解释器候选目录，任一侧改了没同步即红。
守卫只认「语义一致」，不认变量名/函数名（两份脚本命名本就不同）。
"""
import os
import re

import pytest

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPTS = {
    "install-worker.sh": os.path.join(_ROOT, "scripts", "install-worker.sh"),
    "install-pull.sh": os.path.join(_ROOT, "scripts", "install-pull.sh"),
}

_SYSTEM_CANDIDATE_RE = re.compile(
    r'for\s+\w+\s+in\s+([\w. ]+?)\s*;\s*do', re.M)
_BUNDLED_CANDIDATE_RE = re.compile(r'"\$INSTALL_DIR/python[^"]*"')
_GATE = "sys.version_info >= (3,10)"


def _read(name: str) -> str:
    with open(_SCRIPTS[name], encoding="utf-8") as f:
        return f.read()


def _system_candidates(src: str, name: str) -> list:
    out = []
    for m in _SYSTEM_CANDIDATE_RE.finditer(src):
        cands = [t for t in m.group(1).split() if re.fullmatch(r"python3(?:\.\d+)?", t)]
        if not cands:
            continue
        # 候选顺序按版本降序（3.12 先试），系统 python3 兜底排在最后
        assert cands[-1] == "python3", (
            f"{name}: system python candidates must end with bare python3 "
            f"(got {cands}) -- the generic fallback is what old hosts rely on")
        versions = [tuple(int(x) for x in c.split(".")[1:]) if "." in c else None
                    for c in cands]
        ranks = [v for v in versions if v]
        assert ranks == sorted(ranks, reverse=True), (
            f"{name}: system python candidates must be tried newest-first (got {cands})")
        out.append(cands)
    return out


def _bundled_candidates(src: str, name: str) -> list:
    cands = _BUNDLED_CANDIDATE_RE.findall(src)
    assert cands, (
        f"{name}: no bundled interpreter candidate ($INSTALL_DIR/python-$TARGET_ARCH/"
        f"bin/python3, then python/) -- the package ships python-<arch>/ and the "
        f"bootstrap must prefer it (bundled-first: bundled wheels are built for the "
        f"bundled interpreter, cp312)")
    return cands


@pytest.mark.parametrize("name", sorted(_SCRIPTS))
def test_script_declares_bundled_first(name):
    """两份脚本都必须先试包内解释器，再回落系统 Python（bundled-first-#515）。"""
    src = _read(name)
    assert _bundled_candidates(src, name), f"{name}: bundled python block missing"
    # 门禁：至少一处 >=3.10 判定（系统侧 / 包内 --version 之外的版本校验）
    assert _GATE in src, (
        f"{name}: missing the '{_GATE}' gate -- a python3 < 3.10 would be accepted")


def test_python_discovery_semantics_match():
    """两侧的发现语义（系统候选顺序 + 包内候选目录）必须一致。"""
    worker, pull = _read("install-worker.sh"), _read("install-pull.sh")

    w_sys = _system_candidates(worker, "install-worker.sh")
    p_sys = _system_candidates(pull, "install-pull.sh")
    assert w_sys, "install-worker.sh: system python candidate loop not found"
    assert p_sys, (
        "install-pull.sh: system python candidate loop not found -- if the pull "
        "bootstrap stopped probing python3.12/3.11/3.10 explicitly, it will accept "
        "any >=3.10 silently; keep the same ordered probe as install-worker.sh")
    assert w_sys[0] == p_sys[0], (
        f"system python candidate order drifted: install-worker.sh={w_sys[0]} "
        f"vs install-pull.sh={p_sys[0]}")

    w_bundled = _bundled_candidates(worker, "install-worker.sh")
    p_bundled = _bundled_candidates(pull, "install-pull.sh")
    assert w_bundled == p_bundled, (
        f"bundled interpreter candidate paths drifted: install-worker.sh={w_bundled} "
        f"vs install-pull.sh={p_bundled} (both must read python-$TARGET_ARCH/bin/"
        f"python3 first, python/bin/python3 as the old-package fallback)")


def test_worker_pick_python_returns_single_executable_path():
    """pick_python 的返回值必须能直接当可执行文件名用（Issue #7595）。

    Windows ``py`` launcher 需要 ``-3`` 参数，把 ``"py -3"`` 整串回传给
    ``"$PY" -m venv`` 会因文件名不存在而失败；解析成真实解释器路径才是可用值。
    """
    src = _read("install-worker.sh")
    assert 'echo "py -3"' not in src
    assert "py -3 -c 'import sys; print(sys.executable)'" in src


def test_no_script_probes_only_generic_python3():
    """回归本案：只 `command -v python3` 的写法在 HCE 2.0（3.9.9）上必死。"""
    for name in _SCRIPTS:
        src = _read(name)
        assert re.search(r"\bpython3\.12\b", src), (
            f"{name}: no explicit python3.12 probe -- a host whose only python3 is "
            f"3.9 (HCE 2.0) fails the >=3.10 gate even though the package ships a "
            f"usable interpreter")