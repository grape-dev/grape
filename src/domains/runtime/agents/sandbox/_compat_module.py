import os
import shutil
import hashlib


def sandbox_enabled(engine_type: str = "") -> bool:
    """Single sandbox criterion shared with session_tmpdir/ConfigSync (#5380).

    Delegates to ``config_sync.sandbox_enabled_for``: env override wins,
    otherwise ConfigSync ``agent_sandbox`` with the per-engine override
    (default off). Lookup failures fail closed to sandbox enabled.
    """
    try:
        from src.domains.runtime.agents.sandbox.config_sync import (
            sandbox_enabled_for)
        return bool(sandbox_enabled_for(engine_type))
    except Exception:
        return True


def _bwrap_bin() -> str:
    return shutil.which("bwrap") or ""


def _engine_overlay_root(backend_name: str) -> str:
    from src.domains.runtime.engine.descriptor import get_registry
    d = get_registry().get(backend_name)
    return (d.get("sandbox", {}).get("overlay_root") or "") if d else ""


def build_bwrap_cmd(cwd: str, backend_name: str = "", *,
                    force: bool = False, extra_ro_paths=()) -> list[str] | None:
    from src.domains.runtime.engine.os_adapter import is_windows
    if is_windows():
        return None
    if not force and not sandbox_enabled(backend_name):
        return None
    bwrap = _bwrap_bin()
    if not bwrap:
        return None
    if not cwd or not os.path.isdir(cwd):
        return None

    from src.kernel.config import (
        BWRAP_RO_SYSTEM, BWRAP_RO_ENGINE_COMMON, BWRAP_RO_ENGINE, BWRAP_RW_ENGINE,
    )

    opts = [bwrap, "--die-with-parent", "--unshare-all", "--share-net"]

    _sys_ro = {os.path.expanduser(x) for x in BWRAP_RO_SYSTEM if x and os.path.isdir(x)}
    for p in BWRAP_RO_SYSTEM:
        if p and os.path.isdir(p):
            opts += ["--ro-bind", p, p]

    _ro = [os.path.expanduser(x) for x in BWRAP_RO_ENGINE_COMMON]
    _ro += [p for p in (os.path.expanduser(x) for x in (extra_ro_paths or ()))
            if p and p not in _sys_ro]
    _ro += [os.path.expanduser(x) for x in BWRAP_RO_ENGINE.get(backend_name, ())]
    _seen = set()
    for p in _ro:
        if p and os.path.isdir(p) and p not in _seen:
            _seen.add(p)
            opts += ["--ro-bind", p, p]

    for x in BWRAP_RW_ENGINE.get(backend_name, ()):
        p = os.path.expanduser(x)
        if p and os.path.isdir(p):
            opts += ["--bind", p, p]

    opts += ["--tmpfs", "/tmp"]
    _overlay_root = _engine_overlay_root(backend_name)
    if _overlay_root:
        _h = hashlib.md5((cwd or ".").encode()).hexdigest()[:12]
        _overlay = os.path.join(os.path.expanduser(_overlay_root), _h)
        os.makedirs(_overlay, exist_ok=True)
        opts += ["--bind", _overlay, _overlay]

    opts += ["--proc", "/proc", "--dev", "/dev"]

    _issues_idx = cwd.find("/issues/")
    if _issues_idx > 0:
        _codebase = os.path.join(cwd[:_issues_idx], "codebase")
        if os.path.isdir(_codebase):
            opts += ["--bind", _codebase, _codebase]

    opts += ["--bind", cwd, cwd]
    opts += ["--chdir", cwd]


    opts.append("--")
    return opts