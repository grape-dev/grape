"""技能物化落盘目标裁决（Issue #7035）。

物化产物落到 git 工作树内的**会被跟踪**路径时，工作区随即变脏并阻断
`rebase`/`commit` 等要求干净树的门禁。本模块把「解析出目标目录」与「允许落盘」拆开：

- 目标在工作树外 → 原样返回（工作树不受影响）；
- 目标在工作树内、且 git 判定其被忽略且无已跟踪文件 → 原样返回（落盘不脏树）；
- 目标在工作树内、会被跟踪（含已跟踪文件） → 改道到工作树内的运行时旁路目录
  `.grape/runtime-skills`，并把该目录登记进 worktree 的 `.git/info/exclude`。

调用方（物化器 sink 与直连物化入口）必须以本函数的返回值为准落盘并替换
`{{SKILL_DIR}}`，否则占位符会指向未写入的目录。

git 查询通过 `probe(worktree, args)` 注入：本机进程用本地 git，云沙箱用沙箱内
`run_cmd`，因此四种执行入口共用同一份裁决逻辑。`register` 缺省用平台既有的
`info/exclude` 登记实现（`repogit._exclude_in_git`）；远端通道没有等价登记能力时
传 None，此时依赖仓库自身 `.gitignore` 覆盖旁路目录，`verify_materialized_dir`
自检会把漏网情况记为 WARNING。

只读 git 探测超时复用 `repogit._ORIGIN_PROBE_TIMEOUT`（同源常量，见
`_probe_timeout`），本机与沙箱两条通道取同一值；超时即放弃裁决并显式记录。
"""
from __future__ import annotations

import os
import shlex

#: 改道后的运行时技能目录（相对工作树根）。位于 `.grape/` 下，随仓库 `.gitignore`
#: 的运行时目录口径一并被忽略，仍会被显式登记进 `info/exclude` 兜底。
RUNTIME_SKILLS_REL = ".grape/runtime-skills"
#: `register` 缺省占位：区分「用本机登记实现」与「该通道无登记能力（None）」。
_DEFAULT_REGISTER = object()
#: `probe` 缺省占位：区分「用本机探测」与「该通道无探测能力（None）」。
_DEFAULT_PROBE = object()


def _probe_timeout() -> int:
    """只读 git 探测超时（秒）——复用 repogit 既有同源常量。

    取值 `repogit._ORIGIN_PROBE_TIMEOUT`（15s）：本裁决的 git 调用全是只读查询
    （rev-parse/ls-files/check-ignore），与 `repogit.git_origin_identity` 的
    origin 只读探测属同一类调用，复用其超时口径而不另立第三个值。
    """
    from src.domains.runtime.engine.repogit import _ORIGIN_PROBE_TIMEOUT
    return _ORIGIN_PROBE_TIMEOUT


def resolve_skill_dir(target: str, *, repo_dir: str = "", log_tag: str = "",
                      probe=_DEFAULT_PROBE, register=_DEFAULT_REGISTER) -> str:
    """裁决技能物化的最终落盘目录（异常一律降级为原目标）。

    ``probe`` 缺省用本机 git 探测；传 None 表示该通道不可探测（无探测能力），
    此时不做裁决并显式记录，原样返回目标。
    ``register`` 缺省用本机 `info/exclude` 登记；传 None 表示该通道没有等价能力
    （如远端沙箱），改由仓库 `.gitignore` 与自检兜底。
    """
    if not target:
        return target
    if register is _DEFAULT_REGISTER:
        register = local_exclude_register
    if probe is _DEFAULT_PROBE:
        probe = _local_probe
    if probe is None:
        _warn(log_tag, f"skill dir guard skipped (no probe channel) target={target}")
        return target
    try:
        return _resolve(target, repo_dir=repo_dir, log_tag=log_tag,
                        probe=probe, register=register)
    except Exception as e:  # noqa: BLE001 - 裁决失败不得阻断物化
        _warn(log_tag, f"skill dir guard degraded target={target}: {e}")
        return target


def _resolve(target, *, repo_dir, log_tag, probe, register) -> str:
    _norm = os.path.normpath(target).replace(os.sep, "/")
    if _norm.endswith("/" + RUNTIME_SKILLS_REL):
        return target  # 已是旁路目录（sink 先裁后由物化器再裁时幂等）
    worktree = _worktree_root(target, repo_dir, probe)
    if not worktree or not _is_inside(target, worktree):
        return target
    rel = os.path.relpath(os.path.normpath(target), worktree).replace(os.sep, "/")
    _tracked_ok, _tracked_out = _git_out(worktree, ["ls-files", "-z", "--", rel], probe)
    if not _tracked_ok:
        raise RuntimeError(f"git ls-files failed for {rel}")
    tracked = bool(_tracked_out.strip("\0 \n"))
    _ignore_code = _git_code(worktree, ["check-ignore", "-q", "--", rel], probe)
    if _ignore_code not in (0, 1):
        raise RuntimeError(f"git check-ignore failed (code={_ignore_code}) for {rel}")
    ignored = _ignore_code == 0
    if ignored and not tracked:
        return target
    bypass = os.path.join(worktree, RUNTIME_SKILLS_REL)
    if register is not None:
        _ok = None
        try:
            _ok = register(worktree, f"{RUNTIME_SKILLS_REL}/")
        except Exception as e:  # noqa: BLE001 - 登记失败仍改道，交由自检避让
            _ok = False
            _warn(log_tag, f"skill dir exclude registration error "
                           f"worktree={worktree} pattern={RUNTIME_SKILLS_REL}/: {e}")
        if _ok is False:
            _warn(log_tag, f"skill dir exclude registration failed "
                           f"worktree={worktree} pattern={RUNTIME_SKILLS_REL}/")
    _warn(log_tag,
          f"skill dir bypassed target={target} reason="
          f"{'tracked' if tracked else 'would-be-tracked'} fallback={bypass}")
    return bypass


def verify_materialized_dir(target: str, *, repo_dir: str = "", log_tag: str = "",
                            probe=_DEFAULT_PROBE, written=None) -> dict:
    """物化后自检：`git status --porcelain` 不允许因物化产物新增改动。

    非空时只清理 `written`（本次写入清单，相对 target 的路径）里的未跟踪产物——
    不在清单内的一律不删（那是用户/他人内容，记入 dirty）；已跟踪文件的改动**不**
    清理（那是用户/任务内容，交由上层裁决），并记 WARNING。返回
    `{"checked", "clean", "dirty", "cleaned", "skipped"}` 供调用方记录；自检未执行
    或失败时按「未检查」返回（`checked=False, clean=False` 且 `skipped` 标明原因），
    不得误报干净，也不阻断任务。

    `probe` 缺省用本机探测；传 None 时显式记「自检跳过（远端不可见）」并返回。
    远端 probe（`sandbox_probe`）不执行本地删除——清理只针对本机可见产物。
    """
    out = {"checked": False, "clean": False, "dirty": [], "cleaned": [], "skipped": ""}
    if not target:
        out["skipped"] = "no_target"
        return out
    try:
        if probe is _DEFAULT_PROBE:
            probe = _local_probe
        if probe is None:
            out["skipped"] = "remote_not_visible"
            _warn(log_tag, f"skill dir self-check skipped (remote not visible) target={target}")
            return out
        remote = bool(getattr(probe, "remote", False))
        worktree = _worktree_root(target, repo_dir, probe)
        if not worktree or not _is_inside(target, worktree):
            out["skipped"] = "not_in_worktree"
            return out
        rel = os.path.relpath(os.path.normpath(target), worktree).replace(os.sep, "/")
        if rel in ("", "."):
            out["skipped"] = "worktree_root"
            _warn(log_tag, f"skill dir self-check refused: target is worktree root target={target}")
            return out
        _status_ok, status = _git_out(worktree, ["status", "--porcelain", "-z",
                                                 "--untracked-files=all", "--", rel], probe)
        if not _status_ok:
            out["clean"] = False
            out["skipped"] = "status_failed"
            _warn(log_tag, f"skill dir self-check skipped (git status failed) target={target}")
            return out
        entries = _parse_porcelain_z(status)
        out["checked"] = True
        if not entries:
            out["clean"] = True
            return out
        out["clean"] = False
        allowed = None
        if written is not None:
            base = rel.rstrip("/")
            allowed = {f"{base}/{str(w).strip('/')}" if base else str(w).strip('/')
                       for w in written if str(w).strip("/")}
        cleanup = allowed is not None and not remote
        if rel == RUNTIME_SKILLS_REL and cleanup:
            if _git_code(worktree, ["check-ignore", "-q", "--", rel], probe) != 0:
                cleanup = False
                out["skipped"] = "exclude_not_registered"
                _warn(log_tag, f"skill dir self-check skipped cleanup "
                               f"(exclude registration missing) target={target}")
        for code, path in entries:
            _full = os.path.join(worktree, path)
            if code == "??":
                if (cleanup and path in allowed
                        and os.path.normpath(_full) != os.path.normpath(worktree)
                        and _is_inside(_full, worktree)
                        and _remove_path(_full)):
                    out["cleaned"].append(path)
                    continue
                out["dirty"].append(path)
                continue
            out["dirty"].append(path)
        _warn(log_tag, f"skill dir self-check dirty={out['dirty']} cleaned={out['cleaned']}"
                       f" skipped={out['skipped'] or '-'} target={target}")
        return out
    except Exception as e:  # noqa: BLE001 - 自检失败只记日志, 按未检查返回
        out["checked"] = False
        out["clean"] = False
        out["skipped"] = "probe_error"
        _warn(log_tag, f"skill dir self-check skipped (probe error) target={target}: {e}")
        return out


def _parse_porcelain_z(status: str) -> list:
    """解析 `git status --porcelain -z` 输出，返回 `(XY, path)` 列表。

    `-z` 下重命名/复制记录形如 `R  新路径\\0旧路径\\0`：状态码含 R/C 时旧路径
    作为紧随的下一条 token 出现，不构成独立改动，必须跳过该 token。
    """
    fields = (status or "").split("\0")
    entries = []
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC" or code[1] in "RC":
            i += 1
        entries.append((code, path))
    return entries


def _warn(log_tag: str, msg: str) -> None:
    import logging
    logging.getLogger(__name__).warning(f"{(log_tag or '') + ' ' if log_tag else ''}{msg}")


def _is_inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.normpath(os.path.abspath(path)),
                                   os.path.normpath(os.path.abspath(root))]) == \
            os.path.normpath(os.path.abspath(root))
    except ValueError:
        return False


def _worktree_root(target: str, repo_dir: str, probe) -> str:
    """目标所属 git 工作树根；两者都不是工作树时返回空串。"""
    for cand in (target, repo_dir):
        if not cand:
            continue
        ok, root = _git_out(cand, ["rev-parse", "--show-toplevel"], probe)
        if ok and root.strip():
            return os.path.normpath(root.strip())
    return ""


def _git_code(worktree: str, args, probe) -> int:
    return probe(worktree, list(args))[0]


def _git_out(worktree: str, args, probe) -> tuple:
    """执行只读 git 命令，返回 ``(ok, stdout)``。

    非零返回码不再与「输出为空」同形：调用方必须显式处理失败（自检置未检查，
    裁决路径抛错走外层降级），不得把命令失败误判成空结果。
    """
    code, out = probe(worktree, list(args))
    return code == 0, (out or "")


def _local_probe(worktree: str, args) -> tuple:
    """本机 git 探测——复用 repogit 既有 git 执行入口（无凭据参数，只读查询）。

    超时显式传入与沙箱通道同源的常量（`_ORIGIN_PROBE_TIMEOUT`）；超时即抛错，
    由调用方降级并显式记录，不静默落到 900s 缺省值。
    """
    from src.domains.runtime.engine.repogit import (
        _GIT_TIMEOUT_RETURN_CODE, _ORIGIN_PROBE_TIMEOUT, _run_git,
    )
    r = _run_git(["-C", worktree, *args], token="", timeout=_ORIGIN_PROBE_TIMEOUT)
    if r is None:
        raise RuntimeError("git unavailable")
    if r.returncode == _GIT_TIMEOUT_RETURN_CODE:
        raise TimeoutError(
            f"git probe timed out after {_ORIGIN_PROBE_TIMEOUT}s: {' '.join(map(str, args))}")
    return r.returncode, (r.stdout or "")


def local_exclude_register(worktree: str, pattern: str) -> bool:
    """登记 worktree `info/exclude`——复用 repogit 既有登记实现并回读确认。

    `repogit._exclude_in_git` 失败只记日志不返回结果，故此处回读 exclude 文件
    确认模式已落盘：登记失败显式返回 False，由调用方记 WARNING 并在自检避让
    （避免登记失败 → 自检删掉刚物化的技能树）。返回是否确认登记成功。
    """
    from src.domains.runtime.engine.repogit import _exclude_in_git, _run_git
    _exclude_in_git(worktree, pattern)
    try:
        r = _run_git(["-C", worktree, "rev-parse", "--git-path", "info/exclude"],
                     token="", timeout=_probe_timeout())
        if r is None or r.returncode != 0:
            return False
        path = (r.stdout or "").strip()
        if not path:
            return False
        if not os.path.isabs(path):
            path = os.path.join(worktree, path)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return pattern in f.read().splitlines()
    except OSError:
        return False


def _remove_path(path: str) -> bool:
    """删除未跟踪文件/空目录；目录只在自身为空时删除。"""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            for name in os.listdir(path):
                _remove_path(os.path.join(path, name))
            os.rmdir(path)
            return True
        os.remove(path)
        return True
    except OSError:
        return False


def sandbox_probe(sandbox):
    """把沙箱 `run_cmd` 适配成 probe，供云沙箱 sink 走同一裁决逻辑。"""
    def _probe(worktree: str, args) -> tuple:
        cmd = " ".join(["git", "-C", shlex.quote(worktree)] + [shlex.quote(a) for a in args])
        r = sandbox.run_cmd(cmd, timeout=_probe_timeout())
        if isinstance(r, tuple):
            return int(r[0]), str(r[1] or "")
        return int(getattr(r, "exit_code", -1)), str(getattr(r, "stdout", "") or "")
    _probe.remote = True  # 自检据此避免用本机文件操作清理远端产物
    return _probe
