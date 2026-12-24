import os
import shutil
import hashlib


def sandbox_enabled() -> bool:
    try:
        from src.kernel.config import GRAPE_AGENT_SANDBOX
        return bool(GRAPE_AGENT_SANDBOX)
    except Exception:
        return False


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
    if not force and not sandbox_enabled():
        return None
    bwrap = _bwrap_bin()
    if not bwrap:
        return None
    if not cwd or not os.path.isdir(cwd):
        return None

    from src.kernel.config import (
        BWRAP_RO_SYSTEM, BWRAP_RO_ENGINE_COMMON, BWRAP_RO_ENGINE, BWRAP_RW_ENGINE,
    )

    # --unshare-all 含 --unshare-pid：新建 PID namespace 后 --proc /proc 挂载
    # 归该 namespace 的 procfs，getpid() 与 /proc/self 编号同源（Issue #7695）。
    opts = [bwrap, "--die-with-parent", "--unshare-all", "--share-net"]

    _sys_ro = {os.path.expanduser(x) for x in BWRAP_RO_SYSTEM if x and os.path.isdir(x)}
    for p in BWRAP_RO_SYSTEM:
        if p and os.path.isdir(p):
            opts += ["--ro-bind", p, p]

    _ro = [os.path.expanduser(x) for x in BWRAP_RO_ENGINE_COMMON]
    # 调用方补充的只读路径（探针需要解释器自身前缀时传入）避开系统挂载重复项。
    _ro += [p for p in (os.path.expanduser(x) for x in (extra_ro_paths or ()))
            if p and p not in _sys_ro]
    _ro += [os.path.expanduser(x) for x in BWRAP_RO_ENGINE.get(backend_name, ())]
    _seen = set()
    for p in _ro:
        if p and os.path.isdir(p) and p not in _seen:
            _seen.add(p)
            opts += ["--ro-bind", p, p]

    # 引擎缓存（rw）
    for x in BWRAP_RW_ENGINE.get(backend_name, ()):
        p = os.path.expanduser(x)
        if p and os.path.isdir(p):
            opts += ["--bind", p, p]

    # /tmp 隔离（tmpfs）；需要宿主机会话续传的引擎单独 rw-bind 其 overlay
    # issue #238: hermes overlay 已从 /tmp 迁移到 ~/.cache/hermes-acp-homes
    # [B5] 挂载分派来自 descriptor sandbox.overlay_root（仅 hermes）；
    # cwd-hash 动态子目录算法（md5[:12] + makedirs + 精确子目录 bind）是引擎
    # quirk，留此处不描述化。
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

    # hermes 需要写临时 overlay？ACP 只写 ~/.cache/hermes-acp-homes/{hash}（已 bind）。
    # 其余引擎的 /tmp 临时文件落沙箱 tmpfs，任务结束丢弃（更干净）。

    opts.append("--")
    return opts