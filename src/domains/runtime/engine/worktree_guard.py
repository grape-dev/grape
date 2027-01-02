"""Worktree 归档与工作区守卫。

数值来源（Issue #4921 B2 台账；可经环境变量覆盖，非法值回落默认；无实测项登记待决策占位）：
- _ARCHIVE_USAGE_CACHE_TTL_SEC 默认 60s：来源=五源登记：<undecided: 缺归档扫盘耗时与容量判断新鲜度测量>；待决策占位，非最终策略值；env GRAPE_WORKTREE_ARCHIVE_USAGE_CACHE_TTL_SEC；
- _ARCHIVE_USAGE_CACHE_SAFE_RATIO 默认 0.9：来源=五源登记：<undecided: 缺缓存误差分布测量>；待决策占位，非最终策略值；env GRAPE_WORKTREE_ARCHIVE_USAGE_CACHE_SAFE_RATIO。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass

from src.kernel.config import log
from src.kernel.task_states import ACTIVE_TASK_STATUSES

BASELINE_SUFFIX = ".fidelity.json"

_ARTIFACT_DIR_PREFIXES = (
    "dist/", "build/", "out/", "node_modules/", "__pycache__/",
    ".skills/", ".project-info/", ".knowledge/", ".org-context/", ".tmp/",
)

_MAX_FILE_BYTES = 5 * 1024 * 1024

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
_GRAPE_ASSET_PREFIXES = (".grape/docs/", ".grape/skills/")
_SESSION_TOKEN_GLOB = ".grape-sess-*.tok"
#: Issue #7035：`.grape/skills` 下只有随仓分发的资产口径可见，其余（运行时物化的
#: 技能目录）一律排除——否则物化产物会让工作区变脏、阻断 rebase/commit。
#: 白名单与仓库根 `.gitignore` 同源，两侧需一起调整。
_GRAPE_ASSET_SKILL_DIRS = ("dev-workflow", "org", "qa")
WORKSPACE_EXCLUDE_PATTERNS = (
    ".git-session/",
    ".git-session-original-*/",
    ".grape/*",
    "!.grape/docs/",
    "!.grape/skills/",
    ".grape/skills/*",
    *tuple(f"!.grape/skills/{_d}/" for _d in _GRAPE_ASSET_SKILL_DIRS),
    _SESSION_TOKEN_GLOB,
    ".grape-workspace.json",
    ".grape-workspace-lease.json",
    ".grape-workspace-children.json",
    ".git-askpass.sh",
    ".git-askpass-wrapper.sh",
    ".m2/",
)


def is_sensitive_commit_path(rel_path: str, gitdir_rel: str = "") -> bool:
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

_CREDENTIAL_PATTERNS_BYTES = tuple(
    (kind, re.compile(pat.pattern.encode("ascii")))
    for kind, pat in _CREDENTIAL_PATTERNS
)
_SCAN_CHUNK_BYTES = 1024 * 1024
_SCAN_OVERLAP_BYTES = 8192
_MAX_SCAN_BYTES = 64 * 1024 * 1024


def _iter_scan_chunks(data: bytes, chunk: int = _SCAN_CHUNK_BYTES,
                      overlap: int = _SCAN_OVERLAP_BYTES):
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
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "diff", "--cached", "--name-only", "-z"],
                 token=token)
    if r is None or r.returncode != 0:
        return False, []
    return True, [p for p in (r.stdout or "").split("\0") if p]


def _indexed_paths_checked(wt_dir: str, token: str = "") -> tuple:
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "ls-files", "-z"], token=token)
    if r is None or r.returncode != 0:
        return False, set()
    return True, {p for p in (r.stdout or "").split("\0") if p}


def _unstage_path(wt_dir: str, rel: str, token: str = "") -> None:
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "reset", "-q", "--", rel], token=token)
    if r is None or r.returncode != 0:
        _run_git(["-C", wt_dir, "rm", "--cached", "-q", "--ignore-unmatch", "--", rel],
                 token=token)


def scan_staged_credentials(wt_dir: str, token: str = "",
                            session_token: str = "") -> dict:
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
            if name not in indexed:
                continue
            if is_sensitive_commit_path(name, gd_rel):
                out["hits"].append({"path": name, "kind": "sensitive_path"})
                continue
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
    try:
        from src.api.merge_gate import scan_text
        if os.path.getsize(path) > _MAX_FILE_BYTES:
            return {"hard": 0, "soft": 0}
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return scan_text(f.read())
    except Exception:
        return {"hard": 0, "soft": 0}


def _scan_staged_blob(wt_dir: str, name: str, token: str) -> dict | None:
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
    hard: dict = {}
    soft: dict = {}
    try:
        unmerged, changed = _staged_and_unmerged(wt_dir, token)
        if changed is None:
            _legacy = _scan_staged_files_legacy(wt_dir, token=token)
            hard, soft = _legacy["hard"], _legacy["soft"]
        elif changed:
            _hit = _grep_cached_markers(wt_dir, changed, token)
            if _hit is None:
                _legacy = _scan_staged_files_legacy(wt_dir, token=token)
                hard, soft = _legacy["hard"], _legacy["soft"]
            else:
                hard, soft = _hit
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
            if xy[0] in "MADRC":
                if path:
                    changed.add(path)
                if xy[0] in "RC" and i < len(fields):
                    i += 1
        return sorted(set(unmerged)), changed
    except Exception as e:
        log.warning(f"worktree guard git status failed: {e}")
        return [], None


_MARKERS_ERE = r"^(<{7}|>{7})( .*)?\r?$|^={7}\r?$"
_MAX_PATHSPEC = 400


def _classify_marker_line(text: str) -> str:
    line = text.rstrip("\r")
    core = line.rstrip()
    if (core.startswith("<" * 7) or core.startswith(">" * 7)) and (len(core) == 7 or core[7] == " "):
        return "hard"
    if line == "=======":
        return "soft"
    return ""


def _grep_cached_markers(wt_dir: str, changed: set, token: str = "") -> tuple | None:
    from src.domains.runtime.engine.repogit import _run_git
    whole_index = len(changed) > _MAX_PATHSPEC
    args = ["-C", wt_dir, "grep", "--cached", "-n", "-I", "-E", _MARKERS_ERE, "--"]
    if not whole_index:
        args.extend(f":(literal){p}" for p in sorted(changed))
    try:
        r = _run_git(args, token=token)
        if r is None:
            return None
        if r.returncode == 1:
            return {}, {}
        if r.returncode != 0:
            log.warning(f"worktree guard git grep rc={r.returncode}: {(r.stderr or '')[:200]}")
            return None
        hard: dict = {}
        soft: dict = {}
        for line in (r.stdout or "").splitlines():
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
    return f"{wt_dir.rstrip('/')}{BASELINE_SUFFIX}"


def save_baseline(wt_dir: str, token: str = "") -> dict:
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
    except Exception as e:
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
    baseline = load_baseline(wt_dir)
    if not baseline:
        return {"modified": [], "removed": [], "baseline_missing": True}
    current = snapshot_functional_files(wt_dir, token=token)
    modified = sorted(k for k, v in baseline.items() if current.get(k) not in (v, None))
    removed = sorted(k for k in baseline if k not in current)
    return {"modified": modified, "removed": removed, "baseline_missing": False}



RESET_ARCHIVE_DIRNAME = os.path.join(".grape", "archive")
BUNDLE_NAME = "worktree.bundle"
MANIFEST_NAME = "manifest.json"
UNTRACKED_SNAPSHOT_DIR = "untracked"
PLATFORM_SNAPSHOT_DIR = "platform"
PLATFORM_MATERIALIZED_DIRS = (".skills", ".project-info", ".knowledge", ".org-context")
DIRTY_PATCH_NAME = "dirty.patch"

_RESET_IGNORE_NAMES = (".git-askpass.sh", ".git-askpass-wrapper.sh", ".grape-workspace.json")
_RESET_IGNORE_PREFIXES = (".skills/", ".project-info/", ".knowledge/", ".tmp/")

_RECLAIM_IGNORE_NAMES = _RESET_IGNORE_NAMES + (".grape-workspace-lease.json",)
_RECLAIM_IGNORE_PREFIXES = _RESET_IGNORE_PREFIXES + (".org-context/",
                                                     ".m2/",
                                                     ".grape-workspace-lease.json.")
RECLAIM_RELEASE_HINT = (
    "release manually: POST /api/issues/<issue_id>/workspace/reset "
    "(archives then removes) once the in-flight work is no longer needed")

_MAX_LOST_COMMITS = 200
_MAX_DIRTY_LIST = 200
_MAX_UNTRACKED_FILES = 2000
_MAX_UNTRACKED_FILE_BYTES = 10 * 1024 * 1024

_SNAPSHOT_EXCLUDE_DIRS = frozenset({
    ".venv", "venv", "env", ".env", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "site-packages", ".tox", ".git", ".gradle",
    "target", "dist", "build",
})
_SNAPSHOT_EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".so", ".o", ".class")
_ARCHIVE_KEEP_DEFAULT = 10
_ARCHIVE_KEEP_DAYS_DEFAULT = 7
_ARCHIVE_MAX_MB_DEFAULT = 2048.0
_BUNDLE_COMMITS_DEFAULT = 50
_BUNDLE_MAX_MB_DEFAULT = 10.0
_SNAPSHOT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]+$")

_ARCHIVE_MAX_DEFAULT_BYTES = 1024 * 1024 * 1024
_ARCHIVE_MAX_FREE_RATIO = 0.05


def _is_snapshot_excluded(rel: str) -> bool:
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


_ARCHIVE_TOTAL_MAX_MB_DEFAULT = 3072
_ARCHIVE_CAPACITY_RATIO = 0.05
_ARCHIVE_USAGE_CACHE: dict = {}


def _env_pos_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


_ARCHIVE_USAGE_CACHE_TTL_SEC = _env_pos_float(
    "GRAPE_WORKTREE_ARCHIVE_USAGE_CACHE_TTL_SEC", 60.0)
_ARCHIVE_USAGE_CACHE_SAFE_RATIO = _env_pos_float(
    "GRAPE_WORKTREE_ARCHIVE_USAGE_CACHE_SAFE_RATIO", 0.9)
if _ARCHIVE_USAGE_CACHE_SAFE_RATIO > 1.0:
    _ARCHIVE_USAGE_CACHE_SAFE_RATIO = 0.9


def _archive_entries_sig(entries: list) -> tuple:
    return tuple((name, round(mtime, 6)) for name, _path, mtime in entries)


def _prune_archive_usage_cache(now_m: float) -> None:
    for root, rec in list(_ARCHIVE_USAGE_CACHE.items()):
        ts = float((rec or {}).get("ts") or 0)
        if now_m - ts >= _ARCHIVE_USAGE_CACHE_TTL_SEC or not os.path.isdir(root):
            _ARCHIVE_USAGE_CACHE.pop(root, None)


def _archive_total_max_mb() -> int:
    val = int(_env_finite_float("GRAPE_WORKTREE_ARCHIVE_TOTAL_MAX_MB",
                                float(_ARCHIVE_TOTAL_MAX_MB_DEFAULT)))
    return val if val > 0 else _ARCHIVE_TOTAL_MAX_MB_DEFAULT


def _normalize_active_issue_key(raw) -> str:
    value = str(raw or "").strip().lstrip("#")
    if not value:
        return ""
    if value.startswith("pr_"):
        match = re.match(r"^pr_(\d+)", value)
        return f"pr-{match.group(1)}" if match else value
    return value


def _active_issue_keys(repo_key: str = "") -> tuple:
    keys: set = set()
    try:
        from src.kernel.bulk_read import reader
        with reader() as c:
            ph = ",".join("?" * len(ACTIVE_TASK_STATUSES))
            params: list = list(ACTIVE_TASK_STATUSES)
            sql = (f"SELECT DISTINCT issue_id FROM agent_tasks "
                   f"WHERE status IN ({ph})")
            if repo_key:
                sql += " AND repo_key=?"
                params.append(repo_key)
            c.execute(sql, tuple(params))
            keys = {k for k in (_normalize_active_issue_key(r[0])
                                for r in c.fetchall() if r and r[0]) if k}
        return True, keys
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.warning("worktree reset guard: local agent_tasks unavailable, "
                        f"refusing archive capacity prune: {e}")
            return False, keys
        log.warning(f"worktree reset guard: active-issue lookup failed: {e}")
        return False, keys


def _archive_dir_in_use(path: str) -> bool:
    try:
        entries = os.listdir("/proc")
    except Exception:
        return True
    target = os.path.realpath(path)
    for name in entries:
        if not name.isdigit():
            continue
        try:
            cwd = os.path.realpath(f"/proc/{name}/cwd")
        except Exception:
            continue
        if cwd == target or cwd.startswith(target.rstrip(os.sep) + os.sep):
            return True
    return False


def _iter_repo_archive_issue_dirs(archive_root: str) -> list:
    out: list = []
    try:
        names = os.listdir(archive_root)
    except OSError:
        return out
    for name in names:
        path = os.path.join(archive_root, name)
        if not os.path.isdir(path):
            continue
        if not (name.isdigit() or name.startswith("pr_")
                or name.startswith("pr-")):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError as e:
            log.debug(f"worktree reset guard: archive dir mtime unreadable, "
                      f"skip {path}: {e}")
            continue
        out.append((name, path, mtime))
    out.sort(key=lambda t: t[2])
    return out


def _archive_dir_deletable(name: str, path: str, mtime_seen: float,
                           active_keys: set) -> tuple:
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


def _archive_usage_index(paths: list) -> tuple:
    info: dict = {}
    path_keys: dict = {p: [] for p in paths}
    for path in paths:
        seen: set = set()
        for dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                except OSError:
                    log.debug("suppressed exception")
                    continue
                key = (st.st_dev, st.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                rec = info.get(key)
                if rec is None:
                    info[key] = [st.st_size, {path}]
                else:
                    rec[1].add(path)
                path_keys[path].append(key)
    total = sum(rec[0] for rec in info.values())
    return total, info, path_keys


def _enforce_archive_capacity(archive_root: str, ratio: float | None = None,
                              total_max_bytes: int | None = None,
                              active: tuple | None = None,
                              repo_key: str = "") -> dict:
    stats = {"removed": 0, "bytes_freed": 0, "pruned_issues": [],
             "limit_bytes": 0, "total_bytes": 0, "skipped": {}}
    if not archive_root or not os.path.isdir(archive_root):
        return stats
    _ratio = _ARCHIVE_CAPACITY_RATIO if ratio is None else float(ratio)
    _total_max = (_archive_total_max_mb() * 1024 * 1024
                  if total_max_bytes is None else int(total_max_bytes))
    limits: list = []
    if _total_max > 0:
        limits.append(_total_max)
    if _ratio > 0:
        try:
            usage = shutil.disk_usage(archive_root)
        except OSError as e:
            if _total_max <= 0:
                return stats
            log.debug(f"worktree reset guard: archive disk_usage failed "
                      f"{archive_root}: {e}")
        else:
            limits.append(int(usage.total * _ratio))
    if not limits:
        return stats
    limit = min(limits)
    stats["limit_bytes"] = limit
    entries = _iter_repo_archive_issue_dirs(archive_root)
    sig = _archive_entries_sig(entries)
    now_m = time.monotonic()
    _prune_archive_usage_cache(now_m)
    cached = _ARCHIVE_USAGE_CACHE.get(archive_root)
    fresh = bool(cached and cached.get("sig") == sig
                 and (now_m - float(cached.get("ts") or 0))
                 < _ARCHIVE_USAGE_CACHE_TTL_SEC)
    if fresh:
        cached_total = float(cached.get("total") or 0)
        if cached_total <= limit * _ARCHIVE_USAGE_CACHE_SAFE_RATIO:
            stats["total_bytes"] = cached_total
            return stats
    total_bytes, inode_info, path_keys = _archive_usage_index(
        [path for _name, path, _mtime in entries])
    stats["total_bytes"] = total_bytes
    if total_bytes <= limit:
        _ARCHIVE_USAGE_CACHE[archive_root] = {
            "sig": sig, "ts": now_m, "total": total_bytes}
        return stats
    _ARCHIVE_USAGE_CACHE.pop(archive_root, None)
    if active is None:
        active = _active_issue_keys(repo_key)
    ok, active_keys = active
    if not ok:
        return stats
    floor_path = entries[-1][1] if entries else ""
    for name, path, mtime in entries[:-1] if floor_path else entries:
        if total_bytes <= limit:
            break
        deletable, reason = _archive_dir_deletable(name, path, mtime, active_keys)
        if not deletable:
            stats["skipped"][reason] = stats["skipped"].get(reason, 0) + 1
            continue
        snap_count = len(archive_snapshot_dirs(path))
        try:
            shutil.rmtree(path, ignore_errors=False)
        except Exception as e:
            log.warning(f"worktree reset guard: archive capacity rmtree failed "
                        f"{path}: {e}")
            stats["skipped"]["failed"] = stats["skipped"].get("failed", 0) + 1
            continue
        freed = 0
        for key in path_keys.get(path, ()):
            rec = inode_info.pop(key, None)
            if rec is None:
                continue
            rec[1].discard(path)
            if not rec[1]:
                freed += rec[0]
            else:
                inode_info[key] = rec
        stats["removed"] += 1
        stats["bytes_freed"] += freed
        total_bytes -= freed
        stats["pruned_issues"].append(
            {"issue": name, "snapshots": snap_count, "bytes": freed})
    if stats["removed"] or stats["skipped"]:
        pruned_desc = ", ".join(
            f"#{p['issue']}({p['snapshots']}份,{p['bytes']}B)"
            for p in stats["pruned_issues"])
        log.info(f"worktree reset guard: archive total-capacity pruned "
                 f"{stats['removed']} issue dir(s) ({stats['bytes_freed']}B, "
                 f"{stats['total_bytes']}B > {limit}B limit) under "
                 f"{archive_root}"
                 + (f" pruned=[{pruned_desc}]" if pruned_desc else "")
                 + (f" skipped={stats['skipped']}" if stats["skipped"] else ""))
    return stats


def enforce_archive_capacity(archive_root: str, repo_key: str = "") -> dict:
    return _enforce_archive_capacity(archive_root, repo_key=repo_key)


from src.domains.runtime.engine import archive_gc as _archive_gc

_ARCHIVE_GC_MAX_BYTES_DEFAULT = _archive_gc.ARCHIVE_GC_MAX_BYTES_DEFAULT
_ARCHIVE_GC_MAX_AGE_DAYS_DEFAULT = _archive_gc.ARCHIVE_GC_MAX_AGE_DAYS_DEFAULT
_ARCHIVE_GC_MIN_AGE_DAYS = _archive_gc.ARCHIVE_GC_MIN_AGE_DAYS
_ARCHIVE_GC_ROOT_RECORD = _archive_gc.ARCHIVE_GC_ROOT_RECORD
ARCHIVE_GC_ROOT_RECORD = _archive_gc.ARCHIVE_GC_ROOT_RECORD


def _env_finite_float(name: str, default: float) -> float:
    """env 浮点值：缺失 / 非数字 / 非有限（inf、nan）一律回退默认。

    非有限值必须在此拦下：`inf` 让上限恒成立（该维度静默失效），其乘算结果在
    `int()` 处抛 OverflowError、`nan` 抛 ValueError，两者都会把异常抛进归档主流程。
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default



def _archive_keep_days_limit() -> int:
    """年龄淘汰保留天数（GRAPE_WORKTREE_ARCHIVE_KEEP_DAYS；非法值回退默认，<=0 关闭）。"""
    return int(_env_finite_float("GRAPE_WORKTREE_ARCHIVE_KEEP_DAYS",
                                 _ARCHIVE_KEEP_DAYS_DEFAULT))



def _archive_max_mb_limit() -> float:
    """单工作区归档总量上限 MB（GRAPE_WORKTREE_ARCHIVE_MAX_MB；非法值回退默认，<=0 关闭）。"""
    return _env_finite_float("GRAPE_WORKTREE_ARCHIVE_MAX_MB", _ARCHIVE_MAX_MB_DEFAULT)



def _archive_bundle_commits() -> int:
    """bundle 近提交窗口 N（GRAPE_WORKTREE_ARCHIVE_BUNDLE_COMMITS；<1/非法回退默认）。

    <1（0/负数）与非法值同口径回退默认：0 不是「关闭」语义，钳到 1 会把「近 N
    提交窗口」压成单提交窗口，恢复窗口比声明的小。
    """
    n = int(_env_finite_float("GRAPE_WORKTREE_ARCHIVE_BUNDLE_COMMITS",
                             _BUNDLE_COMMITS_DEFAULT))
    return n if n >= 1 else _BUNDLE_COMMITS_DEFAULT



def _archive_bundle_max_mb() -> float:
    """单份 bundle 体积目标 MB（GRAPE_WORKTREE_ARCHIVE_BUNDLE_MAX_MB；<=0 不检查）。"""
    return _env_finite_float("GRAPE_WORKTREE_ARCHIVE_BUNDLE_MAX_MB",
                             _BUNDLE_MAX_MB_DEFAULT)

_REMOTE_PROBE_TIMEOUT = 60




def _archive_gc_limits() -> tuple:
    return _archive_gc.archive_gc_limits()


def _dir_size_and_newest(path: str) -> tuple:
    return _archive_gc._dir_size_and_newest(path)


def archive_gc(archive_root: str, now: "float | None" = None) -> dict:
    return _archive_gc.archive_gc(archive_root, now=now)


def archive_gc_for_repo(repo_key: str, now: "float | None" = None) -> dict:
    try:
        return archive_gc(reset_archive_root(repo_key), now=now)
    except Exception as e:
        log.warning(f"worktree archive gc: repo sweep failed {repo_key}: {e}")
        return {"removed": 0, "bytes_freed": 0, "total_bytes": 0, "protected": 0}


def report_archive_bytes(repo_key: str, issue_num, status: str, size: int) -> None:
    return _archive_gc.report_archive_bytes(repo_key, issue_num, status, size)


_REMOTE_PROBE_TIMEOUT = 60



def _is_reset_ignored_path(rel_path: str) -> bool:
    p = (rel_path or "").strip().strip('"')
    if not p:
        return True
    if p in _RESET_IGNORE_NAMES:
        return True
    return any(p.startswith(prefix) for prefix in _RESET_IGNORE_PREFIXES)


def _porcelain_entries_all(wt_dir: str, token: str = "") -> list | None:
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
    from src.domains.runtime.engine.repogit import _run_git
    ref = _resolve_compare_ref(wt_dir, token=token, base_branch=base_branch)
    out["compare_ref"] = ref
    range_arg = f"{ref}..HEAD" if ref else "HEAD --not --remotes"
    cnt = _run_git(["-C", wt_dir, "rev-list", "--count"] + range_arg.split(), token=token,
                   repo_key=repo_key)
    if cnt is None or cnt.returncode != 0:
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
        return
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


def _classify_porcelain_entries(entries) -> dict:
    """把 porcelain 条目分流为 dirty/untracked 并计算计数、截断与溢出。

    可重建目录（.venv/node_modules/__pycache__ 等）必须在计数与
    ``_MAX_UNTRACKED_FILES`` 截断**之前**剔除，否则它们既占配额、又推高
    untracked_overflow → 归档被判不完整 → 仍然拒绝重置。
    """
    dirty, untracked, excluded = [], [], 0
    for xy, path in entries:
        if _is_reset_ignored_path(path):
            continue
        if xy == "??" and _is_snapshot_excluded(path):
            excluded += 1
            continue
        (untracked if xy == "??" else dirty).append(path)
    return {"dirty": dirty[:_MAX_DIRTY_LIST],
            "untracked": untracked[:_MAX_UNTRACKED_FILES],
            "dirty_count": len(dirty),
            "untracked_count": len(untracked),
            "untracked_overflow": max(0, len(untracked) - _MAX_UNTRACKED_FILES),
            "untracked_excluded_count": excluded}


def collect_reset_risk(wt_dir: str, token: str = "", base_branch: str = "",
                       repo_key: str = "", include_unpushed: bool = True) -> dict:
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
            out["risk"] = True
            out["scan_failed"] = True
            return out
        dirty, untracked = [], []
        excluded_untracked = 0
        for xy, path in entries:
            if _is_reset_ignored_path(path):
                continue
            if xy == "??" and _is_snapshot_excluded(path):
                excluded_untracked += 1
                continue
            (untracked if xy == "??" else dirty).append(path)
        out["untracked_excluded_count"] = excluded_untracked
        out["dirty_count"] = len(dirty)
        out["untracked_count"] = len(untracked)
        out["dirty"] = dirty[:_MAX_DIRTY_LIST]
        out["untracked"] = untracked[:_MAX_UNTRACKED_FILES]
        out["untracked_overflow"] = max(0, len(untracked) - _MAX_UNTRACKED_FILES)
        out.update(_classify_porcelain_entries(entries))
        out["risk"] = bool(out["dirty"] or out["untracked"]
                           or out["untracked_overflow"]
                           or out["unpushed_count"] != 0)
        return out
    except Exception as e:
        log.warning(f"worktree reset guard: risk collect failed {wt_dir}: {e}")
        out["risk"] = True
        out["scan_failed"] = True
        return out


def _worktree_dedupe_state(wt_dir: str, token: str = "") -> dict | None:
    """当前工作区去重指纹：HEAD + dirty/untracked 清单 + 内容摘要。

    归档去重不能只看任务/工作区：同一任务在工作区再次产生提交或未提交改动时，
    复用旧快照会让清理删掉新内容。扫描失败或摘要不可读返回 None（调用方不复用）。
    """
    from src.domains.runtime.engine.repogit import _run_git

    try:
        head = _run_git(["-C", wt_dir, "rev-parse", "HEAD"], token=token)
        head_sha = ((head.stdout or "").strip()
                    if head is not None and head.returncode == 0 else "")
        entries = _porcelain_entries_all(wt_dir, token=token)
        if entries is None:
            return None
        cls = _classify_porcelain_entries(entries)
        dirty, untracked = cls["dirty"], cls["untracked"]
        overflow, excluded = cls["untracked_overflow"], cls["untracked_excluded_count"]
        h = hashlib.sha256()
        h.update(f"head={head_sha}\n".encode())
        h.update(json.dumps(dirty, ensure_ascii=False).encode())
        h.update(json.dumps(untracked, ensure_ascii=False).encode())
        h.update(f"excluded={excluded}\noverflow={overflow}\n".encode())
        diff = _run_git(["-C", wt_dir, "diff", "HEAD", "--binary"], token=token)
        if diff is not None and diff.returncode == 0:
            h.update((diff.stdout or "").encode("utf-8", "replace"))
        for rel in untracked:
            p = os.path.join(wt_dir, rel)
            try:
                with open(p, "rb") as f:
                    h.update(f"{rel}:".encode())
                    h.update(f.read(_MAX_UNTRACKED_FILE_BYTES + 1))
            except OSError:
                h.update(f"{rel}:missing".encode())
        return {"head": head_sha, "dirty": dirty, "untracked": untracked,
                "untracked_overflow": overflow,
                "untracked_excluded_count": excluded, "digest": h.hexdigest()}
    except Exception as e:  # noqa: BLE001 - 去重探测失败退回正常归档
        log.warning(f"worktree reset guard: dedupe state failed {wt_dir}: {e}")
        return None


def reset_archive_root(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), *RESET_ARCHIVE_DIRNAME.split("/"))


def reset_record_path(repo_key: str, issue_num, agent_type: str) -> str:
    return os.path.join(reset_archive_root(repo_key), str(issue_num or "0"),
                       f"{agent_type or 'agent'}-reset.json")


TRIGGER_SUCCESSOR_SESSION_TERMINAL = "successor_session_terminal"
TRIGGER_CHILD_PROCESS_EXIT = "child_process_exit"
TRIGGER_LEASE_EXPIRY = "lease_expiry"
TRIGGER_PATROL_TTL = "patrol_ttl"

_DEFERRED_RECORD_SUFFIX = "-reset-deferred.json"


def deferred_reset_record_path(repo_key: str, issue_num, agent_type: str,
                               pr_number="") -> str:
    from src.kernel.pr_scope import normalize_pr_number
    pr = normalize_pr_number(pr_number)
    name = (f"{agent_type or 'agent'}-pr-{pr}-reset-deferred.json"
            if pr else f"{agent_type or 'agent'}-reset-deferred.json")
    return os.path.join(reset_archive_root(repo_key), str(issue_num or "0"), name)


def record_deferred_reset(worktree: str, repo_key: str, issue_num, agent_type: str,
                          *, reason: str, active_sessions, pr_number="",
                          task_id: str = "",
                          trigger: str = TRIGGER_SUCCESSOR_SESSION_TERMINAL,
                          archive: "dict | None" = None) -> dict:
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
    if archive:
        rec["archive_ok"] = bool(archive.get("ok"))
        rec["archive_dir"] = str(archive.get("archive_dir") or "")
        rec["bundle_path"] = str(archive.get("bundle_path") or "")
        rec["archive_error"] = str(archive.get("error") or "")
        if archive.get("deduplicated"):
            rec["archive_deduplicated"] = True
    if rec["scheduled_reset_trigger"] == TRIGGER_LEASE_EXPIRY:
        try:
            from src.domains.runtime.engine.repogit import _read_workspace_lease
            lease = _read_workspace_lease(worktree) or {}
            expires = float(lease.get("expires_at") or 0)
            if expires > now.timestamp():
                rec["deferred_until"] = datetime.fromtimestamp(
                    expires, timezone.utc).isoformat()
        except Exception as e:
            log.debug(f"worktree reset guard: deferred lease probe skipped {worktree}: {e}")
    path = deferred_reset_record_path(repo_key, issue_num, agent_type,
                                      pr_number=pr_number)
    rec["ok"] = _atomic_json_write(path, rec)
    rec["record_path"] = path
    return rec


def clear_deferred_reset_record(repo_key: str, issue_num, agent_type: str,
                                pr_number="") -> bool:
    path = deferred_reset_record_path(repo_key, issue_num, agent_type,
                                      pr_number=pr_number)
    try:
        if os.path.isfile(path):
            os.remove(path)
            return True
    except Exception as e:
        log.warning(f"worktree reset guard: deferred record clear failed {path}: {e}")
    return False


def clear_deferred_reset_for_workdir(path: str, workspace_dir: str = "") -> bool:
    rk, num, ag = parse_issue_workdir(path, workspace_dir=workspace_dir)
    if not (rk and num and ag):
        return False
    return clear_deferred_reset_record(
        rk, num, ag, pr_number=parse_workdir_pr(path, workspace_dir=workspace_dir))


def clear_deferred_reset_records_for_issue(repo_key: str, issue_num) -> int:
    issue_dir = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
    try:
        names = os.listdir(issue_dir)
    except Exception:
        return 0
    removed = 0
    for name in names:
        if not name.endswith(_DEFERRED_RECORD_SUFFIX):
            continue
        try:
            os.remove(os.path.join(issue_dir, name))
            removed += 1
        except Exception as e:
            log.warning(f"worktree reset guard: deferred record clear failed "
                        f"{os.path.join(issue_dir, name)}: {e}")
    return removed


def issue_archive_dirs(repo_key: str, issue_num, agent_type: str = "") -> list:
    issue_dir = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
    out = []
    for archive_dir in archive_snapshot_dirs(issue_dir):
        try:
            with open(os.path.join(archive_dir, MANIFEST_NAME),
                      "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            log.debug("suppressed exception")
            continue
        if agent_type and str(manifest.get("agent") or "") != agent_type:
            continue
        out.append(archive_dir)
    return out


def clear_issue_archives(repo_key: str, issue_num, agent_type: str = "",
                         only=None) -> int:
    targets = list(only) if only is not None else issue_archive_dirs(
        repo_key, issue_num, agent_type)
    removed = 0
    for archive_dir in targets:
        try:
            shutil.rmtree(archive_dir)
            removed += 1
        except Exception as e:
            log.warning(f"worktree reset guard: archive clear failed "
                        f"{archive_dir}: {e}")
    if removed and agent_type:
        record_path = reset_record_path(repo_key, issue_num, agent_type)
        record = load_reset_record(repo_key, issue_num, agent_type)
        if record and str(record.get("archive_dir") or "") in set(targets):
            try:
                os.remove(record_path)
            except Exception as e:
                log.warning(f"worktree reset guard: stale record clear failed "
                            f"{record_path}: {e}")
    if removed:
        log.warning(f"worktree reset guard: cleared {removed} archived "
                    f"snapshot(s) repo={repo_key} issue={issue_num} "
                    f"agent={agent_type or '*'}")
    return removed


def _ensure_private_dir(path: str) -> None:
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
            log.debug("suppressed exception")


def _chmod_private(path: str) -> None:
    try:
        os.chmod(path, 0o600)
    except Exception:
        log.debug("suppressed exception")


def _atomic_json_write(path: str, data: dict) -> bool:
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
    removed = 0
    for path in paths[:-keep]:
        try:
            shutil.rmtree(path, ignore_errors=ignore_errors)
            removed += 1
        except Exception as e:
            log.warning(f"{label}: prune snapshot failed {path}: {e}")
    if removed:
        log.info(f"{label}: pruned {removed} old snapshot(s) under "
                 f"{issue_archive_dir} (keep={keep})")
    return removed


def archive_snapshot_dirs(issue_archive_dir: str) -> list:
    return _archive_dirs_matching(issue_archive_dir, _SNAPSHOT_NAME_RE)


def _prune_archive_snapshots(issue_archive_dir: str) -> int:
    return _prune_paths_keep_newest(
        archive_snapshot_dirs(issue_archive_dir), _archive_keep_limit(),
        issue_archive_dir=issue_archive_dir, label="worktree reset guard",
        ignore_errors=True)

def path_size_bytes(path: str) -> int:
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
                log.debug("suppressed exception")
                continue
    return total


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
        except Exception as e:
            stats["failed"] += 1
            log.warning(f"worktree reset guard: prune snapshot failed {path}: {e}")
    if stats["dirs"]:
        log.info(f"worktree reset guard: pruned {stats['dirs']} old snapshot(s) "
                 f"({stats['bytes']}B) under {issue_archive_dir} (keep={keep})")
    return stats


def _snapshot_dir_age_days(dirname: str) -> float | None:
    """快照目录名 <ts>-<hash> 的时间戳距今天数（解析不出返回 None，该目录不动）。

    年龄只认目录名（生成侧写入）：拷贝/恢复后 mtime 不可信（#5162 Spec 决策）。
    """
    from datetime import datetime, timezone
    try:
        raw = str(dirname or "").split("-", 1)[0]
        dt = datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
    except ValueError:
        return None


def _dir_size_bytes(path: str) -> int:
    """目录字节量（快照体积口径；只统计文件，异常条目跳过）。"""
    return path_size_bytes(path)


def _issue_record_files(issue_dir: str) -> list:
    """issue 归档目录下的机器可读重置记录（{agent}-reset.json）路径清单。"""
    try:
        return [os.path.join(issue_dir, n) for n in os.listdir(issue_dir)
                if n.endswith("-reset.json")
                and os.path.isfile(os.path.join(issue_dir, n))]
    except OSError:
        return []


def _load_json_dict(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _path_inside(path: str, directory: str) -> bool:
    """path 是否指向 directory 目录内（或等于）。"""
    try:
        av, ad = os.path.abspath(str(path or "")), os.path.abspath(directory)
        return av == ad or av.startswith(ad + os.sep)
    except Exception:
        return False


_RECORD_SNAPSHOT_REF_KEYS = ("bundle_path", "auto_restored_bundle", "dirty_patch")


def _record_snapshot_ref_keys(record: dict, snapshot_dir: str) -> list:
    """record 中指向该快照目录内的路径字段（_RECORD_SNAPSHOT_REF_KEYS 命中者）。"""
    return [k for k in _RECORD_SNAPSHOT_REF_KEYS
            if _path_inside(record.get(k) or "", snapshot_dir)]


def _referenced_fields(issue_dir: str, snapshot_dir: str) -> set:
    """所有「未消费」reset 记录（consumed_at 空）指向该快照的路径字段集合。

    已消费记录的告知已送达，引用允许删除后统一重指向/清理。
    """
    keys = set()
    for rp in _issue_record_files(issue_dir):
        rec = _load_json_dict(rp)
        if not rec or rec.get("consumed_at"):
            continue
        keys.update(_record_snapshot_ref_keys(rec, snapshot_dir))
    return keys


_RECORD_REF_FILES = {
    "bundle_path": BUNDLE_NAME,
    "auto_restored_bundle": BUNDLE_NAME,
    "dirty_patch": DIRTY_PATCH_NAME,
}


def _latest_survivor_file(survivors: list, name: str) -> str:
    """幸存快照中「最新且确实含该文件」的路径；无则 ""。

    不能只取最新幸存目录：最新一份可能是 patch_only（无 bundle），把
    bundle_path 指过去 = 清空仍有可用旧 bundle 的记录（recovery 引导回退）。
    """
    for d in reversed(survivors):
        cand = os.path.join(d, name)
        if os.path.isfile(cand):
            return cand
    return ""


def _refs_recoverable_from(survivors: list, keys) -> bool:
    """被引用的字段是否都能在幸存快照里找到同名文件（供重指向）。

    auto_restored_bundle 是历史恢复事实、重指向时一律清空，不需要幸存者。
    """
    for key in keys:
        if key == "auto_restored_bundle":
            continue
        if not _latest_survivor_file(survivors, _RECORD_REF_FILES[key]):
            return False
    return True


def repoint_issue_records(issue_dir: str, deleted: set) -> None:
    """记录重指向：引用已删快照的记录改指最新幸存同类型文件（无幸存则清空）。

    Spec 验收：manifest/记录不得引用已删快照；有幸存者重指向保证 recovery
    引导语义不回退（同一 issue 归档内最新可用快照）。各字段按自身类型取
    「最新含该文件的幸存快照」（bundle → worktree.bundle，dirty_patch →
    dirty.patch），互不串指；auto_restored_bundle 承载历史恢复事实，一律清空。
    recovery 提示随实际可恢复的内容生成（bundle 优先，patch_only 给补丁指引）。
    失败仅告警（重指向是 best-effort，不回滚已完成的淘汰）。

    所有「删快照」的调用方都必须走这里（本模块三层淘汰、sweeper 全局字节档），
    否则 *-reset.json 会残留已删路径。
    """
    survivors = archive_snapshot_dirs(issue_dir)
    bundle_target = _latest_survivor_file(survivors, BUNDLE_NAME)
    patch_target = _latest_survivor_file(survivors, DIRTY_PATCH_NAME)
    for rp in _issue_record_files(issue_dir):
        rec = _load_json_dict(rp)
        if not rec:
            continue
        changed = False
        for snap in deleted:
            for key in _record_snapshot_ref_keys(rec, snap):
                if key == "bundle_path":
                    rec[key] = bundle_target
                elif key == "dirty_patch":
                    rec[key] = patch_target
                else:
                    rec[key] = ""
                changed = True
        if not changed:
            continue
        if rec.get("bundle_path"):
            rec["recovery"] = (f"git fetch {rec['bundle_path']} "
                               f"&& git reset --hard FETCH_HEAD")
        elif rec.get("dirty_patch"):
            rec["recovery"] = f"git apply {rec['dirty_patch']}"
        else:
            rec["recovery"] = ""
        if not _atomic_json_write(rp, rec):
            log.warning(f"worktree reset guard: record repoint failed {rp}")


def prune_archive_retention(archive_root: str) -> int:
    """归档三层淘汰（canonical，Issue #5162）：年龄 → 单工作区总量 → per-issue 份数。

    - 只扫 ``<archive_root>/*/*/`` 两层、幂等、单次扫描量有界（不读 bundle 内容，
      体积按文件字节量 walk 汇总）；
    - 年龄按目录名 <ts>-<hash> 解析（不依赖 mtime）；被未消费记录引用、且幸存
      快照里找不到该字段承载文件的快照跳过（唯一副本保护，按字段判定）；
    - 总量超限最旧优先删；每 issue「最新且确有内容」的一份是未推送内容的唯一
      副本，永不回收（对齐 sweeper #4374 的 per-issue floor 语义）；
    - 份数保留复用 canonical ``_prune_archive_snapshots``（KEEP env 唯一来源）；
    - 删除后对受影响 issue 的 *-reset.json 记录重指向，保证不引用已删快照。

    调用时机（Spec「每次重置落新快照前后」）：归档 impl 落新快照前（必须先于
    建 archive_dir，否则在建空目录会占住 floor）、``archive_worktree_before_reset``
    收口（失败残档丢弃后）；守护清理（``cleanup._prune_bundle_retention``）按
    archive root 复用本函数。
    返回删除份数（best-effort，任何失败只告警不影响归档/重置结论）。
    """
    if not archive_root or not os.path.isdir(archive_root):
        return 0
    try:
        issue_dirs = sorted(
            os.path.join(archive_root, n) for n in os.listdir(archive_root)
            if os.path.isdir(os.path.join(archive_root, n)))
    except OSError:
        return 0
    snaps = {d: archive_snapshot_dirs(d) for d in issue_dirs}
    deleted: dict = {d: set() for d in issue_dirs}
    removed = 0

    def _delete(issue_dir: str, path: str) -> bool:
        nonlocal removed
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"worktree reset guard: retention remove failed {path}: {e}")
            return False
        deleted[issue_dir].add(os.path.abspath(path))
        removed += 1
        return True

    keep_days = _archive_keep_days_limit()
    if keep_days > 0:
        for issue_dir, lst in snaps.items():
            stale = [p for p in lst
                     if (age := _snapshot_dir_age_days(os.path.basename(p)))
                     is not None and age > keep_days]
            if not stale:
                continue
            survivors = [p for p in lst if p not in stale]
            for p in stale:
                refs = _referenced_fields(issue_dir, p)
                if refs and not _refs_recoverable_from(survivors, refs):
                    continue
                _delete(issue_dir, p)

    max_bytes = int(_archive_max_mb_limit() * 1024 * 1024)
    if max_bytes > 0:
        remaining = {d: [p for p in lst if os.path.abspath(p) not in deleted[d]]
                     for d, lst in snaps.items()}
        newest = {}
        for d, lst2 in remaining.items():
            for p in reversed(lst2):
                if _dir_size_bytes(p):
                    newest[d] = p
                    break
        flat = sorted((p for lst2 in remaining.values() for p in lst2),
                      key=lambda p: os.path.basename(p))
        total = sum(_dir_size_bytes(p) for p in flat)
        floor_hit = False
        for p in flat:
            if total <= max_bytes:
                break
            if p == newest.get(os.path.dirname(p)):
                floor_hit = True
                continue
            size = _dir_size_bytes(p)
            if _delete(os.path.dirname(p), p):
                total -= size
        if total > max_bytes and floor_hit:
            log.info(f"worktree reset guard: archive retention stops at per-issue "
                     f"floor: {total}B > {max_bytes}B under {archive_root}")

    for issue_dir in issue_dirs:
        before = {os.path.abspath(p) for p in snaps[issue_dir]
                  if os.path.abspath(p) not in deleted[issue_dir]}
        try:
            _prune_archive_snapshots(issue_dir)
        except Exception as e:
            log.warning(f"worktree reset guard: keep prune failed {issue_dir}: {e}")
            continue
        after = {os.path.abspath(p) for p in archive_snapshot_dirs(issue_dir)}
        gone = before - after
        deleted[issue_dir] |= gone
        removed += len(gone)

    for issue_dir, delset in deleted.items():
        if not delset:
            continue
        try:
            repoint_issue_records(issue_dir, delset)
        except Exception as e:
            log.warning(f"worktree reset guard: repoint records failed {issue_dir}: {e}")

    if removed:
        log.info(f"worktree reset guard: archive retention removed {removed} "
                  f"snapshot(s) under {archive_root} (days={keep_days}, "
                  f"max_mb={_archive_max_mb_limit()}, keep={_archive_keep_limit()})")
    return removed


def _snapshot_untracked(wt_dir: str, archive_dir: str, untracked: list,
                        overflow: int = 0) -> tuple:
    copied, skipped, excluded = [], [], []
    dst_root = os.path.join(archive_dir, UNTRACKED_SNAPSHOT_DIR)
    if overflow > 0:
        skipped.append({"path": "", "reason": "file_count_cap",
                        "skipped_count": int(overflow)})
    for rel in untracked[:_MAX_UNTRACKED_FILES]:
        if _is_snapshot_excluded(rel):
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
            shutil.copytree(src, dst, symlinks=True)
            count = sum(len(files) for _r, _d, files in os.walk(dst))
            entries.append({"name": name, "files": count})
        return entries, ""
    except Exception as e:
        log.warning(f"worktree reset guard: platform snapshot failed {wt_dir}: {e}")
        return [], f"platform asset snapshot failed: {e}"


def _archive_base_identity(wt_dir: str, base_branch: str = "",
                           token: str = "") -> tuple:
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
                        bundle_info: "dict | None" = None,
                        archive_dir: str = "",
                        bundle_mode: str = "", bundle_commits: int = 0,
                        bundle_base: str = "",
                        worktree: str = "") -> dict:
    """归档 manifest / 机器可读记录（同一份内容，落两处）。"""
    try:
        bundle_size = os.path.getsize(bundle_path) if bundle_path else 0
    except Exception:
        bundle_size = 0
    binfo = dict(bundle_info or {})
    binfo.setdefault("status", "created" if bundle_path else "skipped")
    binfo.setdefault("mode", bundle_mode or "incremental")
    binfo["bytes"] = binfo.get("bytes") or bundle_size
    bundle_created = bool(bundle_path)
    bundle_scope = str(bundle_mode or binfo.get("mode") or "")
    if bundle_mode == "patch_only" or not bundle_path:
        recovery = ("patch-only snapshot (no commit bundle): restore dirty.patch "
                    "and the untracked/ snapshot on a fresh baseline")
    else:
        recovery = f"git fetch {bundle_path} && git reset --hard FETCH_HEAD"
    return {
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
        "bundle": binfo,
        "bundle_path": bundle_path,
        "bundle_created": bundle_created,
        "bundle_scope": bundle_scope if bundle_created else "",
        "bundle_size": bundle_size,
        "bundle_mode": bundle_mode,
        "bundle_commits": bundle_commits,
        "bundle_base": bundle_base,
        "archive_dir": archive_dir,
        "dirty_patch": dirty_patch,
        "archived_at": archived_at,
        "reset_reason": reason or "reset",
        "repo_key": repo_key,
        "issue_number": str(issue_num or ""),
        "agent": agent_type or "",
        "worktree": os.path.abspath(worktree) if worktree else "",
        "branch": risk["branch"],
        "head": risk["head"],
        "head_missing": bool(risk.get("head_missing")),
        "compare_ref": risk["compare_ref"],
        "remote_head": risk.get("remote_head", ""),
        "task_id": task_id or "",
        "worker": os.environ.get("HOSTNAME", ""),
        "recovery": recovery,
    }


def _record_bundle_archive_notice(repo_key: str, issue_num, agent_type: str,
                                  task_id: str, archive_dir: str,
                                  bundle_created: bool, bundle_path: str,
                                  unpushed_count: int, dirty_count: int,
                                  untracked_count: int) -> None:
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
                     f"untracked={int(untracked_count or 0)} path={bundle_path}"),
            payload={"archive_path": bundle_path, "artifact": "worktree.bundle",
                     "snapshot_id": os.path.basename(os.path.dirname(bundle_path)),
                     "unpushed_count": int(unpushed_count or 0),
                     "dirty_count": int(dirty_count or 0),
                     "untracked_count": int(untracked_count or 0),
                     "task_id": str(task_id or ""),
                     "agent_type": agent_type or ""},
            idempotency_key=(f"workspace-archive:{repo_key}:"
                             f"{str(issue_num).lstrip('#')}:{agent_type or ''}:"
                             f"{task_id or '-'}:{path}"),
        )
    except Exception as e:
        log.warning(f"worktree bundle archive notice failed {bundle_path}: {e}")


def _archive_bundle_tier_base(risk: dict) -> str:
    """未推送增量档的区间基（rev-list 可解析形态）。

    compare_ref 为本地 ref（`@{upstream}`/`refs/...`）时直接用；远端复核形态
    （`ls-remote:origin/<branch>`）改用复核拿到的 sha（sha 不在本地时该档
    create 失败，_create_archive_bundle 自动降下一档）。
    """
    ref = str(risk.get("compare_ref") or "")
    if ref and not ref.startswith("ls-remote:"):
        return ref
    return str(risk.get("remote_head") or "")



def _previous_bundle_fingerprint(issue_archive_dir: str) -> tuple:
    try:
        snapshots = archive_snapshot_dirs(issue_archive_dir)
    except Exception as e:
        log.warning(f"worktree reset guard: archive snapshot scan failed "
                    f"{issue_archive_dir}: {e}")
        return "", "", ""
    for snap in reversed(snapshots):
        manifest_path = os.path.join(snap, MANIFEST_NAME)
        if not os.path.isfile(manifest_path):
            continue
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            log.debug(f"worktree reset guard: bundle manifest unreadable "
                      f"{manifest_path}: {e}")
            continue
        if not isinstance(data, dict) or data.get("bundle_mode") == "patch_only":
            continue
        head = str(data.get("bundle_head_sha") or data.get("head") or "")
        bundle = str(data.get("bundle_path") or "")
        base = str(data.get("bundle_base_sha") or data.get("bundle_base") or "")
        if head and bundle and os.path.isfile(bundle):
            return head, bundle, base
    return "", "", ""


def _create_archive_bundle(wt_dir: str, bundle_path: str, risk: dict,
                           token: str = "") -> dict:
    """bundle 两级裁剪 + 超限降级（#5162 治本：全历史 110~117MB/份 → MB 级）。

    档位顺序（体积目标 GRAPE_WORKTREE_ARCHIVE_BUNDLE_MAX_MB，默认 10MB；
    <=0 不做体积检查）：
    1. ``unpushed``：`<base>..HEAD` 未推送增量——归档的保全对象就是未推送链，
       单份最小；prerequisites 为基线尖端，恢复端在同一 mirror 上可满足；
    2. ``recent``：`--max-count=N HEAD` 近 N 提交窗口（N =
       GRAPE_WORKTREE_ARCHIVE_BUNDLE_COMMITS，默认 50；边界提交作 prerequisite，
       实测 git 对窗口边界同样要求 prerequisites）；
    3. ``patch_only``：两级均超体积目标 → 不落 bundle，仅 dirty patch + 未跟踪
       快照 + HEAD sha / branch / compare_ref 元数据——**降级不失败**（Spec：重置
       不被归档阻断），manifest 标 bundle_mode 供恢复端区分口径。

    生成 / verify 硬失败（非体积原因）= 归档不可信：非末档降下一档，末档失败
    返回 err，调用方拒绝重置（fail-closed 口径与 #2041 一致）。
    返回 {"mode", "commits", "base", "err"}。
    """
    from src.domains.runtime.engine.repogit import bundle_create, bundle_verify
    limit_bytes = int(_archive_bundle_max_mb() * 1024 * 1024)
    window = _archive_bundle_commits()
    tiers: list = []
    if risk.get("unpushed_count") != 0:
        base = _archive_bundle_tier_base(risk)
        if base:
            tiers.append(("unpushed", [f"{base}..HEAD"], 0, base))
    tiers.append(("recent", [f"--max-count={window}", "HEAD"], window, ""))
    last_mode = tiers[-1][0]

    def _rm_bundle() -> None:
        try:
            os.remove(bundle_path)
        except OSError:
            pass

    def _over_limit() -> bool:
        try:
            size = os.path.getsize(bundle_path)
        except OSError:
            return True
        return limit_bytes > 0 and size > limit_bytes

    for mode, rev_args, commits, base in tiers:
        ok, err, _info = bundle_create(wt_dir, bundle_path, token=token, rev_args=rev_args)
        if not ok:
            if mode == last_mode:
                return {"mode": "", "commits": 0, "base": "",
                        "err": f"bundle create failed: {err}"}
            _rm_bundle()
            continue
        if not bundle_verify(wt_dir, bundle_path, token=token):
            if mode == last_mode:
                return {"mode": "", "commits": 0, "base": "",
                        "err": "bundle verify failed"}
            _rm_bundle()
            continue
        if _over_limit():
            _rm_bundle()
            continue
        return {"mode": mode, "commits": commits, "base": base, "err": ""}
    return {"mode": "patch_only", "commits": 0, "base": "", "err": ""}



def _archive_worktree_before_reset_impl(wt_dir: str, repo_key: str, issue_num,
                                  agent_type: str, token: str = "",
                                  base_branch: str = "", reason: str = "",
                                  task_id: str = "") -> dict:
    from datetime import datetime, timezone
    import uuid
    from src.domains.runtime.engine.repogit import _run_git, unpushed_commits

    res = {"risk": False, "archived": False, "ok": True, "error": "",
           "archive_dir": "", "bundle_path": "", "record_path": "", "record": {},
           "skipped": []}
    if not wt_dir or not os.path.isdir(wt_dir):
        return res
    risk = collect_reset_risk(wt_dir, token=token, base_branch=base_branch,
                              repo_key=repo_key)
    _plat_present = [d for d in PLATFORM_MATERIALIZED_DIRS
                     if os.path.isdir(os.path.join(wt_dir, d))]
    res["risk"] = bool(risk["risk"] or _plat_present)
    if not res["risk"]:
        return res
    if not risk["risk"]:
        risk = dict(risk)
        risk["risk"] = True
        risk["platform_assets_only"] = True
    if risk.get("scan_failed"):
        res["ok"] = False
        res["error"] = ("worktree scan failed: cannot enumerate "
                        "uncommitted/untracked content to archive")
        log.warning(f"worktree reset guard: refuse reset, worktree scan failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}")
        return res

    archived_at = datetime.now(timezone.utc).isoformat()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_root = reset_archive_root(repo_key)
    archive_dir = os.path.join(archive_root, str(issue_num or "0"),
                              f"{stamp}-{uuid.uuid4().hex[:8]}")
    bundle_path = os.path.join(archive_dir, BUNDLE_NAME)
    try:
        res["pruned_pre"] = prune_archive_retention(archive_root)
    except Exception as e:
        log.warning(f"worktree reset guard: pre-landing retention failed "
                    f"{repo_key} issue={issue_num}: {e}")
    try:
        _ensure_private_dir(archive_dir)
    except Exception as e:
        res["ok"] = False
        res["error"] = f"archive mkdir failed: {e}"
        return res

    bundle_meta = None
    head_sha = str(risk.get("head") or "")
    prev_head, prev_bundle, prev_base = _previous_bundle_fingerprint(
        os.path.dirname(archive_dir))
    if head_sha and prev_head == head_sha and prev_bundle and os.path.isfile(
            prev_bundle):
        from src.domains.runtime.engine.repogit import bundle_verify
        for fallback in ("link", "copy"):
            try:
                if fallback == "link":
                    os.link(prev_bundle, bundle_path)
                else:
                    shutil.copy2(prev_bundle, bundle_path)
            except OSError:
                continue
            if bundle_verify(wt_dir, bundle_path, token=token):
                bundle_meta = {"mode": "reused", "commits": 0,
                               "base": prev_base, "err": ""}
                break
            try:
                os.remove(bundle_path)
            except OSError:
                pass
    if bundle_meta is None:
        bundle_meta = _create_archive_bundle(wt_dir, bundle_path, risk,
                                             token=token)
    if bundle_meta["err"]:
        res.update({"ok": False, "archive_dir": archive_dir,
                    "error": bundle_meta["err"]})
        return res
    bundle_mode = bundle_meta["mode"]
    if bundle_mode == "patch_only" or not bundle_path:
        bundle_path = ""
        bundle_mode = bundle_mode or "patch_only"
    else:
        _chmod_private(bundle_path)
    bundle_created = bool(bundle_path)
    bundle_scope = bundle_mode
    binfo = {"status": "created" if bundle_created else "skipped",
             "mode": bundle_mode, "bytes": 0, "unpushed": risk.get("unpushed_count", 0)}
    try:
        if bundle_created:
            binfo["bytes"] = os.path.getsize(bundle_path)
    except OSError:
        binfo["bytes"] = 0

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
                                 bundle_info=binfo, archive_dir=archive_dir,
                                 bundle_mode=bundle_mode,
                                 bundle_commits=bundle_meta["commits"],
                                 bundle_base=bundle_meta["base"],
                                 worktree=wt_dir)
    record["platform_assets"] = plat_entries
    record["platform_snapshot"] = PLATFORM_SNAPSHOT_DIR if plat_entries else ""
    _mb, _mref, _mtip = _archive_base_identity(wt_dir, base_branch, token=token)
    if _mtip:
        record["base_branch"] = _mb
        record["base_ref"] = _mref
        record["base_tip"] = _mtip
    record["archive_dir"] = archive_dir
    # Issue #7091：归档目录基名是稳定快照标识，failure_info/恢复侧据此定位。
    record["snapshot_id"] = os.path.basename(archive_dir)
    manifest_path = os.path.join(archive_dir, MANIFEST_NAME)
    if not _atomic_json_write(manifest_path, record):
        res["ok"] = False
        res["error"] = "manifest write failed"
        return res
    if snap_skipped:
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

    record_path = reset_record_path(repo_key, issue_num, agent_type)
    if not _atomic_json_write(record_path, record):
        res["ok"] = False
        res["error"] = "reset record write failed"
        return res

    res.update({"archived": True, "archive_dir": archive_dir,
                "bundle_path": bundle_path, "record_path": record_path,
                "snapshot_id": record.get("snapshot_id", ""),
                "record": record})
    report_archive_bytes(repo_key, issue_num,
                        binfo.get("status") or ("created" if bundle_path else "skipped"),
                        binfo.get("bytes") or 0)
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
            _root = os.path.dirname(os.path.dirname(_archive_dir))
            res["pruned"] = prune_archive_retention(_root)
            try:
                res["capacity_pruned"] = _enforce_archive_capacity(
                    _root, repo_key=repo_key)
            except Exception as e:
                log.warning(f"worktree reset guard: archive capacity check "
                            f"failed {_archive_dir}: {e}")
        except Exception as e:
            log.warning(f"worktree reset guard: archive cleanup failed {_archive_dir}: {e}")
    return res


def find_archived_worktree_snapshot(repo_key: str, issue_num, agent_type: str,
                                    *, task_id: str, worktree: str,
                                    token: str = "") -> dict | None:
    """按「任务 + 工作区 + 当前 head/脏状态」查找可复用的归档快照。

    同一任务再次产生提交或未提交改动时，旧快照的 head/dirty 指纹不匹配，
    必须重新归档，避免清理复用旧 bundle 后丢掉新内容。
    """
    if not task_id or not worktree:
        return None
    want_wt = os.path.abspath(worktree)
    state = _worktree_dedupe_state(want_wt, token=token)
    if state is None:
        return None
    for archive_dir in reversed(issue_archive_dirs(repo_key, issue_num, agent_type)):
        try:
            with open(os.path.join(archive_dir, MANIFEST_NAME),
                      "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception as e:  # noqa: BLE001 - manifest 缺失/损坏不参与去重
            log.warning(f"worktree reset guard: dedupe manifest unreadable "
                        f"{archive_dir}: {e}")
            continue
        if str(manifest.get("task_id") or "") != str(task_id):
            continue
        if str(manifest.get("worktree") or "") != want_wt:
            continue
        if str(manifest.get("head") or "") != state["head"]:
            continue
        if list(manifest.get("dirty") or []) != state["dirty"]:
            continue
        if list(manifest.get("untracked") or []) != state["untracked"]:
            continue
        stored_digest = str(manifest.get("state_digest") or "")
        if not stored_digest or stored_digest != state["digest"]:
            continue
        bundle = str(manifest.get("bundle_path")
                     or os.path.join(archive_dir, BUNDLE_NAME))
        if not os.path.isfile(bundle):
            continue
        return {"risk": True, "archived": True, "ok": True, "error": "",
                "archive_dir": archive_dir, "bundle_path": bundle,
                "record_path": reset_record_path(repo_key, issue_num, agent_type),
                "record": manifest, "skipped": [], "deduplicated": True}
    return None


def archive_worktree_before_reset_idempotent(
        wt_dir: str, repo_key: str, issue_num, agent_type: str,
        token: str = "", base_branch: str = "", reason: str = "",
        task_id: str = "") -> dict:
    """「先归档、后清理/登记」统一前置入口：按任务+工作区+现场指纹幂等去重。

    同一任务同一工作区且 head/dirty 状态未变时复用既有快照，避免推迟登记与后续
    清理重复写整份归档；现场已变化或无 task_id（巡检/人工路径）时重新归档。
    """
    if wt_dir and task_id:
        try:
            existing = find_archived_worktree_snapshot(
                repo_key, issue_num, agent_type, task_id=task_id,
                worktree=wt_dir, token=token)
        except Exception as e:  # noqa: BLE001 - 去重探测失败退回正常归档
            log.warning(f"worktree reset guard: archive dedupe probe failed "
                        f"{repo_key} issue={issue_num}: {e}")
            existing = None
        if existing:
            return existing
    return archive_worktree_before_reset(
        wt_dir, repo_key, issue_num, agent_type, token=token,
        base_branch=base_branch, reason=reason, task_id=task_id)


def load_reset_record(repo_key: str, issue_num, agent_type: str) -> dict | None:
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
        except Exception as e:
            log.warning(f"worktree reset guard: mark manifest stale failed "
                        f"{manifest_path}: {e}")
    return bool(ok)


def mark_reset_record_consumed(repo_key: str, issue_num, agent_type: str,
                               task_id: str = "") -> bool:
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
    if (len(parts) >= 4 and parts[-4] == "issues"
            and parts[-2].startswith("pr-")):
        return parts[-3], parts[:-4], False
    if len(parts) >= 3 and parts[-3] == "issues":
        return parts[-2], parts[:-3], False
    if len(parts) >= 3 and parts[-2] == "issues":
        return parts[-1], parts[:-3], True
    return None, [], False


def parse_issue_workdir(path: str, workspace_dir: str = "") -> tuple:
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
            agent, issue_part = parts[-1], parts[-3]
            identity = parts[:-4]
            if not issue_part.isdigit():
                return "", "", ""
        elif len(parts) >= 4 and parts[-3] == "prs":
            agent, issue_part = parts[-1], parts[-2]
            identity = parts[:-3]
            if not issue_part.isdigit():
                return "", "", ""
        else:
            issue_part, identity, legacy = _parse_issue_segment(parts)
            if issue_part is None:
                return "", "", ""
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


_SYNTHETIC_ISSUE_PREFIXES = ("autopilot-",)


def parse_workdir_pr(path: str, workspace_dir: str = "") -> str:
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
    task_issue = str(issue_id or "").strip().lstrip("#").strip()
    if not task_issue or task_issue == "0":
        return True, ""
    if task_issue.startswith(_SYNTHETIC_ISSUE_PREFIXES):
        return True, ""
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
    p = (rel_path or "").strip().strip('"')
    if not p:
        return True
    if p in _RECLAIM_IGNORE_NAMES:
        return True
    return any(p.startswith(prefix) for prefix in _RECLAIM_IGNORE_PREFIXES)


def workspace_reclaim_guard(path: str, token: str = "",
                            now: float | None = None) -> dict:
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
        try:
            from src.domains.runtime.engine.cleanup import workdir_has_active_task
            if workdir_has_active_task(path):
                out.update(allow=False, reason="active_task",
                           alert=f"workspace reclaim skipped: active task "
                                 f"reference path={path}")
                log.info(out["alert"])
                return out
        except Exception:
            out.update(allow=False, reason="active_task_probe_error",
                       alert=f"workspace reclaim skipped: active task probe "
                             f"error path={path}")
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
    out = {"allow": False, "reason": "", "bundle_path": "", "archive_dir": "",
           "archived_at": "", "error": ""}
    try:
        try:
            from src.domains.runtime.engine.cleanup import workdir_has_active_task
            if workdir_has_active_task(path):
                log.warning(f"worktree reset guard: keep {path} "
                            f"(active task reference)")
                out.update(allow=False, reason="active_task")
                return out
        except Exception:
            log.warning(f"worktree reset guard: active task probe error, keep {path}")
            out.update(allow=False, reason="active_task_probe_error")
            return out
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
    return bool(reclaim_issue_workdir(path, reason=reason, token=token,
                                      skip_if_dirty=skip_if_dirty)["allow"])


def restore_platform_assets(archive_dir: str, wt_dir: str) -> dict:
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


DIRTY_PATCH_RECONCILE_KEY = "dirty_patch_reconcile"


def _dirty_patch_files(patch_path: str) -> list:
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
    except Exception as e:
        log.warning(f"worktree reset guard: dirty patch parse failed {patch_path}: {e}")
    return files


def _iter_issue_archive_dirs(repo_key: str, issue_num) -> list:
    root = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
    try:
        if not os.path.isdir(root):
            return []
        return [os.path.join(root, name) for name in os.listdir(root)
                if os.path.isdir(os.path.join(root, name))]
    except Exception as e:
        log.warning(f"worktree reset guard: archive dir scan failed "
                    f"{repo_key} issue={issue_num}: {e}")
        return []


def latest_archived_dirty_patch(repo_key: str, issue_num, agent_type: str = "") -> str:
    try:
        rec = load_reset_record(repo_key, issue_num, agent_type) if agent_type else None
        if rec and rec.get("dirty_patch"):
            p = rec["dirty_patch"]
            if os.path.isfile(p):
                return p
        cands = []
        for ad in _iter_issue_archive_dirs(repo_key, issue_num):
            p = os.path.join(ad, DIRTY_PATCH_NAME)
            if os.path.isfile(p):
                cands.append((os.path.getmtime(p), p))
        return max(cands)[1] if cands else ""
    except Exception as e:
        log.warning(f"worktree reset guard: dirty patch lookup failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")
        return ""


def _collect_conflict_files(wt_dir: str, files: list) -> list:
    out = []
    for rel in files:
        if os.path.isfile(os.path.join(wt_dir, rel + ".rej")):
            out.append(rel)
    return out


def _files_equal(a: str, b: str) -> bool:
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except Exception:
        return False


def _snapshot_worktree_paths(wt_dir: str, files: list):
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
        except Exception as e:
            log.warning(f"worktree reset guard: cannot snapshot {rel}: {e}")
            return None
    return snap


def _restore_worktree_paths(wt_dir: str, snap: dict) -> list:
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
        except Exception as e:
            failed.append(rel)
            log.warning(f"worktree reset guard: rollback {rel} failed: {e}")
    return failed


def _git_index_path(wt_dir: str, token: str = "") -> str:
    from src.domains.runtime.engine.repogit import _run_git
    cp = _run_git(["-C", wt_dir, "rev-parse", "--git-path", "index"], token=token)
    if cp is None or cp.returncode != 0:
        return ""
    p = (cp.stdout or "").strip()
    if not p:
        return ""
    return p if os.path.isabs(p) else os.path.join(wt_dir, p)


def _restore_index(index_path: str, index_bytes: bytes) -> None:
    if not index_path or index_bytes is None:
        return
    tmp = index_path + ".reconcile-restore"
    with open(tmp, "wb") as f:
        f.write(index_bytes)
    os.replace(tmp, index_path)


def _unstage_paths(wt_dir: str, files: list, token: str = "") -> None:
    from src.domains.runtime.engine.repogit import _run_git
    if not files:
        return
    _run_git(["-C", wt_dir, "reset", "-q", "--"] + list(files), token=token)


def _declared_changes(rec: dict) -> tuple:
    rec = rec or {}
    dirty = list(rec.get("dirty") or [])
    untracked = list(rec.get("untracked_snapshot")
                     if rec.get("untracked_snapshot") is not None
                     else (rec.get("untracked") or []))
    return dirty, untracked


def _status_changed_paths(entries: list) -> set:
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
        except Exception as e:
            log.warning(f"worktree reset guard: write {key} to manifest failed "
                        f"{manifest}: {e}")


def _persist_dirty_patch_reconcile(repo_key: str, issue_num, agent_type: str,
                                   receipt: dict, patch_path: str = "") -> None:
    _persist_reconcile(repo_key, issue_num, agent_type, DIRTY_PATCH_RECONCILE_KEY,
                       receipt, patch_path or str(receipt.get("patch_path") or ""))


def reconcile_archived_dirty_patch(wt_dir: str, repo_key: str, issue_num,
                                   agent_type: str = "", token: str = "") -> dict:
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

    snap = _snapshot_worktree_paths(wt_dir, files) if files else None
    index_path = ""
    index_bytes = None
    if snap is not None:
        index_path = _git_index_path(wt_dir, token=token)
        if index_path and os.path.isfile(index_path):
            try:
                with open(index_path, "rb") as f:
                    index_bytes = f.read()
            except Exception as e:
                log.warning(f"worktree reset guard: cannot snapshot index "
                            f"{index_path}: {e}")
                snap = None
    if snap is not None:
        tw = _run_git(["-C", wt_dir, "apply", "--3way", patch_path], token=token)
        if tw is not None and tw.returncode == 0:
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
        except Exception as e:
            log.warning(f"worktree reset guard: index rollback failed "
                        f"{index_path}: {e}")
        log.info(f"worktree reset guard: 3way failed, rolled back to pre-apply "
                 f"state (repo={repo_key} issue={issue_num} "
                 f"agent={agent_type} rollback_failed={len(_rollback)})")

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
        for ad in _iter_issue_archive_dirs(repo_key, issue_num):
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
    except Exception as e:
        log.warning(f"worktree reset guard: archive dir lookup failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")
    return max(cands)[1] if cands else ""


def reconcile_archived_untracked(wt_dir: str, repo_key: str, issue_num,
                                 agent_type: str = "", token: str = "") -> dict:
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
        except Exception as e:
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
                                        agent_type: str = "", token: str = "",
                                        task_id: str = "") -> dict:
    from datetime import datetime, timezone
    # 归档快照属于**归档时的那个任务**（record/reset_record 里的 task_id）。工作区重建时
    # 只有「同一个任务回来接着跑」才该把当时的未提交改动贴回去；换了新任务还回放，等于把
    # 上一个任务被终止时丢下的脏改动悄悄塞进新任务的起点，而且这些旧 patch 会在每次重建
    # 时被反复重放（reset record 不会自动失效），重建永远拿不到干净基线。归档本身保留，
    # 供人工取证。
    _prior_task = ""
    try:
        _rec = load_reset_record(repo_key, issue_num, agent_type) or {}
        _archived_task = str(_rec.get("task_id") or "")
        if task_id and _archived_task and _archived_task != str(task_id):
            _prior_task = _archived_task
    except Exception as e:  # noqa: BLE001 - 归属探测失败不阻断既有恢复口径
        log.warning(f"worktree reset guard: reset record unreadable "
                    f"(repo={repo_key} issue={issue_num} agent={agent_type}): {e}")
    if _prior_task:
        log.warning(f"worktree reset guard: skip replay of prior-task archive "
                    f"(repo={repo_key} issue={issue_num} agent={agent_type} "
                    f"archived_task={_prior_task} task_id={task_id}) "
                    f"reason=prior_task_archive")
        return {"replay_ok": True, "skipped": "prior_task_archive",
                "archived_task_id": _prior_task, "task_id": str(task_id),
                "replayed_files": [], "conflict_files": [],
                "archive_dir": str(_rec.get("archive_dir") or ""),
                "skipped_at": datetime.now(timezone.utc).isoformat()}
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
            return prompt, False
        if record.get("archive_stale"):
            log.info(f"worktree reset guard: archive stale, skip reset notice "
                     f"{rk} issue={num} agent={ag} "
                     f"reason={record.get('archive_stale_reason', '')}")
            mark_reset_record_consumed(rk, num, ag,
                                       task_id=(task or {}).get("id") or "")
            return prompt, False
        # 同 reconcile_archived_worktree_changes：归档属于归档时的任务，换了新任务既不会
        # 回放这些改动，也就不该告诉新任务「你的工作区被重置了、改动已还原」——那会让
        # agent 以为自己继承了一份并不存在的前情。
        _cur_task = str((task or {}).get("id") or "")
        _archived_task = str(record.get("task_id") or "")
        if _cur_task and _archived_task and _archived_task != _cur_task:
            log.info(f"worktree reset guard: skip reset notice for prior-task archive "
                     f"(repo={rk} issue={num} agent={ag} "
                     f"archived_task={_archived_task} task_id={_cur_task})")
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

_RECOVERABLE_REASONS = frozenset({
    "head_unreachable", "head_unresolvable", "count_parse_failed",
    "ff_failed", "diverged", "stale_baseline_dirty", "stale_baseline_unreadable",
    "stale_baseline_reset_failed", "stale_baseline_ahead_unknown",
    "worktree_occupied", "not_git_repo",
})
_UNRECOVERABLE_AHEAD_REASONS = frozenset({"diverged_unaligned", "diverged"})


def _worktree_gitdir(wt_dir: str) -> str:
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
        except Exception:
            return ""
    return ""


def detect_worktree_lock_files(wt_dir: str) -> list:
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
    except Exception as e:
        log.warning(f"worktree guard: recovery risk probe failed {wt_dir}: {e}")
        risk = {}
    out["dirty"] = int(risk.get("dirty_count") or 0) if risk else 0
    out["untracked"] = int(risk.get("untracked_count") or 0) if risk else 0
    if pre.get("action") == PRECHECK_REBUILD:
        out["action"] = BASELINE_RECOVERY_RESET_REPLAY
        out["reason"] = pre.get("reason") or reason or "precheck_rebuild"
        return out
    ahead_i = ahead if isinstance(ahead, int) else -1
    if reason in _UNRECOVERABLE_AHEAD_REASONS and ahead_i > 0:
        out["action"] = BASELINE_RECOVERY_UNRECOVERABLE
        return out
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
    if decision.get("lock_files"):
        out["lock_cleared"] = _clear_stale_git_locks(wt_dir)
    if head_readable:
        arch = archive_worktree_before_reset(
            wt_dir, repo_key, issue_num, agent_type, token=token,
            base_branch=expected, reason=reason or "baseline_mismatch",
            task_id=task_id)
        out["archive_dir"] = str(arch.get("archive_dir") or "")
        if not arch.get("ok"):
            out["reason"] = f"archive_refused:{arch.get('error') or ''}"
            return out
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
    if head_readable:
        try:
            rec = reconcile_archived_dirty_patch(
                wt_dir, repo_key, issue_num, agent_type, token=token)
        except Exception as e:
            rec = {"status": "error", "reason": str(e)[:200], "patch_path": ""}
        out["replay_status"] = rec.get("status") or ""
        out["replay_reason"] = rec.get("reason") or ""
        out["dirty_patch"] = rec.get("patch_path") or ""
        if out["replay_status"] == "conflict":
            _run_git(["-C", wt_dir, "reset", "--hard", f"origin/{expected}"],
                     token=token)
            out["reason"] = "replay_conflict"
            return out
    b = _run_git(["-C", wt_dir, "rev-list", "--left-right", "--count",
                  f"HEAD...origin/{expected}"], token=token)
    if b is None or b.returncode != 0:
        out["reason"] = "count_unreadable"
        return out
    try:
        ahead_s, behind_s = (b.stdout or "").split()[:2]
        out["ahead"], out["behind"] = int(ahead_s), int(behind_s)
    except Exception:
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
    try:
        from src.domains.runtime.engine.repogit import _read_workspace_marker
        return str(_read_workspace_marker(wt_dir).get("baseline") or "").strip()
    except Exception as e:
        log.warning(f"worktree wip: baseline branch read failed {wt_dir}: {e}")
        return ""


def _resolve_wip_base(wt_dir: str, token: str, base_branch: str) -> tuple:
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
    if not snap_dir or not os.path.exists(snap_dir):
        return
    try:
        shutil.rmtree(snap_dir)
    except Exception as e:
        log.warning(f"worktree wip: discard snapshot dir failed {snap_dir}: {e}")


def _wip_target_invalid_reason(wt_dir: str, repo_key: str, issue_num,
                               agent_type: str, task_id: str) -> str:
    if not wt_dir or not os.path.isdir(wt_dir) or not task_id:
        return "invalid_target"
    if not _wip_identity_matches(wt_dir, repo_key, issue_num, agent_type):
        return "not_issue_worktree"
    return ""


def _wip_create_commit(wt_dir: str, dirty: list, token: str) -> tuple:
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
    parent = os.path.dirname(snap_dir)
    base = os.path.basename(snap_dir)
    return os.path.join(parent, f".{base}.{tag}-{os.getpid()}-"
                                f"{uuid.uuid4().hex}")


def _wip_stage_untracked(wt_dir: str, snap_dir: str, untracked: list,
                         overflow: int) -> tuple:
    staging = _wip_sibling_dir(snap_dir, "stage")
    try:
        _ensure_private_dir(os.path.dirname(staging))
        _ensure_private_dir(staging)
    except Exception as e:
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
        except Exception as e:
            log.warning(f"worktree wip: restore previous snapshot failed "
                        f"{backup_dir} -> {snap.snap_dir}: {e}")


def _wip_publish_snapshot(snap: _WipSnapshot, staging_dir: str, meta: dict,
                          token: str) -> tuple:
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
        except Exception as e:
            _remove_wip_dir(staging_dir)
            return "snapshot_dir_failed", str(e)[:300]
    try:
        os.replace(staging_dir, snap.snap_dir)
    except Exception as e:
        _remove_wip_dir(staging_dir)
        if backup_dir:
            try:
                os.replace(backup_dir, snap.snap_dir)
            except Exception as re:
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
    except Exception as e:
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
        except Exception as e:
            log.warning(f"worktree wip: clear dir failed {snap_dir}: {e}")
            ok = False
        if os.path.exists(snap_dir):
            ok = False
    return ok


def clear_wip_snapshot_for_task(task: dict, *, token: str = "",
                                remap=None) -> bool:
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
    meta = _load_wip_meta_from_dir(snap_dir)
    if not meta:
        return True
    return not meta.get("notified_at")


def prune_wip_snapshots(issue_archive_dir: str, *, token: str = "") -> int:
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
        except Exception as e:
            log.warning(f"worktree wip: prune snapshot failed {path}: {e}")
    if removed:
        log.info(f"worktree wip: pruned {removed} old WIP dir(s) under "
                 f"{issue_archive_dir} (keep={keep})")
    return removed


def inject_wip_context(task: dict, env: dict, prompt: str,
                       wt_dir: str = "") -> tuple:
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
    except Exception as e:
        log.warning(f"worktree wip: inject context failed: {e}")
        return prompt, False
