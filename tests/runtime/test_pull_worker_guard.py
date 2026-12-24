import os
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

_PULL_WORKER = os.path.join(ROOT, "src", "domains", "runtime", "engine", "pull_worker.py")
_CLOUD_WORKER = os.path.join(ROOT, "src", "domains", "runtime", "engine", "cloud_worker.py")
_AGENT = os.path.join(ROOT, "src", "domains", "runtime", "engine", "agent.py")
_INSTALL_WORKER_SH = os.path.join(ROOT, "scripts", "install-worker.sh")
_INSTALL_PULL_SH = os.path.join(ROOT, "scripts", "install-pull.sh")

_FORBIDDEN_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+|import\s+)[^\n]*\b(?:cloud_worker|agent)\b", re.MULTILINE)



_WHOAMI_BLOCK_START = '_whoami_json=""'
_WHOAMI_BLOCK_END = 'CRED_TYPE="$(printf'


def _split_whoami_block(src: str) -> "tuple[str, str, str]":
    i = src.index(_WHOAMI_BLOCK_START)
    j = src.index(_WHOAMI_BLOCK_END, i)
    return src[:i], src[i:j], src[j:]

def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def test_pull_worker_does_not_import_cloud_worker_or_agent():
    src = _read(_PULL_WORKER)
    hits = _FORBIDDEN_IMPORT_RE.findall(src)
    assert hits == [], f"pull_worker.py must not import cloud_worker/agent internals: {hits}"
    imports = re.findall(r"^\s*(?:from\s+|import\s+)([^\n]+)", src, re.MULTILINE)
    engine_imports = [i for i in imports if "engine" in i]
    assert all("client" in i or "pull_worker" in i or "worker_retire" in i
               for i in engine_imports), engine_imports


def test_pull_worker_imports_runtime_client():
    src = _read(_PULL_WORKER)
    assert "from src.domains.runtime.engine.client import RuntimeClient" in src


def test_forbidden_files_no_pull_line_coupling():
    forbidden = ("pull_worker", "install-pull", "grape_t_install_hosts",
                 "grape_t_install_records", "/api/install/")
    for path in (_CLOUD_WORKER, _AGENT):
        src = _read(path)
        hits = [token for token in forbidden if token in src]
        assert hits == [], (
            f"{os.path.relpath(path, ROOT)} must stay out of the install-pool "
            f"line (no pull_worker / install-pull / install tables / "
            f"/api/install/ endpoints): {hits}")

    _before, block, _after = _split_whoami_block(_read(_INSTALL_WORKER_SH))
    for branch in ('429)', "401|403)", '\"\"|000)'):
        assert branch in block, (
            f"whoami diagnostic block must keep the '{branch}' branch "
            f"(401 revoked / 429 rate-limited / unreachable differ in fix)")
    assert "http_code" in block or "_whoami_code" in block, (
        "whoami block must capture the HTTP status separately from the body")


def test_install_worker_script_ascii_only():
    assert os.path.isfile(_INSTALL_PULL_SH)
    with open(_INSTALL_PULL_SH, "rb") as f:
        raw = f.read()
    non_ascii = [b for b in raw if b > 0x7F]
    assert non_ascii == [], (
        f"install-pull.sh must be ASCII-only (locale/pip safety); "
        f"{len(non_ascii)} non-ASCII bytes found")


def test_pull_worker_line_budget():
    src = _read(_PULL_WORKER)
    lines = [ln for ln in src.splitlines() if ln.strip()]
    assert len(lines) <= 335, f"pull_worker.py grew past the thin budget: {len(lines)} lines"
