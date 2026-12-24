"""[安装脚本 python 发现语义同步 12-07] install-worker.sh 与 install-pull.sh 各有一份
「找受支持 Python」的硬拷贝——两份脚本都是单文件 HTTP 下发（/api/runtime/install 与
/api/runtime/install-pull），机器上 curl|bash，没有仓库目录可 source，所以暂时无法单一源。

代价已经发生过一次：bundled-first（#515，2026-11-20）只修了 install-worker.sh，
12-05 新写的 install-pull.sh 只 `command -v python3`，于是「系统 python3 = 3.9.9」的
安装机直接死在 "Python>=3.10 not found"，包内 python-aarch64/ 白带。

源级守卫（与本目录 test_worker_deps_lists_sync.py 同款思路）：比对两份脚本的
① 系统解释器候选顺序 ② 解释器下限门禁 ③ 包内解释器候选目录，任一侧改了没同步即红。
守卫只认「语义一致」，不认变量名/函数名（两份脚本命名本就不同）。

门禁字面量的权威值 = `src.kernel.cli_version.MIN_PYTHON`：安装脚本是单文件下发、无法
import 常量，只能由 `scripts/check_runtime_baseline.py` 与常量双向对齐。本守卫因此**读常量**
而非自带副本——抬基线时若守卫存一份旧值，守卫自己就成了下一个漂移源。同一脚本里残留任何
不同于基线的门禁同样判红：多档门禁会让低版本从别的判定处漏过。
"""
import os
import re
import subprocess

import pytest

from src.kernel.cli_version import MIN_PYTHON, format_version

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPTS = {
    "install-worker.sh": os.path.join(_ROOT, "scripts", "install-worker.sh"),
    "install-pull.sh": os.path.join(_ROOT, "scripts", "install-pull.sh"),
}

_SYSTEM_CANDIDATE_RE = re.compile(
    r'for\s+\w+\s+in\s+([\w. ]+?)\s*;\s*do', re.M)
_BUNDLED_CANDIDATE_RE = re.compile(r'"\$INSTALL_DIR/python[^"]*"')
_FLOOR_RE = re.compile(r"sys\.version_info >= \((\d+),(\d+)\)")
_GATE = f"sys.version_info >= ({MIN_PYTHON[0]},{MIN_PYTHON[1]})"


def _read(name: str) -> str:
    with open(_SCRIPTS[name], encoding="utf-8") as f:
        return f.read()


def _declared_floors(src: str) -> set:
    return {tuple(int(x) for x in m) for m in _FLOOR_RE.findall(src)}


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
    # 门禁：至少一处基线下限判定（系统侧 / 包内 --version 之外的版本校验）
    assert _GATE in src, (
        f"{name}: missing the '{_GATE}' gate -- a python3 below "
        f"{format_version(MIN_PYTHON)} would be accepted")


@pytest.mark.parametrize("name", sorted(_SCRIPTS))
def test_script_has_no_floor_other_than_baseline(name):
    """同一脚本的所有下限判定必须都等于 `MIN_PYTHON`（不许残留旧档位）。"""
    floors = _declared_floors(_read(name))
    assert floors, f"{name}: 未找到解释器下限判定 `{_GATE}`"
    stale = sorted(floors - {tuple(MIN_PYTHON)})
    assert not stale, (
        f"{name}: 解释器下限 {stale} 与基线 {format_version(MIN_PYTHON)} 不一致 —— "
        f"同一脚本多档门禁时，低于基线的解释器会从别的判定处漏过")


def test_python_discovery_semantics_match():
    """两侧的发现语义（系统候选顺序 + 包内候选目录）必须一致。"""
    worker, pull = _read("install-worker.sh"), _read("install-pull.sh")

    w_sys = _system_candidates(worker, "install-worker.sh")
    p_sys = _system_candidates(pull, "install-pull.sh")
    assert w_sys, "install-worker.sh: system python candidate loop not found"
    assert p_sys, (
        "install-pull.sh: system python candidate loop not found -- if the pull "
        "bootstrap stopped probing the versioned candidates explicitly, it will "
        "accept whatever bare python3 resolves to; keep the same ordered probe as "
        "install-worker.sh")
    assert w_sys[0] == p_sys[0], (
        f"system python candidate order drifted: install-worker.sh={w_sys[0]} "
        f"vs install-pull.sh={p_sys[0]}")

    w_bundled = _bundled_candidates(worker, "install-worker.sh")
    p_bundled = _bundled_candidates(pull, "install-pull.sh")
    assert w_bundled == p_bundled, (
        f"bundled interpreter candidate paths drifted: install-worker.sh={w_bundled} "
        f"vs install-pull.sh={p_bundled} (both must read python-$TARGET_ARCH/bin/"
        f"python3 first, python/bin/python3 as the old-package fallback)")


def _extract_function(text: str, name: str) -> str:
    """按大括号配对取出 shell 函数体（安装脚本整体不可 source，只跑单函数）。"""
    m = re.search(rf"^{re.escape(name)}\(\) \{{", text, re.M)
    assert m, f"missing shell function {name}"
    i, depth = m.end() - 1, 0
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[m.start():i + 1]
        i += 1
    raise AssertionError(f"unclosed shell function {name}")


def test_worker_pick_python_returns_single_executable_path(tmp_path):
    """pick_python 的返回值必须能直接当可执行文件名用（Issue #7595）。

    Windows ``py`` launcher 需要 ``-3`` 参数，把 ``"py -3"`` 整串回传给
    ``"$PY" -m venv`` 会因文件名不存在而失败；解析成真实解释器路径才是可用值。
    MSYS 下 ``py -3`` 输出带 CRLF，尾部 CR 让路径指向不存在的文件，版本门禁静默
    失败并回落到「无系统 Python」——装的是 3.12 却报找不到解释器。
    """
    src = _read("install-worker.sh")
    assert 'echo "py -3"' not in src

    bindir = tmp_path / "bin"
    bindir.mkdir()
    interp_dir = tmp_path / "Program Files" / "Python312"
    interp_dir.mkdir(parents=True)
    interp = interp_dir / "python.exe"
    interp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    interp.chmod(0o755)
    launcher = bindir / "py"
    launcher.write_text(
        f'#!/bin/sh\nif [ "$1" = "-3" ]; then printf \'%s\\r\\n\' \'{interp}\'; fi\n',
        encoding="utf-8")
    launcher.chmod(0o755)

    script = _extract_function(src, "pick_python") + """
PY="$(pick_python || true)"
printf '%s' "$PY"
"""
    r = subprocess.run(["/bin/bash", "-c", script], text=True,
                       capture_output=True,
                       env={"PATH": str(bindir), "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert r.stdout == str(interp), (r.stdout, r.stderr)
    assert "\r" not in r.stdout


def test_no_script_probes_only_generic_python3():
    """回归本案：只 `command -v python3` 的写法在 HCE 2.0（3.9.9）上必死。"""
    for name in _SCRIPTS:
        src = _read(name)
        assert re.search(r"\bpython3\.12\b", src), (
            f"{name}: no explicit python3.12 probe -- a host whose only python3 is "
            f"3.9 (HCE 2.0) then falls through to the bare python3 candidate, which "
            f"the baseline gate rejects even though the package ships a usable "
            f"interpreter")