import os
import re
import subprocess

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
    src = _read(name)
    assert _bundled_candidates(src, name), f"{name}: bundled python block missing"
    assert _GATE in src, (
        f"{name}: missing the '{_GATE}' gate -- a python3 < 3.10 would be accepted")


def test_python_discovery_semantics_match():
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


def _extract_function(text: str, name: str) -> str:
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
    for name in _SCRIPTS:
        src = _read(name)
        assert re.search(r"\bpython3\.12\b", src), (
            f"{name}: no explicit python3.12 probe -- a host whose only python3 is "
            f"3.9 (HCE 2.0) fails the >=3.10 gate even though the package ships a "
            f"usable interpreter")
