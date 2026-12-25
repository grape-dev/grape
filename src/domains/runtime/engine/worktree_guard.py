"""Issue #752（M2）：worktree 冲突标记推送守卫 + 非产物功能文件指纹保真校验。
+ Issue #2041：worktree 重置前置保全（reset archive guard）。

背景（PR #352 / #778 实证）：服务端自动提交/推送流程对 worktree 执行
`git add -A → commit → push` 盲目整树提交——worktree 中未解决的 merge 冲突
文本会被原样写入分支，覆盖已合入的功能修改（"自动复测产物清理损坏功能文件"
的具体通道）。

设计（docs/issue-752/plan.md §1.2）：
- 推送守卫：commit 前扫描暂存文件，硬命中 `<<<<<<< `/`- 保真校验（AC2）：任务开始（worktree 建/复用时）保存非产物功能文件 sha256 基线，
  清理前比对指纹——modified/removed 非空 → 告警（不阻断，人工裁决）；
  推送口不做保真告警（PR #874 审查修正：正常编码必然修改功能文件，推送口告警
  全是噪声；仅保留清理口信号）；
- 基线文件存 worktree 外（`<wt_dir>.fidelity.json` 兄弟文件），避免被 agent `add -A`
  误提交；
- 产物路径白名单（dist/build/out/node_modules 等）不参与指纹——它们是可清理产物，
  非保真对象。

Issue #2041（docs/issue-2041/plan.md）：worktree 删除/重置入口曾无条件销毁
`worktree remove --force` + `rmtree`——push 被阻断后未推送 commit、未提交改动、
未跟踪文件全部静默丢失且无告知（Issue #11 任务 t_3700b87233c0 实证整体返工）。
本文件提供「前置检查 → 归档保全 → 机器可读告知」三段式守卫：
- `collect_reset_risk`：未推送提交（本地 ref 链 `@{upstream}`→基线 ref→`--not
  --remotes` 先判，命中疑似未推送时用远端分支 SHA 复核——平台 push 用
  `HEAD:refs/heads/<branch>` 不带 `-u`，`@{upstream}` 仍指向基线分支，只靠本地
  判定会把已推送的干净 worktree 误判为有未推送内容）+ 白名单外的未提交/未跟踪改动；
  HEAD 不可解析（unborn/元数据损坏）不再早退放行，仍按工作区扫描判风险；扫描本身
  失败 → scan_failed=true 且一律判风险，不区分 HEAD 是否可解析（扫描失败不能
  用来证明「无内容可丢」）；
- `archive_worktree_before_reset`：命中风险 → `git bundle create HEAD --not --remotes`
  （只打远端不可达的提交，已推送历史在父仓共享对象库里可取；无可打包提交时跳过
  bundle，dirty/untracked 由补丁与快照保全）+ `git bundle verify` +
  `git diff HEAD --binary`
  补丁（dirty 非空但 diff 失败/空输出 = tracked 改动未保全 → ok=False）+
  untracked 文件快照（跳过/拷贝失败 = 未保全 → ok=False）+ manifest/record
  （任一步失败 → ok=False，调用方拒绝重置）；scan_failed → dirty/untracked 清单
  不可枚举、归档无从保全 → 直接拒绝删除；归档树新建各级目录 0700、产物 0600；
- `inject_reset_context`：下一轮任务派发时把 record（worktree_reset/lost_commits/
  bundle_path/archived_at/reset_reason）注入 env + prompt，禁止「实现已在本地」
  的过时自述被无校验继承；注入带「仅当本轮工作区无改动才 reset」前置条件，并
  立即标记 consumed（同一记录只告知一次，避免多轮重复注入与误 reset）。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import uuid
from dataclasses import dataclass

from src.kernel.config import log

BASELINE_SUFFIX = ".fidelity.json"

# 产物路径白名单：这些前缀下的文件是可清理产物（复测清理对象），不做指纹保真
_ARTIFACT_DIR_PREFIXES = (
    "dist/", "build/", "out/", "node_modules/", "__pycache__/",
    ".skills/", ".project-info/", ".knowledge/", ".org-context/", ".tmp/",
)

_MAX_FILE_BYTES = 5 * 1024 * 1024  # 指纹/扫描单文件上限（超大文件跳过，防内存放大）

# Issue #6036：自动/快照提交必须排除的运行时与凭据路径。GIT_DIR 本身（含会话级
# `.git-session`）在 gitdir 位于工作区内时同样必须排除，否则 `git add -A` 会把
# 对象库与 token 文件写入分支历史。
_SENSITIVE_BASENAMES = (
    ".grape-workspace.json",
    ".grape-workspace-lease.json",
    ".grape-workspace-children.json",
    ".git-askpass.sh",
    ".git-askpass-wrapper.sh",
)
_SENSITIVE_PREFIXES = (
    ".git-session/",
    ".git-session-original-",
    ".grape/",
    ".grape-workspace-lease.json.",
    ".m2/",
)
#: `.grape/` 同时承载仓库分发的资产（docs/skills）；运行时清理不得误伤它们。
_GRAPE_ASSET_PREFIXES = (".grape/docs/", ".grape/skills/")
_SESSION_TOKEN_GLOB = ".grape-sess-*.tok"
#: 写入 per-worktree info/exclude 的固定模式（与 _SENSITIVE_* 判定同口径）
WORKSPACE_EXCLUDE_PATTERNS = (
    ".git-session/",
    ".git-session-original-*/",
    ".grape/*",
    "!.grape/docs/",
    "!.grape/skills/",
    _SESSION_TOKEN_GLOB,
    ".grape-workspace.json",
    ".grape-workspace-lease.json",
    ".grape-workspace-children.json",
    ".git-askpass.sh",
    ".git-askpass-wrapper.sh",
    ".m2/",
)


def is_sensitive_commit_path(rel_path: str, gitdir_rel: str = "") -> bool:
    """路径是否属于提交必须排除的运行时/凭据面（Issue #6036）。

    覆盖：会话 gitdir（`.git-session` 及迁移留存）、`.grape/` 运行时目录、
    `.grape-sess-*.tok` 会话 token、工作区 marker/lease、askpass 凭据辅助脚本；
    以及动态解析出的 GIT_DIR（当它位于工作区内时）。
    """
    rel = (rel_path or "").replace("\\", "/").removeprefix("./").lstrip("/")
    if not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    if base in _SENSITIVE_BASENAMES:
        return True
    if base.startswith(".grape-workspace-lease.json."):
        return True
    if fnmatch.fnmatchcase(base, _SESSION_TOKEN_GLOB):
        return True
    if rel.startswith(_GRAPE_ASSET_PREFIXES):
        return False
    for prefix in _SENSITIVE_PREFIXES:
        if rel == prefix.rstrip("/") or rel.startswith(prefix):
            return True
    if gitdir_rel:
        gd = gitdir_rel.replace("\\", "/").strip("/")
        if gd and gd != ".git" and (rel == gd or rel.startswith(gd + "/")):
            return True
    return False


def _workspace_gitdir_rel(wt_dir: str) -> str:
    """GIT_DIR 相对工作区的路径（不在工作区内/解析失败 → 空串）。"""
    try:
        from src.domains.runtime.engine.repogit import resolve_gitdir
        gitdir = resolve_gitdir(wt_dir)
        if not gitdir:
            return ""
        real_wt = os.path.realpath(wt_dir)
        real_gd = os.path.realpath(gitdir)
        if real_gd == real_wt or real_gd.startswith(real_wt + os.sep):
            return os.path.relpath(real_gd, real_wt).replace(os.sep, "/")
    except (OSError, ValueError, ImportError) as e:
        log.debug(f"worktree guard gitdir resolve failed {wt_dir}: {e}")
    return ""


def append_exclude_patterns(path: str, patterns) -> list:
    """幂等追加缺失的 exclude 模式，返回本次新增列表（无新增 → []）。

    三处 exclude 登记（worktree_guard / repogit 会话 gitdir / marker）共用本函数，
    避免「读-补-追加」逻辑分叉：统一处理父目录创建、末行换行与去重。
    """
    existing: set = set()
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing = set(f.read().splitlines())
    missing = [p for p in patterns if p not in existing]
    if not missing:
        return []
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    prefix = ""
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            prefix = "" if f.read(1) == b"\n" else "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(prefix + "\n".join(missing) + "\n")
    return missing


def ensure_workspace_git_excludes(wt_dir: str, token: str = "") -> dict:
    """把敏感/运行时路径写入该工作区实际使用的 `.git/info/exclude`。

    只追加缺失行、幂等；兼容 linked worktree 与 `.git-session`（用
    `git rev-parse --git-path info/exclude` 取 per-worktree 路径）。失败只告警并
    返回 ok=False（调用方仍可用 stage 阶段的显式排除兜底）。
    """
    out = {"ok": False, "path": "", "added": [], "error": ""}
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", wt_dir, "rev-parse", "--git-path", "info/exclude"],
                     token=token)
        if r is None or r.returncode != 0:
            out["error"] = "git rev-parse --git-path info/exclude failed"
            return out
        path = (r.stdout or "").strip()
        if not path:
            out["error"] = "empty info/exclude path"
            return out
        if not os.path.isabs(path):
            path = os.path.join(wt_dir, path)
        patterns = list(WORKSPACE_EXCLUDE_PATTERNS)
        gd_rel = _workspace_gitdir_rel(wt_dir)
        if gd_rel and gd_rel != ".git":
            patterns.append(gd_rel + "/")
        added = append_exclude_patterns(path, patterns)
        out.update(ok=True, path=path, added=added)
        return out
    except Exception as e:
        out["error"] = str(e)
        log.warning(f"worktree guard exclude write failed {wt_dir}: {e}")
        return out


# 凭据扫描模式（Issue #6036）：命中任一项即 fail-closed 阻断提交。
_CREDENTIAL_PATTERNS = (
    ("session_token_file", re.compile(r"\.grape-sess-[A-Za-z0-9_]+\.tok")),
    ("grape_session_token", re.compile(r"\btk_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("gitlab_pat", re.compile(r"\bglpat-[A-Za-z0-9_-]{10,}")),
    ("aws_access_key", re.compile(r"\bAKIA[A-Z0-9]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")),
    ("basic_auth", re.compile(r"Authorization:\s*Basic\s+[A-Za-z0-9+/=]{16,}")),
    ("secret_assignment", re.compile(
        r"(?i)\b(?:password|passwd|secret_key|access_key|client_secret|api_key)"
        r"\s*[:=]\s*['\"][^'\"$]{8,}['\"]")),
)

#: 同一批模式的字节形态：在原始字节流上扫描，避免文本解码把二进制/UTF-16 漏掉。
_CREDENTIAL_PATTERNS_BYTES = tuple(
    (kind, re.compile(pat.pattern.encode("ascii")))
    for kind, pat in _CREDENTIAL_PATTERNS
)
#: 分块扫描粒度与重叠：重叠覆盖跨块边界的长凭据串（Basic Auth 值等）。
_SCAN_CHUNK_BYTES = 1024 * 1024
_SCAN_OVERLAP_BYTES = 8192
#: 单 blob 完整扫描上限：超过则无法保证覆盖全量内容 → 调用方 fail-closed。
_MAX_SCAN_BYTES = 64 * 1024 * 1024


def _iter_scan_chunks(data: bytes, chunk: int = _SCAN_CHUNK_BYTES,
                      overlap: int = _SCAN_OVERLAP_BYTES):
    """按字节分块迭代 data（含重叠），保证整个 blob 都被扫描且不漏边界。"""
    if len(data) <= chunk:
        yield data
        return
    start = 0
    while True:
        end = min(start + chunk, len(data))
        yield data[start:end]
        if end >= len(data):
            return
        start = end - overlap


def _scan_blob_for_credentials(data: bytes, session_token: str = "") -> str:
    """扫描整个暂存 blob 并返回命中类型（'' 表示未命中）。

    - 按字节分块覆盖全量内容，不做 5MB 截断；超出硬上限抛 ValueError 由调用方阻断。
    - 二进制/UTF-16 单独解码不可靠：额外扫描「去除 NUL」的字节流，覆盖 UTF-16LE/BE
      下 ASCII 凭据字符被 \x00 分隔的形态；普通二进制无凭据形态则正常放行。
    """
    if len(data) > _MAX_SCAN_BYTES:
        raise ValueError(f"blob too large to scan fully: {len(data)} bytes")
    token_b = session_token.encode("utf-8") if session_token else b""
    streams = [data]
    if b"\0" in data:
        streams.append(data.replace(b"\0", b""))
    for stream in streams:
        for chunk in _iter_scan_chunks(stream):
            if token_b and token_b in chunk:
                return "session_token_value"
            for kind, pat in _CREDENTIAL_PATTERNS_BYTES:
                if pat.search(chunk):
                    return kind
    return ""


def _staged_paths_checked(wt_dir: str, token: str = "") -> tuple:
    """返回 (ok, paths)；git 读取失败 = ok False（调用方 fail-closed）。"""
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "diff", "--cached", "--name-only", "-z"],
                 token=token)
    if r is None or r.returncode != 0:
        return False, []
    return True, [p for p in (r.stdout or "").split("\0") if p]


def _indexed_paths_checked(wt_dir: str, token: str = "") -> tuple:
    """返回 (ok, paths)：index 中实际存在的路径（用于剔除暂存删除/rename 旧路径）。"""
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "ls-files", "-z"], token=token)
    if r is None or r.returncode != 0:
        return False, set()
    return True, {p for p in (r.stdout or "").split("\0") if p}


def _unstage_path(wt_dir: str, rel: str, token: str = "") -> None:
    """把敏感路径移出暂存区（不改工作区文件内容）。"""
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "reset", "-q", "--", rel], token=token)
    if r is None or r.returncode != 0:
        _run_git(["-C", wt_dir, "rm", "--cached", "-q", "--ignore-unmatch", "--", rel],
                 token=token)


def scan_staged_credentials(wt_dir: str, token: str = "",
                            session_token: str = "") -> dict:
    """扫描暂存 blob 是否含凭据/会话 token；扫描失败同样视为不可放行。

    返回 ``{"ok": bool, "hits": [{"path", "kind"}], "error": str}``。
    ``ok=False`` 表示扫描本身失败（fail-closed），调用方必须阻断提交。
    """
    out = {"ok": False, "hits": [], "error": ""}
    try:
        _listed, names = _staged_paths_checked(wt_dir, token=token)
        if not _listed:
            out["error"] = "git diff --cached failed"
            return out
        _idx_ok, indexed = _indexed_paths_checked(wt_dir, token=token)
        if not _idx_ok:
            out["error"] = "git ls-files failed"
            return out
        gd_rel = _workspace_gitdir_rel(wt_dir)
        for name in names:
            # 暂存的删除 / rename 旧路径在 index 中已无 blob，无内容可扫描。
            if name not in indexed:
                continue
            if is_sensitive_commit_path(name, gd_rel):
                out["hits"].append({"path": name, "kind": "sensitive_path"})
                continue
            # 用字节读取暂存 blob（走 _run_git 统一 env/凭据注入，binary=True 保留原始
            # 字节）。按字节分块覆盖整个 blob，UTF-16/二进制都不跳过；读失败或超限
            # 一律 fail-closed 阻断，而不是放行。
            from src.domains.runtime.engine.repogit import _run_git
            try:
                r = _run_git(["-C", wt_dir, "show", f":{name}"],
                             token=token, timeout=60, binary=True)
            except Exception as e:
                out["error"] = f"cannot read staged blob: {name}: {e}"
                return out
            if r is None or r.returncode != 0:
                out["error"] = f"cannot read staged blob: {name}"
                return out
            try:
                kind = _scan_blob_for_credentials(r.stdout or b"", session_token)
            except ValueError as e:
                out["error"] = f"cannot fully scan staged blob: {name}: {e}"
                return out
            if kind:
                out["hits"].append({"path": name, "kind": kind})
        out["ok"] = True
        return out
    except Exception as e:
        out["error"] = str(e)
        log.warning(f"worktree guard credential scan failed {wt_dir}: {e}")
        return out


def stage_snapshot_paths(wt_dir: str, token: str = "",
                         session_token: str = "") -> dict:
    """快照/检查点提交的受支持暂存路径（Issue #6036）。

    步骤：登记 info/exclude → `git add -A` → 把敏感/GIT_DIR/凭据路径移出暂存区 →
    扫描剩余暂存 blob，命中凭据或扫描失败即 fail-closed。不执行 commit。

    返回 ``{"ok", "blocked", "reason", "staged", "excluded", "hits", "error"}``；
    ``ok=False`` 且 ``blocked=True`` 必须中止提交并告警。
    """
    out = {"ok": False, "blocked": False, "reason": "", "staged": 0,
           "excluded": [], "hits": [], "error": ""}
    try:
        from src.domains.runtime.engine.repogit import _run_git
        exclude = ensure_workspace_git_excludes(wt_dir, token=token)
        if not exclude.get("ok"):
            log.warning(f"worktree guard exclude registration failed {wt_dir}: "
                        f"{exclude.get('error') or ''}")
        r = _run_git(["-C", wt_dir, "add", "-A"], token=token, timeout=60)
        if r is None or r.returncode != 0:
            out.update(reason="git_add_failed",
                       error=((r.stderr if r is not None else "git exec failed") or "")[:300])
            return out
        gd_rel = _workspace_gitdir_rel(wt_dir)
        _listed, _paths = _staged_paths_checked(wt_dir, token=token)
        if not _listed:
            out.update(blocked=True, reason="git_diff_failed",
                       error="git diff --cached failed")
            return out
        sensitive = [p for p in _paths
                     if is_sensitive_commit_path(p, gd_rel)]
        for rel in sensitive:
            _unstage_path(wt_dir, rel, token=token)
        cred = scan_staged_credentials(wt_dir, token=token,
                                       session_token=session_token)
        if not cred.get("ok"):
            out.update(blocked=True, reason="credential_scan_failed",
                       hits=cred.get("hits") or [], error=cred.get("error") or "")
            return out
        if cred.get("hits"):
            out.update(blocked=True, reason="credential_detected",
                       hits=cred["hits"])
            return out
        _listed, _remaining = _staged_paths_checked(wt_dir, token=token)
        if not _listed:
            out.update(blocked=True, reason="git_diff_failed",
                       error="git diff --cached failed")
            return out
        out.update(ok=True, staged=len(_remaining), excluded=sensitive)
        return out
    except Exception as e:
        out.update(blocked=True, reason="stage_exception", error=str(e))
        log.warning(f"worktree guard snapshot stage failed {wt_dir}: {e}")
        return out


def snapshot_commit(wt_dir: str, message: str, token: str = "",
                    session_token: str = "", allow_empty: bool = False) -> dict:
    """安全快照提交：stage_snapshot_paths → fail-closed 凭据扫描 → commit。"""
    staged = stage_snapshot_paths(wt_dir, token=token, session_token=session_token)
    if not staged.get("ok"):
        return {"committed": False, **staged}
    if staged.get("staged", 0) == 0 and not allow_empty:
        return {**staged, "ok": True, "committed": False,
                "reason": "no_staged_changes"}
    try:
        from src.domains.runtime.engine.repogit import _run_git
        args = ["-C", wt_dir, "commit"]
        if allow_empty:
            args.append("--allow-empty")
        args.extend(["-m", message])
        r = _run_git(args, token=token, timeout=60)
        if r is None or r.returncode != 0:
            return {**staged, "ok": False, "committed": False,
                    "reason": "commit_failed",
                    "error": ((r.stderr if r is not None else "git exec failed") or "")[:300]}
        return {**staged, "ok": True, "committed": True}
    except Exception as e:
        return {**staged, "ok": False, "committed": False,
                "reason": "commit_exception", "error": str(e)}


def is_artifact_path(rel_path: str) -> bool:
    """相对路径是否命中产物白名单（产物=可清理对象，非保真对象）。"""
    normalized = rel_path or ""
    normalized = normalized.removeprefix("./")
    return any(normalized.startswith(prefix) for prefix in _ARTIFACT_DIR_PREFIXES)


def _sha256_file(path: str) -> str | None:
    try:
        size = os.path.getsize(path)
        if size > _MAX_FILE_BYTES:
            return None
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def _scan_file_text(path: str) -> dict:
    """读文件文本并扫描冲突标记（复用 merge_gate 的行首锚定口径）。"""
    try:
        from src.api.merge_gate import scan_text
        if os.path.getsize(path) > _MAX_FILE_BYTES:
            return {"hard": 0, "soft": 0}
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return scan_text(f.read())
    except Exception:
        return {"hard": 0, "soft": 0}


def _scan_staged_blob(wt_dir: str, name: str, token: str) -> dict | None:
    """读暂存区 blob（git show :name）并扫描——保证扫描对象=实际将提交的内容。

    PR #874 审查修正：文件暂存后又被修改时，磁盘内容 ≠ 提交内容，须扫 blob。
    `git show :name` 失败（如 unmerged 路径多 stage）→ 返回 None，调用方降级扫磁盘。
    """
    try:
        from src.domains.runtime.engine.repogit import _run_git
        b = _run_git(["-C", wt_dir, "show", f":{name}"], token=token)
        if b is None or b.returncode != 0:
            return None
        text = b.stdout or ""
        if len(text) > _MAX_FILE_BYTES:
            return {"hard": 0, "soft": 0}
        from src.api.merge_gate import scan_text
        return scan_text(text)
    except Exception:
        return None


def scan_staged_files(wt_dir: str, token: str = "") -> dict:
    """扫描暂存区文件内容的冲突标记（批量实现）。

    扫描对象仍是暂存 blob（index 内容，PR #874 审查修正语义不变）：文件暂存后
    又被修改时，与实际提交内容一致。

    实现（Issue #752 性能优化）：用 `git grep --cached -c` 以**单进程**扫描 index，
    替代原「逐文件 `git show :name`」的 N 次进程派生——300 文件暂存从 ~220ms 降到
    ~10ms，且文件数不再线性放大进程开销。unmerged 路径（index 无 stage-0 blob）
    仍降级扫工作区文件；git grep 异常时回退旧的逐文件实现（保证行为不丢）。

    返回 {"hard": {file: n}, "soft": {file: n}}；硬命中调用方应阻断 commit/push。
    """
    hard: dict = {}
    soft: dict = {}
    try:
        unmerged, changed = _staged_and_unmerged(wt_dir, token)
        if changed is None:
            # 批量扫描不可用（老 git / 异常）→ 回退旧的逐文件实现
            _legacy = _scan_staged_files_legacy(wt_dir, token=token)
            hard, soft = _legacy["hard"], _legacy["soft"]
        elif changed:
            # 口径与旧实现一致：只判本次暂存变更的文件，但扫描内容是整块 blob；
            # 单进程 git grep（小变更走 pathspec，大变更扫全 index 后取交集）。
            _hit = _grep_cached_markers(wt_dir, changed, token)
            if _hit is None:
                _legacy = _scan_staged_files_legacy(wt_dir, token=token)
                hard, soft = _legacy["hard"], _legacy["soft"]
            else:
                hard, soft = _hit
        # unmerged：index 无 stage-0（git grep / diff --cached 都不覆盖）→ 扫工作区
        for name in unmerged:
            path = os.path.join(wt_dir, name)
            if not os.path.isfile(path):
                continue
            got = _scan_file_text(path)
            if got["hard"]:
                hard[name] = got["hard"]
            if got["soft"]:
                soft[name] = got["soft"]
    except Exception as e:
        log.warning(f"worktree guard staged scan failed {wt_dir}: {e}")
    return {"hard": hard, "soft": soft}


def _staged_and_unmerged(wt_dir: str, token: str = "") -> tuple[list, set | None]:
    """一次 `git status` 同时取「本次暂存变更路径」与「unmerged 路径」。

    返回 (unmerged_list, changed_set)；执行失败 → ([], None)（调用方回退旧实现）。
    - 只看索引列（暂存），不看工作区列：git status --porcelain=v1 -z 的 `XY path`，
      X 为索引状态；unmerged 组合（DD/AU/UD/UA/DU/AA/UU）单列返回。
    - `--untracked-files=no`：避免大仓未跟踪文件拖慢（守卫不关心未跟踪）。
    """
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", wt_dir, "status", "--porcelain=v1", "-z", "--untracked-files=no"],
                     token=token)
        if r is None or r.returncode != 0:
            return [], None
        fields = (r.stdout or "").split("\0")
        changed: set = set()
        unmerged: list = []
        i = 0
        while i < len(fields):
            entry = fields[i]
            i += 1
            if not entry or len(entry) < 3:
                continue
            xy, path = entry[:2], entry[3:]
            if xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU"):
                if path:
                    unmerged.append(path)
                continue
            if xy[0] in "MADRC":  # 索引有变更（含 rename/copy 的新路径）
                if path:
                    changed.add(path)
                # -z 下 rename/copy 的「原路径」为紧随的独立字段，需跳过
                if xy[0] in "RC" and i < len(fields):
                    i += 1
        return sorted(set(unmerged)), changed
    except Exception as e:
        log.warning(f"worktree guard git status failed: {e}")
        return [], None


# 冲突标记的 ERE 形态（git grep -E）：等价的 Python 口径见 merge_gate.scan_text。
# 行首锚定 + \r? 兼容 CRLF；硬=<<<<<<</>>>>>>>，软=孤立 =======。
_MARKERS_ERE = r"^(<{7}|>{7})( .*)?\r?$|^={7}\r?$"
_MAX_PATHSPEC = 400  # pathspec 上限：超过则扫全 index 后按变更集合取交集（防命令行过长）


def _classify_marker_line(text: str) -> str:
    """单行归类：'hard' / 'soft' / ''（口径对齐 merge_gate.scan_text）。"""
    line = text.rstrip("\r")
    core = line.rstrip()
    if (core.startswith("<" * 7) or core.startswith(">" * 7)) and (len(core) == 7 or core[7] == " "):
        return "hard"
    if line == "=======":
        return "soft"
    return ""


def _grep_cached_markers(wt_dir: str, changed: set, token: str = "") -> tuple | None:
    """**单进程**扫描 index 中变更文件的冲突标记 → ({hard: n}, {soft: n})。

    `git grep --cached -n -I -E <组合模式>`：一次进程同时拿到两类标记，按行归类计数。
    变更文件数 ≤ _MAX_PATHSPEC 时用 pathspec 只扫这些文件（小推送更快）；超过则扫
    全 index 后按变更集合取交集。执行失败/异常 → None（调用方回退旧实现）。
    """
    from src.domains.runtime.engine.repogit import _run_git
    whole_index = len(changed) > _MAX_PATHSPEC
    args = ["-C", wt_dir, "grep", "--cached", "-n", "-I", "-E", _MARKERS_ERE, "--"]
    if not whole_index:
        args.extend(f":(literal){p}" for p in sorted(changed))
    try:
        r = _run_git(args, token=token)
        if r is None:
            return None
        if r.returncode == 1:  # 无命中
            return {}, {}
        if r.returncode != 0:
            log.warning(f"worktree guard git grep rc={r.returncode}: {(r.stderr or '')[:200]}")
            return None
        hard: dict = {}
        soft: dict = {}
        for line in (r.stdout or "").splitlines():
            # 输出格式：<path>:<lineno>:<content>
            parts = line.split(":", 2)
            if len(parts) < 3:
                continue
            name, _lineno, content = parts[0], parts[1], parts[2]
            if whole_index and name not in changed:
                continue
            kind = _classify_marker_line(content)
            if kind == "hard":
                hard[name] = hard.get(name, 0) + 1
            elif kind == "soft":
                soft[name] = soft.get(name, 0) + 1
        return hard, soft
    except Exception as e:
        log.warning(f"worktree guard git grep failed: {e}")
        return None


def _scan_staged_files_legacy(wt_dir: str, token: str = "") -> dict:
    """旧实现（逐文件 `git show :name`），仅在批量扫描不可用时回退。"""
    hard: dict = {}
    soft: dict = {}
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", wt_dir, "diff", "--cached", "--name-only", "-z"], token=token)
        if r is None or r.returncode != 0:
            return {"hard": hard, "soft": soft}
        names = [n for n in (r.stdout or "").split("\0") if n]
        for name in names:
            got = _scan_staged_blob(wt_dir, name, token)
            if got is None:
                # 降级：unmerged 路径无单 stage blob，扫工作区文件（git 冲突标记在工作区）
                path = os.path.join(wt_dir, name)
                if not os.path.isfile(path):
                    continue
                got = _scan_file_text(path)
            if got["hard"]:
                hard[name] = got["hard"]
            if got["soft"]:
                soft[name] = got["soft"]
    except Exception as e:
        log.warning(f"worktree guard staged scan failed {wt_dir}: {e}")
    return {"hard": hard, "soft": soft}


def snapshot_functional_files(wt_dir: str, token: str = "") -> dict:
    """非产物功能文件指纹快照：git ls-files 列 tracked 文件，排除产物白名单。"""
    out: dict = {}
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", wt_dir, "ls-files", "-z"], token=token)
        if r is None or r.returncode != 0:
            return out
        for name in [n for n in (r.stdout or "").split("\0") if n]:
            if is_artifact_path(name):
                continue
            digest = _sha256_file(os.path.join(wt_dir, name))
            if digest:
                out[name] = digest
    except Exception as e:
        log.warning(f"worktree guard snapshot failed {wt_dir}: {e}")
    return out


def _baseline_path(wt_dir: str) -> str:
    # worktree 外兄弟文件（wt_dir 本身就是 issue 级 agent 目录），不会被 add -A 提交
    return f"{wt_dir.rstrip('/')}{BASELINE_SUFFIX}"


def save_baseline(wt_dir: str, token: str = "") -> dict:
    """任务开始时保存功能文件指纹基线（=保真校验的"清理前"快照）。"""
    snap = snapshot_functional_files(wt_dir, token=token)
    try:
        with open(_baseline_path(wt_dir), "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
    except Exception as e:
        log.warning(f"worktree guard baseline write failed {wt_dir}: {e}")
    return snap


def load_baseline(wt_dir: str) -> dict:
    try:
        with open(_baseline_path(wt_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def check_delivery_alignment(wt_dir: str, delivery_sha: str, token: str = "") -> dict:
    """QA 前置自检（Issue #1954）：工作区检出 sha 与被检交付 sha 一致性门禁。

    返回 {"ok", "head_sha", "delivery_sha", "reason", "message"}：
    - delivery_sha 缺失 / HEAD 不可读 → 降级放行（reason 显式标注，调用方告警）；
    - HEAD == delivery_sha → 放行；
    - 不一致 → 阻断（ok=False），文案为「基线不一致」而非「输入缺失」。
    """
    delivery = (delivery_sha or "").strip()
    out = {"ok": True, "head_sha": "", "delivery_sha": delivery, "reason": "", "message": ""}
    if not delivery:
        out["reason"] = "delivery_sha_missing"
        out["message"] = "未提供被检交付 sha，跳过基线一致性自检（降级放行）"
        return out
    try:
        from src.domains.runtime.engine.repogit import worktree_head_sha
        head = worktree_head_sha(wt_dir, token=token)
    except Exception as e:
        out["reason"] = "head_unreadable"
        out["message"] = f"无法读取工作区检出 sha，跳过自检（降级放行）：{e}"
        return out
    out["head_sha"] = head
    if not head:
        out["reason"] = "head_unreadable"
        out["message"] = "无法读取工作区检出 sha，跳过自检（降级放行）"
        return out
    if head != delivery:
        out["ok"] = False
        out["reason"] = "baseline_mismatch"
        out["message"] = (
            f"基线不一致：QA 工作区检出 sha={head[:12]} 与被检交付 sha={delivery[:12]} 不一致，"
            f"阻断执行以避免检测错误产物。")
        log.warning(f"worktree guard delivery mismatch {wt_dir}: head={head} delivery={delivery}")
        return out
    out["reason"] = "aligned"
    return out


def verify_inspector_head(wt_dir: str, expected_sha: str, token: str = "") -> dict:
    """被审 PR head 一致性校验（Issue #4842，严格模式）。

    与 ``check_delivery_alignment`` 的「缺失即降级放行」不同：本函数供**已解析出
    被审 PR head sha** 的物化路径使用——HEAD 不可读或与期望 sha 不一致都是失败，
    必须先刷新再检出，刷新后仍不一致则显式失败（禁止静默产出旧树）。

    Returns:
        {"ok", "head_sha", "expected_sha", "reason", "message"}
    """
    expected = (expected_sha or "").strip()
    out = {"ok": True, "head_sha": "", "expected_sha": expected,
           "reason": "", "message": ""}
    if not expected:
        out["reason"] = "expected_sha_missing"
        out["message"] = "未提供被审 PR head sha，跳过 head 一致性校验"
        return out
    try:
        from src.domains.runtime.engine.repogit import worktree_head_sha
        head = worktree_head_sha(wt_dir, token=token)
    except Exception as e:  # noqa: BLE001 - 读取失败按不一致 fail-closed
        out.update(ok=False, reason="head_unreadable",
                   message=f"无法读取工作区 HEAD sha：{e}")
        return out
    out["head_sha"] = head
    if not head:
        out.update(ok=False, reason="head_unreadable",
                   message="无法读取工作区 HEAD sha，无法确认被审 PR head")
        return out
    if head != expected:
        out.update(ok=False, reason="head_mismatch",
                   message=(f"worktree HEAD sha={head[:12]} 与被审 PR head sha="
                            f"{expected[:12]} 不一致，阻断执行以避免在旧树上产出伪结论"))
        log.warning(f"worktree guard inspector head mismatch {wt_dir}: "
                    f"head={head} expected={expected}")
        return out
    out["reason"] = "verified"
    return out


def verify_fidelity(wt_dir: str, token: str = "") -> dict:
    """保真校验（AC2）：当前功能文件指纹 vs 基线。

    返回 {"modified": [...], "removed": [...], "baseline_missing": bool}。
    modified/removed 非空 = 非产物功能文件被改动/删除（复测清理损坏功能文件的证据），
    调用方告警（不阻断，人工裁决）。
    """
    baseline = load_baseline(wt_dir)
    if not baseline:
        return {"modified": [], "removed": [], "baseline_missing": True}
    current = snapshot_functional_files(wt_dir, token=token)
    modified = sorted(k for k, v in baseline.items() if current.get(k) not in (v, None))
    removed = sorted(k for k in baseline if k not in current)
    return {"modified": modified, "removed": removed, "baseline_missing": False}


# ===========================================================================
# Issue #2041：worktree 重置前置保全（reset archive guard）
# ===========================================================================

# 归档目录：{WORKSPACE_DIR}/{provider}/{owner}/{repo}/.grape/archive/{issue}/
# （worktree 之外的仓库级持久目录，删除/重建 worktree 不会波及；Spec 兜底保留策略）
RESET_ARCHIVE_DIRNAME = os.path.join(".grape", "archive")
BUNDLE_NAME = "worktree.bundle"
MANIFEST_NAME = "manifest.json"
UNTRACKED_SNAPSHOT_DIR = "untracked"
# Issue #5044：平台物化目录（.skills 等）被 .gitignore 忽略，git 证据链看不到；
# 归档时额外做文件系统级快照，归档不完整即拒绝删除。
PLATFORM_SNAPSHOT_DIR = "platform"
PLATFORM_MATERIALIZED_DIRS = (".skills", ".project-info", ".knowledge", ".org-context")
DIRTY_PATCH_NAME = "dirty.patch"

# 脏检测白名单：平台物化的轻文件与凭据辅助脚本不是「待保全改动」，不触发归档
#（口径对齐 repogit 复用物化产物：.skills/.project-info/.knowledge；askpass 由
# repogit._write_askpass 写入；.grape-workspace.json 为 #1939 归属标记，前向兼容）
_RESET_IGNORE_NAMES = (".git-askpass.sh", ".git-askpass-wrapper.sh", ".grape-workspace.json")
_RESET_IGNORE_PREFIXES = (".skills/", ".project-info/", ".knowledge/", ".tmp/")

# Issue #6447：自动回收前的 dirty 守卫忽略集。回收判定只看「用户改动」，平台物化目录
# （含 .org-context）与租约文件不是待保全改动，不阻塞干净工作区回收。
_RECLAIM_IGNORE_NAMES = _RESET_IGNORE_NAMES + (".grape-workspace-lease.json",)
_RECLAIM_IGNORE_PREFIXES = _RESET_IGNORE_PREFIXES + (".org-context/",
                                                     ".m2/",
                                                     ".grape-workspace-lease.json.")
# Issue #6447：跳过回收必须可追溯且提供人工显式释放路径。
RECLAIM_RELEASE_HINT = (
    "release manually: POST /api/issues/<issue_id>/workspace/reset "
    "(archives then removes) once the in-flight work is no longer needed")

_MAX_LOST_COMMITS = 200          # manifest 记录的未推送提交上限
_MAX_DIRTY_LIST = 200            # manifest 记录的脏文件清单上限
_MAX_UNTRACKED_FILES = 2000      # untracked 快照文件数上限（超出 → 归档不完整 → 拒绝删除）
_MAX_UNTRACKED_FILE_BYTES = 10 * 1024 * 1024  # 单文件快照上限（超大 → 归档不完整 → 拒绝删除）

# 2026-11 事故复盘：未跟踪快照把 .venv 一起拷走（单份约 57MB），单个 issue 的
# 归档目录累积数百份快照把工作区盘打满 → 任务技能物化失败（ENOSPC），流水线 fail-fast。
# 可重建的大目录永不进快照（它们不是「待保全改动」，删了能重装）。
_SNAPSHOT_EXCLUDE_DIRS = frozenset({
    ".venv", "venv", "env", ".env", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "site-packages", ".tox", ".git", ".gradle",
    "target", "dist", "build",
})
_SNAPSHOT_EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".so", ".o", ".class")
# 每个 issue 归档目录保留的快照份数（时间戳目录，按名字/时间淘汰旧档），只约束
# 单个 issue 的回滚窗口；单仓总量由 _prune_archive_to_watermark 按体积水位收敛。
# 份数不能代表体积：bundle 随未推送提交链变化、未跟踪快照随工作区变化。调整请走
# GRAPE_WORKTREE_ARCHIVE_KEEP（env 覆盖优先）。
_ARCHIVE_KEEP_DEFAULT = 10
_SNAPSHOT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]+$")

# 单仓 archive 总量基线；有效阈值再与所在盘可用空间的 _ARCHIVE_MAX_FREE_RATIO
# 取小，使小盘机器自动收紧。SWEEPER_BUNDLE_MAX_BYTES 设置时替换该基线（仍受可用
# 空间比例约束），与 sweeper 复用同一开关。
_ARCHIVE_MAX_DEFAULT_BYTES = 1024 * 1024 * 1024
_ARCHIVE_MAX_FREE_RATIO = 0.05


def _is_snapshot_excluded(rel: str) -> bool:
    """未跟踪路径是否属于「可重建的大目录」（不进快照，也不计为 skipped）。"""
    parts = [p for p in re.split(r"[\\/]+", str(rel or "")) if p and p not in (".", "..")]
    if not parts:
        return True
    if any(seg in _SNAPSHOT_EXCLUDE_DIRS for seg in parts[:-1]):
        return True
    return parts[-1].lower().endswith(_SNAPSHOT_EXCLUDE_SUFFIXES)


def _archive_keep_limit() -> int:
    raw = (os.environ.get("GRAPE_WORKTREE_ARCHIVE_KEEP") or "").strip()
    try:
        return max(1, int(raw)) if raw else _ARCHIVE_KEEP_DEFAULT
    except ValueError:
        return _ARCHIVE_KEEP_DEFAULT


def _archive_max_bytes(archive_root: str) -> int:
    """单仓 archive 总量上限（字节）：基线（env 覆盖或 _ARCHIVE_MAX_DEFAULT_BYTES）
    与可用空间的 _ARCHIVE_MAX_FREE_RATIO 取小。env 值再大也受盘空间约束。"""
    cap = _ARCHIVE_MAX_DEFAULT_BYTES
    raw = (os.environ.get("SWEEPER_BUNDLE_MAX_BYTES") or "").strip()
    if raw:
        try:
            cap = max(0, int(float(raw)))
        except ValueError:
            pass
    try:
        free = shutil.disk_usage(archive_root).free
        cap = min(cap, int(free * _ARCHIVE_MAX_FREE_RATIO))
    except OSError:
        pass
    return max(0, cap)


# ===========================================================================
# Issue #5263：worktree archive 跨 issue 整目录回收（TTL + 容量兜底）
# ===========================================================================
# 背景：per-issue 快照淘汰（_prune_archive_snapshots）只在单个 issue 目录内保留
# 最新 N 份，跨 issue 无任何回收——每个历史 issue 目录恒留至少一份 bundle，总量 =
# 单份体积 × 历史 issue 数单调增长至盘满（实测 98 个目录约 4GB，30 天写满 78G 盘）。
# 本段补 issue 目录级回收：超 TTL 整目录删除 + 容量兜底按 mtime 由旧到新淘汰。

# issue 目录级 TTL（天）：超期且无活跃任务、未被 /proc/*/cwd 引用 → 删除整个 issue
# 目录。7 天 = 归档排查窗口（#2041 机器可读记录只告知一次，bundle 恢复排查集中
# 在任务后短期内）；调整走 GRAPE_WORKTREE_ARCHIVE_TTL_DAYS（env 覆盖优先，<=0 关闭）。
_ARCHIVE_TTL_DAYS_DEFAULT = 7
# 容量兜底比例：archive 总量占 shutil.disk_usage().total 超过该比例 → 按 issue
# 目录 mtime 由旧到新整目录淘汰直至回落。比例而非绝对值适配 40G/78G 等不同盘型；
# 调整走 GRAPE_WORKTREE_ARCHIVE_CAPACITY_RATIO（env 覆盖优先，<=0 关闭）。
_ARCHIVE_CAPACITY_RATIO_DEFAULT = 0.05
# 活跃任务状态集合：kernel 词表 ACTIVE_TASK_STATUSES 派生（含 queued/dispatched/
# running/pending_self_report）——手抄集合会漏掉 pending_self_report（在跑等自报），
# 把活跃任务的归档目录当过期回收；cleanup 侧同口径（Issue #6887 词表棘轮）。
def _archive_active_task_statuses() -> tuple:
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    return tuple(ACTIVE_TASK_STATUSES)


def _archive_ttl_days() -> float:
    raw = (os.environ.get("GRAPE_WORKTREE_ARCHIVE_TTL_DAYS") or "").strip()
    if not raw:
        return float(_ARCHIVE_TTL_DAYS_DEFAULT)
    try:
        return float(raw)
    except ValueError:
        return float(_ARCHIVE_TTL_DAYS_DEFAULT)


def _archive_capacity_ratio() -> float:
    """容量兜底比例；非法/非有限值回落默认，``<=0`` 按 env 契约关闭容量段。

    Issue #5263 QA：负值不得回落默认 0.05（会把关闭写成开启），必须原样返回负值
    交由调用方 ``_ratio <= 0`` 关闭，与 ``GRAPE_WORKTREE_ARCHIVE_TTL_DAYS`` 同语义。
    """
    raw = (os.environ.get("GRAPE_WORKTREE_ARCHIVE_CAPACITY_RATIO") or "").strip()
    if not raw:
        return _ARCHIVE_CAPACITY_RATIO_DEFAULT
    try:
        v = float(raw)
    except ValueError:
        return _ARCHIVE_CAPACITY_RATIO_DEFAULT
    if not math.isfinite(v):
        return _ARCHIVE_CAPACITY_RATIO_DEFAULT
    return v


_ACTIVE_TASK_COLUMNS = ("id", "issue_id")


def query_active_task_column(column: str) -> tuple:
    """(探测是否成功, 活跃（kernel 词表口径）任务指定列的去重值集合)。

    canonical 共用原语（Issue #5263 QA Dedupe）：worktree_guard 归档回收（issue_id）
    与 cleanup janitor（id）共用，口径一致。读侧走免锁通道 ``bulk_read.reader()``
    （持 db_lock 会让心跳/claim 路径排队）。两类失败分开：

    - **缺表/缺列**（``missing_schema``）：worker 本地库无 agent_tasks 表 = 本机
      没有活跃任务概念（非故障）→ ``(True, set())``，继续回收；
    - **其它异常**（连接/权限/锁超时）：真故障 → ``(False, set())``，调用方本轮
      不删任何目录（fail-closed，绝不把「查不到」当「没有活跃任务」）。
    """
    if column not in _ACTIVE_TASK_COLUMNS:
        raise ValueError(f"unsupported active-task column: {column!r}")
    values: set = set()
    try:
        from src.kernel.bulk_read import reader
        statuses = _archive_active_task_statuses()
        with reader() as c:
            ph = ",".join("?" * len(statuses))
            if column == "id":
                c.execute(f"SELECT id FROM agent_tasks WHERE status IN ({ph})",
                          statuses)
            else:
                c.execute(f"SELECT DISTINCT issue_id FROM agent_tasks "
                          f"WHERE status IN ({ph})", statuses)
            values = {str(r[0]) for r in c.fetchall() if r and r[0]}
        return True, values
    except Exception as e:  # noqa: BLE001 - 探测失败按真故障 fail-closed
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug("worktree reset guard: local agent_tasks unavailable, "
                      f"treating as 'no active tasks': {e}")
            return True, values
        log.warning(f"worktree reset guard: active-task lookup failed: {e}")
        return False, values


def _active_issue_keys() -> tuple:
    """(探测是否成功, 活跃 issue key 集合)。

    实现委托共用原语 ``query_active_task_column("issue_id")``（与 cleanup
    janitor 的 ``id`` 查询同一套 bulk_read/missing_schema/fail-closed 口径，
    Issue #5263 QA Dedupe）；key 归一 ``#5`` → ``5``（``lstrip('#')``）。
    """
    ok, keys = query_active_task_column("issue_id")
    return ok, {str(k).lstrip("#") for k in keys}


def _archive_dir_in_use(path: str) -> bool:
    """目录是否被任何进程的 cwd 引用（realpath 位于其下，含等于）。

    扫描异常（/proc 不可读、权限拒绝）**必须按「在用」返回**：把探测失败当
    「无引用」会在回收窗口内删掉正在使用的目录，保守跳过才是安全姿态。
    仅当 ``/proc`` 本身不存在（非 Linux）→ 无引用概念，返回 False。
    单进程 cwd 只有「进程已退出/僵尸」（``ProcessLookupError`` / ``FileNotFoundError``）
    才视为无 cwd 可判；权限拒绝或其它未知异常一律保守返回 True。
    """
    if not os.path.isdir("/proc"):
        return False
    try:
        entries = os.listdir("/proc")
    except Exception as e:  # noqa: BLE001 - 无法枚举进程 → 保守按在用
        log.warning(f"worktree reset guard: /proc scan failed, treating archive "
                    f"dir as in-use: {e}")
        return True
    target = os.path.realpath(path)
    for name in entries:
        if not name.isdigit():
            continue
        try:
            cwd = os.path.realpath(os.readlink(f"/proc/{name}/cwd"))
        except (ProcessLookupError, FileNotFoundError):
            continue    # 进程已退出/僵尸，无 cwd 可判
        except Exception as e:  # noqa: BLE001 - 权限拒绝/未知 → 保守按在用
            log.debug(f"worktree reset guard: /proc/{name}/cwd unreadable, "
                      f"treating archive dir as in-use: {e}")
            return True
        if cwd == target or cwd.startswith(target.rstrip(os.sep) + os.sep):
            return True
    return False


def path_size_bytes(path: str) -> int:
    """目录/文件体积（best-effort；读不了的条目按 0 计，不阻断回收/清理）。

    canonical 共用原语（Issue #5263 QA Dedupe）：worktree_guard 归档回收与
    cleanup sweeper 共用同一实现，不得各写一份。
    """
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                continue
    return total


def _archive_dir_bytes(path: str) -> int:
    """单目录体积：委托 canonical ``path_size_bytes``（#5263 QA Dedupe，两侧不再各写一份）。"""
    return path_size_bytes(path)

def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _prune_archive_to_watermark(archive_root: str) -> tuple:
    """按单仓 archive 总量水位淘汰最老快照；每个 issue 最新一份受保护。

    per-issue keep 计数约束不了「issue 数 × 单份体积」的总量，归档完成后必须把整
    仓占用压回阈值，否则下一次 sweeper 到来前就可能撑满工作区盘。受保护快照自身
    超限时无法再删，只告警。返回 (淘汰份数, 失败份数, 剩余字节)；异常只告警，不影
    响归档结论。
    """
    try:
        issue_names = sorted(os.listdir(archive_root))
    except OSError:
        return 0, 0, 0
    entries = []
    for name in issue_names:
        issue_dir = os.path.join(archive_root, name)
        if not os.path.isdir(issue_dir):
            continue
        snapshots = archive_snapshot_dirs(issue_dir)
        if not snapshots:
            continue
        newest = max(snapshots, key=_safe_mtime)
        for path in snapshots:
            entries.append((_safe_mtime(path), path, path == newest))
    if not entries:
        return 0, 0, 0
    sizes = {path: _archive_dir_bytes(path) for _ts, path, _k in entries}
    total = sum(sizes.values())
    max_bytes = _archive_max_bytes(archive_root)
    if total <= max_bytes:
        return 0, 0, total
    pruned = failed = 0
    for _ts, path, protected in sorted(entries, key=lambda e: e[0]):
        if total <= max_bytes:
            break
        if protected:
            continue
        try:
            shutil.rmtree(path)
            total -= sizes[path]
            pruned += 1
        except Exception as e:  # noqa: BLE001 - 单份清理失败不阻断其余
            failed += 1
            log.warning(f"worktree reset guard: watermark prune failed {path}: {e}")
    if pruned:
        log.info(f"worktree reset guard: archive watermark pruned {pruned} snapshot(s) "
                 f"under {archive_root} -> {total}B / {max_bytes}B")
    elif total > max_bytes:
        log.warning(f"worktree reset guard: archive over watermark but no prunable "
                    f"snapshot (newest per issue protected) under {archive_root}: "
                    f"{total}B / {max_bytes}B")
    return pruned, failed, total

def _iter_issue_archive_dirs(archive_root: str) -> list:
    """archive 根下一层 issue 目录 [(name, path, mtime)]（mtime 升序）。

    issue 目录名口径与归档写入侧（``reset_record_path``）一致：数字 issue 号、
    ``pr_<num>_<uuid>``（PR 订阅伪 issue_id 形态）都可能出现；文件与其它名目录
    （含任意 ``pr-`` 前缀运维手工物）一律不碰——Spec 只要求数字 issue 号与
    ``pr_<num>_<uuid>``（Issue #5263 QA 越界项）。mtime 读失败 → 跳过该目录
    （无法判过期就不删，保守）。
    """
    out: list = []
    try:
        names = os.listdir(archive_root)
    except OSError:
        return out
    for name in names:
        path = os.path.join(archive_root, name)
        if not os.path.isdir(path):
            continue
        if not (name.isdigit() or name.startswith("pr_")):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError as e:
            log.debug(f"worktree reset guard: archive dir mtime unreadable, "
                      f"skip {path}: {e}")
            continue
        out.append((name, path, mtime))
    out.sort(key=lambda t: t[2])   # 旧 → 新
    return out


def _archive_segment_stats() -> dict:
    """单个回收段的统计骨架（dirs/bytes + 跳过/失败计数）。"""
    return {"dirs": 0, "bytes": 0, "skipped_active": 0, "skipped_in_use": 0,
            "skipped_touched": 0, "failed": 0}


def _archive_skip_summary(stats: dict) -> dict:
    """日志用：只列非零的跳过/失败计数。"""
    return {k: stats.get(k, 0) for k in
            ("skipped_active", "skipped_in_use", "skipped_touched", "failed")
            if stats.get(k)}


def _archive_dir_deletable(name: str, path: str, mtime_seen: float,
                           active_keys: set) -> tuple:
    """删除前三重活性校验（TTL/容量两路共用），返回 (可删, 跳过原因)。

    ① 该 issue 无 queued/dispatched/running 任务（目录名即 issue key，active_keys
       已含 ``#`` 归一）；② 目录未被任何 /proc/*/cwd 引用；③ 删除前重读 mtime 与
       首读一致——窗口期内新归档写入 / reset record 落盘都会刷新目录 mtime，
       首读值过期说明有活跃回写，跳过等下一轮。
    """
    if name in active_keys:
        return False, "skipped_active"
    if _archive_dir_in_use(path):
        return False, "skipped_in_use"
    try:
        if os.path.getmtime(path) != mtime_seen:
            return False, "skipped_touched"
    except OSError:
        return False, "skipped_touched"
    return True, ""


def _prune_expired_issue_archives(archive_root: str, ttl_days: float | None = None,
                                  active: tuple | None = None,
                                  now: float | None = None) -> dict:
    """超 TTL 的 issue 归档目录整目录删除。

    返回分段统计 dict：``{"dirs", "bytes", "skipped_active", "skipped_in_use",
    "skipped_touched", "failed"}``（跳过/失败计数真实回传，供调用方汇总）。

    - ``ttl_days`` 缺省读 ``GRAPE_WORKTREE_ARCHIVE_TTL_DAYS``（默认 7）；<=0 关闭；
    - 目录 mtime 作 last-touch（新快照 / reset record 写入都会刷新，回写活跃即
      自动续期）；超期目录逐个过三重活性校验，任一不满足跳过并计数（原因入日志）；
    - 活跃探测失败（``_active_issue_keys`` 返回 ok=False）→ 本轮 0 删除。
    """
    stats = _archive_segment_stats()
    if not archive_root or not os.path.isdir(archive_root):
        return stats
    _ttl = _archive_ttl_days() if ttl_days is None else float(ttl_days)
    if _ttl <= 0:
        return stats
    if active is None:
        active = _active_issue_keys()
    ok, active_keys = active
    if not ok:
        return stats
    if now is None:
        import time
        now = time.time()
    for name, path, mtime in _iter_issue_archive_dirs(archive_root):
        if now - mtime <= _ttl * 86400.0:
            continue
        deletable, reason = _archive_dir_deletable(name, path, mtime, active_keys)
        if not deletable:
            stats[reason] = stats.get(reason, 0) + 1
            continue
        size = path_size_bytes(path)
        try:
            shutil.rmtree(path, ignore_errors=False)
        except Exception as e:  # noqa: BLE001 - 单目录失败不阻断其余回收
            log.warning(f"worktree reset guard: archive TTL rmtree failed "
                        f"{path}: {e}")
            stats["failed"] += 1
            continue
        stats["dirs"] += 1
        stats["bytes"] += size
    skipped = _archive_skip_summary(stats)
    if stats["dirs"] or skipped:
        log.info(f"worktree reset guard: archive TTL pruned {stats['dirs']} issue "
                 f"dir(s) ({stats['bytes']}B, ttl={_ttl}d) under {archive_root}"
                 + (f" skipped={skipped}" if skipped else ""))
    return stats


def _enforce_archive_capacity(archive_roots, ratio: float | None = None,
                              active: tuple | None = None) -> dict:
    """容量兜底：合并 archive 总量超 ``ratio × disk total`` 按 mtime 由旧到新整目录淘汰。

    ``archive_roots`` 可为单个 root（str）或**同一文件系统上的多个 root**列表：
    ``shutil.disk_usage(roots[0])`` 取所在文件系统 total；总量按组内全部 root 的
    issue 目录合计（Issue #5263 QA：按单 root 各自对照 total 时，多仓共享盘各自
    <5% 但合计可远超 5% 而不触发兜底）。淘汰顺序为组内全部 issue 目录按 mtime
    全局升序；逐目录过三重活性校验后 rmtree，直到回落阈值以下或无可删目录。
    活跃/引用目录被跳过后继续淘汰次旧目录（floor 只保护「不可删」，不是「必须
    保留最新」）。探测失败 → 本轮 0 删除（fail-closed 同 TTL 段）。

    返回分段统计 dict（同 ``_prune_expired_issue_archives``）。
    """
    stats = _archive_segment_stats()
    roots = ([archive_roots] if isinstance(archive_roots, str)
             else list(archive_roots or []))
    roots = [r for r in roots if r and os.path.isdir(r)]
    if not roots:
        return stats
    _ratio = _archive_capacity_ratio() if ratio is None else float(ratio)
    if _ratio <= 0:
        return stats
    try:
        usage = shutil.disk_usage(roots[0])
    except OSError as e:
        log.warning(f"worktree reset guard: archive disk_usage failed "
                    f"{roots[0]}: {e}")
        return stats
    entries: list = []
    total_bytes = 0
    for root in roots:
        for name, path, mtime in _iter_issue_archive_dirs(root):
            size = path_size_bytes(path)
            entries.append((mtime, name, path, size))
            total_bytes += size
    cap = usage.total * _ratio
    if total_bytes <= cap:
        return stats
    if active is None:
        active = _active_issue_keys()
    ok, active_keys = active
    if not ok:
        return stats
    entries.sort(key=lambda t: (t[0], t[2]))   # 组内全局：mtime 旧 → 新
    for mtime, name, path, size in entries:
        if total_bytes <= cap:
            break
        deletable, reason = _archive_dir_deletable(name, path, mtime, active_keys)
        if not deletable:
            stats[reason] = stats.get(reason, 0) + 1
            continue
        try:
            shutil.rmtree(path, ignore_errors=False)
        except Exception as e:  # noqa: BLE001 - 单目录失败不阻断其余回收
            log.warning(f"worktree reset guard: archive capacity rmtree failed "
                        f"{path}: {e}")
            stats["failed"] += 1
            continue
        stats["dirs"] += 1
        stats["bytes"] += size
        total_bytes -= size
    skipped = _archive_skip_summary(stats)
    if stats["dirs"] or skipped:
        log.info(f"worktree reset guard: archive capacity pruned {stats['dirs']} "
                 f"issue dir(s) ({stats['bytes']}B, {total_bytes}B > "
                 f"{cap:.0f}B cap) across {len(roots)} root(s) "
                 f"(first={roots[0]})"
                 + (f" skipped={skipped}" if skipped else ""))
    return stats


def _archive_recycle_stats(active_ok: bool) -> dict:
    return {"ttl_dirs": 0, "ttl_bytes": 0, "cap_dirs": 0, "cap_bytes": 0,
            "skipped_active": 0, "skipped_in_use": 0, "skipped_touched": 0,
            "failed": 0, "active_probe_ok": active_ok}


def archive_recycle_roots(archive_roots, now: float | None = None) -> dict:
    """多个 archive root 的统一回收入口（容量段按文件系统汇总口径）。

    - TTL 段逐 root 独立（过期与容量无关），超期/跳过/失败计数累加；
    - 容量段先按 ``os.stat(root).st_dev`` 分组（同一文件系统），再以组内全部
      root 的 archive 合计占用对照 ``disk_usage().total × ratio``；单 root 便捷
      入口 ``archive_recycle_once`` 即只传一个 root 的本函数。
    """
    roots = sorted({r for r in (archive_roots or []) if r and os.path.isdir(r)})
    active = _active_issue_keys()
    stats = _archive_recycle_stats(active[0])
    if not active[0]:
        # 活跃探测真故障：本轮不删任何目录（fail-closed），不重复探测第二段
        log.warning("worktree reset guard: archive recycle skipped this round "
                    "(active-issue probe failed)")
        return stats
    for root in roots:
        ttl = _prune_expired_issue_archives(root, active=active, now=now)
        stats["ttl_dirs"] += ttl.get("dirs", 0)
        stats["ttl_bytes"] += ttl.get("bytes", 0)
        for key in ("skipped_active", "skipped_in_use", "skipped_touched",
                    "failed"):
            stats[key] += ttl.get(key, 0)
    groups: dict = {}
    for root in roots:
        try:
            dev = ("dev", os.stat(root).st_dev)
        except OSError as e:
            log.warning(f"worktree reset guard: archive stat failed {root}: {e}")
            dev = ("root", root)
        groups.setdefault(dev, []).append(root)
    for group_roots in groups.values():
        cap = _enforce_archive_capacity(group_roots, active=active)
        stats["cap_dirs"] += cap.get("dirs", 0)
        stats["cap_bytes"] += cap.get("bytes", 0)
        for key in ("skipped_active", "skipped_in_use", "skipped_touched",
                    "failed"):
            stats[key] += cap.get(key, 0)
    return stats


def archive_recycle_once(archive_root: str, now: float | None = None) -> dict:
    """issue 目录级回收公开入口（单 root；sweeper / worker housekeeping 共用）。

    先 TTL 后容量兜底（串联：TTL 先删明显过期项，容量段只需处理剩余超额），
    活跃探测两段共用同一次结果。返回分段统计供调用方两段打印（跳过/失败与
    探活结果真实回传，不再恒 0）：

    ``{"ttl_dirs", "ttl_bytes", "cap_dirs", "cap_bytes", "skipped_active",
    "skipped_in_use", "skipped_touched", "failed", "active_probe_ok"}``

    多仓库共享盘需汇总容量口径时用 ``archive_recycle_roots(roots)``。
    """
    return archive_recycle_roots([archive_root], now=now)


_REMOTE_PROBE_TIMEOUT = 60       # `ls-remote` 远端事实探测上限（网络抖动不影响保守判定）



def _is_reset_ignored_path(rel_path: str) -> bool:
    """相对路径是否命中重置保全白名单（平台轻文件不触发归档）。"""
    p = (rel_path or "").strip().strip('"')
    if not p:
        return True
    if p in _RESET_IGNORE_NAMES:
        return True
    return any(p.startswith(prefix) for prefix in _RESET_IGNORE_PREFIXES)


def _porcelain_entries_all(wt_dir: str, token: str = "") -> list | None:
    """`git status --porcelain=v1 -z --untracked-files=all` → [(xy, path)]。

    -uall 展开未跟踪目录到文件级（新增包目录要逐文件保全）；rename/copy 的原路径
    是紧随的独立字段，需跳过——索引侧（`X`）与工作区侧（`Y`）都可能出现 R/C
    （` R new\\0old\\0` 为未暂存 rename），两列都要判，否则后续条目错位。

    执行失败 → None（调用方据此区分「工作区无改动」与「扫描本身失败」，
    后者不可用来证明无内容可丢）。
    """
    from src.domains.runtime.engine.repogit import _run_git
    try:
        r = _run_git(["-C", wt_dir, "status", "--porcelain=v1", "-z",
                      "--untracked-files=all"], token=token)
        if r is None or r.returncode != 0:
            return None
        fields = (r.stdout or "").split("\0")
        out, i = [], 0
        while i < len(fields):
            entry = fields[i]
            i += 1
            if not entry or len(entry) < 4:
                continue
            xy, path = entry[:2], entry[3:]
            if (xy[0] in "RC" or xy[1] in "RC") and i < len(fields):
                i += 1
            if path:
                out.append((xy, path))
        return out
    except Exception:
        return None


def _resolve_compare_ref(wt_dir: str, token: str = "", base_branch: str = "") -> str:
    """未推送判定的对比 ref（Spec：`@{upstream}` 优先，无 upstream 对比基线分支）。

    候选链：@{upstream} → origin/<base_branch> → origin/main → origin/master →
    本地 <base_branch>/main/master。全部不可解析 → ""（调用方走无 ref 兜底）。
    """
    from src.domains.runtime.engine.repogit import _run_git
    candidates = ["@{upstream}"]
    if base_branch:
        candidates.append(f"refs/remotes/origin/{base_branch}")
        candidates.append(f"refs/heads/{base_branch}")
    candidates += ["refs/remotes/origin/main", "refs/remotes/origin/master",
                   "refs/heads/main", "refs/heads/master"]
    for ref in candidates:
        r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                      f"{ref}^{{commit}}"], token=token)
        if r is not None and r.returncode == 0:
            return ref
    return ""


def _remote_branch_head(wt_dir: str, branch: str, token: str = "",
                        repo_key: str = "") -> tuple:
    """远端事实：`git ls-remote --heads origin refs/heads/<branch>` → (probed, sha)。

    probed=False 表示远端不可达/探测失败（无网络、无 origin、鉴权失败），调用方
    必须回退本地 ref 链判定，不能把「探测失败」当成「分支未推送」。
    """
    from src.domains.runtime.engine.repogit import _run_git
    if not branch:
        return False, ""
    r = _run_git(["-C", wt_dir, "ls-remote", "--heads", "origin",
                  f"refs/heads/{branch}"], token=token, timeout=_REMOTE_PROBE_TIMEOUT,
                  repo_key=repo_key)
    if r is None or r.returncode != 0:
        return False, ""
    out = (r.stdout or "").strip()
    return True, (out.split()[0] if out else "")


def _collect_unpushed(out: dict, wt_dir: str, token: str = "",
                      base_branch: str = "", repo_key: str = "") -> None:
    """填充 out 的 unpushed_count / lost_commits / compare_ref / remote_head。

    两步判定：
    1. 本地 ref 链（零网络）：`@{upstream}`（worktree 分支由 `worktree add -b` 创建
       时指向基线 `origin/<base>`）→ 基线 ref → `--not --remotes`。计数为 0 即
       「相对基线无新增提交」→ 无可丢内容，直接返回；
    2. 本地判定「疑似有未推送」→ 远端事实复核：`ls-remote --heads origin
       refs/heads/<branch>`（平台 push 用 `HEAD:refs/heads/<branch>` 不带 `-u`，
       upstream 仍是基线，只靠第 1 步会把「已推送且干净」误判为有未推送内容）。
       远端 SHA==HEAD → unpushed=0；远端落后 → 以远端 SHA 为基点重算；
       远端无该分支 / 探测失败 → 保留第 1 步的保守结论。
    """
    from src.domains.runtime.engine.repogit import _run_git
    ref = _resolve_compare_ref(wt_dir, token=token, base_branch=base_branch)
    out["compare_ref"] = ref
    range_arg = f"{ref}..HEAD" if ref else "HEAD --not --remotes"
    cnt = _run_git(["-C", wt_dir, "rev-list", "--count"] + range_arg.split(), token=token,
                   repo_key=repo_key)
    if cnt is None or cnt.returncode != 0:
        # 无法计数 → 保守视为有未推送内容（宁可多归档，不放过丢失）
        out["unpushed_count"] = -1
        return
    try:
        out["unpushed_count"] = int((cnt.stdout or "0").strip() or 0)
    except ValueError:
        out["unpushed_count"] = -1
    if out["unpushed_count"] == 0:
        return
    if out["unpushed_count"] > 0:
        lst = _run_git(["-C", wt_dir, "rev-list"] + range_arg.split(), token=token)
        if lst is not None and lst.returncode == 0:
            out["lost_commits"] = [s for s in (lst.stdout or "").split()
                                   if s][:_MAX_LOST_COMMITS]

    probed, remote_sha = _remote_branch_head(wt_dir, out["branch"], token=token,
                                             repo_key=repo_key)
    if not (probed and remote_sha):
        return  # 探测失败 / 远端无该分支 → 保留本地保守结论
    out["remote_head"] = remote_sha
    out["compare_ref"] = f"ls-remote:origin/{out['branch']}"
    if remote_sha == out["head"]:
        out["unpushed_count"] = 0
        out["lost_commits"] = []
        return
    cnt = _run_git(["-C", wt_dir, "rev-list", "--count",
                    f"{remote_sha}..HEAD"], token=token)
    if cnt is None or cnt.returncode != 0:
        out["unpushed_count"] = -1
        return
    try:
        out["unpushed_count"] = int((cnt.stdout or "0").strip() or 0)
    except ValueError:
        out["unpushed_count"] = -1
        return
    if out["unpushed_count"] > 0:
        lst = _run_git(["-C", wt_dir, "rev-list", f"{remote_sha}..HEAD"], token=token)
        if lst is not None and lst.returncode == 0:
            out["lost_commits"] = [s for s in (lst.stdout or "").split()
                                   if s][:_MAX_LOST_COMMITS]
    else:
        out["lost_commits"] = []


def collect_reset_risk(wt_dir: str, token: str = "", base_branch: str = "",
                       repo_key: str = "", include_unpushed: bool = True) -> dict:
    """重置前置检查：未推送提交 + 白名单外的未提交/未跟踪改动。

    返回 {"risk", "dirty", "untracked", "unpushed_count", "lost_commits",
          "compare_ref", "branch", "head", "head_missing", "remote_head",
          "dirty_count", "untracked_count", "untracked_overflow", "scan_failed"}：
    - 未推送：本地 ref 链优先（零网络），疑似未推送时远端 `ls-remote` 复核
      （见 _collect_unpushed）；计数失败保守视为有风险（unpushed_count=-1）；
    - HEAD 不可解析（unborn / git 元数据损坏）不再早退放行：仍执行
      porcelain 扫描，按 dirty/untracked 判风险；
    - 工作区扫描失败（index.lock/索引损坏/超时/权限异常）→ scan_failed=true
      且一律判风险，不区分 HEAD 是否可解析（第 2 轮审查 Required#1：扫描失败
      不能用来证明「无内容可丢」，归档侧据此拒绝删除）；
    - dirty/untracked 为白名单外路径清单（各带上限，count 为真实总数）。
    """
    out = {"risk": False, "dirty": [], "untracked": [], "unpushed_count": 0,
           "lost_commits": [], "compare_ref": "", "branch": "", "head": "",
           "head_missing": False, "remote_head": "", "dirty_count": 0,
           "untracked_count": 0, "untracked_overflow": 0, "scan_failed": False,
           "untracked_excluded_count": 0}
    from src.domains.runtime.engine.repogit import _run_git
    try:
        head = _run_git(["-C", wt_dir, "rev-parse", "HEAD"], token=token)
        head_sha = ((head.stdout or "").strip()
                    if head is not None and head.returncode == 0 else "")
        out["head"] = head_sha
        if not head_sha:
            out["head_missing"] = True
            log.warning(f"worktree reset guard: HEAD unresolvable in {wt_dir}, "
                        f"fallback to worktree scan (no early pass)")
        br = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"], token=token)
        if br is not None and br.returncode == 0:
            name = (br.stdout or "").strip()
            out["branch"] = "" if name in ("", "HEAD") else name

        if head_sha and include_unpushed:
            _collect_unpushed(out, wt_dir, token=token, base_branch=base_branch,
                              repo_key=repo_key)

        entries = _porcelain_entries_all(wt_dir, token=token)
        if entries is None:
            # 工作区扫描失败：无法证明「无内容可丢」（index.lock/索引损坏/
            # 超时/权限异常）→ 一律判风险并标记 scan_failed，不区分 HEAD 是否
            # 可解析（第 2 轮审查 Required#1：HEAD 可解析时曾直接放行=fail-open）
            out["risk"] = True
            out["scan_failed"] = True
            return out
        dirty, untracked = [], []
        excluded_untracked = 0
        for xy, path in entries:
            if _is_reset_ignored_path(path):
                continue
            if xy == "??" and _is_snapshot_excluded(path):
                # QA F1：可重建目录（.venv/node_modules/__pycache__ 等）必须在
                # 计数与 _MAX_UNTRACKED_FILES 截断**之前**剔除，否则它们既占 2000
                # 配额、又推高 untracked_overflow → 归档被判不完整 → 仍然拒绝重置
                # （2026-11-24 事故在 node_modules 仓库上会原样复发）。
                excluded_untracked += 1
                continue
            (untracked if xy == "??" else dirty).append(path)
        out["untracked_excluded_count"] = excluded_untracked
        out["dirty_count"] = len(dirty)
        out["untracked_count"] = len(untracked)
        out["dirty"] = dirty[:_MAX_DIRTY_LIST]
        out["untracked"] = untracked[:_MAX_UNTRACKED_FILES]
        out["untracked_overflow"] = max(0, len(untracked) - _MAX_UNTRACKED_FILES)
        out["risk"] = bool(out["dirty"] or out["untracked"]
                           or out["untracked_overflow"]
                           or out["unpushed_count"] != 0)
        return out
    except Exception as e:
        # 守卫自身异常 → 视为有风险且无法枚举内容（scan_failed），
        # 归档侧据此拒绝删除（宁可残留，不可丢改动）
        log.warning(f"worktree reset guard: risk collect failed {wt_dir}: {e}")
        out["risk"] = True
        out["scan_failed"] = True
        return out


def reset_archive_root(repo_key: str) -> str:
    """归档根目录：workspace repo 目录下 .grape/archive（worktree 删除路径之外）。"""
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), *RESET_ARCHIVE_DIRNAME.split("/"))


def reset_record_path(repo_key: str, issue_num, agent_type: str) -> str:
    """机器可读最新记录：{archive}/{issue}/{agent}-reset.json（原子覆盖写）。"""
    return os.path.join(reset_archive_root(repo_key), str(issue_num or "0"),
                       f"{agent_type or 'agent'}-reset.json")


TRIGGER_SUCCESSOR_SESSION_TERMINAL = "successor_session_terminal"
TRIGGER_CHILD_PROCESS_EXIT = "child_process_exit"
TRIGGER_LEASE_EXPIRY = "lease_expiry"
TRIGGER_PATROL_TTL = "patrol_ttl"

_DEFERRED_RECORD_SUFFIX = "-reset-deferred.json"


def deferred_reset_record_path(repo_key: str, issue_num, agent_type: str,
                               pr_number="") -> str:
    """推迟重置记录：`{archive}/{issue}/<agent>[-pr-<p>]-reset-deferred.json`。

    Issue #6508：同一 Issue 的不同 PR 是不同工位，文件名带 PR 维度，避免 A 工位的
    推迟事实被 B 工位的终态清理覆盖或误清。
    """
    from src.kernel.pr_scope import normalize_pr_number
    pr = normalize_pr_number(pr_number)
    name = (f"{agent_type or 'agent'}-pr-{pr}-reset-deferred.json"
            if pr else f"{agent_type or 'agent'}-reset-deferred.json")
    return os.path.join(reset_archive_root(repo_key), str(issue_num or "0"), name)


def record_deferred_reset(worktree: str, repo_key: str, issue_num, agent_type: str,
                          *, reason: str, active_sessions, pr_number="",
                          task_id: str = "",
                          trigger: str = TRIGGER_SUCCESSOR_SESSION_TERMINAL) -> dict:
    """登记一次因活跃会话而推迟的 worktree 重置（机器可读、可追溯）。

    Issue #6508：终态清理命中同工位在飞任务/有效租约时保留现场，只登记「推迟」事实。
    真正的重置由触发者终态清理或巡检 TTL 兜底执行，因此记录给出确定的触发口径，
    不另建重置队列。

    `scheduled_reset_trigger` 是触发口径（谁将执行重置）；`deferred_until` 只承载
    可观测上界——触发口径为租约到期时取租约到期 ISO 时间，否则为 null。
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    rec = {
        "reset_deferred": True,
        "worktree_reset": False,
        "issue_number": str(issue_num or ""),
        "agent": agent_type or "",
        "worktree": worktree,
        "pr_number": str(pr_number or ""),
        "reason": reason or "task_terminal",
        "active_sessions": sorted(str(s) for s in (active_sessions or [])),
        "deferred_at": now.isoformat(),
        "scheduled_reset_trigger": trigger or TRIGGER_PATROL_TTL,
        "deferred_until": None,
        "task_id": task_id or "",
    }
    if rec["scheduled_reset_trigger"] == TRIGGER_LEASE_EXPIRY:
        try:
            from src.domains.runtime.engine.repogit import _read_workspace_lease
            lease = _read_workspace_lease(worktree) or {}
            expires = float(lease.get("expires_at") or 0)
            if expires > now.timestamp():
                rec["deferred_until"] = datetime.fromtimestamp(
                    expires, timezone.utc).isoformat()
        except Exception as e:  # noqa: BLE001 - 租约读取失败不影响推迟登记
            log.debug(f"worktree reset guard: deferred lease probe skipped {worktree}: {e}")
    path = deferred_reset_record_path(repo_key, issue_num, agent_type,
                                      pr_number=pr_number)
    rec["ok"] = _atomic_json_write(path, rec)
    rec["record_path"] = path
    return rec


def clear_deferred_reset_record(repo_key: str, issue_num, agent_type: str,
                                pr_number="") -> bool:
    """重置真正执行后清掉推迟记录（幂等）；记录不存在返回 False。"""
    path = deferred_reset_record_path(repo_key, issue_num, agent_type,
                                      pr_number=pr_number)
    try:
        if os.path.isfile(path):
            os.remove(path)
            return True
    except Exception as e:  # noqa: BLE001 - 清理失败不影响重置结论
        log.warning(f"worktree reset guard: deferred record clear failed {path}: {e}")
    return False


def clear_deferred_reset_for_workdir(path: str, workspace_dir: str = "") -> bool:
    """按工作树路径清除对应工位的推迟记录；路径解析不出工位 → False。

    Issue #6508：回收路径先删除工作树再清记录，只能从路径还原 Issue/agent/PR 维度；
    PR 维度缺失会把同 Issue 其它工位的记录一并清掉。
    """
    rk, num, ag = parse_issue_workdir(path, workspace_dir=workspace_dir)
    if not (rk and num and ag):
        return False
    return clear_deferred_reset_record(
        rk, num, ag, pr_number=parse_workdir_pr(path, workspace_dir=workspace_dir))


def clear_deferred_reset_records_for_issue(repo_key: str, issue_num) -> int:
    """清除某 Issue 全部工位的推迟记录；工作树已全部回收时记录必然陈旧。"""
    issue_dir = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
    try:
        names = os.listdir(issue_dir)
    except Exception:  # noqa: BLE001 - 归档目录不存在即无记录可清
        return 0
    removed = 0
    for name in names:
        if not name.endswith(_DEFERRED_RECORD_SUFFIX):
            continue
        try:
            os.remove(os.path.join(issue_dir, name))
            removed += 1
        except Exception as e:  # noqa: BLE001 - 单条清理失败不阻断其余
            log.warning(f"worktree reset guard: deferred record clear failed "
                        f"{os.path.join(issue_dir, name)}: {e}")
    return removed


def issue_archive_dirs(repo_key: str, issue_num, agent_type: str = "") -> list:
    """该 Issue 下归属指定 agent 的归档快照目录（绝对路径；归属不可判定者跳过）。

    快照集合只取自 ``archive_snapshot_dirs``：运维手工创建/改名的同层目录不是快照
    （Issue #4374 QA Required-1），不能在 reset 清理时被当作快照回收。
    """
    issue_dir = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
    out = []
    for archive_dir in archive_snapshot_dirs(issue_dir):
        try:
            with open(os.path.join(archive_dir, MANIFEST_NAME),
                      "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:  # noqa: BLE001 - 归属不可判定则保留
            continue
        if agent_type and str(manifest.get("agent") or "") != agent_type:
            continue
        out.append(archive_dir)
    return out


def clear_issue_archives(repo_key: str, issue_num, agent_type: str = "",
                         only=None) -> int:
    """删除该 Issue 下归属指定 agent 的归档快照（含 reset record）。

    Issue #6777：`workspace/reset` 后如果旧归档仍在，下一轮派发
    ``restore_worktree_from_bundle`` 会再次把上一轮产物回放进干净工作区，使
    ``stale_baseline_dirty`` 复现——重置接口对这类卡死形同无效。快照集合取自
    ``archive_snapshot_dirs`` 并按其 manifest 的 ``agent`` 过滤，避免同 Issue 其它
    角色（qa/sre）的归档或运维手工目录被误删；manifest 缺失/损坏的目录保留。
    ``only`` 限定只删指定的历史快照，未提供时删除全部匹配项。

    reset record 只在它指向被删快照时才移除：cleanup 刚写入的记录指向本次新保全的
    归档，删掉会让 ``inject_reset_context``/``auto_restored`` 的告知失效。
    """
    targets = list(only) if only is not None else issue_archive_dirs(
        repo_key, issue_num, agent_type)
    removed = 0
    for archive_dir in targets:
        try:
            shutil.rmtree(archive_dir)
            removed += 1
        except Exception as e:  # noqa: BLE001 - 单个快照清理失败不阻断其余
            log.warning(f"worktree reset guard: archive clear failed "
                        f"{archive_dir}: {e}")
    if removed and agent_type:
        record_path = reset_record_path(repo_key, issue_num, agent_type)
        record = load_reset_record(repo_key, issue_num, agent_type)
        if record and str(record.get("archive_dir") or "") in set(targets):
            try:
                os.remove(record_path)
            except Exception as e:  # noqa: BLE001 - record 删除失败不影响结论
                log.warning(f"worktree reset guard: stale record clear failed "
                            f"{record_path}: {e}")
    if removed:
        log.warning(f"worktree reset guard: cleared {removed} archived "
                    f"snapshot(s) repo={repo_key} issue={issue_num} "
                    f"agent={agent_type or '*'}")
    return removed


def _ensure_private_dir(path: str) -> None:
    """归档树目录 0700（含凭据类未跟踪文件时，同机其它任务不可读）。

    新建的每一级（.grape / archive / {issue} / 叶子）都收紧 0700，不再只对
    叶子目录 chmod（第 2 轮审查建议项：父目录按 umask 0755 会暴露归档清单
    元数据）；已存在的目录不回写（不动仓库工作区等外部属主目录）。
    """
    full = os.path.abspath(path)
    missing, cur = [], full
    while cur and not os.path.isdir(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    os.makedirs(path, exist_ok=True)
    for d in missing + [full]:
        try:
            os.chmod(d, 0o700)
        except Exception:
            pass


def _chmod_private(path: str) -> None:
    """归档产物 0600（best effort；权限位失败不影响保全语义）。"""
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _atomic_json_write(path: str, data: dict) -> bool:
    """原子写 JSON（tmp + rename；借用 checkpoint 的防半截策略），产物 0600。"""
    try:
        _ensure_private_dir(os.path.dirname(path))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        _chmod_private(tmp)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log.warning(f"worktree reset guard: record write failed {path}: {e}")
        return False


def _archive_dirs_matching(issue_archive_dir: str, pattern) -> list:
    """issue 归档目录下一层匹配命名模式的目录（绝对路径，字典序）。"""
    try:
        names = sorted(
            d for d in os.listdir(issue_archive_dir)
            if pattern.match(d)
            and os.path.isdir(os.path.join(issue_archive_dir, d))
        )
    except Exception:
        return []
    return [os.path.join(issue_archive_dir, n) for n in names]


def _prune_paths_keep_newest(paths: list, keep: int, *, issue_archive_dir: str,
                             label: str, ignore_errors: bool) -> int:
    """按调用方排好的旧→新顺序保留最新 N 份，返回删除份数。"""
    removed = 0
    for path in paths[:-keep]:
        try:
            shutil.rmtree(path, ignore_errors=ignore_errors)
            removed += 1
        except Exception as e:  # noqa: BLE001 - 清理失败不影响主流程
            log.warning(f"{label}: prune snapshot failed {path}: {e}")
    if removed:
        log.info(f"{label}: pruned {removed} old snapshot(s) under "
                 f"{issue_archive_dir} (keep={keep})")
    return removed


def archive_snapshot_dirs(issue_archive_dir: str) -> list:
    """本 issue 归档目录下的时间戳快照目录（绝对路径，字典序 = 旧→新）。

    只认 ``_SNAPSHOT_NAME_RE`` 命中的目录名：bundle/patch/manifest 文件、运维手工
    放在同层的目录一律不在其列。**所有**归档回收方（本模块的份数保留、sweeper 的
    字节上限）都必须用这个函数取快照集合，不得把 ``os.listdir`` 的任意子目录当快照
    删除（Issue #4374 QA Required-1：否则会删掉非快照内容）。
    """
    return _archive_dirs_matching(issue_archive_dir, _SNAPSHOT_NAME_RE)


def _prune_archive_snapshots(issue_archive_dir: str) -> int:
    """按时间戳目录名保留最新 N 份快照，返回删除份数（best-effort，不影响归档结论）。

    保留口径唯一来源 = ``GRAPE_WORKTREE_ARCHIVE_KEEP``（``_archive_keep_limit()``）；
    sweeper 复用本函数做份数保留，不得另立 ``SWEEPER_*KEEP`` 开关（同一策略两个 env
    会分叉）。快照目录名形如 ``20261124T045905Z-1b625ca2``，字典序即时间序；只处理
    本 issue 归档目录下一层，不动 bundle/patch/manifest 文件与其它目录。
    """
    return _prune_paths_keep_newest(
        archive_snapshot_dirs(issue_archive_dir), _archive_keep_limit(),
        issue_archive_dir=issue_archive_dir, label="worktree reset guard",
        ignore_errors=True)

def _prune_archive_snapshots_stats(issue_archive_dir: str) -> dict:
    """per-issue 快照淘汰的带体积版本（Issue #5263：sweeper 需回传 per_issue_bytes）。

    返回 ``{"dirs": 删除份数, "bytes": 回收字节数, "failed": 失败数}``。
    """
    snapshots = archive_snapshot_dirs(issue_archive_dir)
    keep = _archive_keep_limit()
    stats = {"dirs": 0, "bytes": 0, "failed": 0}
    for path in snapshots[:-keep]:
        size = path_size_bytes(path)
        try:
            shutil.rmtree(path, ignore_errors=True)
            stats["dirs"] += 1
            stats["bytes"] += size
        except Exception as e:  # noqa: BLE001 - 清理失败不影响归档主流程
            stats["failed"] += 1
            log.warning(f"worktree reset guard: prune snapshot failed {path}: {e}")
    if stats["dirs"]:
        log.info(f"worktree reset guard: pruned {stats['dirs']} old snapshot(s) "
                 f"({stats['bytes']}B) under {issue_archive_dir} (keep={keep})")
    return stats


def _snapshot_untracked(wt_dir: str, archive_dir: str, untracked: list,
                        overflow: int = 0) -> tuple:
    """未跟踪文件内容快照（bundle 只含已提交对象，新增文件必须逐个拷贝）。

    bundle/补丁都保不住未跟踪文件，因此「跳过」= 内容无法保全：单文件超过
    _MAX_UNTRACKED_FILE_BYTES、文件数超 _MAX_UNTRACKED_FILES（overflow）、
    非法类型、copy 抛异常，全部计入 skipped（reason + path），由调用方置
    ok=False 拒绝删除（AC-a：归档成功才放行）。

    返回 (copied, skipped)；skipped 元素形如
    {"path": "<rel>", "reason": "too_large|not_regular_file|copy_error|file_count_cap"}。

    第三返回值 excluded = 命中可重建大目录（.venv/node_modules/__pycache__ 等）被
    有意跳过的路径，仅作记录，**不**影响 archive_complete（见 _SNAPSHOT_EXCLUDE_DIRS）。
    """
    copied, skipped, excluded = [], [], []
    dst_root = os.path.join(archive_dir, UNTRACKED_SNAPSHOT_DIR)
    if overflow > 0:
        skipped.append({"path": "", "reason": "file_count_cap",
                        "skipped_count": int(overflow)})
    for rel in untracked[:_MAX_UNTRACKED_FILES]:
        if _is_snapshot_excluded(rel):
            # 可重建目录/产物：不进快照也不计入「不完整」，避免把 venv 拷进归档
            excluded.append(rel)
            continue
        src = os.path.join(wt_dir, rel)
        if not os.path.isfile(src):
            skipped.append({"path": rel, "reason": "not_regular_file"})
            continue
        try:
            size = os.path.getsize(src)
        except Exception as e:
            skipped.append({"path": rel, "reason": "copy_error", "error": str(e)[:200]})
            continue
        if size > _MAX_UNTRACKED_FILE_BYTES:
            skipped.append({"path": rel, "reason": "too_large", "size": size})
            continue
        try:
            dst = os.path.join(dst_root, rel)
            _ensure_private_dir(os.path.dirname(dst))
            shutil.copy2(src, dst)
            _chmod_private(dst)
            copied.append(rel)
        except Exception as e:
            log.warning(f"worktree reset guard: untracked snapshot failed {rel}: {e}")
            skipped.append({"path": rel, "reason": "copy_error", "error": str(e)[:200]})
    return copied, skipped, excluded


def _snapshot_platform_assets(wt_dir: str, archive_dir: str) -> tuple:
    """Issue #5044：快照 `.skills` 等被 .gitignore 忽略的平台物化目录。

    返回 (entries, error)：entries=[{"name","files"}]；error 非空 = 快照不完整，
    调用方必须置 ok=False 拒绝删除（宁可残留，不可丢 .skills 与未跟踪改动）。
    """
    names = [d for d in PLATFORM_MATERIALIZED_DIRS
             if os.path.isdir(os.path.join(wt_dir, d))]
    if not names:
        return [], ""
    dst_root = os.path.join(archive_dir, PLATFORM_SNAPSHOT_DIR)
    entries = []
    try:
        _ensure_private_dir(dst_root)
        for name in names:
            src = os.path.join(wt_dir, name)
            dst = os.path.join(dst_root, name)
            # symlinks=True：保留链接本身而不跟随，避免把工作区外内容拷入归档
            # （与 repogit.archive_workspace_platform_assets 同一策略）
            shutil.copytree(src, dst, symlinks=True)
            count = sum(len(files) for _r, _d, files in os.walk(dst))
            entries.append({"name": name, "files": count})
        return entries, ""
    except Exception as e:
        log.warning(f"worktree reset guard: platform snapshot failed {wt_dir}: {e}")
        return [], f"platform asset snapshot failed: {e}"


def _archive_base_identity(wt_dir: str, base_branch: str = "",
                           token: str = "") -> tuple:
    """归档时刻的基线身份 (分支名, ref, tip)。

    归档入口未必知道基线名（任务终态清理只拿到 repo/issue），因此按工作区自身的
    证据解析：显式传入的基线名 → 当前分支的上游 ref → origin/HEAD → origin/main、
    origin/master。全部不可解析时返回空三元组，记录里不写 base_tip（恢复侧按
    「无指纹」处理）。
    """
    from src.domains.runtime.engine.repogit import _run_git
    cands = []
    if base_branch:
        cands.append(f"origin/{base_branch}")
    up = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref", "@{upstream}"],
                  token=token)
    if up is not None and up.returncode == 0 and (up.stdout or "").strip():
        cands.append(up.stdout.strip())
    head_ref = _run_git(["-C", wt_dir, "symbolic-ref", "--short",
                         "refs/remotes/origin/HEAD"], token=token)
    if head_ref is not None and head_ref.returncode == 0 and (head_ref.stdout or "").strip():
        cands.append(head_ref.stdout.strip())
    cands += ["origin/main", "origin/master"]
    seen = set()
    for ref in cands:
        if ref in seen:
            continue
        seen.add(ref)
        r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet", ref],
                     token=token)
        if r is None or r.returncode != 0:
            continue
        branch = ref.split("/", 1)[1] if "/" in ref else ref
        return branch, ref, (r.stdout or "").strip()
    log.warning(f"worktree reset guard: archive baseline unresolved in {wt_dir}")
    return "", "", ""


def _reset_recovery(record: dict) -> str:
    """按记录实际存在的归档物给出恢复命令；无归档物返回空串。"""
    bundle = str(record.get("bundle_path") or "")
    if bundle:
        return f"git fetch {bundle} && git reset --hard FETCH_HEAD"
    patch = str(record.get("dirty_patch") or "")
    if patch:
        return f"git apply --3way {patch}"
    if record.get("untracked_snapshot"):
        return (f"cp -a {record.get('archive_dir') or '?'}/untracked/."
                f" {record.get('worktree_dir') or '<worktree>'}/")
    return ""


def _build_reset_record(risk: dict, repo_key: str, issue_num, agent_type: str,
                        bundle_path: str, dirty_patch: str,
                        snap_files: list, snap_skipped: list, archived_at: str,
                        reason: str, task_id: str,
                        snap_excluded: "list | None" = None,
                        bundle_created: bool = True,
                        bundle_scope: str = "") -> dict:
    """归档 manifest / 机器可读记录（同一份内容，落两处）。

    ``bundle_created=False`` 时不写 bundle 路径——该次归档未产 bundle，记录不能
    宣告一个不存在的文件；恢复指向 dirty.patch / untracked 快照这些实际产物。
    """
    bundle_path = bundle_path if bundle_created else ""
    try:
        bundle_size = os.path.getsize(bundle_path) if bundle_path else 0
    except Exception:
        bundle_size = 0
    record = {
        "worktree_reset": True,
        "archive_complete": not snap_skipped,
        "lost_commits": risk["lost_commits"],
        "unpushed_count": risk["unpushed_count"],
        "dirty": risk["dirty"],
        "untracked": risk["untracked"],
        "untracked_snapshot": snap_files,
        "untracked_skipped": snap_skipped,
        "untracked_excluded": list(snap_excluded or []),
        "untracked_overflow": risk.get("untracked_overflow", 0),
        "bundle_path": bundle_path,
        "bundle_created": bool(bundle_created),
        "bundle_scope": bundle_scope if bundle_created else "",
        "bundle_size": bundle_size,
        "dirty_patch": dirty_patch,
        "archived_at": archived_at,
        "reset_reason": reason or "reset",
        "repo_key": repo_key,
        "issue_number": str(issue_num or ""),
        "agent": agent_type or "",
        "branch": risk["branch"],
        "head": risk["head"],
        "head_missing": bool(risk.get("head_missing")),
        "compare_ref": risk["compare_ref"],
        "remote_head": risk.get("remote_head", ""),
        "task_id": task_id or "",
        "worker": os.environ.get("HOSTNAME", ""),
        "recovery": "",
    }
    record["recovery"] = _reset_recovery(record)
    return record


def _record_bundle_archive_notice(repo_key: str, issue_num, agent_type: str,
                                  task_id: str, archive_dir: str,
                                  bundle_created: bool, bundle_path: str,
                                  unpushed_count: int, dirty_count: int,
                                  untracked_count: int) -> None:
    """把一次归档写成可查询事件。

    repush 消费的是 bundle，而不是单独补丁；只留 WARN 会让「归档恢复」在 Issue
    事件详情里找不到证据。无未推送提交且无 dirty/untracked 时不产生事件；
    未产 bundle 时事件记录归档目录，artifact 不冒称 `worktree.bundle`。
    """
    if not repo_key or not str(issue_num or "").strip():
        return
    if not bundle_created and max(int(unpushed_count or 0),
                                  int(dirty_count or 0),
                                  int(untracked_count or 0)) <= 0:
        return
    path = bundle_path if bundle_created else archive_dir
    artifact = "worktree.bundle" if bundle_created else "worktree.archive"
    label = "bundle" if bundle_created else "changes"
    try:
        from src.domains.runtime.event_store import append_event
        append_event(
            repo_key=repo_key, event_type="workspace_archive",
            title=f"worktree archive {label}: issue #{issue_num} {agent_type or ''}".strip(),
            issue_id=f"#{str(issue_num).lstrip('#')}",
            agent_type=agent_type or "", source="runtime",
            summary=(f"worktree archived: unpushed={int(unpushed_count or 0)} "
                     f"dirty={int(dirty_count or 0)} "
                     f"untracked={int(untracked_count or 0)} path={path}"),
            payload={"archive_path": path, "archive_dir": archive_dir,
                     "artifact": artifact, "bundle_created": bool(bundle_created),
                     "snapshot_id": os.path.basename(archive_dir),
                     "unpushed_count": int(unpushed_count or 0),
                     "dirty_count": int(dirty_count or 0),
                     "untracked_count": int(untracked_count or 0),
                     "task_id": str(task_id or ""),
                     "agent_type": agent_type or ""},
            idempotency_key=(f"workspace-archive:{repo_key}:"
                             f"{str(issue_num).lstrip('#')}:{agent_type or ''}:"
                             f"{task_id or '-'}:{path}"),
        )
    except Exception as e:  # noqa: BLE001 - 事件记录失败不阻断归档
        log.warning(f"worktree archive notice failed {path}: {e}")


def _archive_worktree_before_reset_impl(wt_dir: str, repo_key: str, issue_num,
                                  agent_type: str, token: str = "",
                                  base_branch: str = "", reason: str = "",
                                  task_id: str = "") -> dict:
    """重置/删除前的归档保全（Issue #2041 核心）。

    流程：collect_reset_risk → 无风险原样返回（零副作用，AC-c/AC-d）；
    scan_failed（工作区扫描失败/守卫异常）→ dirty/untracked 清单不可枚举、
    归档无从保全未提交内容 → 直接拒绝删除（不产「空归档」假保全）；有风险：
    bundle create（远端不可达提交，空则跳过）→ bundle verify → dirty.patch（dirty 非空但
    diff 失败/空输出 = tracked 改动未保全 → ok=False）→ untracked 快照
    （逐文件，跳过/失败即「未保全」）→ manifest.json + {agent}-reset.json
    机器可读记录。任一步失败或存在未保全的未跟踪文件 → ok=False（调用方必须
    拒绝重置，保留现场）。

    返回 {"risk", "archived", "ok", "error", "archive_dir", "bundle_path",
          "record_path", "record", "skipped"}。
    """
    from datetime import datetime, timezone
    import uuid
    from src.domains.runtime.engine.repogit import (
        _run_git, bundle_create, bundle_verify, unpushed_commits)

    res = {"risk": False, "archived": False, "ok": True, "error": "",
           "archive_dir": "", "bundle_path": "", "record_path": "", "record": {},
           "skipped": []}
    if not wt_dir or not os.path.isdir(wt_dir):
        return res
    risk = collect_reset_risk(wt_dir, token=token, base_branch=base_branch,
                              repo_key=repo_key)
    # Issue #5044：.skills/.project-info/.knowledge/.org-context 被
    # _ARTIFACT_DIR_PREFIXES 排除在 git 风险之外，tracked 干净且无未推送提交的
    # 闲置工作区会在此被误判「无内容可丢」。平台物化目录存在即必须纳入风险，
    # 走归档快照，否则僵尸 TTL / 终态清理会无快照 rmtree 掉 .skills。
    _plat_present = [d for d in PLATFORM_MATERIALIZED_DIRS
                     if os.path.isdir(os.path.join(wt_dir, d))]
    res["risk"] = bool(risk["risk"] or _plat_present)
    if not res["risk"]:
        return res
    if not risk["risk"]:
        # 仅平台物化目录需保全：git 证据链无内容，补齐 risk 语义后继续归档。
        risk = dict(risk)
        risk["risk"] = True
        risk["platform_assets_only"] = True
    if risk.get("scan_failed"):
        # 工作区扫描失败（index.lock/索引损坏/超时/权限/守卫异常）：dirty/
        # untracked 清单不可枚举，bundle 只含已提交对象、归档无从保全未提交
        # 与未跟踪内容 → 拒绝删除保留现场（第 2 轮审查 Required#1，fail-closed：
        # 不产「空归档」假保全后放行删除）
        res["ok"] = False
        res["error"] = ("worktree scan failed: cannot enumerate "
                        "uncommitted/untracked content to archive")
        log.warning(f"worktree reset guard: refuse reset, worktree scan failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}")
        return res

    archived_at = datetime.now(timezone.utc).isoformat()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_dir = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"),
                              f"{stamp}-{uuid.uuid4().hex[:8]}")
    bundle_path = os.path.join(archive_dir, BUNDLE_NAME)
    try:
        _ensure_private_dir(archive_dir)
    except Exception as e:
        res["ok"] = False
        res["error"] = f"archive mkdir failed: {e}"
        return res

    # bundle 只打包远端引用不可达的提交：已推送历史在父仓共享对象库始终可取，重复
    # 打包整段历史会让每份归档随仓库历史增长；没有可打包提交时提交链无内容可保
    # （dirty/untracked 另有补丁与快照保全），跳过而不产空 bundle（git 拒绝空
    # bundle）。rev-list 失败（None）按未知处理，退回全量 bundle。同一份
    # unpushed_commits 结果同时写进记录，保证 unpushed_count 与 bundle 范围一致。
    _unpushed = unpushed_commits(wt_dir, token=token)
    unpushed = None if _unpushed is None else len(_unpushed)
    if unpushed is not None:
        risk = dict(risk)
        risk["unpushed_count"] = unpushed
        risk["lost_commits"] = _unpushed[:_MAX_LOST_COMMITS] if unpushed else []
    bundle_created = False
    bundle_scope = ""
    if unpushed == 0:
        res["bundle_skipped"] = "no_unpushed_commits"
    else:
        incremental = unpushed is not None
        ok, err = bundle_create(wt_dir, bundle_path, token=token,
                                exclude_remotes=incremental)
        if not ok:
            res["ok"] = False
            res["error"] = f"bundle create failed: {err}"
            return res
        bundle_created = True
        bundle_scope = "unpushed" if incremental else "head"
        _chmod_private(bundle_path)
        if not bundle_verify(wt_dir, bundle_path, token=token):
            res["ok"] = False
            res["error"] = "bundle verify failed"
            return res

    # 未提交改动：bundle 只含已提交对象，`git diff HEAD --binary` 单独保全。
    # dirty 非空说明存在 tracked 未提交改动：diff 执行失败（None/非零返回码）
    # 或输出为空 = 补丁未保全 → 拒绝删除（第 2 轮审查 Required#2：不留空的
    # dirty_patch 后 ok=True 删除 = 归档链 fail-open）。
    dirty_patch = ""
    if risk["dirty"]:
        r = _run_git(["-C", wt_dir, "diff", "HEAD", "--binary"], token=token)
        if r is None or r.returncode != 0 or not (r.stdout or "").strip():
            res["ok"] = False
            res["error"] = (f"dirty diff failed: {len(risk['dirty'])} tracked "
                            f"path(s) with uncommitted changes not archived")
            log.warning(f"worktree reset guard: dirty diff failed "
                        f"{repo_key} issue={issue_num} agent={agent_type} "
                        f"-> refuse reset")
            return res
        dirty_patch = os.path.join(archive_dir, DIRTY_PATCH_NAME)
        try:
            with open(dirty_patch, "w", encoding="utf-8") as f:
                f.write(r.stdout)
            _chmod_private(dirty_patch)
        except Exception as e:
            res["ok"] = False
            res["error"] = f"dirty patch write failed: {e}"
            return res

    snap_files, snap_skipped, snap_excluded = _snapshot_untracked(
        wt_dir, archive_dir, risk["untracked"],
        overflow=risk.get("untracked_overflow") or 0)
    plat_entries, plat_err = _snapshot_platform_assets(wt_dir, archive_dir)
    if plat_err:
        res.update({"ok": False, "archive_dir": archive_dir,
                    "bundle_path": bundle_path, "error": plat_err})
        log.warning(f"worktree reset guard: platform snapshot incomplete {repo_key} "
                    f"issue={issue_num} agent={agent_type} -> refuse reset")
        return res
    record = _build_reset_record(risk, repo_key, issue_num, agent_type,
                                 bundle_path, dirty_patch, snap_files, snap_skipped,
                                 archived_at, reason, task_id,
                                 snap_excluded=snap_excluded,
                                 bundle_created=bundle_created,
                                 bundle_scope=bundle_scope)
    record["platform_assets"] = plat_entries
    record["platform_snapshot"] = PLATFORM_SNAPSHOT_DIR if plat_entries else ""
    # 归档时刻的基线指纹：恢复侧据此判断这份归档是否出自已被重建的基线。
    _mb, _mref, _mtip = _archive_base_identity(wt_dir, base_branch, token=token)
    if _mtip:
        record["base_branch"] = _mb
        record["base_ref"] = _mref
        record["base_tip"] = _mtip
    # Issue #6372：恢复侧据此定位 untracked 快照目录（旧记录无此字段时回退
    # bundle_path/dirty_patch 的同级目录）。
    record["archive_dir"] = archive_dir
    # Issue #7091：归档目录基名是稳定快照标识，failure_info/恢复侧据此定位。
    record["snapshot_id"] = os.path.basename(archive_dir)
    record["recovery"] = _reset_recovery(record)
    manifest_path = os.path.join(archive_dir, MANIFEST_NAME)
    if not _atomic_json_write(manifest_path, record):
        res["ok"] = False
        res["error"] = "manifest write failed"
        return res
    if snap_skipped:
        # 未跟踪内容无法完整保全（超限/拷贝失败）→ 拒绝删除，保留现场（AC-a）
        res.update({"ok": False, "skipped": snap_skipped,
                    "archive_dir": archive_dir, "bundle_path": bundle_path,
                    "record": record,
                    "error": (f"untracked snapshot incomplete: "
                              f"{len(snap_skipped)} item(s) not archived")})
        log.warning(f"worktree reset guard: archive incomplete {repo_key} "
                    f"issue={issue_num} agent={agent_type} "
                    f"untracked={risk['untracked_count']} "
                    f"skipped={len(snap_skipped)} -> refuse reset")
        return res

    # 机器可读最新记录（下一轮任务派发读取注入）
    record_path = reset_record_path(repo_key, issue_num, agent_type)
    if not _atomic_json_write(record_path, record):
        res["ok"] = False
        res["error"] = "reset record write failed"
        return res

    res.update({"archived": True, "archive_dir": archive_dir,
                "bundle_path": record["bundle_path"], "record_path": record_path,
                "snapshot_id": record.get("snapshot_id", ""),
                "record": record, "bundle_created": bundle_created,
                "bundle_scope": bundle_scope})
    _record_bundle_archive_notice(
        repo_key, issue_num, agent_type, task_id, archive_dir,
        bundle_created, record["bundle_path"],
        risk["unpushed_count"], len(risk["dirty"]), len(risk["untracked"]))
    try:
        _size_mb = (round(os.path.getsize(bundle_path) / (1024 * 1024), 1)
                    if bundle_created else 0)
    except OSError:
        _size_mb = 0
    log.warning(
        f"worktree reset guard: archived {repo_key} issue={issue_num} "
        f"agent={agent_type} unpushed={risk['unpushed_count']} "
        f"dirty={len(risk['dirty'])} untracked={len(risk['untracked'])} "
        f"size_mb={_size_mb} bundle={bundle_scope or 'skipped'} "
        f"reason={record['reset_reason']} -> {record['bundle_path'] or archive_dir}")
    return res


def archive_worktree_before_reset(wt_dir: str, repo_key: str, issue_num,
                                  agent_type: str, token: str = "",
                                  base_branch: str = "", reason: str = "",
                                  task_id: str = "") -> dict:
    """重置前归档（公开入口）：在 impl 之上统一做「失败不留残档 + 保留裁剪」。

    QA #2098 F2：裁剪原先只在归档成功路径执行，快照不完整（超大文件/拷贝失败）时
    直接 return，反复重试会每轮新建一份永不裁剪的归档目录 —— 正是 2026-11-24
    事故的形态。这里改为所有出口统一收口：

    - 失败（ok=False）：删除本次新建的 archive_dir（残档无保全价值，manifest 已
      记录失败原因），再执行该 issue 的保留裁剪；
    - 成功：保留最新 N 份（GRAPE_WORKTREE_ARCHIVE_KEEP 可调），再按单仓
      archive 总量水位淘汰最老快照（每 issue 最新一份受保护）；
    - 裁剪异常只告警，不影响归档结论（保全语义优先）。
    """
    res = _archive_worktree_before_reset_impl(
        wt_dir, repo_key, issue_num, agent_type, token=token,
        base_branch=base_branch, reason=reason, task_id=task_id)
    _archive_dir = str(res.get("archive_dir") or "")
    if _archive_dir:
        try:
            if not res.get("ok"):
                shutil.rmtree(_archive_dir, ignore_errors=True)
                res["discarded_archive_dir"] = _archive_dir
                res["archive_dir"] = ""
            res["pruned"] = _prune_archive_snapshots(os.path.dirname(_archive_dir))
            if res.get("ok"):
                _wm_pruned, _wm_failed, _wm_total = _prune_archive_to_watermark(
                    reset_archive_root(repo_key))
                res["watermark_pruned"] = _wm_pruned
                res["watermark_bytes"] = _wm_total
                if _wm_failed:
                    res["watermark_failed"] = _wm_failed
        except Exception as e:  # noqa: BLE001 - 清理失败不影响归档结论
            log.warning(f"worktree reset guard: archive cleanup failed {_archive_dir}: {e}")
    return res


def load_reset_record(repo_key: str, issue_num, agent_type: str) -> dict | None:
    """读取该 (repo, issue, agent) 的最新重置记录；缺失/损坏返回 None。"""
    try:
        with open(reset_record_path(repo_key, issue_num, agent_type),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_deferred_reset_record(repo_key: str, issue_num, agent_type: str,
                               pr_number="") -> dict:
    """读取该工位的推迟重置记录；缺失/损坏返回空 dict。

    Issue #6508：同 Issue 不同 PR 是不同工位，推迟记录文件名带 PR 维度，读取必须
    用同一维度，否则 PR 工位读不到自己的推迟事实。
    """
    try:
        with open(deferred_reset_record_path(repo_key, issue_num, agent_type,
                                             pr_number=pr_number),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def latest_worktree_archive_evidence(repo_key: str, issue_num, agent_type: str,
                                     pr_number="", worktree: str = "") -> dict:
    """重置/回收之后交付物可恢复位置的取证（Issue #7091）。

    回答「交付物在哪」：仅当归档目录仍在磁盘上时才返回 ``archive_path``/
    ``snapshot_id``（``_prune_archive_snapshots`` 与 sweeper 保留策略会删除旧快照，
    返回已删除路径等于虚构可恢复位置）；推迟重置的工位给出 ``reset_deferred`` 并
    按 PR 维度判定原树是否仍在；两处都无 → 返回空 dict（不虚构）。

    ``pr_number`` 与调用方使用的工位维度一致：推迟记录与 worktree 目录均按 PR 隔离，
    缺 PR 会把现存 PR 工位误判为不存在。``worktree`` 缺省时按同一维度推导。
    """
    ev = {"worktree_preserved": False, "archive_path": "", "snapshot_id": "",
          "archived_at": "", "reset_reason": "", "reset_deferred": False}
    rec = load_reset_record(repo_key, issue_num, agent_type) or {}
    if rec:
        archive_dir = str(rec.get("archive_dir") or "")
        # 只承认仍存在、且仍是一份快照目录的归档；被裁剪/清空的不算可恢复位置。
        if archive_dir and os.path.isdir(archive_dir):
            ev["archive_path"] = archive_dir
            ev["snapshot_id"] = str(rec.get("snapshot_id") or "")
            ev["archived_at"] = str(rec.get("archived_at") or "")
            ev["reset_reason"] = str(rec.get("reset_reason") or "")
    deferred = load_deferred_reset_record(repo_key, issue_num, agent_type,
                                          pr_number=pr_number)
    if deferred.get("reset_deferred"):
        ev["reset_deferred"] = True
        ev["reset_reason"] = ev["reset_reason"] or str(deferred.get("reason") or "")
    if not worktree:
        try:
            from src.domains.runtime.engine.repogit import issue_dir_for
            worktree = issue_dir_for(repo_key, agent_type, issue_num,
                                     pr_number=pr_number)
        except Exception:  # noqa: BLE001 - 推导失败按未知处理，不阻断取证
            worktree = ""
    if worktree and os.path.isdir(worktree):
        ev["worktree_preserved"] = True
    if not (ev["worktree_preserved"] or ev["archive_path"]
            or ev["reset_deferred"]):
        return {}
    return ev


def mark_archive_stale(repo_key: str, issue_num, agent_type: str,
                       reason: str = "", manifest_path: str = "") -> bool:
    """把重置记录标记为「归档作废」（归档出自已被重建的基线）。

    恢复侧放弃归档找回时调用。标记后 `inject_reset_context` 不再给出
    `git reset --hard FETCH_HEAD` 的恢复指引 —— 那条路会把工作区拉回旧线。
    """
    from datetime import datetime, timezone
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if not rec:
        return False
    rec["archive_stale"] = True
    rec["archive_stale_reason"] = reason or "archive_baseline_rewritten"
    rec["archive_stale_at"] = datetime.now(timezone.utc).isoformat()
    ok = _atomic_json_write(reset_record_path(repo_key, issue_num, agent_type), rec)
    if manifest_path:
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            manifest["archive_stale"] = True
            manifest["archive_stale_reason"] = rec["archive_stale_reason"]
            manifest["archive_stale_at"] = rec["archive_stale_at"]
            _atomic_json_write(manifest_path, manifest)
        except Exception as e:  # noqa: BLE001 - manifest 缺失不影响记录侧结论
            log.warning(f"worktree reset guard: mark manifest stale failed "
                        f"{manifest_path}: {e}")
    return bool(ok)


def mark_reset_record_consumed(repo_key: str, issue_num, agent_type: str,
                               task_id: str = "") -> bool:
    """标记记录已被某轮任务消费（`consumed_at` / `consumed_by_task`）。

    记录只用于「告知下一轮」，告知过即失效：否则同一 (repo, issue, agent) 之后
    每一轮都会注入「worktree 已被重置 + git reset --hard FETCH_HEAD」提示与
    env，多轮任务 prompt 持续膨胀，且 Agent 照抄恢复命令会丢弃当轮未提交改动。
    归档目录内 manifest 不受影响（永久归档证据保留）。
    """
    from datetime import datetime, timezone
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if not rec:
        return False
    rec["consumed_at"] = datetime.now(timezone.utc).isoformat()
    rec["consumed_by_task"] = task_id or ""
    path = reset_record_path(repo_key, issue_num, agent_type)
    if not _atomic_json_write(path, rec):
        log.warning(f"worktree reset guard: mark record consumed failed {path}")
        return False
    log.info(f"worktree reset guard: record consumed "
             f"(repo={repo_key} issue={issue_num} agent={agent_type} task={task_id})")
    return True


def _parse_issue_segment(parts: list) -> tuple:
    """按尾部布局锚定解析 `issues/<segment>`（Issue #3441）。

    返回 (issue_segment, identity_parts, legacy)：
    - 同 Issue 多 PR `{...}/issues/{segment}/pr-<p>/{agent}`：
      `parts[-4] == "issues"` 且 `parts[-2].startswith("pr-")`（Issue #3375）；
    - 新 `{...}/issues/{segment}/{agent}`：`parts[-3] == "issues"`；
    - 过渡期 `{...}/issues/{segment}`：`parts[-2] == "issues"`。

    仅从路径尾部锚定，避免路径中更早出现的名为 `issues` 的目录/仓库段被误取；
    `pr-<p>` 分支须先于通用 `issues/{segment}/{agent}` 判定，否则会把 PR 维度
    目录名误当作 Issue 标识。不匹配 → (None, [], False)。`identity_parts` 为
    `issues` 之前的部分。
    """
    if (len(parts) >= 4 and parts[-4] == "issues"
            and parts[-2].startswith("pr-")):
        return parts[-3], parts[:-4], False
    if len(parts) >= 3 and parts[-3] == "issues":
        return parts[-2], parts[:-3], False
    if len(parts) >= 3 and parts[-2] == "issues":
        return parts[-1], parts[:-3], True
    return None, [], False


def parse_issue_workdir(path: str, workspace_dir: str = "") -> tuple:
    """从 issue workdir 绝对路径解析 (repo_key, issue_num, agent_type)。

    支持结构：
    - 新 `{provider}/{owner}/{repo}/issues/{n}/{agent}`；
    - 同 Issue 多 PR `{provider}/{owner}/{repo}/issues/{n}/pr-<p>/{agent}`（Issue #3375）；
    - issue-less PR `{provider}/{owner}/{repo}/prs/<p>/{agent}`（Issue #3375）；
    - 旧 `{owner}/{repo}/issues/{n}/{agent}`（provider 回退 gitcode）；
- 过渡期旧 `{repo}/{agent}/issues/{n}`（cleanup._zombie_issue_dirs 仍扫描该布局，
      不解析会绕开保全闸直接 rmtree）。
    非该形态 / 非 git agent / 过渡期旧布局与同 Issue 多 PR 布局的非数字 issue 号
    → ("", "", "")；新 `issues/{segment}/{agent}` 布局允许字符串标识（PR 订阅伪
    id、Gitee 字符串 Issue 标识），与 `extract_workdir_issue_num` 同口径。
    """
    from src.domains.runtime.engine.repogit import is_git_agent
    try:
        from src.kernel.config import WORKSPACE_DIR
        ws = os.path.abspath(workspace_dir or WORKSPACE_DIR)
        rel = os.path.relpath(os.path.abspath(path), ws)
        if rel.startswith(".."):
            return "", "", ""
        parts = rel.split(os.sep)
        if (len(parts) >= 6 and parts[-4] == "issues"
                and parts[-2].startswith("pr-")):
            # {..}/issues/{n}/pr-<p>/{agent}
            agent, issue_part = parts[-1], parts[-3]
            identity = parts[:-4]
            if not issue_part.isdigit():
                return "", "", ""
        elif len(parts) >= 4 and parts[-3] == "prs":
            # issue-less PR {..}/prs/<p>/{agent}
            agent, issue_part = parts[-1], parts[-2]
            identity = parts[:-3]
            if not issue_part.isdigit():
                return "", "", ""
        else:
            issue_part, identity, legacy = _parse_issue_segment(parts)
            if issue_part is None:
                return "", "", ""
            # 新布局 {..}/issues/{n}/{agent}；过渡期旧布局 {repo}/{agent}/issues/{n}
            agent = parts[-3] if legacy else parts[-1]
            if legacy and not issue_part.isdigit():
                return "", "", ""
        if not is_git_agent(agent):
            return "", "", ""
        if len(identity) == 3:
            provider, owner, repo = identity
        elif len(identity) == 2:
            provider, owner, repo = "gitcode", identity[0], identity[1]
        else:
            return "", "", ""
        if not provider or not owner or not repo or not issue_part:
            return "", "", ""
        return f"{provider}:{owner}/{repo}", issue_part, agent
    except Exception:
        return "", "", ""


# Issue #3441：合成 Issue 标识前缀（autopilot 远端派发用仓库级 cwd，无 issues 段）
_SYNTHETIC_ISSUE_PREFIXES = ("autopilot-",)


def parse_workdir_pr(path: str, workspace_dir: str = "") -> str:
    """workdir 路径中的 PR 号：`issues/<n>/pr-<p>/<agent>` → `<p>`，其余空串。

    Issue #6508：推迟记录按「Issue+PR」工位分文件。僵尸 TTL 直接删目录后需据此定位
    并清除对应记录；不取路径上的 PR 维度会清错同 Issue 其它 PR 工位的记录。
    """
    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.pr_scope import normalize_pr_number
        ws = os.path.abspath(workspace_dir or WORKSPACE_DIR)
        rel = os.path.relpath(os.path.abspath(path), ws)
        if rel.startswith(".."):
            return ""
        parts = rel.split(os.sep)
        if len(parts) >= 5 and parts[-2].startswith("pr-"):
            return normalize_pr_number(parts[-2][3:])
    except Exception:
        return ""
    return ""


def extract_workdir_issue_num(path: str) -> str:
    """从 workdir 路径提取 `issues/<segment>` 段中的 Issue 标识（Issue #3441）。

    兼容新布局 {provider}/{owner}/{repo}/issues/{segment}/{agent}、同 Issue 多 PR
    布局 {provider}/{owner}/{repo}/issues/{segment}/pr-<p>/{agent}（Issue #3375）
    与过渡期 {repo}/{agent}/issues/{segment}，与 parse_issue_workdir 复用同一
    `_parse_issue_segment`（尾部锚定，避免更早出现的 issues 段被误取）。
    issue-less PR 布局 {provider}/{owner}/{repo}/prs/<p>/{agent} 不含 Issue 标识
    → 返回 ''（该类任务无关联 Issue，不会进入本校验）。
    segment 取目录名原样字符串（非纯数字，与 get_agent_workdir 派生口径一致：
    PR 订阅伪 id `pr_257_default`、Gitee 字符串 Issue 标识等均可解析）。
    无法解析出标识 → 返回 ''。
    """
    try:
        raw = str(path or "").strip()
        if not raw:
            return ""
        parts = [p for p in raw.replace("\\", "/").split("/") if p]
        issue_part, _, _ = _parse_issue_segment(parts)
        return issue_part or ""
    except Exception:
        return ""


def validate_workdir_issue_consistency(cwd: str, issue_id: str,
                                       agent_type: str = "") -> tuple:
    """任务启动 fail-fast 校验：workdir 中的 Issue 标识必须与任务 Issue 标识一致。

    Issue #3441：并发 coding 任务曾共用同一 workdir 导致 HEAD/分支/提交互相污染
    （#3383 的提交父链混入 #3350 内容）。本校验在任务启动/就绪入口拦截
    「workdir 与任务 Issue 不一致」的错配派发，不静默继续。

    比较口径（与 event_pipeline._issue_num_from/get_agent_workdir 一致）：
    - 任务标识 = issue_id 去掉前导 `#` 后的字符串（不提取数字，兼容
      PR 订阅伪 id `pr_257_default` 与字符串 Issue 标识）；
    - workdir 标识 = `issues/<segment>` 目录名原样字符串；
    - 二者按字符串相等比较。

    返回 (ok: bool, message: str)：
    - 任务无 Issue 标识（push/#0 等非 Issue 任务）→ (True, "") 不校验；
    - 任务标识为合成键（`autopilot-<letters>`，autopilot 远端派发用仓库级 cwd）→
      (True, "") 不校验（该链路 cwd 从来不含 issues/<segment>）；
    - workdir 根本不是 issues 布局（VOD `vod/<provider>/<repo>`、autopilot
      `issue-agent` 等既有非 Issue 目录）→ (True, "") 不校验（本闸只负责
      「同为 issues 布局但标识不同」的错配）；
    - issues 布局下解析不出 <segment> 或标识不一致 → (False, <显式错误>)。
    """
    # 与 event_pipeline._issue_num_from 同口径：仅去前导 #，按字符串比较；
    # #0/0/空 视为无关联 Issue 任务，不校验
    task_issue = str(issue_id or "").strip().lstrip("#").strip()
    if not task_issue or task_issue == "0":
        return True, ""
    # Issue #3441 复审：合成 Issue 键（autopilot 远端/广播派发）不走 issues 布局，
    # 直接跳过，避免对既有链路 fail-fast
    if task_issue.startswith(_SYNTHETIC_ISSUE_PREFIXES):
        return True, ""
    # 只校验「issues 布局」的 workdir：VOD `vod/<provider>/<repo_>`、autopilot
    # `issue-agent` 等既有非 Issue 目录不属于本闸范围（否则会误伤既有派发）
    _parts = [p for p in str(cwd or "").replace("\\", "/").split("/") if p]
    if "issues" not in _parts:
        return True, ""
    workdir_issue = extract_workdir_issue_num(cwd)
    if not workdir_issue:
        return False, (
            f"workdir issue mismatch: cannot parse issue number from workdir "
            f"'{cwd}' (expected issues/{task_issue}/... layout) but task is for "
            f"issue #{task_issue} (agent={agent_type or 'unknown'}); aborting "
            f"task start to prevent cross-issue worktree pollution "
            f"(see docs/issue-3441/workdir-pollution-baseline-rebuild.md)"
        )
    if workdir_issue != task_issue:
        return False, (
            f"workdir issue mismatch: workdir '{cwd}' belongs to issue "
            f"#{workdir_issue} but task is for issue #{task_issue} "
            f"(agent={agent_type or 'unknown'}); aborting task start to prevent "
            f"cross-issue worktree pollution "
            f"(see docs/issue-3441/workdir-pollution-baseline-rebuild.md)"
        )
    return True, ""


def _is_reclaim_ignored_path(rel_path: str) -> bool:
    """回收判定白名单：平台物化目录/租约文件不是「用户待保全改动」。"""
    p = (rel_path or "").strip().strip('"')
    if not p:
        return True
    if p in _RECLAIM_IGNORE_NAMES:
        return True
    return any(p.startswith(prefix) for prefix in _RECLAIM_IGNORE_PREFIXES)


def workspace_reclaim_guard(path: str, token: str = "",
                            now: float | None = None) -> dict:
    """Issue #6447：自动回收（巡检/僵尸兜底）前的最后一道 git status 守卫。

    返回 ``{"allow", "reason", "dirty", "untracked", "alert"}``：
    - 非 git 工作树（无 .git）→ allow=True（无版本库内容可丢，保持垃圾残留回收）；
    - 任务租约有效 → allow=False/reason=live_lease（执行态绝不回收）；
    - ``git status`` 不可读（索引损坏/权限/超时）→ allow=False/reason=scan_failed
      （无法证明可安全删除 → 保守保留）；
    - 白名单外 dirty/untracked 非空 → allow=False/reason=dirty + alert；
      平台物化目录与可重建大目录（node_modules 等）不算用户改动；
    - 干净 → allow=True。

    调用方对 allow=False 跳过回收并保留现场，由任务正常收尾或人工显式释放
    （``RECLAIM_RELEASE_HINT``）。异常一律 fail-closed（保留）。
    """
    out = {"allow": True, "reason": "", "dirty": 0, "untracked": 0, "alert": ""}
    try:
        if not path or not os.path.isdir(path):
            return out
        if not (os.path.isfile(os.path.join(path, ".git"))
                or os.path.isdir(os.path.join(path, ".git"))):
            return out
        try:
            from src.domains.runtime.engine import repogit as _rg
            if _rg.workspace_lease_live(path, now=now):
                out.update(allow=False, reason="live_lease",
                           alert=f"workspace reclaim skipped: live task lease "
                                 f"path={path}")
                log.info(out["alert"])
                return out
        except Exception:
            out.update(allow=False, reason="lease_unreadable",
                       alert=f"workspace reclaim skipped: lease unreadable "
                             f"path={path}")
            log.warning(out["alert"])
            return out
        entries = _porcelain_entries_all(path, token=token)
        if entries is None:
            out.update(allow=False, reason="scan_failed",
                       alert=f"workspace reclaim skipped: git status unreadable "
                             f"path={path}; {RECLAIM_RELEASE_HINT}")
            log.warning(out["alert"])
            return out
        dirty = untracked = 0
        for xy, rel in entries:
            if _is_reclaim_ignored_path(rel):
                continue
            if xy == "??":
                if _is_snapshot_excluded(rel):
                    continue
                untracked += 1
            else:
                dirty += 1
        out["dirty"], out["untracked"] = dirty, untracked
        if dirty or untracked:
            out.update(allow=False, reason="dirty",
                       alert=f"workspace reclaim skipped: dirty={dirty} "
                             f"untracked={untracked} path={path}; "
                             f"{RECLAIM_RELEASE_HINT}")
            log.warning(out["alert"])
        return out
    except Exception as e:
        out.update(allow=False, reason="guard_error",
                   alert=f"workspace reclaim skipped: guard error {path}: {e}")
        log.warning(out["alert"])
        return out


def reclaim_issue_workdir(path: str, reason: str = "zombie_ttl",
                          token: str = "", skip_if_dirty: bool = False,
                          now: float | None = None) -> dict:
    """僵尸/巡检 TTL 兜底删除前的统一保全处置。

    返回 ``{"allow", "reason", "bundle_path", "archive_dir", "archived_at", "error"}``：
    ``allow=True`` 才可删除；``bundle_path`` 非空表示删前已落归档——manifest 里带
    ``reset_reason``/``bundle_path``/``archived_at``，调用方据此把「清理动作」追溯到
    归档位置（Issue #6875）。

    - 非 git 工作树（无 .git）→ allow=True（无版本库内容可丢，保持垃圾残留回收）；
    - ``skip_if_dirty``（Issue #6447）：先过 ``workspace_reclaim_guard``，租约有效 /
      dirty / untracked / status 不可读 → allow=False 保留现场；
    - 含 .git 但无法解析归属（布局未知）→ 无法证明其无未推送内容，保守保留
      + log.warning（宁可残留，不可静默 rmtree 掉带 .git 的现场）；
    - 解析成功 → ``archive_worktree_before_reset``（未推送提交/未提交改动先归档；
      归档失败或不完整 → allow=False）；
    - 守卫自身异常 → allow=False（保守保留现场）。
    """
    out = {"allow": False, "reason": "", "bundle_path": "", "archive_dir": "",
           "archived_at": "", "error": ""}
    try:
        if not (os.path.isfile(os.path.join(path, ".git"))
                or os.path.isdir(os.path.join(path, ".git"))):
            out.update(allow=True, reason="no_git")
            return out
        if skip_if_dirty:
            decision = workspace_reclaim_guard(path, token=token, now=now)
            if not decision["allow"]:
                log.warning(f"worktree reclaim guard: keep {path} "
                            f"reason={decision['reason']}")
                out.update(allow=False, reason=decision["reason"])
                return out
        repo_key, issue_num, agent = parse_issue_workdir(path)
        if not repo_key or not issue_num or not agent:
            log.warning(f"worktree reset guard: unparsable workdir with .git, "
                        f"keep it for manual inspection: {path}")
            out.update(allow=False, reason="unparsable_workdir")
            return out
        res = archive_worktree_before_reset(path, repo_key, issue_num, agent,
                                            token=token, reason=reason)
        if res.get("risk") and not res.get("ok"):
            log.warning(f"worktree reset guard: removal refused {path}: "
                        f"{res.get('error', '')}")
            out.update(allow=False, reason="archive_incomplete",
                       error=str(res.get("error") or ""))
            return out
        record = res.get("record") or {}
        out.update(allow=True, reason=reason if res.get("archived") else "clean",
                   bundle_path=str(res.get("bundle_path") or ""),
                   archive_dir=str(res.get("archive_dir") or ""),
                   archived_at=str(record.get("archived_at") or ""))
        return out
    except Exception as e:
        log.warning(f"worktree reset guard: reclaim guard failed {path}: {e}")
        out.update(allow=False, reason="guard_error", error=str(e))
        return out


def guard_issue_workdir_removal(path: str, reason: str = "zombie_ttl",
                                token: str = "", skip_if_dirty: bool = False) -> bool:
    """``reclaim_issue_workdir`` 的布尔出口（旧调用方契约不变）。"""
    return bool(reclaim_issue_workdir(path, reason=reason, token=token,
                                      skip_if_dirty=skip_if_dirty)["allow"])


def restore_platform_assets(archive_dir: str, wt_dir: str) -> dict:
    """Issue #5044：从归档目录的 platform/ 快照恢复 .skills 等物化目录。

    返回 {"ok": bool, "restored": [...], "error": str}；快照缺失/复制失败 → ok=False。
    """
    out = {"ok": False, "restored": [], "error": ""}
    try:
        src_root = os.path.join(archive_dir, PLATFORM_SNAPSHOT_DIR)
        if not archive_dir or not os.path.isdir(src_root) or not os.path.isdir(wt_dir):
            out["error"] = "platform snapshot or target dir missing"
            return out
        names = [n for n in PLATFORM_MATERIALIZED_DIRS
                 if os.path.isdir(os.path.join(src_root, n))]
        if not names:
            out["error"] = "platform snapshot empty"
            return out
        for name in names:
            shutil.copytree(os.path.join(src_root, name),
                            os.path.join(wt_dir, name),
                            symlinks=True, dirs_exist_ok=True)
            out["restored"].append(name)
        out["ok"] = True
        log.info(f"worktree reset guard: platform assets restored {archive_dir} -> "
                 f"{wt_dir} (dirs={', '.join(out['restored'])})")
        return out
    except Exception as e:
        out["error"] = str(e)
        log.warning(f"worktree reset guard: platform restore failed {archive_dir}: {e}")
        return out


def mark_worktree_restored(repo_key: str, issue_num, agent_type: str,
                           head: str = "", bundle_path: str = "",
                           source: str = "bundle") -> bool:
    """Issue #2281：记录「新回合已自动找回上一轮未推送 commit」。

    ensure_issue_worktree 重建成功恢复后调用：把 auto_restored/auto_restored_at/
    auto_restored_head/auto_restored_source 写回最新重置记录，使
    inject_reset_context 能区分「已找回（只需重试 push）」与「仍未找回（需手工
    fetch+reset）」，同时保留 lost_commits/bundle_path 作为审计依据。

    source: "bundle"（从归档 bundle fetch+reset）/ "branch"（分支 ref 复用）。
    """
    from datetime import datetime, timezone
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if not rec:
        return False
    rec["auto_restored"] = True
    rec["auto_restored_at"] = datetime.now(timezone.utc).isoformat()
    rec["auto_restored_head"] = head or ""
    rec["auto_restored_source"] = source or "bundle"
    if bundle_path:
        rec["auto_restored_bundle"] = bundle_path
    path = reset_record_path(repo_key, issue_num, agent_type)
    if not _atomic_json_write(path, rec):
        log.warning(f"worktree reset guard: mark auto-restored failed {path}")
        return False
    log.info(f"worktree reset guard: worktree auto-restored ({rec['auto_restored_source']}) "
             f"(repo={repo_key} issue={issue_num} agent={agent_type} head={head[:12]})")
    return True


def mark_platform_assets_restored(repo_key: str, issue_num, agent_type: str,
                                  dirs: list, snapshot: str = "") -> bool:
    """Issue #5044：把「已从快照恢复平台物化目录」写回最新重置记录。

    恢复发生在 ensure_issue_worktree 重建工作区之后；写回记录让下一轮可区分
    「.skills 已找回」与「仍未找回」，并提供审计依据。失败仅告警。
    """
    from datetime import datetime, timezone
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if not rec:
        return False
    rec["platform_assets_restored"] = list(dirs or [])
    rec["platform_assets_restored_at"] = datetime.now(timezone.utc).isoformat()
    rec["platform_assets_restored_from"] = snapshot or ""
    path = reset_record_path(repo_key, issue_num, agent_type)
    if not _atomic_json_write(path, rec):
        log.warning(f"worktree reset guard: mark platform restore failed {path}")
        return False
    log.info(f"worktree reset guard: platform assets restored "
             f"(repo={repo_key} issue={issue_num} agent={agent_type} "
             f"dirs={', '.join(dirs or [])})")
    return True


# Issue #5266：reset 恢复链路在「回放红线 commit」之后对账 archive dirty.patch。
# 回执写回最新重置记录（机器可读）+ 归档 manifest（永久取证），并在下一轮
# inject_reset_context 注入结构化行动项（不再仅依赖 GRAPE_WORKTREE_RESET_INFO
# 里的一次性 notice，Agent 无需解析环境变量即可获知待 apply / 已 applied / 冲突）。
DIRTY_PATCH_RECONCILE_KEY = "dirty_patch_reconcile"


def _dirty_patch_files(patch_path: str) -> list:
    """从 unified diff 的 `diff --git a/X b/Y` 行解析受影响的仓内路径（去重保序）。"""
    files: list = []
    seen = set()
    try:
        with open(patch_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.startswith("diff --git "):
                    continue
                parts = line.strip().split(" ")
                if len(parts) < 4:
                    continue
                b = parts[3]
                rel = b[2:] if b.startswith("b/") else b
                if rel and rel not in seen:
                    seen.add(rel)
                    files.append(rel)
    except Exception as e:  # noqa: BLE001 - 解析失败不阻断对账
        log.warning(f"worktree reset guard: dirty patch parse failed {patch_path}: {e}")
    return files


def _iter_repo_issue_archive_dirs(repo_key: str, issue_num) -> list:
    """该 Issue 归档根下的候选归档目录绝对路径（不保证含 manifest）。"""
    root = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
    try:
        if not os.path.isdir(root):
            return []
        return [os.path.join(root, name) for name in os.listdir(root)
                if os.path.isdir(os.path.join(root, name))]
    except Exception as e:  # noqa: BLE001 - 定位失败按无归档处理
        log.warning(f"worktree reset guard: archive dir scan failed "
                    f"{repo_key} issue={issue_num}: {e}")
        return []


def latest_archived_dirty_patch(repo_key: str, issue_num, agent_type: str = "") -> str:
    """该 (repo, issue, agent) 最近一次归档的 dirty.patch 路径；无归档返回 ""。

    优先读重置记录的 dirty_patch 字段；记录缺失/路径被清理时回退扫描
    archive/{issue}/*/dirty.patch 取 mtime 最新者（与 latest_archived_bundle 同口径）。
    """
    try:
        rec = load_reset_record(repo_key, issue_num, agent_type) if agent_type else None
        if rec and rec.get("dirty_patch"):
            p = rec["dirty_patch"]
            if os.path.isfile(p):
                return p
        cands = []
        for ad in _iter_repo_issue_archive_dirs(repo_key, issue_num):
            p = os.path.join(ad, DIRTY_PATCH_NAME)
            if os.path.isfile(p):
                cands.append((os.path.getmtime(p), p))
        return max(cands)[1] if cands else ""
    except Exception as e:  # noqa: BLE001 - 查找失败按无补丁处理
        log.warning(f"worktree reset guard: dirty patch lookup failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")
        return ""


def _collect_conflict_files(wt_dir: str, files: list) -> list:
    """`git apply --reject` 会为失败 hunk 生成 `<file>.rej`；据此识别冲突文件。"""
    out = []
    for rel in files:
        if os.path.isfile(os.path.join(wt_dir, rel + ".rej")):
            out.append(rel)
    return out


def _files_equal(a: str, b: str) -> bool:
    """两文件内容是否一致（上下文管理器关闭句柄）。"""
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except Exception:
        return False


def _snapshot_worktree_paths(wt_dir: str, files: list):
    """3way apply 前快照受影响文件字节；不可安全快照（目录/读取失败）→ None。"""
    snap = {}
    for rel in files:
        dst = os.path.join(wt_dir, rel)
        try:
            if os.path.isfile(dst):
                with open(dst, "rb") as f:
                    snap[rel] = (True, f.read())
            elif os.path.exists(dst):
                return None
            else:
                snap[rel] = (False, b"")
        except Exception as e:  # noqa: BLE001 - 无法快照则放弃 3way，退回 --reject
            log.warning(f"worktree reset guard: cannot snapshot {rel}: {e}")
            return None
    return snap


def _restore_worktree_paths(wt_dir: str, snap: dict) -> list:
    """把 3way 失败时改动过的受影响文件回滚到 apply 前状态。"""
    failed = []
    for rel, (existed, data) in snap.items():
        dst = os.path.join(wt_dir, rel)
        try:
            if existed:
                os.makedirs(os.path.dirname(dst) or wt_dir, exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(data)
            elif os.path.isfile(dst):
                os.remove(dst)
        except Exception as e:  # noqa: BLE001 - 单文件回滚失败登记后继续
            failed.append(rel)
            log.warning(f"worktree reset guard: rollback {rel} failed: {e}")
    return failed


def _git_index_path(wt_dir: str, token: str = "") -> str:
    """该 worktree 的 index 文件路径（worktree/linked worktree 均适用）。"""
    from src.domains.runtime.engine.repogit import _run_git
    cp = _run_git(["-C", wt_dir, "rev-parse", "--git-path", "index"], token=token)
    if cp is None or cp.returncode != 0:
        return ""
    p = (cp.stdout or "").strip()
    if not p:
        return ""
    return p if os.path.isabs(p) else os.path.join(wt_dir, p)


def _restore_index(index_path: str, index_bytes: bytes) -> None:
    """原子回写 index 文件（3way 失败会留下 UU 冲突项）。"""
    if not index_path or index_bytes is None:
        return
    tmp = index_path + ".reconcile-restore"
    with open(tmp, "wb") as f:
        f.write(index_bytes)
    os.replace(tmp, index_path)


def _unstage_paths(wt_dir: str, files: list, token: str = "") -> None:
    """3way 成功隐含 --index，成功后解除暂存以对齐 plain apply 的工作区语义。"""
    from src.domains.runtime.engine.repogit import _run_git
    if not files:
        return
    _run_git(["-C", wt_dir, "reset", "-q", "--"] + list(files), token=token)


def _declared_changes(rec: dict) -> tuple:
    """重置记录声明的 tracked dirty / untracked 快照文件清单。"""
    rec = rec or {}
    dirty = list(rec.get("dirty") or [])
    untracked = list(rec.get("untracked_snapshot")
                     if rec.get("untracked_snapshot") is not None
                     else (rec.get("untracked") or []))
    return dirty, untracked


def _status_changed_paths(entries: list) -> set:
    """从 `git status --porcelain=v1 -z` 的 NUL 分段解析变更文件路径集合。"""
    paths = set()
    i = 0
    while i < len(entries):
        e = entries[i]
        if len(e) >= 3:
            paths.add(e[3:])
            if e[0] in ("R", "C") or e[1] in ("R", "C"):
                i += 1
        i += 1
    return paths


def _declared_missing(wt_dir: str, declared_dirty: list,
                      declared_untracked: list, changed_paths: set) -> list:
    """回执声明但工作区未出现的文件（dirty 变更缺席 / untracked 文件不存在）。"""
    missing = []
    for rel in declared_dirty:
        if rel not in changed_paths:
            missing.append(rel)
    for rel in declared_untracked:
        if rel not in changed_paths and not os.path.isfile(
                os.path.join(wt_dir, rel)):
            missing.append(rel)
    return missing


def _persist_reconcile(repo_key: str, issue_num, agent_type: str, key: str,
                       receipt: dict, artifact_path: str = "") -> None:
    """把对账回执写回最新重置记录（下一轮 inject 读取）与归档 manifest（永久取证）。"""
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if rec:
        rec[key] = dict(receipt)
        path = reset_record_path(repo_key, issue_num, agent_type)
        if not _atomic_json_write(path, rec):
            log.warning(f"worktree reset guard: write {key} receipt failed {path}")
    _pp = artifact_path or str(receipt.get("patch_path") or "")
    if _pp:
        manifest = os.path.join(os.path.dirname(_pp), MANIFEST_NAME)
        try:
            if os.path.isfile(manifest):
                with open(manifest, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data[key] = dict(receipt)
                    _atomic_json_write(manifest, data)
        except Exception as e:  # noqa: BLE001 - manifest 取证失败不影响对账结论
            log.warning(f"worktree reset guard: write {key} to manifest failed "
                        f"{manifest}: {e}")


def _persist_dirty_patch_reconcile(repo_key: str, issue_num, agent_type: str,
                                   receipt: dict, patch_path: str = "") -> None:
    """dirty.patch 对账回执落记录 + manifest（Issue #5266 兼容入口）。"""
    _persist_reconcile(repo_key, issue_num, agent_type, DIRTY_PATCH_RECONCILE_KEY,
                       receipt, patch_path or str(receipt.get("patch_path") or ""))


def reconcile_archived_dirty_patch(wt_dir: str, repo_key: str, issue_num,
                                   agent_type: str = "", token: str = "") -> dict:
    """Issue #5266：重置回放红线提交后，自动对账 archive 的 dirty.patch。

    在 ``ensure_issue_worktree`` 完成红线 commit 回放（bundle fetch+reset / 分支 ref
    复用）之后调用，对恢复后的工作区尝试应用归档的未提交改动：

    - 无归档 / 空补丁 / 工作区缺失 → status=skipped（幂等，零副作用）；
    - `git apply --reverse --check` 成功 → 说明改动已在工作区，status=skipped
      （already_applied，避免二次 apply 污染）；
    - `git apply --check` + `git apply` 成功 → status=clean（自动 apply）；
    - 否则 `git apply --reject` 保留现场（.rej / 冲突标记），status=conflict，
      conflict_files 列出冲突文件，交 Agent 决策（禁止静默丢弃）。

    返回结构化回执 {"status", "reason", "patch_path", "file_count", "files",
    "conflict_files", "applied_at"}，并写回重置记录 / 归档 manifest。
    """
    from datetime import datetime, timezone
    res = {"status": "skipped", "reason": "", "patch_path": "", "file_count": 0,
           "files": [], "conflict_files": [], "applied_at": ""}
    if not wt_dir or not os.path.isdir(wt_dir):
        res["reason"] = "no_worktree"
        return res
    patch_path = latest_archived_dirty_patch(repo_key, issue_num, agent_type)
    if not patch_path:
        res["reason"] = "no_patch"
        return res
    res["patch_path"] = patch_path
    try:
        if os.path.getsize(patch_path) == 0:
            res["reason"] = "empty_patch"
            return res
    except Exception:
        res["reason"] = "patch_unreadable"
        return res
    files = _dirty_patch_files(patch_path)
    res["files"] = files
    res["file_count"] = len(files)
    from src.domains.runtime.engine.repogit import _run_git

    # 幂等：改动已在工作区（上一次已 apply / 红线回放带出）→ 不重复应用。
    chk_rev = _run_git(["-C", wt_dir, "apply", "--reverse", "--check", patch_path],
                       token=token)
    if chk_rev is not None and chk_rev.returncode == 0:
        res["reason"] = "already_applied"
        _persist_dirty_patch_reconcile(repo_key, issue_num, agent_type, res, patch_path)
        log.info(f"worktree reset guard: dirty.patch already applied, skip "
                 f"(repo={repo_key} issue={issue_num} agent={agent_type})")
        return res

    chk = _run_git(["-C", wt_dir, "apply", "--check", patch_path], token=token)
    if chk is not None and chk.returncode == 0:
        ap = _run_git(["-C", wt_dir, "apply", patch_path], token=token)
        if ap is not None and ap.returncode == 0:
            res["status"] = "clean"
            res["reason"] = "applied"
            res["applied_at"] = datetime.now(timezone.utc).isoformat()
            _persist_dirty_patch_reconcile(repo_key, issue_num, agent_type, res, patch_path)
            log.info(f"worktree reset guard: dirty.patch auto-applied clean "
                     f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                     f"files={len(files)})")
            return res

    # Issue #6372：plain apply 的精确上下文未命中（红线回放已推进基线）时，
    # 用 `git apply --3way` 三方合并回放。`--3way --check` 不检测合并冲突
    # （git 2.34 实测可冲突补丁仍 rc=0），故不预检：先快照受影响文件与 index，
    # 直接 apply；失败时回滚工作区 + index 到 apply 前状态，再走 --reject 保留现场
    # （冲突不得污染当前工作区 / 不得残留 index UU）。
    snap = _snapshot_worktree_paths(wt_dir, files) if files else None
    index_path = ""
    index_bytes = None
    if snap is not None:
        index_path = _git_index_path(wt_dir, token=token)
        if index_path and os.path.isfile(index_path):
            try:
                with open(index_path, "rb") as f:
                    index_bytes = f.read()
            except Exception as e:  # noqa: BLE001 - 无 index 快照则放弃 3way
                log.warning(f"worktree reset guard: cannot snapshot index "
                            f"{index_path}: {e}")
                snap = None
    if snap is not None:
        tw = _run_git(["-C", wt_dir, "apply", "--3way", patch_path], token=token)
        if tw is not None and tw.returncode == 0:
            # --3way 隐含 --index，改动被暂存；解除暂存以对齐 plain apply 语义。
            _unstage_paths(wt_dir, files, token=token)
            res["status"] = "clean"
            res["reason"] = "applied_3way"
            res["applied_at"] = datetime.now(timezone.utc).isoformat()
            _persist_dirty_patch_reconcile(repo_key, issue_num, agent_type, res, patch_path)
            log.info(f"worktree reset guard: dirty.patch auto-applied 3way "
                     f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                     f"files={len(files)})")
            return res
        _rollback = _restore_worktree_paths(wt_dir, snap)
        try:
            _restore_index(index_path, index_bytes)
        except Exception as e:  # noqa: BLE001 - index 回滚失败仅告警，--reject 仍尽力保留
            log.warning(f"worktree reset guard: index rollback failed "
                        f"{index_path}: {e}")
        log.info(f"worktree reset guard: 3way failed, rolled back to pre-apply "
                 f"state (repo={repo_key} issue={issue_num} "
                 f"agent={agent_type} rollback_failed={len(_rollback)})")

    # 冲突：--reject 尽量应用可行 hunk，失败 hunk 留 .rej，保留现场交 Agent 决策。
    rej = _run_git(["-C", wt_dir, "apply", "--reject", patch_path], token=token)
    _err = ((rej.stderr if rej is not None else "") or "").strip()
    conflict_files = _collect_conflict_files(wt_dir, files) or list(files)
    res["status"] = "conflict"
    res["reason"] = (f"apply_conflict: {_err[:300]}" if _err else "apply_conflict")
    res["conflict_files"] = conflict_files
    res["applied_at"] = datetime.now(timezone.utc).isoformat()
    _persist_dirty_patch_reconcile(repo_key, issue_num, agent_type, res, patch_path)
    log.warning(f"worktree reset guard: dirty.patch conflict, scene kept "
                f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                f"conflict_files={', '.join(conflict_files)})")
    return res


UNTRACKED_RECONCILE_KEY = "untracked_reconcile"
RESTORE_VERIFY_KEY = "restore_verify"


def _record_archive_dir(rec: dict, repo_key: str, issue_num, agent_type: str = "") -> str:
    """重置记录对应的归档目录；旧记录无 archive_dir 时回退同级目录或扫描。"""
    _d = str((rec or {}).get("archive_dir") or "")
    if _d and os.path.isdir(_d):
        return _d
    for key in ("bundle_path", "dirty_patch"):
        _p = str((rec or {}).get(key) or "")
        if _p:
            _d = os.path.dirname(_p)
            if os.path.isdir(_d):
                return _d
    cands = []
    try:
        for ad in _iter_repo_issue_archive_dirs(repo_key, issue_num):
            mp = os.path.join(ad, MANIFEST_NAME)
            if not os.path.isfile(mp):
                continue
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if agent_type and str(data.get("agent") or "") != agent_type:
                continue
            cands.append((os.path.getmtime(ad), ad))
    except Exception as e:  # noqa: BLE001 - 定位失败按无归档处理
        log.warning(f"worktree reset guard: archive dir lookup failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")
    return max(cands)[1] if cands else ""


def reconcile_archived_untracked(wt_dir: str, repo_key: str, issue_num,
                                 agent_type: str = "", token: str = "") -> dict:
    """Issue #6372：回放归档 untracked 快照到恢复后的工作区。

    重置记录 ``untracked_snapshot`` 列出归档时逐文件拷贝的未跟踪文件，
    快照内容位于 ``{archive_dir}/untracked/<rel>``。恢复阶段回指分支 ref /
    bundle 只还原本地 commit，未跟踪文件不在 git 证据链内，必须单独还原。

    - 目标已存在且内容一致 → already_present（幂等，不重复覆盖）；
    - 目标已存在但内容不同 → conflict，保留当前文件，登记冲突路径（禁止静默丢弃）；
    - 快照源缺失 → missing，登记缺失路径（回执 failed，交上层显式恢复）。

    返回回执 {"status", "reason", "archive_dir", "snapshot_dir", "declared_count",
    "restored", "already_present", "conflict_files", "missing", "restored_at"}，
    并写回重置记录 / 归档 manifest。
    """
    from datetime import datetime, timezone
    res = {"status": "skipped", "reason": "", "archive_dir": "", "snapshot_dir": "",
           "declared_count": 0, "restored": [], "already_present": [],
           "conflict_files": [], "missing": [], "restored_at": ""}
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if not rec:
        res["reason"] = "no_record"
        return res
    declared = [str(x) for x in _declared_changes(rec)[1]]
    res["declared_count"] = len(declared)
    if not declared:
        res["reason"] = "no_untracked"
        return res
    archive_dir = _record_archive_dir(rec, repo_key, issue_num, agent_type)
    res["archive_dir"] = archive_dir
    snap_root = (os.path.join(archive_dir, UNTRACKED_SNAPSHOT_DIR)
                 if archive_dir else "")
    res["snapshot_dir"] = snap_root if snap_root and os.path.isdir(snap_root) else ""
    if not wt_dir or not os.path.isdir(wt_dir):
        res["status"] = "failed"
        res["reason"] = "no_worktree"
        return res
    if not snap_root or not os.path.isdir(snap_root):
        res["status"] = "failed"
        res["reason"] = "snapshot_dir_missing"
        res["missing"] = list(declared)
        _persist_reconcile(repo_key, issue_num, agent_type, UNTRACKED_RECONCILE_KEY,
                           res, os.path.join(archive_dir, MANIFEST_NAME)
                           if archive_dir else "")
        return res
    for rel in declared:
        _norm = os.path.normpath(rel)
        if os.path.isabs(_norm) or _norm == ".." or _norm.startswith(".." + os.sep):
            res["missing"].append(rel)
            continue
        src = os.path.join(snap_root, rel)
        dst = os.path.join(wt_dir, rel)
        if not os.path.isfile(src):
            res["missing"].append(rel)
            continue
        if os.path.exists(dst):
            same = os.path.isfile(dst) and _files_equal(src, dst)
            if same:
                res["already_present"].append(rel)
            else:
                res["conflict_files"].append(rel)
            continue
        try:
            os.makedirs(os.path.dirname(dst) or wt_dir, exist_ok=True)
            shutil.copy2(src, dst)
            res["restored"].append(rel)
        except Exception as e:  # noqa: BLE001 - 单文件失败登记后继续还原其余
            log.warning(f"worktree reset guard: untracked restore failed {rel}: {e}")
            res["missing"].append(rel)
    if res["conflict_files"]:
        res["status"] = "conflict"
        res["reason"] = "target_exists_with_different_content"
    elif res["missing"]:
        res["status"] = "failed"
        res["reason"] = "snapshot_file_missing"
    elif res["restored"]:
        res["status"] = "restored"
        res["reason"] = "restored"
    else:
        res["status"] = "skipped"
        res["reason"] = "already_present"
    res["restored_at"] = datetime.now(timezone.utc).isoformat()
    _persist_reconcile(repo_key, issue_num, agent_type, UNTRACKED_RECONCILE_KEY, res,
                       os.path.join(archive_dir, MANIFEST_NAME) if archive_dir else "")
    if res["status"] == "conflict":
        log.warning(f"worktree reset guard: untracked restore conflict, scene kept "
                    f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                    f"conflict_files={', '.join(res['conflict_files'])})")
    elif res["status"] == "failed":
        log.warning(f"worktree reset guard: untracked restore incomplete "
                    f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                    f"missing={', '.join(res['missing'])} snap={snap_root})")
    else:
        log.info(f"worktree reset guard: untracked restored "
                 f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                 f"restored={len(res['restored'])} "
                 f"already_present={len(res['already_present'])})")
    return res


def _restore_recovery_steps(wt_dir: str, rec: dict, archive_dir: str) -> list:
    """快照声明有改动但工作区 clean 时的可执行恢复步骤（含 archive 实际路径）。"""
    steps = []
    patch = str((rec or {}).get("dirty_patch") or "")
    if patch:
        steps.append(f"git -C {wt_dir} apply --3way {patch}")
    snap_root = (os.path.join(archive_dir, UNTRACKED_SNAPSHOT_DIR)
                 if archive_dir else "")
    if snap_root and os.path.isdir(snap_root):
        steps.append(f"cp -a {snap_root}/. {wt_dir}/")
    elif snap_root:
        steps.append(f"# untracked snapshot missing: {snap_root}")
    steps.append(f"git -C {wt_dir} status --porcelain")
    return steps


def verify_reset_restore(wt_dir: str, repo_key: str, issue_num,
                         agent_type: str = "", token: str = "") -> dict:
    """Issue #6372：恢复后以 `git status --porcelain` 核验快照是否真正回放。

    快照声明了 dirty/untracked 而工作区 clean → 判定恢复失败（仅仅回指 ref
    不等于实现已恢复）；有变更但声明的文件未逐个出现（dirty.patch 丢失而仅
    untracked 还原等）→ 同样判失败，避免 dirty 内容静默丢失。返回含 archive
    实际路径的可执行恢复步骤。无声明改动的干净 worktree → ok=True（行为不变）。
    回执写回重置记录 / manifest。
    """
    from datetime import datetime, timezone
    from src.domains.runtime.engine.repogit import _run_git
    out = {"ok": True, "reason": "", "declared_dirty": 0, "declared_untracked": 0,
           "worktree_changes": None, "archive_dir": "", "dirty_patch": "",
           "untracked_dir": "", "declared_missing": [], "recovery_steps": [],
           "verified_at": ""}
    rec = load_reset_record(repo_key, issue_num, agent_type)
    if not rec:
        out["reason"] = "no_record"
        return out
    declared_dirty, declared_untracked = _declared_changes(rec)
    declared_dirty = [str(x) for x in declared_dirty]
    declared_untracked = [str(x) for x in declared_untracked]
    out["declared_dirty"] = len(declared_dirty)
    out["declared_untracked"] = len(declared_untracked)
    if not declared_dirty and not declared_untracked:
        out["reason"] = "no_declared_changes"
        return out
    if not wt_dir or not os.path.isdir(wt_dir):
        out["ok"] = False
        out["reason"] = "no_worktree"
        return out
    archive_dir = _record_archive_dir(rec, repo_key, issue_num, agent_type)
    out["archive_dir"] = archive_dir
    patch = str(rec.get("dirty_patch") or "")
    out["dirty_patch"] = patch
    snap_root = (os.path.join(archive_dir, UNTRACKED_SNAPSHOT_DIR)
                 if archive_dir else "")
    out["untracked_dir"] = snap_root if snap_root and os.path.isdir(snap_root) else ""
    r = _run_git(["-C", wt_dir, "status", "--porcelain=v1", "-z",
                  "--untracked-files=all"], token=token)
    if r is None or r.returncode != 0:
        out["ok"] = False
        out["reason"] = "status_unreadable"
        out["recovery_steps"] = _restore_recovery_steps(wt_dir, rec, archive_dir)
    else:
        changes = [e for e in (r.stdout or "").split("\0") if e.strip()]
        out["worktree_changes"] = len(changes)
        if changes:
            missing = _declared_missing(
                wt_dir, declared_dirty, declared_untracked,
                _status_changed_paths(changes))
            if missing:
                # 有变更但声明的文件未逐个出现（如 dirty.patch 丢失、仅 untracked
                # 还原）→ 判恢复失败，避免 dirty 内容静默丢失。
                out["ok"] = False
                out["reason"] = "declared_files_missing"
                out["declared_missing"] = missing
                out["recovery_steps"] = _restore_recovery_steps(
                    wt_dir, rec, archive_dir)
            else:
                out["ok"] = True
                out["reason"] = "changes_present"
        else:
            out["ok"] = False
            out["reason"] = "snapshot_declared_but_worktree_clean"
            out["recovery_steps"] = _restore_recovery_steps(wt_dir, rec, archive_dir)
    out["verified_at"] = datetime.now(timezone.utc).isoformat()
    _persist_reconcile(repo_key, issue_num, agent_type, RESTORE_VERIFY_KEY, out,
                       os.path.join(archive_dir, MANIFEST_NAME) if archive_dir else "")
    if not out["ok"]:
        log.warning(f"worktree reset guard: restore verification FAILED "
                    f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                    f"reason={out['reason']} declared_dirty={out['declared_dirty']} "
                    f"declared_untracked={out['declared_untracked']} "
                    f"archive={archive_dir} steps={' ; '.join(out['recovery_steps'])})")
    return out


def reconcile_archived_worktree_changes(wt_dir: str, repo_key: str, issue_num,
                                        agent_type: str = "", token: str = "") -> dict:
    """Issue #6372：回指 ref 后回放 dirty.patch + untracked，并核验恢复结果。

    依次执行 dirty.patch 三方回放、untracked 快照还原、`git status` 核验，
    把「是否回放成功 + 回放文件清单 + 冲突文件 + 恢复步骤」汇总为一条回执
    （``restore_verify``）写回重置记录 / manifest，供 GRAPE_WORKTREE_RESET_INFO
    回读与日志追溯。冲突不静默丢弃：冲突路径保留现场并显式登记。
    """
    from datetime import datetime, timezone
    dirty = reconcile_archived_dirty_patch(
        wt_dir, repo_key, issue_num, agent_type, token=token)
    untracked = reconcile_archived_untracked(
        wt_dir, repo_key, issue_num, agent_type, token=token)
    verify = verify_reset_restore(
        wt_dir, repo_key, issue_num, agent_type, token=token)
    dirty_ok = (dirty.get("status") == "clean"
                or dirty.get("reason") == "already_applied"
                or dirty.get("reason") in ("no_patch", "empty_patch"))
    replayed = []
    if dirty_ok:
        replayed += list(dirty.get("files") or [])
    replayed += list(untracked.get("restored") or [])
    replayed += list(untracked.get("already_present") or [])
    conflicts = list(dirty.get("conflict_files") or [])
    conflicts += list(untracked.get("conflict_files") or [])
    replay_ok = (bool(verify.get("ok"))
                 and not conflicts
                 and untracked.get("status") != "failed"
                 and dirty.get("status") != "conflict")
    receipt = dict(verify)
    receipt.update({
        "replay_ok": replay_ok,
        "replayed_files": replayed,
        "conflict_files": conflicts,
        "dirty_patch": dirty,
        "untracked": untracked,
        "archive_dir": (verify.get("archive_dir")
                        or untracked.get("archive_dir") or ""),
        "replayed_at": datetime.now(timezone.utc).isoformat(),
    })
    archive_dir = receipt["archive_dir"]
    _persist_reconcile(repo_key, issue_num, agent_type, RESTORE_VERIFY_KEY, receipt,
                       os.path.join(archive_dir, MANIFEST_NAME) if archive_dir else "")
    if not replay_ok:
        log.warning(f"worktree reset guard: worktree restore incomplete "
                    f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                    f"replay_ok={replay_ok} conflicts={', '.join(conflicts)} "
                    f"verify={verify.get('reason')} "
                    f"steps={' ; '.join(verify.get('recovery_steps') or [])})")
    elif replayed:
        log.info(f"worktree reset guard: worktree restore replayed "
                 f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                 f"files={len(replayed)})")
    return receipt


def inject_reset_context(task: dict, env: dict, prompt: str) -> tuple:
    """下一轮任务注入重置告知（worker _execute_task / direct_executor 调用）。

    读该 (repo_key, issue, agent) 的最新重置记录，命中且未被消费：
    - env 注入 `GRAPE_WORKTREE_RESET=true` + `GRAPE_WORKTREE_RESET_INFO=<record JSON>`
      （机器可读，AC-b）；
    - prompt 追加显式提示块：本地实现已归档、不可假定仍在 worktree、恢复命令
      与「仅当本轮工作区无改动时才执行恢复」的前置条件；
    - Issue #2281：记录带 auto_restored=true（ensure_issue_worktree 已从 bundle
      找回）时，提示块改为「已自动找回、只需重试 push」，不再引导手工 reset；
    - 注入后立即标记 consumed（同一记录只告知一次，避免每轮重复注入/reset 误用）。
    无记录 / 已消费 / 非 git agent → 原样返回（零副作用）。返回 (prompt, injected)。
    """
    try:
        from src.domains.runtime.engine.repogit import issue_num_from, is_git_agent
        rk = (task or {}).get("repo_key") or ""
        ag = (task or {}).get("agent_type") or ""
        num = issue_num_from((task or {}).get("issue_id") or "")
        if not rk or not num or not is_git_agent(ag):
            return prompt, False
        record = load_reset_record(rk, num, ag)
        if not record or not record.get("worktree_reset"):
            return prompt, False
        if record.get("consumed_at"):
            # 已告知过（同一记录只注入一次）→ 不再重复污染 prompt/env
            return prompt, False
        if record.get("archive_stale"):
            # 归档出自已被重建的基线：不再注入 reset 指引（会把工作区拉回旧线），
            # 标记消费避免每轮重复判定。
            log.info(f"worktree reset guard: archive stale, skip reset notice "
                     f"{rk} issue={num} agent={ag} "
                     f"reason={record.get('archive_stale_reason', '')}")
            mark_reset_record_consumed(rk, num, ag,
                                       task_id=(task or {}).get("id") or "")
            return prompt, False
        env["GRAPE_WORKTREE_RESET"] = "true"
        env["GRAPE_WORKTREE_RESET_INFO"] = json.dumps(record, ensure_ascii=False)
        fields = {k: record.get(k) for k in
                  ("worktree_reset", "lost_commits", "bundle_path", "bundle_created",
                   "bundle_scope", "archived_at",
                   "reset_reason", "unpushed_count", "auto_restored",
                   "auto_restored_head", "auto_restored_source",
                   "dirty", "untracked", "untracked_snapshot",
                   DIRTY_PATCH_RECONCILE_KEY, UNTRACKED_RECONCILE_KEY,
                   RESTORE_VERIFY_KEY)}
        _branch = record.get("branch") or f"feat/issue-{num}"
        _push_retry = (f"git push origin HEAD:refs/heads/{_branch}")
        if record.get("auto_restored"):
            _src = record.get("auto_restored_source") or "bundle"
            _how = ("the branch ref was kept and the worktree reused it"
                    if _src == "branch"
                    else "the worktree was restored from the archived bundle")
            block = (
                "\n\n[grape runtime] NOTE: the worktree for this issue was reset at "
                f"{record.get('archived_at', '?')} (reason: {record.get('reset_reason', '?')}), "
                f"but {_how} (HEAD {str(record.get('auto_restored_head') or '')[:12]}, "
                f"unpushed commits recovered: {record.get('unpushed_count', '?')}). "
                "The previous local commits are present again - verify with "
                f"`git log origin/<base_branch>..HEAD` / `git status`, do NOT re-implement. "
                "If the previous push was blocked, retry it first: "
                f"{_push_retry}. Recovery audit entry: "
                f"{record.get('bundle_path', '?')}. "
                "(env GRAPE_WORKTREE_RESET_INFO carries the full machine-readable record; "
                "this notice is delivered once per reset record.) "
                "Machine-readable context: "
                + json.dumps(fields, ensure_ascii=False)
                + "\n"
            )
        else:
            _bundle_created = bool(record.get("bundle_created",
                                              bool(record.get("bundle_path"))))
            _archive_dir = (record.get("archive_dir")
                            or os.path.dirname(str(record.get("bundle_path") or ""))
                            or "?")
            _recover = []
            if record.get("dirty_patch"):
                _recover.append(f"git apply --3way {record.get('dirty_patch')}")
            if record.get("untracked_snapshot"):
                _recover.append(f"restore untracked files from {_archive_dir}")
            if _bundle_created:
                _archived_line = (
                    f"Unpushed work was archived to: {record.get('bundle_path', '?')} "
                    f"(unpushed commits: {record.get('unpushed_count', '?')}). "
                    "Otherwise recover with: git fetch <bundle_path> && "
                    "git reset --hard FETCH_HEAD ONLY IF the current worktree has no "
                    "local changes of this run; never run reset --hard while this run "
                    "has uncommitted or untracked work - keep the current implementation "
                    "and rebuild on top of it instead. ")
            else:
                _archived_line = (
                    "No commits unreachable from a remote required a bundle, so none was "
                    f"archived (unpushed commits: {record.get('unpushed_count', '?')}); "
                    f"archived uncommitted work lives under: {_archive_dir}. "
                    + (("Recover it with: " + "; ".join(_recover) + ". ")
                       if _recover else
                       "The previous local commits are already reachable from a remote; "
                       "verify with `git log` / `git status` instead of fetching a bundle. "))
            block = (
                "\n\n[grape runtime] NOTE: the worktree for this issue was reset at "
                f"{record.get('archived_at', '?')} (reason: {record.get('reset_reason', '?')}). "
                "Do NOT assume the previous local implementation is still in the worktree. "
                + _archived_line
                + "If the previous round committed locally and only the push was blocked, "
                f"retry the push first: {_push_retry}. "
                "(env GRAPE_WORKTREE_RESET_INFO carries the full machine-readable record; "
                "this notice is delivered once per reset record.) "
                "Machine-readable context: "
                + json.dumps(fields, ensure_ascii=False)
                + "\n"
            )
        # Issue #5266：dirty.patch 对账回执 / 结构化「待 apply」行动项。
        # 不再让 Agent 只能解析 GRAPE_WORKTREE_RESET_INFO 的一次性 notice：
        # 回执（clean/conflict/skipped）进 env + prompt，冲突给出显式告警。
        _reconcile = record.get(DIRTY_PATCH_RECONCILE_KEY) or {}
        _dirty_block = ""
        if isinstance(_reconcile, dict) and _reconcile:
            _status = str(_reconcile.get("status") or "")
            _pp = str(_reconcile.get("patch_path") or "?")
            _cfl = [str(x) for x in (_reconcile.get("conflict_files") or [])]
            _files = [str(x) for x in (_reconcile.get("files") or [])]
            _n = _reconcile.get("file_count") or len(_files)
            _listing = ", ".join((_files or _cfl)[:20]) or "-"
            env["GRAPE_WORKTREE_DIRTY_PATCH_INFO"] = json.dumps(_reconcile, ensure_ascii=False)
            if _status == "conflict":
                _action = {
                    "action": "apply_dirty_patch",
                    "status": "conflict",
                    "patch_path": _pp,
                    "file_count": _n,
                    "files": _files,
                    "conflict_files": _cfl,
                    "message": ("archived dirty.patch failed to apply cleanly; "
                                "conflicts are preserved in-place (.rej files / "
                                "conflict markers) - resolve before re-implementing"),
                }
                env["GRAPE_WORKTREE_DIRTY_PATCH_ACTION"] = json.dumps(
                    _action, ensure_ascii=False)
                _dirty_block = (
                    "\n\n[grape runtime] dirty.patch reconciliation CONFLICT: the archived "
                    f"uncommitted patch ({_pp}, {_n} file(s): {_listing}) could not apply "
                    "cleanly on top of the restored commits. The conflict scene is PRESERVED "
                    f"in-place (conflict_files: {', '.join(_cfl) or _listing}; look for "
                    "`*.rej` files / conflict markers). Resolve these conflicts before "
                    "re-implementing or continuing - do NOT silently drop the archived changes. "
                    "Machine-readable action item: "
                    + json.dumps(_action, ensure_ascii=False)
                    + "\n"
                )
            elif _status == "clean":
                _action = {
                    "action": "dirty_patch_applied",
                    "status": "clean",
                    "patch_path": _pp,
                    "file_count": _n,
                    "files": _files,
                }
                env["GRAPE_WORKTREE_DIRTY_PATCH_ACTION"] = json.dumps(
                    _action, ensure_ascii=False)
                _dirty_block = (
                    "\n\n[grape runtime] dirty.patch reconciliation OK: the archived "
                    f"uncommitted patch ({_pp}, {_n} file(s): {_listing}) was auto-applied "
                    "onto the restored worktree. Verify with `git status`; do NOT "
                    "re-implement these changes. Machine-readable receipt: "
                    + json.dumps(_action, ensure_ascii=False)
                    + "\n"
                )
            elif _reconcile.get("reason") == "already_applied":
                _dirty_block = (
                    "\n\n[grape runtime] dirty.patch reconciliation: the archived patch "
                    f"({_pp}, {_n} file(s)) is ALREADY present in the worktree - "
                    "nothing to re-apply.\n"
                )
        # Issue #6372：untracked 回放回执 + 恢复核验（是否回放成功 / 文件清单 /
        # 冲突 / 恢复步骤）进 env + prompt，供会话重启后确认实现已恢复。
        _unt = record.get(UNTRACKED_RECONCILE_KEY) or {}
        _unt_block = ""
        if isinstance(_unt, dict) and _unt:
            _u_status = str(_unt.get("status") or "")
            _u_restored = [str(x) for x in (_unt.get("restored") or [])]
            _u_present = [str(x) for x in (_unt.get("already_present") or [])]
            _u_conflict = [str(x) for x in (_unt.get("conflict_files") or [])]
            _u_missing = [str(x) for x in (_unt.get("missing") or [])]
            if _u_status == "restored":
                _unt_block = (
                    "\n\n[grape runtime] untracked restore OK: "
                    f"{len(_u_restored)} archived untracked file(s) restored "
                    f"({', '.join(_u_restored[:20]) or '-'}). Verify with "
                    "`git status`; do NOT re-create these files.\n"
                )
            elif _u_status == "conflict":
                _unt_block = (
                    "\n\n[grape runtime] untracked restore CONFLICT: these archived "
                    f"untracked paths already exist with different content and were "
                    f"kept as-is: {', '.join(_u_conflict) or '-'}. Resolve manually - "
                    "do NOT silently drop the archived versions "
                    f"(snapshot: {_unt.get('snapshot_dir') or '?'}).\n"
                )
            elif _u_status == "failed":
                _unt_block = (
                    "\n\n[grape runtime] untracked restore INCOMPLETE: archived "
                    f"untracked paths could not be restored: "
                    f"{', '.join(_u_missing) or '-'} "
                    f"(snapshot dir: {_unt.get('snapshot_dir') or '?'}). Restore them "
                    "from the archive before continuing.\n"
                )
        _verify = record.get(RESTORE_VERIFY_KEY) or {}
        _verify_block = ""
        if isinstance(_verify, dict) and _verify and not _verify.get("ok"):
            _steps = [str(x) for x in (_verify.get("recovery_steps") or [])]
            env["GRAPE_WORKTREE_RESTORE_VERIFY"] = json.dumps(
                _verify, ensure_ascii=False)
            _verify_block = (
                "\n\n[grape runtime] RESTORE VERIFICATION FAILED: the reset snapshot "
                "declared uncommitted/untracked changes but the worktree is not "
                f"restored ({_verify.get('reason')}; archive: "
                f"{_verify.get('archive_dir') or '?'}). Recover with:\n  "
                + "\n  ".join(_steps)
                + "\nDo NOT treat the ref-only restore as a completed recovery.\n"
            )
        block = block + _dirty_block + _unt_block + _verify_block
        _task_id = str((task or {}).get("task_id") or (task or {}).get("id") or "")
        mark_reset_record_consumed(rk, num, ag, task_id=_task_id)
        return prompt + block, True
    except Exception as e:
        log.warning(f"worktree reset guard: context inject failed: {e}")
        return prompt, False


def readonly_gitdir_degradation_hint(gitdir: str, reason: str = "",
                                     branch: str = "") -> str:
    """Issue #4972：只读 gitdir 的统一降级路径提示（guard/告警/会话上下文同一口径）。

    三条可选路径（按优先级）：
    1. 会话可写 gitdir 自动迁移（`clone --shared` + alternates，不复制对象库；
       只切 `.git` 指针 + `reset --mixed` 重建索引，不触碰工作区文件）——由
       `repogit.ensure_worktree_git_writable` 在建树/复用入口执行；预置/复用
       worktree 的 gitdir 若位于共享 codebase（Issue #6014）会主动迁到工作区内的
       会话 gitdir，不依赖进程内写探测（`GRAPE_PRESET_GITDIR_SESSION=0` 可回滚）；
    2. 迁移不可用（`.git` 目录位于不可改名的只读挂载 / 工作区本身只读）时，在受控
       可写目录克隆后 rebase，再向 PR head 推送；
    3. 推送侧 lease 基线无法对齐真实远端时，显式指定
       `--force-with-lease=refs/heads/<branch>:<sha>`，避免陈旧 remote-tracking
       ref 导致的 `stale info`。
    """
    from src.domains.runtime.engine.branch_guard import explicit_lease_hint
    _branch = (branch or "").strip()
    _lease = explicit_lease_hint(_branch or "<branch>")
    return (
        f"Git metadata directory is read-only: {gitdir or '?'} ({reason or 'unknown'}). "
        "This session runs in READ-ONLY git mode: grape git config/fetch/commit/push are "
        "unavailable until migrated. "
        "Degradation path: (1) auto-migrate to a session-writable git dir "
        "(clone --shared + alternates, switch .git pointer + reset --mixed, workspace files "
        "untouched) via ensure_worktree_git_writable; (2) if migration is unavailable "
        "(.git directory on an un-renamable read-only mount or read-only workspace), clone "
        "into a controlled writable directory, rebase onto the real remote baseline, then "
        "push to the PR head; (3) when the push lease baseline cannot be aligned with the "
        f"real remote ref, retry explicitly: {_lease} "
        "(Issue #4972).")


# ===========================================================================
# Issue #6500：派发前工作区一致性预检 + 基线 mismatch 决定/应用分离自愈
#
# 现场：`workspace baseline mismatch` 仅比对+判死，工作区被后台回收/Windows 文件
# 占用/HEAD 受损后无自动恢复路径，同一坏工作区逐轮重派仍判死（24h 20 条）。
# 本组函数把「决定」与「执行」拆开：
#   - precheck_workspace_consistency：派发前只读预检 head 可解析 + 无占用；
#   - decide_baseline_recovery_reconcile：只读产出结构化重建决定；
#   - apply_baseline_recovery_reconcile：存档（dirty.patch/untracked）→ 重置基线
#     → 重放 dirty patch → 校验，重试一次后才由调用方判死。
# ===========================================================================

# Git 运行期锁文件名（占用/上次异常残留的判据；Windows 上文件被占用同样命中）。
_GIT_LOCK_FILENAMES = (
    "index.lock", "HEAD.lock", "config.lock", "shallow.lock",
    "packed-refs.lock", "worktree.lock",
)

PRECHECK_OK = "ok"
PRECHECK_REBUILD = "rebuild"
PRECHECK_REASON_HEAD_UNRESOLVABLE = "head_unresolvable"
PRECHECK_REASON_OCCUPIED = "worktree_occupied"
PRECHECK_REASON_NOT_GIT = "not_git_repo"

BASELINE_RECOVERY_NOOP = "noop"
BASELINE_RECOVERY_RESET_REPLAY = "reset_replay"
BASELINE_RECOVERY_UNRECOVERABLE = "unrecoverable"

# 可由「重置基线 + 重放」自愈的原因：不依赖已提交的本地历史（脏树/纯落后/
# HEAD 不可读/占用/ff 失败）。有未推送本地提交的分叉在 _UNRECOVERABLE 中排除。
_RECOVERABLE_REASONS = frozenset({
    "head_unreachable", "head_unresolvable", "count_parse_failed",
    "ff_failed", "diverged", "stale_baseline_dirty", "stale_baseline_unreadable",
    "stale_baseline_reset_failed", "stale_baseline_ahead_unknown",
    "worktree_occupied", "not_git_repo",
})
# 既 ahead 又 behind 且本地有未推送提交：保留原 fail-closed（分支级自愈已尝试过，
# 再 reset 会丢已提交工作）。
_UNRECOVERABLE_AHEAD_REASONS = frozenset({"diverged_unaligned", "diverged"})


def _worktree_gitdir(wt_dir: str) -> str:
    """worktree 的 gitdir：``<wt>/.git`` 目录本身，或 ``gitdir:`` 文件指向路径。"""
    dot = os.path.join(wt_dir, ".git")
    if os.path.isdir(dot):
        return dot
    if os.path.isfile(dot):
        try:
            with open(dot, "r", encoding="utf-8") as fh:
                first = fh.readline().strip()
            if first.startswith("gitdir:"):
                return os.path.normpath(
                    os.path.join(wt_dir, first.split(":", 1)[1].strip()))
        except Exception:  # noqa: BLE001 - 指针损坏按无 gitdir 处理
            return ""
    return ""


def detect_worktree_lock_files(wt_dir: str) -> list:
    """返回 worktree 本地 gitdir 下现存的 git 运行期锁文件路径（占用判据）。

    只探测 worktree 私有 gitdir，不探测共享 commondir：共享锁由主仓统一管理，
    误删会波及同仓其它工作树。顺序稳定便于断言。
    """
    gd = _worktree_gitdir(wt_dir)
    if not gd:
        return []
    found = []
    for name in _GIT_LOCK_FILENAMES:
        p = os.path.join(gd, name)
        if os.path.exists(p):
            found.append(p)
    return found


def _clear_stale_git_locks(wt_dir: str) -> list:
    """清理 worktree 私有 gitdir 下的锁文件（占用重建的前置；失败静默）。

    仅供派发前/重建路径调用：任务开工时该工作树本应空闲，残留锁来自上次异常退出
    （进程崩溃/被杀）。真实并发占用（Windows 被别进程持有）时删除会失败——此处
    忽略，由后续 git 操作如实报错，调用方保留现场不静默复用。
    """
    removed = []
    for p in detect_worktree_lock_files(wt_dir):
        try:
            os.remove(p)
            removed.append(p)
        except OSError as e:
            log.warning(f"worktree guard: stale lock remove failed {p}: {e}")
    if removed:
        log.warning(f"worktree guard: cleared {len(removed)} stale git lock(s) "
                    f"in {wt_dir}")
    return removed


def _worktree_head_sha(wt_dir: str, token: str = "") -> str:
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "rev-parse", "HEAD"], token=token)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def precheck_workspace_consistency(wt_dir: str, token: str = "") -> dict:
    """派发前工作区一致性预检（只读）：head 可解析 + 无占用。

    Returns:
        ``{ok, action, reason, head_sha, head_resolvable, lock_files}``。
        ``action`` ∈ ``{ok, rebuild}``：``rebuild`` 表示工作树不可自证可用（HEAD 不可
        解析 / 存在 git 运行期锁文件 / 非 git 目录），调用方应走重建路径，**不得**据此
        直接判死——Windows 文件占用同样落到 rebuild，由 archive→remove→add 或就地
        重置修复（对齐 #6472/#6447 工作区生命周期口径）。
    """
    out = {"ok": True, "action": PRECHECK_OK, "reason": "", "head_sha": "",
           "head_resolvable": True, "lock_files": []}
    if not wt_dir or not os.path.isdir(wt_dir):
        out.update(ok=False, action=PRECHECK_REBUILD,
                   reason=PRECHECK_REASON_NOT_GIT, head_resolvable=False)
        return out
    if not _worktree_gitdir(wt_dir):
        out.update(ok=False, action=PRECHECK_REBUILD,
                   reason=PRECHECK_REASON_NOT_GIT, head_resolvable=False)
        return out
    locks = detect_worktree_lock_files(wt_dir)
    out["lock_files"] = locks
    head = _worktree_head_sha(wt_dir, token=token)
    out["head_sha"] = head
    out["head_resolvable"] = bool(head)
    if not head:
        out.update(ok=False, action=PRECHECK_REBUILD,
                   reason=PRECHECK_REASON_HEAD_UNRESOLVABLE)
        return out
    if locks:
        out.update(ok=False, action=PRECHECK_REBUILD,
                   reason=PRECHECK_REASON_OCCUPIED)
        return out
    return out


def decide_baseline_recovery_reconcile(wt_dir: str, *, expected_baseline: str = "",
                                       actual_head: str = "", ahead=None, behind=None,
                                       reason: str = "", token: str = "") -> dict:
    """决定是否对 baseline mismatch 做自愈重置（只读，零副作用）。

    决定与执行分离：本函数只产出结构化决定，不改工作区、不删文件。``action``：
    - ``noop``：无需自愈（未命中任何可重建情形）；
    - ``reset_replay``：存档后重置到基线、重放 dirty patch、校验后重试一次；
    - ``unrecoverable``：不可自愈（有未推送本地提交的既 ahead 又 behind 分叉等），
      保留原 fail-closed 语义，交由分支级自愈/人工处置。

    Returns:
        ``{action, reason, expected_baseline, actual_head, ahead, behind, dirty,
        untracked, head_resolvable, lock_files, precheck}``。
    """
    pre = precheck_workspace_consistency(wt_dir, token=token)
    out = {"action": BASELINE_RECOVERY_NOOP, "reason": reason or "",
           "expected_baseline": expected_baseline or "",
           "actual_head": actual_head or "", "ahead": ahead, "behind": behind,
           "dirty": 0, "untracked": 0,
           "head_resolvable": pre.get("head_resolvable"),
           "lock_files": list(pre.get("lock_files") or []),
           "precheck": pre}
    if not wt_dir or not os.path.isdir(wt_dir):
        out["action"] = BASELINE_RECOVERY_UNRECOVERABLE
        return out
    try:
        risk = collect_reset_risk(wt_dir, token=token,
                                  base_branch=expected_baseline)
    except Exception as e:  # noqa: BLE001 - 探测失败按无改动处理，不误判
        log.warning(f"worktree guard: recovery risk probe failed {wt_dir}: {e}")
        risk = {}
    out["dirty"] = int(risk.get("dirty_count") or 0) if risk else 0
    out["untracked"] = int(risk.get("untracked_count") or 0) if risk else 0
    # HEAD 不可解析 / 存在运行期锁文件 → 重建（先试修复，不当场判死）。
    if pre.get("action") == PRECHECK_REBUILD:
        out["action"] = BASELINE_RECOVERY_RESET_REPLAY
        out["reason"] = pre.get("reason") or reason or "precheck_rebuild"
        return out
    ahead_i = ahead if isinstance(ahead, int) else -1
    if reason in _UNRECOVERABLE_AHEAD_REASONS and ahead_i > 0:
        out["action"] = BASELINE_RECOVERY_UNRECOVERABLE
        return out
    # 有未提交/未跟踪改动：存档后重置+重放（保留 dirty.patch/untracked 快照）。
    if out["dirty"] > 0 or out["untracked"] > 0:
        out["action"] = BASELINE_RECOVERY_RESET_REPLAY
        return out
    if reason in _RECOVERABLE_REASONS or (ahead_i == 0 and int(behind or 0) > 0):
        out["action"] = BASELINE_RECOVERY_RESET_REPLAY
        return out
    return out


def apply_baseline_recovery_reconcile(wt_dir: str, repo_key: str, issue_num,
                                      agent_type: str, decision: dict, *,
                                      token: str = "", reason: str = "",
                                      task_id: str = "") -> dict:
    """执行基线自愈（存档 → 重置基线 → 重放 dirty patch → 校验）。

    严格执行 ``decision``：仅 ``reset_replay`` 动手；其它决定原样返回不产生副作用。
    任一步失败保留现场并 ``ok=False``，调用方据此按原 fail-closed 语义处置（不静默
    复用坏树）。成功时对新 HEAD 复算 ahead/behind，``behind`` 必须归零。

    HEAD 不可解析（篡改/损坏）时不做存档（bundle 依赖 HEAD，无从打包），直接
    ``reset --hard origin/<baseline>`` 修复 HEAD；未跟踪文件不受 reset 影响而保留。

    Returns:
        ``{ok, action, reason, head_before, head_after, ahead, behind, archive_dir,
        dirty_patch, replay_status, replay_reason, lock_cleared}``。
    """
    from src.domains.runtime.engine.repogit import _run_git, _worktree_state

    out = {"ok": False, "action": (decision or {}).get("action", ""),
           "reason": "", "head_before": "", "head_after": "", "ahead": None,
           "behind": None, "archive_dir": "", "dirty_patch": "",
           "replay_status": "", "replay_reason": "", "lock_cleared": []}
    if not wt_dir or not os.path.isdir(wt_dir):
        out["reason"] = "no_worktree"
        return out
    if (decision or {}).get("action") != BASELINE_RECOVERY_RESET_REPLAY:
        out["reason"] = "not_reset_replay"
        return out
    expected = str((decision or {}).get("expected_baseline") or "").strip()
    if not expected:
        out["reason"] = "no_baseline"
        return out
    _, _, head_before = _worktree_state(wt_dir, token=token)
    out["head_before"] = head_before or ""
    head_readable = bool(head_before)
    # 占用重建：清掉上次异常退出的残留锁，后续 git 操作才可能成功（真实并发占用会
    # 删除失败，保留现场由调用方判死）。
    if decision.get("lock_files"):
        out["lock_cleared"] = _clear_stale_git_locks(wt_dir)
    if head_readable:
        # 1) 存证：dirty.patch + untracked 快照（对齐 #6372，绝不丢未提交改动）。
        arch = archive_worktree_before_reset(
            wt_dir, repo_key, issue_num, agent_type, token=token,
            base_branch=expected, reason=reason or "baseline_mismatch",
            task_id=task_id)
        out["archive_dir"] = str(arch.get("archive_dir") or "")
        if not arch.get("ok"):
            out["reason"] = f"archive_refused:{arch.get('error') or ''}"
            return out
    # 2) 重置到基线（drop 本地临时改动，已由存证保全；HEAD 损坏时此举自动修复）。
    rr = _run_git(["-C", wt_dir, "reset", "--hard", f"origin/{expected}"],
                  token=token)
    if rr is None or rr.returncode != 0:
        _err = ((rr.stderr if rr is not None else "") or "")
        if "index.lock" in _err or "File exists" in _err:
            out["lock_cleared"] = _clear_stale_git_locks(wt_dir)
            rr = _run_git(["-C", wt_dir, "reset", "--hard", f"origin/{expected}"],
                          token=token)
        if rr is None or rr.returncode != 0:
            out["reason"] = "reset_failed"
            return out
    # 3) 重放 dirty patch（仅 HEAD 可读、确有存证时；幂等）。
    if head_readable:
        try:
            rec = reconcile_archived_dirty_patch(
                wt_dir, repo_key, issue_num, agent_type, token=token)
        except Exception as e:  # noqa: BLE001 - 重放异常不得伪装成已恢复
            rec = {"status": "error", "reason": str(e)[:200], "patch_path": ""}
        out["replay_status"] = rec.get("status") or ""
        out["replay_reason"] = rec.get("reason") or ""
        out["dirty_patch"] = rec.get("patch_path") or ""
        if out["replay_status"] == "conflict":
            # 冲突：回到干净基线（不留半成品/冲突标记），归档现场即取证；
            # 调用方按原语义失败，下一轮可按归档人工/自动处置。
            _run_git(["-C", wt_dir, "reset", "--hard", f"origin/{expected}"],
                     token=token)
            out["reason"] = "replay_conflict"
            return out
    # 4) 校验：behind 必须归零（不允许"重置了但仍在基线后"）。
    b = _run_git(["-C", wt_dir, "rev-list", "--left-right", "--count",
                  f"HEAD...origin/{expected}"], token=token)
    if b is None or b.returncode != 0:
        out["reason"] = "count_unreadable"
        return out
    try:
        ahead_s, behind_s = (b.stdout or "").split()[:2]
        out["ahead"], out["behind"] = int(ahead_s), int(behind_s)
    except Exception:  # noqa: BLE001 - 计数不可解析按失败处理
        out["reason"] = "count_parse_failed"
        return out
    _, _, head_after = _worktree_state(wt_dir, token=token)
    out["head_after"] = head_after or ""
    if out["behind"] != 0:
        out["reason"] = "behind_not_zero"
        return out
    out["ok"] = True
    out["reason"] = "recovered"
    log.warning(
        f"worktree guard: baseline recovery recovered issue={issue_num} "
        f"agent={agent_type} path={wt_dir} baseline={expected} "
        f"head={ (out['head_before'] or '-')[:12] }->{ (out['head_after'] or '-')[:12] } "
        f"ahead={out['ahead']} behind={out['behind']} "
        f"replay={out['replay_status'] or 'skipped'} "
        f"archive={out['archive_dir'] or '-'}")
    return out


# ===========================================================================
# Issue #4619：超时自动重试/接管前的 WIP 保活与恢复提示
# ===========================================================================
#
# 在超时重试/接管边界把 worktree 未提交内容快照成任务级 WIP 记录：
# - `git stash create` 产出 WIP commit（只创建对象，不动工作区、不入 stash 栈）；
# - 未跟踪文件按 issue 归档目录做文件级快照；
# - 记录写 `{archive}/{issue}/wip-<task_id>/wip.json`，ref 为
#   `refs/grape/wip/<task_id>`，多任务共享 gitdir 时互不干扰；
# - 下一轮派发只注入恢复提示与命令入口，不自动应用：过期改动不得静默叠到新基线。

WIP_REF_PREFIX = "refs/grape/wip/"
WIP_META_NAME = "wip.json"
WIP_UNTRACKED_DIR = "untracked"
_WIP_DIR_RE = re.compile(r"^wip-[A-Za-z0-9._-]+$")


def wip_snapshot_dir(repo_key: str, issue_num, task_id: str) -> str:
    return os.path.join(reset_archive_root(repo_key), str(issue_num or "0"),
                        f"wip-{task_id or 'unknown'}")


def wip_snapshot_path(repo_key: str, issue_num, task_id: str) -> str:
    return os.path.join(wip_snapshot_dir(repo_key, issue_num, task_id),
                        WIP_META_NAME)


def load_wip_snapshot(repo_key: str, issue_num, task_id: str) -> dict | None:
    """读取任务级 WIP 记录；缺失/损坏返回 None。"""
    try:
        with open(wip_snapshot_path(repo_key, issue_num, task_id),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data else None
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning(f"worktree wip: snapshot read failed {repo_key}/{issue_num}/{task_id}: {e}")
        return None


def _wip_env_extra(task: dict) -> dict:
    """任务 env_extra 统一读取：dict 原样、明文 JSON / enc:v1 信封经解密入口。"""
    raw = (task or {}).get("env_extra")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        env = decrypt_env_extra(raw, task_id=str((task or {}).get("id") or ""),
                                plaintext_policy="report")
        return env if isinstance(env, dict) else {}
    except Exception as e:
        log.warning(f"worktree wip: env_extra decrypt failed task_id={(task or {}).get('id')!r}: {e}")
        return {}


def _worktree_baseline_branch(wt_dir: str) -> str:
    """工作区标记里的基线分支——detached/PR-head 工位不依赖 @{upstream}。"""
    try:
        from src.domains.runtime.engine.repogit import _read_workspace_marker
        return str(_read_workspace_marker(wt_dir).get("baseline") or "").strip()
    except Exception as e:
        log.warning(f"worktree wip: baseline branch read failed {wt_dir}: {e}")
        return ""


def _resolve_wip_base(wt_dir: str, token: str, base_branch: str) -> tuple:
    """解析基线分支名、ref 与 commit；不可解析返回空 commit（不阻断保全）。

    候选顺序：任务注入的 GRAPE_WORK_BRANCH → 工作区标记 baseline → @{upstream}。
    标记 baseline 用于 detached / PR-head worktree，此时 upstream 可能缺失或指向
    PR head 而非目标基线。
    """
    from src.domains.runtime.engine.repogit import _run_git
    branches = []
    for cand in (base_branch, _worktree_baseline_branch(wt_dir)):
        if cand and cand not in branches:
            branches.append(cand)
    for branch in branches:
        for ref in (f"refs/remotes/origin/{branch}",
                    f"refs/heads/{branch}", branch):
            r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                          f"{ref}^{{commit}}"], token=token)
            if r is not None and r.returncode == 0 and (r.stdout or "").strip():
                return branch, ref, (r.stdout or "").strip()
    r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                  "@{upstream}^{commit}"], token=token)
    if r is not None and r.returncode == 0 and (r.stdout or "").strip():
        up = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref",
                       "--symbolic-full-name", "@{upstream}"], token=token)
        up_name = ((up.stdout or "").strip()
                   if up is not None and up.returncode == 0 else "")
        if up_name:
            name = up_name.split("/", 1)[1] if "/" in up_name else up_name
            return base_branch or name, up_name, (r.stdout or "").strip()
    return base_branch or (branches[0] if branches else ""), "", ""


def _wip_ancestor_relation(wt_dir: str, ancestor: str, descendant: str,
                           token: str):
    """True/False 为明确祖先判断；None 表示 git 无法判定（不得当 diverged）。"""
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "merge-base", "--is-ancestor",
                  ancestor, descendant], token=token)
    if r is None:
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    return None


def _wip_base_relation(wt_dir: str, base_sha: str, head: str,
                       token: str) -> str:
    """描述 HEAD 与基线的提交关系（equal/ahead/behind/diverged/unknown）。"""
    if not base_sha or not head:
        return "unknown"
    if base_sha == head:
        return "equal"
    forward = _wip_ancestor_relation(wt_dir, base_sha, head, token)
    if forward is None:
        return "unknown"
    if forward:
        return "ahead"
    backward = _wip_ancestor_relation(wt_dir, head, base_sha, token)
    if backward is None:
        return "unknown"
    return "behind" if backward else "diverged"


def _wip_identity_matches(wt_dir: str, repo_key: str, issue_num,
                          agent_type: str) -> bool:
    """目录布局必须同时匹配 repo/issue/agent；空 agent_type 不放行。"""
    if not wt_dir or not agent_type:
        return False
    parsed_rk, parsed_num, parsed_agent = parse_issue_workdir(wt_dir)
    return (bool(parsed_rk)
            and parsed_rk == str(repo_key)
            and str(parsed_num) == str(issue_num or "").lstrip("#")
            and parsed_agent == str(agent_type))


@dataclass
class _WipSnapshot:
    wt_dir: str
    repo_key: str
    issue_num: str
    task_id: str
    agent_type: str
    dirty: list
    untracked: list
    base: tuple
    relation: str
    head: str
    branch: str
    commit: str
    ref: str
    snap_dir: str
    dirty_count: int
    untracked_count: int


def _remove_wip_dir(snap_dir: str) -> None:
    """丢弃未完成/失败的快照目录；失败只记录，不覆盖原始错误原因。"""
    if not snap_dir or not os.path.exists(snap_dir):
        return
    try:
        shutil.rmtree(snap_dir)
    except Exception as e:  # noqa: BLE001 - 清理失败留给归档保留策略兜底
        log.warning(f"worktree wip: discard snapshot dir failed {snap_dir}: {e}")


def _wip_target_invalid_reason(wt_dir: str, repo_key: str, issue_num,
                               agent_type: str, task_id: str) -> str:
    if not wt_dir or not os.path.isdir(wt_dir) or not task_id:
        return "invalid_target"
    if not _wip_identity_matches(wt_dir, repo_key, issue_num, agent_type):
        return "not_issue_worktree"
    return ""


def _wip_create_commit(wt_dir: str, dirty: list, token: str) -> tuple:
    """dirty 非空时创建 stash commit；返回 (commit, error)，失败时 commit 为 None。"""
    from src.domains.runtime.engine.repogit import _run_git
    if not dirty:
        return "", ""
    r = _run_git(["-C", wt_dir, "stash", "create"], token=token, timeout=60)
    if r is not None and r.returncode == 0:
        commit = (r.stdout or "").strip()
        if commit:
            return commit, ""
    error = ((r.stderr if r is not None else "git exec failed") or "")[:300]
    log.warning(f"worktree wip: stash create failed {wt_dir}: {error}")
    return None, error


def _wip_sibling_dir(snap_dir: str, tag: str) -> str:
    """快照目录的同级隐藏目录（staging/backup，不被 _WIP_DIR_RE 识别为归档）。"""
    parent = os.path.dirname(snap_dir)
    base = os.path.basename(snap_dir)
    return os.path.join(parent, f".{base}.{tag}-{os.getpid()}-"
                                f"{uuid.uuid4().hex}")


def _wip_stage_untracked(wt_dir: str, snap_dir: str, untracked: list,
                         overflow: int) -> tuple:
    """在隐藏 staging 目录中完成未跟踪拷贝；返回 (staging, copied, skipped, error)。"""
    staging = _wip_sibling_dir(snap_dir, "stage")
    try:
        _ensure_private_dir(os.path.dirname(staging))
        _ensure_private_dir(staging)
    except Exception as e:  # noqa: BLE001 - 目录失败 = 无法保全
        _remove_wip_dir(staging)
        return "", [], [], str(e)[:300]
    copied, skipped, _excluded = _snapshot_untracked(
        wt_dir, staging, untracked, overflow=overflow)
    if skipped:
        _remove_wip_dir(staging)
        return "", copied, skipped, ""
    return staging, copied, [], ""


def _wip_build_meta(snap: _WipSnapshot) -> dict:
    from datetime import datetime, timezone
    base_name, base_ref, base_sha = snap.base
    return {
        "task_id": snap.task_id,
        "repo_key": snap.repo_key,
        "issue_number": str(snap.issue_num or ""),
        "agent": snap.agent_type or "",
        "worktree": snap.wt_dir,
        "base": base_sha,
        "base_branch": base_name,
        "base_ref": base_ref,
        "base_relation": snap.relation,
        "head": snap.head,
        "branch": snap.branch,
        "wip_commit": snap.commit,
        "ref": snap.ref,
        "snapshot_dir": snap.snap_dir,
        "untracked_dir": os.path.join(snap.snap_dir, WIP_UNTRACKED_DIR),
        "dirty": snap.dirty[:_MAX_DIRTY_LIST],
        "untracked": snap.untracked[:_MAX_UNTRACKED_FILES],
        "dirty_count": snap.dirty_count,
        "untracked_count": snap.untracked_count,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "recovery": (f"git stash apply {snap.commit}" if snap.commit
                     else "copy files from untracked_dir"),
    }


def _wip_read_existing_ref(wt_dir: str, ref: str, token: str) -> tuple:
    """返回 (probe_ok, sha)；sha 为空表示 ref 不存在，probe_ok=False 表示无法判定。"""
    from src.domains.runtime.engine.repogit import _run_git
    chk = _run_git(["-C", wt_dir, "show-ref", "--verify", "--quiet", ref],
                   token=token)
    if chk is None:
        return False, ""
    if chk.returncode == 1:
        return True, ""
    if chk.returncode != 0:
        return False, ""
    r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                  f"{ref}^{{commit}}"], token=token)
    if r is None or r.returncode != 0:
        return False, ""
    return True, (r.stdout or "").strip()


def _wip_rollback_publish(snap: _WipSnapshot, backup_dir: str,
                          ref_written: bool, old_ref_sha: str, token: str) -> None:
    from src.domains.runtime.engine.repogit import _run_git
    ref_restored = True
    if ref_written and snap.ref:
        if old_ref_sha:
            args = ["-C", snap.wt_dir, "update-ref", snap.ref, old_ref_sha]
            target = f"{snap.ref} -> {old_ref_sha[:12]}"
        else:
            args = ["-C", snap.wt_dir, "update-ref", "-d", snap.ref]
            target = f"-d {snap.ref}"
        ur = _run_git(args, token=token)
        if ur is None or ur.returncode != 0:
            ref_restored = False
            err = ((ur.stderr if ur is not None
                    else "git exec failed") or "")[:300]
            log.warning(f"worktree wip: rollback ref failed ({target}): {err}; "
                        f"backup kept for manual recovery: {backup_dir or '-'}")
    _remove_wip_dir(snap.snap_dir)
    if backup_dir and os.path.exists(backup_dir):
        try:
            if ref_restored:
                os.replace(backup_dir, snap.snap_dir)
            else:
                shutil.copytree(backup_dir, snap.snap_dir, symlinks=True)
        except Exception as e:  # noqa: BLE001 - 回滚失败保留 backup 供人工恢复
            log.warning(f"worktree wip: restore previous snapshot failed "
                        f"{backup_dir} -> {snap.snap_dir}: {e}")


def _wip_publish_snapshot(snap: _WipSnapshot, staging_dir: str, meta: dict,
                          token: str) -> tuple:
    """用 staging 原子替换快照目录/ref/元数据；失败时恢复上一轮快照。"""
    from src.domains.runtime.engine.repogit import _run_git
    ref_name = f"{WIP_REF_PREFIX}{snap.task_id}"
    probe_ok, old_ref_sha = _wip_read_existing_ref(
        snap.wt_dir, ref_name, token)
    if not probe_ok:
        _remove_wip_dir(staging_dir)
        return "ref_probe_failed", "cannot inspect existing WIP ref"
    backup_dir = ""
    if os.path.exists(snap.snap_dir):
        backup_dir = _wip_sibling_dir(snap.snap_dir, "backup")
        try:
            os.replace(snap.snap_dir, backup_dir)
        except Exception as e:  # noqa: BLE001 - 保留旧快照，返回失败
            _remove_wip_dir(staging_dir)
            return "snapshot_dir_failed", str(e)[:300]
    try:
        os.replace(staging_dir, snap.snap_dir)
    except Exception as e:  # noqa: BLE001 - 恢复旧目录
        _remove_wip_dir(staging_dir)
        if backup_dir:
            try:
                os.replace(backup_dir, snap.snap_dir)
            except Exception as re:  # noqa: BLE001 - 回滚失败保留 backup 供人工恢复
                log.warning(f"worktree wip: restore previous snapshot failed "
                            f"{backup_dir} -> {snap.snap_dir}: {re}")
        return "snapshot_dir_failed", str(e)[:300]
    ref_written = False
    if snap.ref:
        ur = _run_git(["-C", snap.wt_dir, "update-ref", snap.ref, snap.commit],
                      token=token)
        if ur is None or ur.returncode != 0:
            error = ((ur.stderr if ur is not None
                      else "git exec failed") or "")[:300]
            _wip_rollback_publish(snap, backup_dir, False, old_ref_sha, token)
            return "update_ref_failed", error
        ref_written = True
    meta_path = wip_snapshot_path(snap.repo_key, snap.issue_num, snap.task_id)
    if not _atomic_json_write(meta_path, meta):
        _wip_rollback_publish(snap, backup_dir, ref_written, old_ref_sha, token)
        return "meta_write_failed", ""
    if not snap.ref and old_ref_sha:
        deleted = _run_git(["-C", snap.wt_dir, "update-ref", "-d", ref_name],
                           token=token)
        if deleted is None or deleted.returncode != 0:
            log.warning(f"worktree wip: delete superseded ref failed {ref_name}")
    if backup_dir:
        _remove_wip_dir(backup_dir)
    return "", ""


def wip_snapshot_before_retry(wt_dir: str, repo_key: str, issue_num,
                              agent_type: str, task_id: str, token: str = "",
                              base_branch: str = "") -> dict:
    """超时重试/接管前保存未提交改动（零副作用，干净工作区不产生记录）。

    只对该 issue 的真实 worktree 生效（目录布局必须同时匹配 repo/issue/agent）。
    任何无法完整保全的情形都返回 ok=False，绝不写「已保全」记录；base 分叉（其他
    任务推进基线）仍保全改动并如实记录 diverged，不在重试重置前丢改动。
    """
    out = {"ok": False, "created": False, "ref": "", "commit": "",
           "snapshot_dir": "", "meta_path": "", "dirty_count": 0,
           "untracked_count": 0, "reason": "", "error": "", "base": ""}
    invalid = _wip_target_invalid_reason(
        wt_dir, repo_key, issue_num, agent_type, task_id)
    if invalid:
        out["reason"] = invalid
        return out
    risk = collect_reset_risk(wt_dir, token=token, base_branch=base_branch,
                              repo_key=repo_key, include_unpushed=False)
    if risk.get("scan_failed"):
        out.update(ok=False, reason="scan_failed")
        return out
    dirty = list(risk.get("dirty") or [])
    untracked = list(risk.get("untracked") or [])
    out["dirty_count"] = int(risk.get("dirty_count") or 0)
    out["untracked_count"] = int(risk.get("untracked_count") or 0)
    if not dirty and not untracked:
        out.update(ok=True, reason="clean")
        return out

    head = str(risk.get("head") or "")
    branch = str(risk.get("branch") or "")
    base = _resolve_wip_base(wt_dir, token, base_branch)
    relation = _wip_base_relation(wt_dir, base[2], head, token)
    out["base"] = base[2]

    commit, commit_err = _wip_create_commit(wt_dir, dirty, token)
    if commit is None:
        out.update(ok=False, reason="stash_create_failed", error=commit_err)
        return out

    snap_dir = wip_snapshot_dir(repo_key, issue_num, task_id)
    staging, copied, skipped, stage_err = _wip_stage_untracked(
        wt_dir, snap_dir, untracked, risk.get("untracked_overflow") or 0)
    if stage_err:
        out.update(ok=False, reason="snapshot_dir_failed", error=stage_err)
        return out
    if skipped:
        out.update(ok=False, reason="untracked_incomplete", commit=commit,
                   error=f"{len(skipped)} untracked item(s) not archived")
        return out
    if not commit and not copied:
        _remove_wip_dir(staging)
        out.update(ok=False, reason="snapshot_empty")
        return out

    ref = f"{WIP_REF_PREFIX}{task_id}" if commit else ""
    snap = _WipSnapshot(
        wt_dir=wt_dir, repo_key=repo_key, issue_num=str(issue_num or ""),
        task_id=task_id, agent_type=agent_type or "", dirty=dirty,
        untracked=untracked, base=base, relation=relation, head=head,
        branch=branch, commit=commit, ref=ref, snap_dir=snap_dir,
        dirty_count=out["dirty_count"],
        untracked_count=out["untracked_count"])
    reason, publish_error = _wip_publish_snapshot(
        snap, staging, _wip_build_meta(snap), token)
    if reason:
        out.update(ok=False, reason=reason, commit=commit)
        if publish_error:
            out["error"] = publish_error
        return out
    out.update(ok=True, created=True, ref=ref, commit=commit,
               snapshot_dir=snap_dir,
               meta_path=wip_snapshot_path(repo_key, issue_num, task_id),
               reason="snapshot_created")
    log.warning(f"worktree wip: preserved uncommitted changes {repo_key} "
                f"issue={issue_num} agent={agent_type} task={task_id} "
                f"dirty={out['dirty_count']} untracked={out['untracked_count']} "
                f"commit={commit[:12] or '-'} dir={snap_dir}")
    return out


def wip_snapshot_for_task(task: dict, *, token: str = "", remap=None) -> dict:
    """agent 超时与 takeover 共用的任务级快照入口（env_extra 解密、cwd 重映射）。"""
    try:
        from src.domains.runtime.engine import repogit
        task = task or {}
        cwd = str(task.get("cwd") or "")
        if remap is not None and cwd:
            cwd = remap(cwd)
        repo_key = str(task.get("repo_key") or "")
        task_id = str(task.get("id") or "")
        issue_num = repogit.issue_num_from(task.get("issue_id") or "")
        if not (cwd and repo_key and task_id and issue_num):
            return {"ok": False, "reason": "invalid_target"}
        base_branch = str(_wip_env_extra(task).get("GRAPE_WORK_BRANCH") or "")
        res = wip_snapshot_before_retry(
            cwd, repo_key, issue_num, str(task.get("agent_type") or ""),
            task_id, token=token, base_branch=base_branch)
    except Exception as e:  # noqa: BLE001 - 保活失败不得阻断超时/接管主流程
        log.warning(f"worktree wip: snapshot exception task="
                    f"{(task or {}).get('id') or '-'}: {e}")
        return {"ok": False, "reason": "snapshot_exception", "error": str(e)[:300]}
    if res.get("created"):
        log.warning(f"worktree wip: preserved before retry/takeover task={task_id} "
                    f"dirty={res.get('dirty_count')} "
                    f"untracked={res.get('untracked_count')} "
                    f"ref={res.get('ref') or '-'}")
    elif res.get("reason") not in ("clean", "not_issue_worktree"):
        log.warning(f"worktree wip: snapshot skipped/failed task={task_id} "
                    f"reason={res.get('reason') or '-'} "
                    f"error={res.get('error') or '-'}")
    return res


def _wip_delete_ref(wt_dir: str, ref: str, token: str = "") -> bool:
    """删除任务 WIP ref；ref 不存在视为成功，无法判定/删除失败返回 False。"""
    from src.domains.runtime.engine.repogit import _run_git
    if not ref:
        return True
    if not wt_dir or not os.path.isdir(wt_dir):
        log.warning(f"worktree wip: cannot delete ref {ref} without worktree")
        return False
    chk = _run_git(["-C", wt_dir, "show-ref", "--verify", "--quiet", ref],
                   token=token)
    if chk is None:
        log.warning(f"worktree wip: ref probe failed {ref}")
        return False
    if chk.returncode == 1:
        return True
    if chk.returncode != 0:
        log.warning(f"worktree wip: ref probe failed {ref}")
        return False
    r = _run_git(["-C", wt_dir, "update-ref", "-d", ref], token=token)
    if r is None or r.returncode != 0:
        log.warning(f"worktree wip: delete ref failed {ref}: "
                    f"{((r.stderr if r is not None else 'git exec failed') or '')[:200]}")
        return False
    return True


def clear_wip_snapshot(wt_dir: str, repo_key: str, issue_num, task_id: str,
                       token: str = "") -> bool:
    """恢复/任务成功收尾后清理 WIP ref 与快照目录（幂等，失败返回 False）。"""
    ok = True
    meta = load_wip_snapshot(repo_key, issue_num, task_id)
    ref = str((meta or {}).get("ref") or
              (f"{WIP_REF_PREFIX}{task_id}" if task_id else ""))
    if ref and not _wip_delete_ref(wt_dir, ref, token=token):
        ok = False
    snap_dir = wip_snapshot_dir(repo_key, issue_num, task_id)
    if os.path.isdir(snap_dir):
        try:
            shutil.rmtree(snap_dir)
        except Exception as e:  # noqa: BLE001 - 清理失败如实返回
            log.warning(f"worktree wip: clear dir failed {snap_dir}: {e}")
            ok = False
        if os.path.exists(snap_dir):
            ok = False
    return ok


def clear_wip_snapshot_for_task(task: dict, *, token: str = "",
                                remap=None) -> bool:
    """任务成功收尾后清理该任务残留 WIP 快照（生产清理入口）。"""
    from src.domains.runtime.engine import repogit
    task = task or {}
    tid = str(task.get("id") or "")
    rk = str(task.get("repo_key") or "")
    num = repogit.issue_num_from(task.get("issue_id") or "")
    cwd = str(task.get("cwd") or "")
    if remap is not None and cwd:
        cwd = remap(cwd)
    if not (tid and rk and num and cwd):
        return False
    return clear_wip_snapshot(cwd, rk, num, tid, token=token)


def archive_wip_dirs(issue_archive_dir: str) -> list:
    """issue 归档目录下的 WIP 任务目录（绝对路径）。"""
    return _archive_dirs_matching(issue_archive_dir, _WIP_DIR_RE)


def _load_wip_meta_from_dir(snap_dir: str) -> dict | None:
    try:
        with open(os.path.join(snap_dir, WIP_META_NAME),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data else None
    except Exception as exc:
        log.warning(f"worktree wip: load snapshot meta failed {snap_dir}: {exc}")
        return None


def _wip_dir_is_active(snap_dir: str) -> bool:
    """未注入恢复提示或元数据不可读的快照视为待恢复活跃快照，不参与淘汰。"""
    meta = _load_wip_meta_from_dir(snap_dir)
    if not meta:
        return True
    return not meta.get("notified_at")


def prune_wip_snapshots(issue_archive_dir: str, *, token: str = "") -> int:
    """按最近修改时间回收陈旧且已注入的 WIP 归档（先删 ref，再删目录）。"""
    eligible = [p for p in archive_wip_dirs(issue_archive_dir)
                if not _wip_dir_is_active(p)]
    keep = _archive_keep_limit()
    if len(eligible) <= keep:
        return 0
    eligible.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)))
    removed = 0
    for path in eligible[:-keep]:
        meta = _load_wip_meta_from_dir(path) or {}
        ref = str(meta.get("ref") or "")
        if ref and not _wip_delete_ref(str(meta.get("worktree") or ""),
                                       ref, token=token):
            log.warning(f"worktree wip: keep snapshot dir after ref delete "
                        f"failed {path} ref={ref}")
            continue
        try:
            shutil.rmtree(path, ignore_errors=False)
            removed += 1
        except Exception as e:  # noqa: BLE001 - 清理失败不影响主流程
            log.warning(f"worktree wip: prune snapshot failed {path}: {e}")
    if removed:
        log.info(f"worktree wip: pruned {removed} old WIP dir(s) under "
                 f"{issue_archive_dir} (keep={keep})")
    return removed


def inject_wip_context(task: dict, env: dict, prompt: str,
                       wt_dir: str = "") -> tuple:
    """下一轮派发注入 WIP 恢复提示（一次性）。

    命中该任务的 WIP 记录且未告知过 → env 注入 ref/目录/机器可读记录，prompt
    追加恢复块（含 diff 摘要与恢复命令）。不自动应用：避免过期改动静默叠到
    新基线上。写入 notified_at 失败时不注入，避免重复提示。
    """
    try:
        from src.domains.runtime.engine.repogit import issue_num_from, is_git_agent
        rk = (task or {}).get("repo_key") or ""
        ag = (task or {}).get("agent_type") or ""
        tid = str((task or {}).get("id") or "")
        num = issue_num_from((task or {}).get("issue_id") or "")
        if not rk or not num or not tid or not ag or not is_git_agent(ag):
            return prompt, False
        if wt_dir and not _wip_identity_matches(wt_dir, rk, num, ag):
            return prompt, False
        meta = load_wip_snapshot(rk, num, tid)
        if not meta or meta.get("notified_at"):
            return prompt, False
        commit = str(meta.get("wip_commit") or "")
        untracked = list(meta.get("untracked") or [])
        _files = ", ".join((meta.get("dirty") or [])[:20]) or "-"
        _restore = (f"git stash apply {commit}" if commit
                    else "copy the archived untracked files back")
        block = (
            "\n\n[grape runtime] NOTE: a previous attempt of this task timed out and "
            "uncommitted work was preserved before retry. "
            f"WIP commit: {commit or 'none'} (ref {meta.get('ref') or '-'}); "
            f"dirty files: {_files}; untracked files: {len(untracked)}. "
            "If the current worktree no longer contains that work, restore it with: "
            f"{_restore}"
            + (f"; untracked files are under {meta.get('untracked_dir')}"
               if untracked else "")
            + ". Only restore when this run has not produced its own uncommitted work; "
            "never reset/lose the current implementation. "
            "(env GRAPE_WIP_SNAPSHOT_INFO carries the machine-readable snapshot.)\n"
        )
        from datetime import datetime, timezone
        updated = dict(meta)
        updated["notified_at"] = datetime.now(timezone.utc).isoformat()
        if not _atomic_json_write(wip_snapshot_path(rk, num, tid), updated):
            log.warning(f"worktree wip: inject notice marker write failed "
                        f"{rk} issue={num} task={tid}")
            return prompt, False
        env["GRAPE_WIP_SNAPSHOT_INFO"] = json.dumps(updated,
                                                    ensure_ascii=False)
        env["GRAPE_WIP_SNAPSHOT_REF"] = str(updated.get("ref") or "")
        env["GRAPE_WIP_SNAPSHOT_DIR"] = str(updated.get("snapshot_dir") or "")
        log.info(f"worktree wip: restore notice injected {rk} issue={num} "
                 f"task={tid} commit={commit[:12] or '-'}")
        return prompt + block, True
    except Exception as e:  # noqa: BLE001 - 注入失败不得阻断任务
        log.warning(f"worktree wip: inject context failed: {e}")
        return prompt, False
