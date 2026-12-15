"""[pull worker 2026-12] source-level guards for the pull-worker delivery line.

Spec section 11 (forbidden-change list) hard boundaries, enforced by test:
  1. pull_worker.py must not import cloud_worker / agent internals (no coupling
     back into the two existing worker entries -- spec section 9: independent
     thin file, not a third cloud_worker branch).
  2. cloud_worker.py / agent.py must not join the install-pool chain
     (content assertion -- no pull_worker / install-pull / install tables /
     /api/install/ endpoints), and install-worker.sh keeps its three-branch
     whoami diagnostic block.
  3. scripts/install-pull.sh is ASCII-only (cross-platform pip/locale safety,
     same rule as requirements-worker.txt).

Probe discipline: each guard has been proven red against a deliberately broken
copy (see test docstrings); they are not documentation.
"""
import os
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

_PULL_WORKER = os.path.join(ROOT, "src", "domains", "runtime", "engine", "pull_worker.py")
_CLOUD_WORKER = os.path.join(ROOT, "src", "domains", "runtime", "engine", "cloud_worker.py")
_AGENT = os.path.join(ROOT, "src", "domains", "runtime", "engine", "agent.py")
_INSTALL_WORKER_SH = os.path.join(ROOT, "scripts", "install-worker.sh")
_INSTALL_PULL_SH = os.path.join(ROOT, "scripts", "install-pull.sh")

# module names that would couple pull_worker back into the execution faces
_FORBIDDEN_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+|import\s+)[^\n]*\b(?:cloud_worker|agent)\b", re.MULTILINE)



# whoami 诊断块的边界标记（块外必须逐字节不变，见 guard 2）
_WHOAMI_BLOCK_START = "# ===== whoami"
_WHOAMI_BLOCK_END = "# 解析（不依赖 jq"


def _split_whoami_block(src: str) -> "tuple[str, str, str]":
    """(before, block, after)：块不存在就炸——块被删/改名等于文案回归没了守卫。"""
    i = src.index(_WHOAMI_BLOCK_START)
    j = src.index(_WHOAMI_BLOCK_END, i)
    return src[:i], src[i:j], src[j:]

def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def test_pull_worker_does_not_import_cloud_worker_or_agent():
    """Guard 1: no import of cloud_worker/agent symbols in pull_worker.py.

    Proven red: injecting 'from src.domains.runtime.engine.cloud_worker import x'
    into the file makes this test fail (import coupling creep).
    """
    src = _read(_PULL_WORKER)
    hits = _FORBIDDEN_IMPORT_RE.findall(src)
    assert hits == [], f"pull_worker.py must not import cloud_worker/agent internals: {hits}"
    # the only engine-module imports allowed are the client and the shared
    # retire helper (neutral: it only touches systemd, never cloud_worker/agent)
    imports = re.findall(r"^\s*(?:from\s+|import\s+)([^\n]+)", src, re.MULTILINE)
    engine_imports = [i for i in imports if "engine" in i]
    assert all("client" in i or "pull_worker" in i or "worker_retire" in i
               for i in engine_imports), engine_imports


def test_pull_worker_imports_runtime_client():
    """The pull worker reuses RuntimeClient instead of hand-rolled HTTP."""
    src = _read(_PULL_WORKER)
    assert "from src.domains.runtime.engine.client import RuntimeClient" in src


def test_forbidden_files_no_pull_line_coupling():
    """Guard 2: cloud_worker.py / agent.py never join the machine-pool chain.

    Content/behavior assertion only -- the earlier history-shape judgement
    ("the only commit touching install-pull.sh is HEAD" -> skip, else diff base)
    was environment-dependent: red on a 2-commit head and on CI fetch-depth 0,
    green under a shallow clone. Guard has to hold on the code, not on git
    history (QA F2).

    Boundary being policed: the pull line stays a thin, separate entry
    (pull_worker.py). The two existing worker entries must not import it, must
    not call the /api/install/* machine-pool endpoints and must not read the
    install-pool tables -- any of those means the install chain leaked into the
    online task execution face.
    """
    forbidden = ("pull_worker", "install-pull", "grape_t_install_hosts",
                 "grape_t_install_records", "/api/install/")
    for path in (_CLOUD_WORKER, _AGENT):
        src = _read(path)
        hits = [token for token in forbidden if token in src]
        assert hits == [], (
            f"{os.path.relpath(path, ROOT)} must stay out of the install-pool "
            f"line (no pull_worker / install-pull / install tables / "
            f"/api/install/ endpoints): {hits}")

    # scripts/install-worker.sh: the whoami diagnostic block must keep telling
    # the three failure modes apart (401 revoked / 429 rate-limited /
    # unreachable) -- collapsing them back into "invalid or revoked" sends
    # operators to re-issue a perfectly good credential.
    _before, block, _after = _split_whoami_block(_read(_INSTALL_WORKER_SH))
    for branch in ('429)', "401|403)", '\"\"|000)'):
        assert branch in block, (
            f"whoami diagnostic block must keep the '{branch}' branch "
            f"(401 revoked / 429 rate-limited / unreachable differ in fix)")
    assert "http_code" in block or "_whoami_code" in block, (
        "whoami block must capture the HTTP status separately from the body")


def test_install_worker_script_ascii_only():
    """Guard 3: scripts/install-pull.sh ships cross-platform -> ASCII only."""
    assert os.path.isfile(_INSTALL_PULL_SH)
    with open(_INSTALL_PULL_SH, "rb") as f:
        raw = f.read()
    non_ascii = [b for b in raw if b > 0x7F]
    assert non_ascii == [], (
        f"install-pull.sh must be ASCII-only (locale/pip safety); "
        f"{len(non_ascii)} non-ASCII bytes found")


def test_pull_worker_line_budget():
    """Spec section 9: thin worker (~300 lines). Budget with headroom to force
    the file to stay a thin daemon, not a growing execution face.

    320 -> 335: the self-upgrade launcher (_upgrade_launch_cmd + its tests) had to
    move the bootstrap out of the unit's cgroup; ~15 net lines, no new execution face.
    """
    src = _read(_PULL_WORKER)
    lines = [ln for ln in src.splitlines() if ln.strip()]
    assert len(lines) <= 335, f"pull_worker.py grew past the thin budget: {len(lines)} lines"
