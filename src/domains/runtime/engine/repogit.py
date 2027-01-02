
import base64, contextlib, errno, glob, hashlib, inspect, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time
from functools import partial
from datetime import datetime, timezone

from src.kernel import config
from src.kernel.agent_roles import ROLE_GENERATOR, ROLE_RELEASER, ROLE_VALIDATOR, role_to_legacy
from src.kernel.git_limits import (
    DEFAULT_GIT_CLONE_TIMEOUT,
    GRAPE_GIT_CLONE_TIMEOUT_ENV,
    resolve_clone_timeout,
    resolve_watchdog_margin,
)
from src.kernel.keyed_lock import KeyedLockRegistry
from src.kernel.baseline_naming import (
    expected_baseline_source,
    is_local_baseline_sentinel,
)

from src.kernel.config import log
from src.domains.runtime.engine.submodule_guard import (
    _SUBMODULE_REJECTED,
    init_workspace_submodules,
)
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed

_HOSTS = {"gitcode": "gitcode.com", "github": "github.com"}

_GIT_AGENTS = tuple(role_to_legacy(r) for r in (ROLE_GENERATOR, ROLE_VALIDATOR, ROLE_RELEASER))

_REUSE_CLEAN_AGENTS = ("qa", "sre")


WORKSPACE_MARKER = ".grape-workspace.json"
WORKSPACE_LEASE = ".grape-workspace-lease.json"
WORKSPACE_CHILDREN = ".grape-workspace-children.json"
PR_HEAD_MARKER_KEYS = ("pr_head_available", "pr_head_ref", "pr_head_sha",
                       "pr_head_head_check", "pr_head_hint")

_DIRT_IGNORE_NAMES = (WORKSPACE_MARKER, WORKSPACE_LEASE, WORKSPACE_CHILDREN,
                      ".git-askpass.sh", ".git-askpass-wrapper.sh")
def _platform_dirt_prefixes() -> tuple:
    from src.domains.runtime.engine.worktree_guard import (
        PLATFORM_MATERIALIZED_DIRS)
    return tuple(f"{d.rstrip('/')}/" for d in PLATFORM_MATERIALIZED_DIRS)


_DIRT_IGNORE_PREFIXES = (_platform_dirt_prefixes()
                         + (".tmp/", WORKSPACE_LEASE + ".",
                            WORKSPACE_CHILDREN + "."))

_PLATFORM_ASSET_NAMES = (WORKSPACE_MARKER, ".skills", ".project-info", ".knowledge",
                         "_grape_stage2.py", ".git-askpass.sh", ".git-askpass-wrapper.sh")
_PLATFORM_ASSET_PREFIXES = (".git-askpass", ".grape-")

_GIT_HARDENING_ARGS = ("-c", "core.hooksPath=/dev/null",
                       "-c", "core.fsmonitor=false",
                       "-c", "core.sshCommand=false")


def _git_command(args: list) -> list:
    return ["git", *_GIT_HARDENING_ARGS, *args]


_NON_WORKSPACE_DIRS = ("codebase", "artifacts")


def _workspace_ttl_hours() -> float:
    try:
        return float(os.environ.get("GRAPE_WORKSPACE_TTL_HOURS", "") or 24)
    except Exception:
        return 24.0


def _workspace_strict(override=None) -> bool:
    raw = override if override is not None else os.environ.get("GRAPE_WORKSPACE_STRICT", "")
    raw = str(raw).strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "off", "no")


_STRICT_TRUE = ("1", "true", "on", "yes")
_STRICT_FALSE = ("0", "false", "off", "no")


def normalize_workspace_strict(raw) -> str | None:
    val = str(raw).strip().lower() if raw is not None else ""
    if not val:
        return None
    if val in _STRICT_FALSE:
        return "0"
    if val in _STRICT_TRUE:
        return "1"
    return None


WORKSPACE_RESET_ENDPOINT = "/api/issues/{issue_id}/workspace/reset"
WORKSPACE_RESET_EXAMPLE = (
    "curl -X POST \"$GRAPE_SERVER_URL/api/issues/<issue_id>/workspace/reset\" "
    "-H \"Authorization: Bearer <token>\" -H \"Content-Type: application/json\" "
    "-d '{\"agent\":\"coding\"}'")


def workspace_strict_from_payload(payload) -> str | None:
    if not isinstance(payload, dict):
        return None
    val = normalize_workspace_strict(payload.get("workspace_strict"))
    if val is not None:
        return val
    inner = payload.get("payload")
    if isinstance(inner, dict):
        return normalize_workspace_strict(inner.get("workspace_strict"))
    return None


class WorkspaceBaselineError(Exception):

    def __init__(self, issue_number, path, expected_baseline, actual_head,
                 ahead, behind, reason="diverged", requested_baseline="",
                 expected_baseline_tip="", expected_baseline_tip_at="",
                 anchor: dict | None = None,
                 expected_baseline_source: str = ""):
        self.issue_number = issue_number
        self.path = path
        self.expected_baseline = expected_baseline
        self.actual_head = actual_head
        self.ahead = ahead
        self.behind = behind
        self.reason = reason
        self.requested_baseline = requested_baseline or ""
        self.expected_baseline_source = expected_baseline_source or ""
        self.anchor = dict(anchor or {})
        self.anchor_fallback = bool(self.anchor.get("anchor_fallback"))
        self.expected_baseline_tip = expected_baseline_tip or ""
        self.expected_baseline_tip_at = expected_baseline_tip_at or ""
        ahead_s = "unknown" if ahead is None else ahead
        behind_s = "unknown" if behind is None else behind
        msg = (f"workspace baseline mismatch: issue=#{issue_number} path={path} "
               f"expected_baseline={expected_baseline} actual_head={actual_head} "
               f"ahead={ahead_s} behind={behind_s} reason={reason}")
        if self.requested_baseline and self.requested_baseline != expected_baseline:
            msg += f" requested_baseline={self.requested_baseline}"
        if self.expected_baseline_source:
            msg += f" expected_baseline_source={self.expected_baseline_source}"
        if self.expected_baseline_tip:
            msg += f" expected_baseline_tip={self.expected_baseline_tip}"
        if self.expected_baseline_tip_at:
            msg += f" expected_baseline_tip_at={self.expected_baseline_tip_at}"
        if self.anchor:
            _exp = str(self.anchor.get("anchor_expected_sha") or "")
            _act = str(self.anchor.get("anchor_actual_sha") or "")
            if _exp:
                msg += f" anchor_expected_sha={_exp}"
            if _act:
                msg += f" anchor_actual_sha={_act}"
            msg += f" anchor_drift={'true' if self.anchor.get('anchor_drift') else 'false'}"
            if self.anchor.get("anchor_redispatch_count"):
                msg += (f" anchor_redispatch_count="
                        f"{self.anchor.get('anchor_redispatch_count')}")
            if self.anchor_fallback:
                msg += " anchor_fallback=true"
        msg += f" recovery_endpoint={WORKSPACE_RESET_ENDPOINT}"
        super().__init__(msg)

    def to_dict(self) -> dict:
        d = {
            "issue": str(self.issue_number),
            "path": self.path,
            "expected_baseline": self.expected_baseline,
            "requested_baseline": self.requested_baseline,
            "actual_head": self.actual_head,
            "ahead": self.ahead,
            "behind": self.behind,
            "reason": self.reason,
            "expected_baseline_tip": self.expected_baseline_tip,
            "expected_baseline_tip_at": self.expected_baseline_tip_at,
            "recovery_endpoint": WORKSPACE_RESET_ENDPOINT,
            "recovery_example": WORKSPACE_RESET_EXAMPLE,
        }
        if self.expected_baseline_source:
            d["expected_baseline_source"] = self.expected_baseline_source
        if self.anchor:
            d.update({
                "anchor_expected_sha": str(self.anchor.get("anchor_expected_sha") or ""),
                "anchor_actual_sha": str(self.anchor.get("anchor_actual_sha") or ""),
                "anchor_drift": bool(self.anchor.get("anchor_drift")),
                "anchor_redispatch_count": int(
                    self.anchor.get("anchor_redispatch_count") or 0),
                "anchor_fallback": bool(self.anchor_fallback),
            })
        return d

    def to_log_fields(self) -> dict:
        d = self.to_dict()
        d["ahead"] = "unknown" if d.get("ahead") is None else d["ahead"]
        d["behind"] = "unknown" if d.get("behind") is None else d["behind"]
        return d

    def format_one_line(self) -> str:
        d = self.to_log_fields()
        issue = str(d.get("issue") or "")
        if not issue.startswith("#"):
            issue = f"#{issue}"
        line = (f"workspace baseline mismatch: issue={issue} path={d.get('path')} "
                f"expected_baseline={d.get('expected_baseline')} "
                f"actual_head={d.get('actual_head')} ahead={d.get('ahead')} "
                f"behind={d.get('behind')} reason={d.get('reason')}")
        rb = d.get("requested_baseline") or ""
        if rb and rb != (d.get("expected_baseline") or ""):
            line += f" requested_baseline={rb}"
        src = d.get("expected_baseline_source") or ""
        if src:
            line += f" expected_baseline_source={src}"
        tip = d.get("expected_baseline_tip") or ""
        if tip:
            line += f" expected_baseline_tip={tip}"
        tip_at = d.get("expected_baseline_tip_at") or ""
        if tip_at:
            line += f" expected_baseline_tip_at={tip_at}"
        if "anchor_drift" in d:
            if d.get("anchor_expected_sha"):
                line += f" anchor_expected_sha={d.get('anchor_expected_sha')}"
            if d.get("anchor_actual_sha"):
                line += f" anchor_actual_sha={d.get('anchor_actual_sha')}"
            line += f" anchor_drift={'true' if d.get('anchor_drift') else 'false'}"
            if d.get("anchor_redispatch_count"):
                line += f" anchor_redispatch_count={d.get('anchor_redispatch_count')}"
            if d.get("anchor_fallback"):
                line += " anchor_fallback=true"
        line += f" recovery_endpoint={d.get('recovery_endpoint')}"
        return line


WORKSPACE_BASELINE_UNAVAILABLE = "WORKSPACE_BASELINE_UNAVAILABLE"
WORKSPACE_BASELINE_MISMATCH = "WORKSPACE_BASELINE_MISMATCH"


class WorkspaceBaselineUnavailableError(Exception):

    error_code = WORKSPACE_BASELINE_UNAVAILABLE

    def __init__(self, base, requested="", candidates=("main", "master"),
                 details=None, available_branches=None):
        self.base = base or ""
        self.requested = (requested or "").strip()
        self.candidates = tuple(candidates or ("main", "master"))
        self.details = dict(details or {})
        self.available_branches = tuple(available_branches or ())
        super().__init__(self._build_message())

    def _build_message(self) -> str:
        show_ref = ",".join(
            f"{c}:{self.details.get(c, 'unknown')}" for c in self.candidates)
        msg = (f"无可校验基线：repo_base={self.base or '-'} "
               f"requested={self.requested or '-'} "
               f"candidates={','.join(self.candidates)} show_ref={show_ref} ")
        if self.available_branches:
            msg += f"available={','.join(self.available_branches)} "
        return msg + f"error_code={WORKSPACE_BASELINE_UNAVAILABLE}"

    def to_dict(self) -> dict:
        return {
            "base": self.base,
            "requested": self.requested,
            "candidates": list(self.candidates),
            "details": dict(self.details),
            "available_branches": list(self.available_branches),
            "error_code": WORKSPACE_BASELINE_UNAVAILABLE,
        }


def _git_timeout_seconds() -> int:
    raw = os.environ.get("REPOGIT_GIT_TIMEOUT_SECONDS", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 120
    return value if value > 0 else 120


_GIT_TIMEOUT_SECONDS = _git_timeout_seconds()

_BASELINE_ERROR_FIELDS = ("issue", "path", "expected_baseline", "actual_head",
                          "ahead", "behind", "reason", "requested_baseline",
                          "expected_baseline_source",
                          "expected_baseline_tip", "expected_baseline_tip_at",
                          "anchor_expected_sha", "anchor_actual_sha",
                          "anchor_drift", "anchor_redispatch_count",
                          "anchor_fallback",
                          "recovery_endpoint")


def parse_baseline_error_text(text) -> dict:
    s = str(text or "")
    if "workspace baseline mismatch:" not in s:
        return {}
    fields = {}
    for key in _BASELINE_ERROR_FIELDS:
        m = re.search(rf"(?:^|\s){re.escape(key)}=(\S+)", s)
        if m:
            fields[key] = m.group(1)
    if not (fields.get("issue") and fields.get("reason")):
        return {}
    if fields.get("issue"):
        fields["issue"] = fields["issue"].lstrip("#")
    fields.setdefault("requested_baseline", "")
    fields.setdefault("expected_baseline_tip", "")
    fields.setdefault("expected_baseline_tip_at", "")
    fields.setdefault("recovery_endpoint", WORKSPACE_RESET_ENDPOINT)
    fields.setdefault("recovery_example", WORKSPACE_RESET_EXAMPLE)
    for key in ("ahead", "behind"):
        val = fields.get(key)
        if val == "unknown":
            fields[key] = None
        elif val is not None:
            try:
                fields[key] = int(val)
            except (TypeError, ValueError) as e:
                log.debug(f"repogit: baseline error field {key}={val!r} not int: {e}")
    if "anchor_drift" in fields:
        for key in ("anchor_expected_sha", "anchor_actual_sha"):
            fields.setdefault(key, "")
        fields["anchor_drift"] = str(fields.get("anchor_drift")).lower() in (
            "true", "1", "yes")
        try:
            fields["anchor_redispatch_count"] = int(
                fields.get("anchor_redispatch_count") or 0)
        except (TypeError, ValueError):
            fields["anchor_redispatch_count"] = 0
        fields["anchor_fallback"] = str(
            fields.get("anchor_fallback")).lower() in ("true", "1", "yes")
    return fields


def _is_ignored_dirt(rel_path: str) -> bool:
    p = (rel_path or "").strip().strip('"')
    if not p:
        return True
    if p in _DIRT_IGNORE_NAMES:
        return True
    return any(p.startswith(prefix) for prefix in _DIRT_IGNORE_PREFIXES)


def _porcelain_entries(issue_dir: str, token: str = "", untracked_all: bool = False):
    args = ["-C", issue_dir, "status", "--porcelain=v1", "-z"]
    if untracked_all:
        args.append("--untracked-files=all")
    r = _run_git(args, token=token)
    if r is None or r.returncode != 0:
        return None
    fields = (r.stdout or "").split("\0")
    entries = []
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        entries.append((entry[0], entry[3:]))
        if ("R" in entry[:2] or "C" in entry[:2]) and i < len(fields):
            i += 1
    return entries


def _worktree_state(issue_dir: str, token: str = "") -> tuple:
    entries = _porcelain_entries(issue_dir, token=token)
    if entries is not None:
        dirty = sum(1 for _flag, path in entries if not _is_ignored_dirt(path))
        branch, head = "", ""
        br = _run_git(["-C", issue_dir, "rev-parse", "--abbrev-ref", "HEAD"], token=token)
        if br is not None and br.returncode == 0:
            branch = (br.stdout or "").strip()
        sha = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
        if sha is not None and sha.returncode == 0:
            head = (sha.stdout or "").strip()
        return dirty, branch, head
    return -1, "", ""


def _marker_path(issue_dir: str) -> str:
    return os.path.join(issue_dir, WORKSPACE_MARKER)


def read_workspace_marker(issue_dir: str) -> dict:
    try:
        with open(_marker_path(issue_dir), "r", encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def _read_workspace_marker(issue_dir: str) -> dict:
    return read_workspace_marker(issue_dir)


def workspace_marker_lock(base: str):
    return _repo_lock(base)


def clear_workspace_pr_head_marker(issue_dir: str, head_branch: str = "",
                                   lock_base: str = "") -> bool:
    if not issue_dir:
        return False
    path = _marker_path(issue_dir)
    with workspace_marker_lock(lock_base or issue_dir):
        marker = read_workspace_marker(issue_dir)
        if not marker or not marker.get("pr_head_ref"):
            return False
        if head_branch and str(marker.get("pr_head_ref") or "").strip() != head_branch:
            return False
        for key in PR_HEAD_MARKER_KEYS:
            marker.pop(key, None)
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".grape-workspace-",
                                            suffix=".tmp", dir=issue_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(marker, f, ensure_ascii=False, indent=1)
            os.replace(tmp_path, path)
            tmp_path = ""
            return True
        except Exception as e:
            log.warning(f"workspace marker pr_head clear failed {path}: {e}")
            if tmp_path:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            return False


def read_workspace_pr_head(issue_dir: str) -> dict:
    marker = _read_workspace_marker(issue_dir)
    if not marker or "pr_head_available" not in marker:
        return {"available": None, "ref": "", "sha": "",
                "head_check": "", "hint": ""}
    return {
        "available": bool(marker.get("pr_head_available")),
        "ref": str(marker.get("pr_head_ref") or ""),
        "sha": str(marker.get("pr_head_sha") or ""),
        "head_check": str(marker.get("pr_head_head_check") or ""),
        "hint": str(marker.get("pr_head_hint") or ""),
    }


def read_workspace_identity(issue_dir: str) -> dict:
    marker = _read_workspace_marker(issue_dir)
    if not marker:
        return {}
    embedded = marker.get("workspace_identity")
    if isinstance(embedded, dict):
        return dict(embedded)
    return {
        "head_sha": str(marker.get("head_sha") or ""),
        "baseline_branch": str(marker.get("baseline") or ""),
        "baseline_sha": "",
        "head_matches_baseline": None,
        "head_contains_baseline": None,
        "submodule_status": str(marker.get("submodule_status") or ""),
        "submodule_strategy": str(marker.get("submodule_strategy") or ""),
        "submodule_initialized": [],
        "submodule_applied": False,
        "submodule_ok": True,
    }


WORKSPACE_SUBMODULE_STRATEGY_ENV = "GRAPE_WORKSPACE_SUBMODULE_STRATEGY"
SUBMODULE_STRATEGY_INIT = "init"
SUBMODULE_STRATEGY_EMPTY = "empty"


def workspace_submodule_strategy() -> str:
    raw = (os.environ.get(WORKSPACE_SUBMODULE_STRATEGY_ENV) or "").strip().lower()
    if raw in (SUBMODULE_STRATEGY_INIT, SUBMODULE_STRATEGY_EMPTY):
        return raw
    return SUBMODULE_STRATEGY_EMPTY


def _has_submodules(work_dir: str) -> bool:
    return bool(work_dir) and os.path.isfile(os.path.join(work_dir, ".gitmodules"))


def workspace_submodule_status(work_dir: str, token: str = "") -> dict:
    out = {"present": False, "status": "", "initialized": [],
           "uninitialized": [], "reason": ""}
    if not work_dir:
        out["reason"] = "no_workdir"
        return out
    if not _has_submodules(work_dir):
        out["reason"] = "no_submodules"
        return out
    out["present"] = True
    r = _run_git(["-C", work_dir, "submodule", "status", "--recursive"],
                 token=token, timeout=_GIT_TIMEOUT_SECONDS)
    if r is None or r.returncode != 0:
        out["reason"] = "submodule_status_failed"
        return out
    out["status"] = (r.stdout or "").strip()
    for line in out["status"].splitlines():
        flag, path = _parse_submodule_status_line(line)
        if not path:
            continue
        if flag == "-":
            out["uninitialized"].append(path)
        else:
            out["initialized"].append(path)
    return out


def _parse_submodule_status_line(line: str) -> tuple[str, str]:
    s = (line or "").strip()
    if not s:
        return "", ""
    flag = s[0] if s[0] in " +-U" else ""
    rest = s[1:].strip() if flag else s
    parts = rest.split(None, 1)
    if len(parts) < 2:
        return flag, rest
    path = parts[1]
    describe_idx = path.rfind(" (")
    if describe_idx > 0:
        path = path[:describe_idx].rstrip()
    return flag, path


def apply_workspace_submodule_strategy(work_dir: str, strategy: str = "",
                                       token: str = "", repo_key: str = "",
                                       skip: bool = False) -> dict:
    strat = strategy or workspace_submodule_strategy()
    out = {"strategy": strat, "applied": False, "ok": True, "reason": "",
           "skipped": False, "status": {}}
    if not work_dir:
        out.update(ok=False, reason="no_workdir")
        out["status"] = workspace_submodule_status(work_dir, token=token)
        return out
    if skip:
        out["skipped"] = True
        out["reason"] = "skipped_mode"
        out["status"] = workspace_submodule_status(work_dir, token=token)
        return out
    if not _has_submodules(work_dir):
        out["reason"] = "no_submodules"
        out["status"] = workspace_submodule_status(work_dir, token=token)
        return out
    out["applied"] = True
    if strat == SUBMODULE_STRATEGY_INIT:
        _gm_val = init_workspace_submodules(
            work_dir, token=token, repo_key=repo_key,
            run_git=_run_git, probe_timeout=_ORIGIN_PROBE_TIMEOUT,
            update_timeout=600)
        if not _gm_val.get("ok"):
            out["ok"] = False
            out["reason"] = _gm_val.get("reason") or _SUBMODULE_REJECTED
            out["status"] = workspace_submodule_status(work_dir)
            return out
    else:
        r = _run_git(["-C", work_dir, "submodule", "deinit", "-f", "--all"],
                     token=token, repo_key=repo_key, timeout=_GIT_TIMEOUT_SECONDS)
        out["ok"] = r is not None and r.returncode == 0
        if not out["ok"]:
            _err = (((r.stderr if r is not None else "") or "") or "").lower()
            if ("no submodule" in _err or "not initialized" in _err
                    or "did not match any file" in _err):
                out["ok"] = True
            else:
                out["reason"] = (((r.stderr if r is not None else "") or "")
                                 or "git exec failed")[:300]
    out["status"] = workspace_submodule_status(work_dir, token=token)
    return out


def workspace_baseline_state(work_dir: str, base_branch: str, token: str = "",
                             fetch: bool = False, repo_key: str = "") -> dict:
    out = {"head_sha": "", "baseline_branch": base_branch or "", "baseline_sha": "",
           "ahead": -1, "behind": -1, "contains_baseline": None,
           "matches": False, "reason": "", "fetch_ok": None, "fetch_error": ""}
    if not work_dir or not base_branch:
        out["reason"] = "no_workdir_or_baseline"
        return out
    if fetch:
        fr = _run_git(["-C", work_dir, "fetch", "origin", base_branch], token=token,
                      timeout=30, repo_key=repo_key)
        if fr is None or fr.returncode != 0:
            out["fetch_ok"] = False
            out["fetch_error"] = (((fr.stderr if fr is not None else "") or "")
                                  or "git fetch failed")[:300]
            log.warning(f"workspace.fetch_failed baseline={base_branch} "
                        f"path={work_dir} error={out['fetch_error']} "
                        f"(continue with existing origin/{base_branch} ref)")
        else:
            out["fetch_ok"] = True
    head = worktree_head_sha(work_dir, token=token)
    out["head_sha"] = head
    b = _run_git(["-C", work_dir, "rev-parse", "--verify", "--quiet",
                  f"origin/{base_branch}"], token=token)
    if b is None or b.returncode != 0:
        out["reason"] = "baseline_unresolved"
        return out
    baseline = (b.stdout or "").strip()
    out["baseline_sha"] = baseline
    out["matches"] = bool(head) and head == baseline
    rel = _run_git(["-C", work_dir, "rev-list", "--left-right", "--count",
                    f"HEAD...origin/{base_branch}"], token=token)
    if rel is not None and rel.returncode == 0:
        try:
            _a, _b = (rel.stdout or "").split()[:2]
            out["ahead"], out["behind"] = int(_a), int(_b)
        except Exception:
            pass
    anc = _run_git(["-C", work_dir, "merge-base", "--is-ancestor",
                    f"origin/{base_branch}", "HEAD"], token=token)
    if anc is not None:
        out["contains_baseline"] = anc.returncode == 0
    return out


def workspace_identity(work_dir: str, base_branch: str = "", token: str = "",
                       submodule: dict | None = None) -> dict:
    st = workspace_baseline_state(work_dir, base_branch, token=token)
    sub = submodule if isinstance(submodule, dict) else None
    if sub is None:
        sub = {"strategy": workspace_submodule_strategy(),
               "status": workspace_submodule_status(work_dir, token=token),
               "applied": False, "ok": True}
    sub_status = sub.get("status")
    if not isinstance(sub_status, dict):
        sub_status = workspace_submodule_status(work_dir, token=token)
    return {
        "head_sha": st.get("head_sha", ""),
        "baseline_branch": st.get("baseline_branch", ""),
        "baseline_sha": st.get("baseline_sha", ""),
        "head_matches_baseline": st.get("matches"),
        "head_contains_baseline": st.get("contains_baseline"),
        "ahead": st.get("ahead", -1),
        "behind": st.get("behind", -1),
        "submodule_status": str(sub_status.get("status") or ""),
        "submodule_strategy": str(sub.get("strategy") or workspace_submodule_strategy()),
        "submodule_initialized": list(sub_status.get("initialized") or []),
        "submodule_uninitialized": list(sub_status.get("uninitialized") or []),
        "submodule_applied": bool(sub.get("applied")),
        "submodule_ok": bool(sub.get("ok", True)),
    }


def _raise_baseline_error(issue_num, work_dir, base_branch, st, reason,
                          expected_tip: str = ""):
    raise WorkspaceBaselineError(
        issue_num, work_dir, base_branch or "", st.get("head_sha", ""),
        st.get("ahead"), st.get("behind"), reason=reason,
        expected_baseline_tip=expected_tip)


def _decide_baseline_action(st: dict, work_dir: str, base_branch: str,
                            repo_key: str, token: str, *, skip: bool):
    if skip or is_local_baseline_sentinel(base_branch):
        return "skip", "", {}
    if not work_dir or not base_branch or st.get("reason") == "baseline_unresolved":
        return "raise", "stale_baseline_unresolved", {"tip": st.get("baseline_sha", "")}
    if st.get("contains_baseline") is True:
        return "keep", "", {}
    try:
        _ro = readonly_errno_reason(work_dir, repo_base_dir(repo_key))
    except Exception:
        _ro = ""
    if _ro:
        return "readonly", _ro, {}
    dirty, branch, _head = _worktree_state(work_dir, token=token)
    if dirty < 0:
        return "raise", "stale_baseline_unreadable", {}
    ahead = st.get("ahead", -1)
    if dirty > 0:
        if ahead == 0:
            return "reset_after_archive", "", {}
        return "raise", "stale_baseline_dirty", {}
    expected_branch = branch if branch and branch != "HEAD" else ""
    if ahead > 0:
        return "rebase", "", {"expected_branch": expected_branch}
    if ahead == 0:
        return "reset", "", {}
    return "raise", "stale_baseline_ahead_unknown", {"tip": st.get("baseline_sha", "")}


def _discard_archived_untracked(work_dir: str, record: dict) -> int:
    root = os.path.realpath(work_dir)
    removed = 0
    for rel in list((record or {}).get("untracked") or []):
        path = os.path.realpath(os.path.join(root, str(rel)))
        if path == root or not path.startswith(root + os.sep):
            continue
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            elif os.path.lexists(path):
                os.remove(path)
            else:
                continue
            removed += 1
        except Exception as e:
            log.warning(f"workspace.untracked_discard_failed path={path}: {e}")
    return removed


def _apply_baseline_rebase(st: dict, work_dir: str, base_branch: str,
                           repo_key: str, token: str, *, issue_num,
                           agent_type: str, expected_branch: str) -> bool:
    if not expected_branch:
        st["skipped"] = True
        st["reason"] = "diverged_no_branch"
        log.warning(f"workspace.diverged_align_failed issue={issue_num} "
                    f"agent={agent_type} path={work_dir} baseline={base_branch} "
                    f"ahead={st.get('ahead')} behind={st.get('behind')} "
                    f"reason=no_branch source=stale (defer baseline gate)")
        return False
    log.warning(f"workspace.diverged_align issue={issue_num} agent={agent_type} "
                f"path={work_dir} baseline={base_branch} ahead={st.get('ahead')} "
                f"behind={st.get('behind')} source=stale")
    res = align_diverged_worktree(
        work_dir, issue_num, agent_type, base_branch, token=token,
        repo_key=repo_key, source="stale", expected_branch=expected_branch)
    if not res.get("ok"):
        st["skipped"] = True
        st["reason"] = f"diverged_align_{res.get('reason') or 'failed'}"
        st["align_failed"] = st["reason"]
        log.warning(f"workspace.diverged_align_failed issue={issue_num} "
                    f"agent={agent_type} path={work_dir} baseline={base_branch} "
                    f"ahead={st.get('ahead')} behind={st.get('behind')} "
                    f"reason={res.get('reason') or 'failed'} "
                    f"source=stale (defer baseline gate)")
        return False
    return True


def ensure_workspace_baseline_materialized(repo_key: str, work_dir: str,
                                           base_branch: str, *, token: str = "",
                                           issue_num=None, agent_type: str = "",
                                           task_id: str = "",
                                           skip: bool = False) -> dict:
    st = workspace_baseline_state(work_dir, base_branch, token=token,
                                  fetch=True, repo_key=repo_key)
    st["rematerialized"] = False
    st["skipped"] = bool(skip)
    st["readonly_degraded"] = False
    action, reason, extra = _decide_baseline_action(
        st, work_dir, base_branch, repo_key, token, skip=skip)
    if action == "skip":
        st["skipped"] = True
        return st
    if action == "keep":
        return st
    if action == "raise":
        _raise_baseline_error(issue_num, work_dir, base_branch, st, reason,
                              extra.get("tip", ""))
    if action == "readonly":
        st["readonly_degraded"] = True
        log.warning(f"workspace.stale_readonly issue={issue_num} agent={agent_type} "
                    f"path={work_dir} baseline={base_branch} reason={reason} "
                    f"(read-only gitdir, skip rematerialize)")
        return st
    if action == "rebase":
        if not _apply_baseline_rebase(
                st, work_dir, base_branch, repo_key, token, issue_num=issue_num,
                agent_type=agent_type, expected_branch=extra.get("expected_branch", "")):
            return st
    elif action in ("reset", "reset_after_archive"):
        if action == "reset_after_archive":
            from src.domains.runtime.engine.worktree_guard import (
                archive_worktree_before_reset)
            _arch = archive_worktree_before_reset(
                work_dir, repo_key, issue_num, agent_type, token=token,
                base_branch=base_branch,
                reason="stale_baseline_dirty_selfheal", task_id=task_id)
            st["archive_dir"] = str(_arch.get("archive_dir") or "")
            if not _arch.get("ok"):
                _raise_baseline_error(
                    issue_num, work_dir, base_branch, st,
                    "stale_baseline_archive_failed", st.get("baseline_sha", ""))
            st["archive_untracked_discarded"] = _discard_archived_untracked(
                work_dir, _arch.get("record") or {})
        rr = _run_git(["-C", work_dir, "reset", "--hard", f"origin/{base_branch}"],
                      token=token, repo_key=repo_key)
        if rr is None or rr.returncode != 0:
            _raise_baseline_error(
                issue_num, work_dir, base_branch, st, "stale_baseline_reset_failed",
                st.get("baseline_sha", ""))
    after = workspace_baseline_state(work_dir, base_branch, token=token)
    after["rematerialized"] = True
    after["skipped"] = False
    after["readonly_degraded"] = False
    if st.get("archive_dir"):
        after["archive_dir"] = st["archive_dir"]
    if st.get("archive_untracked_discarded"):
        after["archive_untracked_discarded"] = st["archive_untracked_discarded"]
    if after.get("contains_baseline") is not True:
        _raise_baseline_error(
            issue_num, work_dir, base_branch, after, "stale_baseline_unrepaired",
            after.get("baseline_sha", ""))
    log.warning(f"workspace.rematerialized issue={issue_num} agent={agent_type} "
                f"path={work_dir} baseline={base_branch} "
                f"head={after.get('head_sha', '')[:12]} "
                f"baseline_sha={after.get('baseline_sha', '')[:12]}")
    return after


def _write_workspace_marker(issue_dir: str, issue_num, agent_type: str,
                            baseline: str = "", task_id: str = "",
                            branch_delivered=None, branch_delivered_hint: str = "",
                            branch_delivered_aligned=None,
                            branch_delivered_head_check: str = "",
                            preset_gitdir_relocation_failed=None,
                            preset_gitdir_relocation_error: str = "",
                            pr_head_ref: str = "", pr_head_sha: str = "",
                            pr_head_available=None, pr_head_head_check: str = "",
                            pr_head_hint: str = "", branch: str = "",
                            workspace_identity: dict | None = None,
                            baseline_source: str = "",
                            pr_number: str = "") -> None:
    from datetime import datetime, timezone
    if baseline and is_local_baseline_sentinel(baseline):
        log.warning(f"workspace.baseline_sentinel stage=marker_write "
                    f"issue=#{issue_num} agent={agent_type} path={issue_dir} "
                    f"baseline={baseline} action=clear_sentinel_marker")
        baseline = ""
    try:
        marker = _read_workspace_marker(issue_dir)
        marker.update({
            "issue_number": str(issue_num),
            "agent": agent_type,
            "baseline": baseline or "",
            "baseline_source": baseline_source or marker.get("baseline_source", ""),
            "task_id": task_id or marker.get("task_id", ""),
            "created_at": marker.get("created_at") or datetime.now(timezone.utc).isoformat(),
        })
        if branch:
            marker["branch"] = branch
        else:
            marker.pop("branch", None)
        from src.kernel.pr_scope import normalize_pr_number
        marker["pr_number"] = normalize_pr_number(pr_number)
        _device = _current_device_id()
        if _device:
            marker["device"] = _device
        if branch_delivered is not None:
            marker["branch_delivered"] = bool(branch_delivered)
            if not branch_delivered and branch_delivered_hint:
                marker["branch_delivered_hint"] = branch_delivered_hint
            else:
                marker.pop("branch_delivered_hint", None)
        if branch_delivered_aligned is not None:
            marker["branch_delivered_aligned"] = bool(branch_delivered_aligned)
        else:
            marker.pop("branch_delivered_aligned", None)
        if branch_delivered_head_check:
            marker["branch_delivered_head_check"] = branch_delivered_head_check
        else:
            marker.pop("branch_delivered_head_check", None)
        if preset_gitdir_relocation_failed:
            marker["preset_gitdir_relocation_failed"] = True
            marker["preset_gitdir_relocation_error"] = preset_gitdir_relocation_error or ""
        else:
            marker.pop("preset_gitdir_relocation_failed", None)
            marker.pop("preset_gitdir_relocation_error", None)
        if pr_head_available is not None or pr_head_sha or pr_head_ref:
            marker["pr_head_available"] = bool(pr_head_available) if pr_head_available is not None else bool(pr_head_sha)
            marker["pr_head_ref"] = pr_head_ref or ""
            marker["pr_head_sha"] = pr_head_sha or ""
            if pr_head_head_check:
                marker["pr_head_head_check"] = pr_head_head_check
            else:
                marker.pop("pr_head_head_check", None)
            if pr_head_hint:
                marker["pr_head_hint"] = pr_head_hint
            else:
                marker.pop("pr_head_hint", None)
        else:
            for _key in ("pr_head_available", "pr_head_ref", "pr_head_sha",
                         "pr_head_head_check", "pr_head_hint"):
                marker.pop(_key, None)
        if workspace_identity is not None:
            _wi = dict(workspace_identity)
            marker["workspace_identity"] = _wi
            marker["head_sha"] = str(_wi.get("head_sha") or "")
            marker["submodule_status"] = str(_wi.get("submodule_status") or "")
            marker["submodule_strategy"] = str(_wi.get("submodule_strategy") or "")
        with open(_marker_path(issue_dir), "w", encoding="utf-8") as f:
            json.dump(marker, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log.warning(f"workspace marker write failed {issue_dir}: {e}")


def _current_device_id() -> str:
    for _key in ("GRAPE_DEVICE_ID", "GRAPE_HOSTNAME", "HOSTNAME"):
        _v = (os.environ.get(_key) or "").strip()
        if _v:
            return _v
    try:
        import socket
        return (socket.gethostname() or "").strip()
    except Exception:
        return ""


def _validate_baseline_sentinel_workspace(issue_dir, issue_num, agent_type, expected,
                                         requested: str = "", repo_key: str = "") -> None:
    marker = _read_workspace_marker(issue_dir)
    marker_issue = str(marker.get("issue_number", "") or "")
    marker_agent = str(marker.get("agent", "") or "")
    owner_ok = bool(marker) and marker_issue == str(issue_num) \
        and marker_agent == str(agent_type)
    marker_device = str(marker.get("device", "") or "")
    current_device = _current_device_id()
    device_ok = (not marker_device) or (not current_device) \
        or marker_device == current_device
    log.warning(
        f"workspace.baseline_sentinel issue=#{issue_num} agent={agent_type} "
        f"path={issue_dir} expected_baseline={expected} requested={requested or '-'} "
        f"repo={repo_key or '-'} action=skip_sha_compare "
        f"marker_owner_ok={owner_ok} device_ok={device_ok} "
        f"marker_device={marker_device or '-'} current_device={current_device or '-'}")
    if marker and not owner_ok:
        log.warning(
            f"workspace.baseline_sentinel_owner_mismatch issue=#{issue_num} "
            f"agent={agent_type} path={issue_dir} marker_issue={marker_issue or '-'} "
            f"marker_agent={marker_agent or '-'} (skip sha compare, non-fatal)")
    if marker_device and current_device and marker_device != current_device:
        log.warning(
            f"workspace.baseline_sentinel_device_mismatch issue=#{issue_num} "
            f"agent={agent_type} path={issue_dir} marker_device={marker_device} "
            f"current_device={current_device} (skip sha compare, non-fatal)")


def _exclude_in_git(issue_dir: str, *names: str, token: str = "") -> None:
    wanted = tuple(n for n in names if n)
    if not wanted:
        return
    try:
        r = _run_git(["-C", issue_dir, "rev-parse", "--git-path", "info/exclude"], token=token)
        if r is None or r.returncode != 0:
            return
        path = (r.stdout or "").strip()
        if not path:
            return
        if not os.path.isabs(path):
            path = os.path.join(issue_dir, path)
        from src.domains.runtime.engine.worktree_guard import append_exclude_patterns
        append_exclude_patterns(path, list(wanted))
    except Exception as e:
        log.warning(f"workspace exclude failed {issue_dir} names={wanted}: {e}")


def _exclude_marker_in_git(issue_dir: str, token: str = "") -> None:
    from src.domains.runtime.engine.worktree_guard import WORKSPACE_EXCLUDE_PATTERNS
    _exclude_in_git(issue_dir, WORKSPACE_MARKER, WORKSPACE_LEASE,
                    *WORKSPACE_EXCLUDE_PATTERNS, token=token)


def _workspace_lease_hours() -> float:
    try:
        return float(os.environ.get("GRAPE_WORKSPACE_LEASE_HOURS", "") or 24)
    except (TypeError, ValueError):
        return 24.0


def _workspace_lease_path(issue_dir: str) -> str:
    return os.path.join(issue_dir, WORKSPACE_LEASE)


def _read_workspace_lease(issue_dir: str) -> dict:
    try:
        with open(_workspace_lease_path(issue_dir), "r", encoding="utf-8") as f:
            lease = json.load(f)
        return lease if isinstance(lease, dict) else {}
    except Exception:
        return {}


_LEASE_HEARTBEATS: dict = {}
_LEASE_HEARTBEAT_LOCK = threading.Lock()
_lease_locks = KeyedLockRegistry()


def _lease_key(issue_dir: str) -> str:
    return os.path.normcase(os.path.realpath(issue_dir))


def _write_workspace_lease(issue_dir: str, task_id: str, owner: str,
                           ttl: float, session_id: str = "") -> bool:
    """写租约文件；心跳与首次写入共用同一实现。"""
    from datetime import datetime, timezone
    now = time.time()
    prior = _read_workspace_lease(issue_dir)
    lease = {
        "task_id": str(task_id or prior.get("task_id") or ""),
        "session_id": str(session_id or prior.get("session_id") or ""),
        "owner": str(owner or prior.get("owner") or ""),
        "heartbeat_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "expires_at": now + ttl * 3600.0,
        "ttl_hours": ttl,
    }
    path = _workspace_lease_path(issue_dir)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(lease, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        raise
    return True


def _workspace_lease_heartbeat_seconds(ttl_hours: float) -> float:
    try:
        raw = os.environ.get("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", "")
        if raw:
            val = float(raw)
            if val > 0:
                return val
    except (TypeError, ValueError):
        pass
    return max(30.0, ttl_hours * 3600.0 / 3.0)


def _stop_workspace_lease_heartbeat(issue_dir: str) -> None:
    key = _lease_key(issue_dir)
    with _LEASE_HEARTBEAT_LOCK:
        entry = _LEASE_HEARTBEATS.pop(key, None)
    if entry:
        entry["stop"].set()


def begin_workspace_lease(issue_dir: str, task_id: str = "", owner: str = "",
                          ttl_hours: float | None = None,
                          session_id: str = "") -> bool:
    """Issue #5044：任务执行态写/刷新工作区租约，并启动周期心跳续期。

    `expires_at` = 现在 + TTL（默认 GRAPE_WORKSPACE_LEASE_HOURS=24h）；巡检与僵尸
    回收读取该值，未过期即拒绝删除。长任务（>TTL）由后台心跳按 TTL/3 续期
    （GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS 可覆盖周期）；release 时停止心跳。
    Issue #7705：租约按 session 维度隔离——有效租约由其它 session/任务持有时拒绝
    覆盖（返回 False），由调用方 fail-closed，不把同一 worktree 交给两个会话。
    返回 True=已写入（或同会话续期）。
    """
    with _lease_locks.handle(_lease_key(issue_dir)):
        return _begin_workspace_lease(issue_dir, task_id, owner, ttl_hours, session_id)


def _begin_workspace_lease(issue_dir, task_id, owner, ttl_hours, session_id):
    try:
        if not os.path.isdir(issue_dir):
            return False
        ttl = _workspace_lease_hours() if ttl_hours is None else float(ttl_hours)
        if session_id:
            prior = _read_workspace_lease(issue_dir)
            if not prior and os.path.lexists(_workspace_lease_path(issue_dir)):
                return False
            try:
                _prior_exp = float(prior["expires_at"]) if prior else 0.0
            except (TypeError, ValueError):
                return False
            if _prior_exp > time.time():
                _prior_tid = str(prior.get("task_id") or "")
                _prior_sid = str(prior.get("session_id") or "")
                if (_prior_tid and task_id and _prior_tid != str(task_id)) or (
                        _prior_sid and _prior_sid != str(session_id)):
                    log.warning(f"workspace lease conflict {issue_dir}: held by "
                                f"task={_prior_tid or '-'} session={_prior_sid or '-'} "
                                f"request task={task_id or '-'} session={session_id}")
                    return False
        if not _write_workspace_lease(issue_dir, task_id, owner, ttl,
                                     session_id=session_id):
            return False
        if ttl <= 0:
            return True

        key = _lease_key(issue_dir)
        with _LEASE_HEARTBEAT_LOCK:
            existing = _LEASE_HEARTBEATS.get(key)
            if existing and existing["thread"].is_alive():
                if (existing["task_id"] == str(task_id or "")
                        and existing["ttl"] == ttl
                        and existing.get("session_id", "") == str(session_id or "")):
                    return True
                existing["stop"].set()
            stop = threading.Event()
            def _loop(stop_ev=stop, _dir=issue_dir, _tid=str(task_id or ""),
                      _owner=str(owner or ""), _ttl=ttl, _sid=str(session_id or "")):
                interval = _workspace_lease_heartbeat_seconds(_ttl)
                while not stop_ev.wait(interval):
                    with _lease_locks.handle(key):
                        if stop_ev.is_set() or not os.path.isdir(_dir):
                            return
                        lease = _read_workspace_lease(_dir)
                        if not lease or (_tid and lease.get("task_id") != _tid):
                            return
                        if _sid and lease.get("session_id") != _sid:
                            return
                        try:
                            _write_workspace_lease(_dir, _tid, _owner, _ttl, session_id=_sid)
                        except Exception as e:
                            log.warning(f"workspace lease heartbeat failed {_dir}: {e}")
                            return
            th = threading.Thread(target=_loop, name=f"workspace-lease-{key}",
                                  daemon=True)
            _LEASE_HEARTBEATS[key] = {"thread": th, "stop": stop,
                                      "task_id": str(task_id or ""), "ttl": ttl,
                                      "session_id": str(session_id or "")}
            th.start()
        return True
    except Exception as e:
        log.warning(f"workspace lease write failed {issue_dir}: {e}")
        return False


def _lease_live_holder(issue_dir: str,
                       now: float | None = None) -> tuple[bool, str]:
    lease = _read_workspace_lease(issue_dir)
    if not lease:
        return False, ""
    try:
        expires = float(lease.get("expires_at") or 0)
    except (TypeError, ValueError):
        return False, ""
    live = expires > (time.time() if now is None else float(now))
    return live, str(lease.get("task_id") or "")


def workspace_lease_live(issue_dir: str, now: float | None = None) -> bool:
    return _lease_live_holder(issue_dir, now=now)[0]


def release_workspace_lease(issue_dir: str, task_id: str = "",
                            session_id: str = "") -> bool:
    """任务终态释放租约；仅租约持有者（task_id + session_id 匹配）可释放。"""
    with _lease_locks.handle(_lease_key(issue_dir)):
        return _release_workspace_lease(issue_dir, task_id, session_id)


def _release_workspace_lease(issue_dir, task_id, session_id):
    try:
        lease = _read_workspace_lease(issue_dir)
        if session_id and not lease and os.path.lexists(_workspace_lease_path(issue_dir)):
            return False
        if session_id and lease and lease.get("session_id") != str(session_id):
            return False
        if task_id and lease and lease.get("task_id") != str(task_id):
            return False
        _stop_workspace_lease_heartbeat(issue_dir)
        path = _workspace_lease_path(issue_dir)
        if os.path.isfile(path):
            os.remove(path)
        return True
    except Exception as e:
        log.warning(f"workspace lease release failed {issue_dir}: {e}")
        return False


def _workspace_children_path(issue_dir: str) -> str:
    return os.path.join(issue_dir, WORKSPACE_CHILDREN)


def _workspace_child_ttl_seconds() -> float:
    try:
        return float(os.environ.get(
            "GRAPE_WORKSPACE_CHILD_TTL_SECONDS", "") or 6 * 3600.0)
    except (TypeError, ValueError):
        return 6 * 3600.0


def _read_workspace_children(issue_dir: str) -> dict:
    try:
        with open(_workspace_children_path(issue_dir), "r", encoding="utf-8") as f:
            raw = json.load(f)
        pgids = raw.get("pgids") if isinstance(raw, dict) else None
    except Exception:
        return {}
    if not isinstance(pgids, dict):
        if pgids is not None:
            log.warning(
                "workspace child read: pgids field is %s, expected dict; treating as empty",
                type(pgids).__name__)
        return {}
    result: dict[str, float] = {}
    for k, v in pgids.items():
        try:
            result[str(k)] = float(v)
        except (TypeError, ValueError):
            log.warning("workspace child read: unparseable ts %r for pgid %r, skipping", v, k)
    return result


def _write_workspace_children(issue_dir: str, pgids: dict) -> bool:
    path = _workspace_children_path(issue_dir)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pgids": {str(k): float(v) for k, v in pgids.items()}},
                      f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception as e:
        log.warning(f"workspace children write failed {issue_dir}: {e}")
        try:
            os.remove(tmp)
        except Exception:
            log.debug(f"workspace children write: temp file cleanup failed {tmp}")
        return False


def _pgid_alive(pgid) -> bool:
    if not hasattr(os, "killpg"):
        return False
    try:
        _pgid = int(pgid)
    except (TypeError, ValueError):
        return False
    if _pgid <= 0:
        return False
    try:
        os.killpg(_pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as e:
        return e.errno == errno.EPERM
    except Exception:
        return False


def register_workspace_child_pgid(issue_dir: str, pgid, task_id: str = "") -> bool:
    try:
        if not issue_dir or not os.path.isdir(issue_dir):
            return False
        if not os.path.isfile(os.path.join(issue_dir, WORKSPACE_MARKER)):
            return False
        now = time.time()
        pgids = _prune_workspace_children(_read_workspace_children(issue_dir), now)
        try:
            _pgid = int(pgid)
        except (TypeError, ValueError):
            return False
        pgids[str(_pgid)] = now
        return _write_workspace_children(issue_dir, pgids)
    except Exception as e:
        log.warning(f"workspace child register failed {issue_dir}: {e}")
        return False


def _prune_workspace_children(pgids: dict, now: float | None = None) -> dict:
    _now = time.time() if now is None else float(now)
    _ttl = _workspace_child_ttl_seconds()
    kept = {}
    for pgid, ts in (pgids or {}).items():
        _ts = float(ts)
        if _now - _ts > _ttl:
            continue
        if _pgid_alive(pgid):
            kept[str(pgid)] = _ts
    return kept


def workspace_children_live(issue_dir: str, now: float | None = None) -> bool:
    try:
        if not issue_dir or not os.path.isdir(issue_dir):
            return False
        pgids = _read_workspace_children(issue_dir)
        if not pgids:
            return False
        kept = _prune_workspace_children(pgids, now)
        if kept != pgids:
            _write_workspace_children(issue_dir, kept)
        return bool(kept)
    except Exception as e:
        log.debug(f"workspace children probe failed {issue_dir}: {e}")
        return False


def clear_workspace_children(issue_dir: str) -> bool:
    try:
        path = _workspace_children_path(issue_dir)
        if os.path.isfile(path):
            os.remove(path)
        return True
    except Exception as e:
        log.warning(f"workspace children clear failed {issue_dir}: {e}")
        return False


_ACTIVE_UNSET = object()


class _ActiveWorkspaceSessions(set):

    def __init__(self, rows=()):
        rows = list(rows)
        super().__init__((rk, ag, issue) for rk, ag, issue, _pr in rows)
        self.pr_keys = set(rows)


def _active_workspace_sessions():
    try:
        from src.domains.runtime.engine.cleanup import _active_issue_sessions_full
        return _ActiveWorkspaceSessions(_active_issue_sessions_full())
    except Exception as e:
        log.debug(f"workspace patrol active-session probe skipped: {e}")
        return None


def _active_task_workdirs(exclude_task_id: str = "") -> set:
    try:
        from src.domains.runtime.engine.cleanup import _active_task_workdirs as _probe
        return _probe(exclude_task_id=exclude_task_id)
    except Exception as e:
        log.debug(f"workspace patrol active task cwd probe skipped: {e}")
        return set()


def _dir_under(path: str, roots) -> bool:
    if not roots:
        return False
    try:
        real = os.path.realpath(path)
    except Exception:
        return True
    for root in roots:
        if real == root or real.startswith(root + os.sep):
            return True
    return False


def _workspace_in_flight_state(agent_dir: str, repo_key: str, issue_num, agent_type: str,
                               active=_ACTIVE_UNSET, now: float | None = None,
                               exclude_task_id: str = "", pr_number="",
                               collect_successors: bool = False,
                               session_id: str = "",
                               active_workdirs=_ACTIVE_UNSET) -> dict:
    """``workspace_in_flight`` 的单次探测详情：在飞原因与同工位 successor 任务。

    Issue #6508：保留现场时需要同时记录「为何推迟、由谁终态后重置」，布尔谓词无法
    承载。返回 ``reasons``（命中的判据）、``successor_tasks``（带 ``exclude_task_id``
    时的同工位兄弟任务）、``db_unknown``（DB 探测失败，fail-closed）。

    ``collect_successors=False`` 命中任一在飞判据即返回；守卫需要完整原因时才置
    True，避免同一工位重复 DB 探测。
    """
    state = {"in_flight": False, "reasons": [], "successor_tasks": [],
             "db_unknown": False}
    tid = str(exclude_task_id or "")
    if workspace_children_live(agent_dir, now=now):
        state["reasons"].append("child_process")
    if tid:
        if active_workdirs is _ACTIVE_UNSET:
            active_workdirs = _active_task_workdirs(exclude_task_id=tid)
        else:
            active_workdirs = active_workdirs or set()
    elif active_workdirs is _ACTIVE_UNSET:
        active_workdirs = _active_task_workdirs()
    if _dir_under(agent_dir, active_workdirs):
        state["reasons"].append("active_task_cwd")
    try:
        if tid:
            live, holder = _lease_live_holder(agent_dir, now=now)
            if live:
                _lease_sid = str((_read_workspace_lease(agent_dir) or {}).get("session_id") or "")
                _other_session = bool(session_id and _lease_sid
                                      and _lease_sid != str(session_id))
                if (not holder or holder != tid) or _other_session:
                    state["reasons"].append("lease")
        elif workspace_lease_live(agent_dir, now=now):
            state["reasons"].append("lease")
    except Exception:
        state["reasons"].append("probe_error")
    if state["reasons"] and not collect_successors:
        state["in_flight"] = True
        return state
    if tid:
        try:
            from src.domains.runtime.engine.cleanup import _active_issue_sibling_tasks
            siblings = _active_issue_sibling_tasks(
                repo_key, agent_type, issue_num, tid, pr_number=pr_number)
        except Exception:
            siblings = None
        if siblings is None:
            state["db_unknown"] = True
            state["reasons"].append("db_unknown")
        else:
            state["successor_tasks"] = sorted(str(s) for s in siblings)
            if siblings:
                state["reasons"].append("successor_task")
    else:
        if active is _ACTIVE_UNSET:
            active = _active_workspace_sessions()
        if active is None:
            state["db_unknown"] = True
            state["reasons"].append("db_unknown")
        else:
            key = (str(repo_key or ""), str(agent_type or ""),
                   str(issue_num or "").lstrip("#"))
            pr_keys = getattr(active, "pr_keys", None)
            if pr_keys is not None:
                from src.kernel.pr_scope import normalize_pr_number
                hit = key + (normalize_pr_number(pr_number),) in pr_keys
            else:
                hit = key in active
            if hit:
                state["reasons"].append("active_session")
    state["in_flight"] = bool(state["reasons"])
    return state


def workspace_in_flight(agent_dir: str, repo_key: str, issue_num, agent_type: str,
                        active=_ACTIVE_UNSET, now: float | None = None,
                        exclude_task_id: str = "", pr_number="",
                        session_id: str = "",
                        active_workdirs=_ACTIVE_UNSET) -> bool:
    """统一 in-flight 谓词（cleanup/patrol 共用）：租约有效 或 DB 有活跃任务。

    fail-closed 口径：租约探测异常 / DB 探测失败（active=None）→ 返回 True，
    保留工作区；只有「租约明确过期 + 活跃集合明确为空」才允许回收。

    Issue #6118：建树复用路径需要判断「**别的**任务是否正在写此工位」，而当前
    任务在 ensure 阶段已是 running。传 ``exclude_task_id`` 时排除自身：
    - 租约 task_id 等于自身 → 不据此判忙（继续查 DB）；
    - DB 改用 `_active_issue_sibling_tasks` 返回**其他**活跃任务 id 集合，并按
      当前工位的 ``pr_number`` 过滤（同 Issue 不同 PR 是不同工位，不能互相判忙）；
    - 未传 exclude_task_id 时保持原语义（patrol/cleanup 用，不排除任何任务）。
    """
    return _workspace_in_flight_state(
        agent_dir, repo_key, issue_num, agent_type, active=active, now=now,
        exclude_task_id=exclude_task_id, pr_number=pr_number,
        session_id=session_id, active_workdirs=active_workdirs)["in_flight"]


def _untracked_files(issue_dir: str, token: str = "", expand_dirs: bool = False) -> list:
    entries = _porcelain_entries(issue_dir, token=token, untracked_all=expand_dirs) or []
    return [path for flag, path in entries
            if flag == "?" and not _is_ignored_dirt(path)]


def _archive_workspace_label(issue_num, agent_type, task_id: str = "",
                             pr_number: str = "") -> str:
    tid = str(task_id or "").strip()
    if tid:
        return tid
    pr = str(pr_number or "").strip()
    suffix = f"-pr{pr}" if pr else ""
    return f"issue{issue_num}{suffix}-{agent_type}"


def _record_workspace_archive_notice(repo_key: str, issue_num, agent_type: str,
                                     task_id: str, archive_path: str,
                                     dirty_count: int, untracked_count: int) -> None:
    if not repo_key or not str(issue_num or "").strip():
        return
    if max(int(dirty_count or 0), int(untracked_count or 0)) <= 0:
        return
    try:
        from src.domains.runtime.event_store import append_event
        append_event(
            repo_key=repo_key, event_type="workspace_archive",
            title=f"workspace archive: issue #{issue_num} {agent_type or ''}".strip(),
            issue_id=f"#{str(issue_num).lstrip('#')}",
            agent_type=agent_type or "", source="runtime",
            summary=(f"workspace archive written: dirty={int(dirty_count or 0)} "
                     f"untracked={int(untracked_count or 0)} path={archive_path}"),
            payload={"archive_path": archive_path,
                     "dirty_count": int(dirty_count or 0),
                     "untracked_count": int(untracked_count or 0),
                     "task_id": str(task_id or ""),
                     "agent_type": agent_type or ""},
            idempotency_key=(f"workspace-archive:{repo_key}:"
                             f"{str(issue_num).lstrip('#')}:{agent_type or ''}:"
                             f"{task_id or '-'}:{archive_path}"),
        )
    except Exception as e:
        log.warning(f"workspace archive notice failed {archive_path}: {e}")


def _archive_workspace_patch(issue_dir: str, repo_key: str, task_id: str = "",
                             token: str = "", suffix: str = "",
                             log_range: tuple | None = None,
                             issue_num=None, agent_type: str = "") -> str:
    from src.kernel.repo_key import workspace_repo_dir
    try:
        art_dir = os.path.join(workspace_repo_dir(repo_key), "artifacts")
        os.makedirs(art_dir, exist_ok=True)
        name = f"workspace-{task_id or 'unknown'}{suffix}.patch"
        out = os.path.join(art_dir, name)
        parts = []
        dirty, branch, head = _worktree_state(issue_dir, token)
        parts.append(f"# grape workspace archive\n# path={issue_dir}\n"
                     f"# branch={branch} head={head} dirty_files={max(dirty, 0)}\n\n")
        r = _run_git(["-C", issue_dir, "diff", "HEAD", "--binary"], token=token)
        if r is None or _is_git_timeout_result(r):
            raise RuntimeError("git diff HEAD failed")
        dirty_part = ""
        if (r.stdout or "").strip():
            dirty_part = "# --- git diff HEAD (tracked/staged) ---\n" + r.stdout + "\n"
        unpushed_part = ""
        if log_range:
            rl = _run_git(["-C", issue_dir, "log", "-p", "--reverse", "--binary",
                           f"{log_range[0]}..{log_range[1]}"], token=token)
            if rl is None or rl.returncode != 0:
                raise RuntimeError("git log -p failed")
            if (rl.stdout or "").strip():
                unpushed_part = (
                    f"# --- unpushed commits {log_range[0]}..{log_range[1]} ---\n"
                    + rl.stdout + "\n")
        # unpushed commits replay before the dirty diff, which is relative to HEAD.
        if unpushed_part:
            parts.append(unpushed_part)
        if dirty_part:
            parts.append(dirty_part)
        untracked = _untracked_files(issue_dir, token=token, expand_dirs=True)
        if untracked:
            chunks, failed = [], []
            for rel in untracked:
                d = _run_git(["-C", issue_dir, "diff", "--no-index", "--binary",
                              "--", "/dev/null", rel], token=token)
                if d is None or d.returncode not in (0, 1):
                    failed.append(rel)
                    continue
                if (d.stdout or "").strip():
                    chunks.append(d.stdout if d.stdout.endswith("\n") else d.stdout + "\n")
            if failed:
                raise RuntimeError(f"untracked content archive failed: {failed[:3]}")
            parts.append("# --- untracked file contents (git diff --no-index --binary) ---\n"
                         + "".join(chunks))
        with open(out, "w", encoding="utf-8") as f:
            f.write("".join(parts))
        log.warning(f"workspace archive written: {out} (dirty={max(dirty, 0)}, "
                    f"untracked={len(untracked)}, log_range={log_range})")
        _record_workspace_archive_notice(
            repo_key, issue_num, agent_type, task_id, out,
            max(dirty, 0), len(untracked))
        return out
    except Exception as e:
        log.warning(f"workspace archive failed {issue_dir}: {e}")
        return ""


_COMPLETE_ARCHIVE_PATCH_SUFFIXES = (
    "-unpushed.patch", "-reuse-checkout-conflict.patch", "-reuse-refused.patch")


def _is_complete_workspace_archive_patch(path: str) -> bool:
    """含未推送提交或完整冲突快照的补丁；基础 dirty 补丁不在此列。"""
    name = os.path.basename(str(path or ""))
    return name.endswith(_COMPLETE_ARCHIVE_PATCH_SUFFIXES)


def find_workspace_archive_patches(repo_key: str, issue_num, agent_type: str,
                                    task_id: str = "") -> list[str]:
    """定位任务归档落盘的 workspace 补丁，含未推送提交/重建冲突变体。

    优先返回包含未推送提交或完整冲突快照的补丁（同时含 dirty 与 untracked 段，
    单独回放即可恢复全部现场），基础补丁仅作兜底。
    """
    from src.kernel.repo_key import workspace_repo_dir
    out: list[str] = []
    try:
        art_dir = os.path.join(workspace_repo_dir(repo_key), "artifacts")
        label = _archive_workspace_label(issue_num, agent_type, task_id)
        for suffix in ("-unpushed", "-reuse-checkout-conflict", "-reuse-refused", ""):
            path = os.path.join(art_dir, f"workspace-{label}{suffix}.patch")
            if os.path.isfile(path):
                out.append(path)
    except Exception as e:  # noqa: BLE001 - 查找失败按无归档处理
        log.warning(f"workspace archive patch lookup failed {repo_key} "
                    f"issue={issue_num} agent={agent_type}: {e}")
    return out


def workspace_resume_archive_evidence(repo_key: str, issue_num, agent_type: str,
                                      task_id: str = "") -> dict:
    """续跑恢复前可用的归档证据：reset 归档目录与 workspace 补丁候选。"""
    out = {"has_archive": False, "reset_archive_dir": "",
           "reset_archive_stale": False, "patches": []}
    try:
        from src.domains.runtime.engine.worktree_guard import load_reset_record
        rec = load_reset_record(repo_key, issue_num, agent_type) or {}
        archive_dir = str(rec.get("archive_dir") or "")
        if archive_dir and os.path.isdir(archive_dir):
            out["reset_archive_dir"] = archive_dir
            out["reset_archive_stale"] = bool(rec.get("archive_stale"))
            out["has_archive"] = True
    except Exception as e:  # noqa: BLE001 - 记录读取失败仍尝试补丁证据
        log.debug(f"workspace resume reset archive lookup skipped {repo_key} "
                  f"issue={issue_num}: {e}")
    patches = find_workspace_archive_patches(repo_key, issue_num, agent_type, task_id)
    out["patches"] = patches
    if patches:
        out["has_archive"] = True
    return out


def restore_workspace_archive_changes(wt_dir: str, repo_key: str, issue_num,
                                      agent_type: str, task_id: str = "",
                                      token: str = "") -> dict:
    """回放该 (repo, issue, agent) 归档的未提交/未跟踪改动与未推送提交快照。

    先用 worktree_guard 的重置归档对账回放 dirty.patch 与 untracked 快照；对账
    不完整时再按 workspace-*.patch 兜底。完整快照补丁（含未推送提交/冲突变体）
    存在时失败即止，不回退基础 dirty 补丁冒充恢复成功。返回的 ok 仅在
    现场确实回放成功时为 True，供上层区分「目录已重建」与「改动已恢复」。
    """
    out = {"ok": False, "source": "", "reason": "no_archive", "patch_path": "",
           "replayed_files": [], "conflict_files": []}
    if not wt_dir or not os.path.isdir(wt_dir):
        out["reason"] = "no_worktree"
        return out
    ev = workspace_resume_archive_evidence(repo_key, issue_num, agent_type, task_id)
    if ev.get("reset_archive_dir") and not ev.get("reset_archive_stale"):
        try:
            from src.domains.runtime.engine.worktree_guard import (
                reconcile_archived_worktree_changes)
            rr = reconcile_archived_worktree_changes(
                wt_dir, repo_key, issue_num, agent_type, token=token) or {}
            if rr.get("replay_ok"):
                out.update(ok=True, source="reset_archive",
                           reason="reset_archive_replayed",
                           replayed_files=list(rr.get("replayed_files") or []))
                return out
            out["reason"] = ("reset_archive_replay_incomplete:"
                             + str(rr.get("reason") or ""))[:200]
            out["replayed_files"] = list(rr.get("replayed_files") or [])
            out["conflict_files"] = list(rr.get("conflict_files") or [])
        except Exception as e:  # noqa: BLE001 - 回放失败保留现场并继续补丁兜底
            log.warning(f"workspace resume reset archive replay failed {wt_dir}: {e}")
            out["reason"] = f"reset_archive_replay_error:{e}"[:200]
    elif ev.get("reset_archive_stale"):
        out["reason"] = "reset_archive_stale"
    patches = list(ev.get("patches") or [])
    complete = [p for p in patches if _is_complete_workspace_archive_patch(p)]
    for patch_path in (complete or patches):
        if apply_workspace_archive_patch(wt_dir, patch_path, token=token):
            out.update(ok=True, source="workspace_patch", patch_path=patch_path,
                       reason="workspace_patch_replayed")
            return out
        out["patch_path"] = patch_path
    if patches and out["reason"] == "no_archive":
        out["reason"] = "patch_replay_failed"
    if not out["ok"]:
        log.warning(f"workspace resume archive changes not restored {wt_dir} "
                    f"repo={repo_key} issue={issue_num} agent={agent_type} "
                    f"reason={out['reason']}")
    return out


_ARCHIVE_SECTION_RE = re.compile(
    r"^# --- (git diff HEAD \(tracked/staged\)|"
    r"unpushed commits [^\n]+|"
    r"untracked file contents \(git diff --no-index --binary\)) ---$",
    re.M)


def _workspace_archive_patch_body(text: str) -> str:
    """按回放顺序重组归档分段：未推送提交 → dirty diff（相对 HEAD）→ untracked。"""
    matches = list(_ARCHIVE_SECTION_RE.finditer(text))
    if not matches:
        m = re.search(r"^diff --git ", text, flags=re.M)
        return text[m.start():] if m else ""
    sections = {"unpushed": [], "dirty": [], "untracked": []}
    for i, m in enumerate(matches):
        start = m.end()
        if start < len(text) and text[start] == "\n":
            start += 1
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip("\n")
        if not body:
            continue
        marker = m.group(1)
        if marker.startswith("unpushed commits"):
            key = "unpushed"
        elif marker.startswith("git diff HEAD"):
            key = "dirty"
        else:
            key = "untracked"
        sections[key].append(body + "\n")
    return "".join(sections["unpushed"] + sections["dirty"] + sections["untracked"])


def apply_workspace_archive_patch(wt_dir: str, patch_path: str, token: str = "") -> bool:
    """把任务归档的 workspace-*.patch 回放到工作区（续跑恢复兜底）。

    归档文件头部带 ``#`` 注释与分段说明；回放前按未推送提交→dirty→untracked
    重排分段，整段交给 ``git apply`` 按序应用；已应用（反向校验通过）视为成功，
    无 diff 段或应用失败返回 False（调用方保留现场并继续尝试其它候选）。
    """
    try:
        if not wt_dir or not os.path.isdir(wt_dir) or not os.path.isfile(patch_path):
            return False
        with open(patch_path, "r", encoding="utf-8") as f:
            text = f.read()
        body = _workspace_archive_patch_body(text)
        if not body:
            return False
        fd, tmp = tempfile.mkstemp(prefix="grape-resume-patch-", suffix=".patch")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
            chk = _run_git(["-C", wt_dir, "apply", "--check", "--binary",
                            "--whitespace=nowarn", tmp], token=token)
            if chk is not None and chk.returncode == 0:
                ap = _run_git(["-C", wt_dir, "apply", "--binary",
                               "--whitespace=nowarn", tmp], token=token)
                return ap is not None and ap.returncode == 0
            rev = _run_git(["-C", wt_dir, "apply", "--reverse", "--check", "--binary",
                            "--whitespace=nowarn", tmp], token=token)
            if rev is not None and rev.returncode == 0:
                return True
            log.warning(f"repogit: workspace archive patch check failed {patch_path}")
            return False
        finally:
            try:
                os.remove(tmp)
            except OSError as e:
                log.debug(f"repogit: resume patch temp cleanup skipped {tmp}: {e}")
    except Exception as e:  # noqa: BLE001 - 归档回放失败不阻断续跑编排
        log.warning(f"repogit: workspace archive patch apply failed {patch_path}: {e}")
        return False


def _platform_assets_present(issue_dir: str) -> list:
    from src.domains.runtime.engine.worktree_guard import PLATFORM_MATERIALIZED_DIRS
    return [d for d in PLATFORM_MATERIALIZED_DIRS
            if os.path.isdir(os.path.join(issue_dir, d))]


def archive_workspace_platform_assets(issue_dir: str, repo_key: str,
                                      task_id: str = "", suffix: str = "") -> str | None:
    from src.kernel.repo_key import workspace_repo_dir
    dirs = _platform_assets_present(issue_dir)
    if not dirs:
        return ""
    snap_dir = ""
    tmp_dir = ""
    backup_dir = ""
    try:
        art_dir = os.path.join(workspace_repo_dir(repo_key), "artifacts")
        os.makedirs(art_dir, exist_ok=True)
        label = _archive_workspace_label("", "", task_id)
        snap_dir = os.path.join(art_dir, f"workspace-{label}{suffix}.snapshot")
        tmp_dir = f"{snap_dir}.tmp-{os.getpid()}-{time.time_ns()}"
        if os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(tmp_dir, exist_ok=True)
        manifest = {"source": issue_dir, "task_id": str(task_id or ""),
                    "dirs": [], "files": 0}
        for d in dirs:
            src = os.path.join(issue_dir, d)
            dst = os.path.join(tmp_dir, d)
            shutil.copytree(src, dst, symlinks=True)
            count = sum(len(files) for _root, _dirs, files in os.walk(dst))
            manifest["dirs"].append({"name": d, "files": count})
            manifest["files"] += count
        with open(os.path.join(tmp_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        if os.path.isdir(snap_dir):
            backup_dir = f"{snap_dir}.bak-{os.getpid()}-{time.time_ns()}"
            os.replace(snap_dir, backup_dir)
        try:
            os.replace(tmp_dir, snap_dir)
        except Exception:
            if backup_dir and os.path.isdir(backup_dir) and not os.path.isdir(snap_dir):
                os.replace(backup_dir, snap_dir)
                backup_dir = ""
            raise
        tmp_dir = ""
        if backup_dir:
            shutil.rmtree(backup_dir, ignore_errors=True)
            backup_dir = ""
        log.warning(f"workspace platform snapshot written: {snap_dir} "
                    f"(dirs={', '.join(dirs)}, files={manifest['files']})")
        return snap_dir
    except Exception as e:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        log.warning(f"workspace platform snapshot failed {issue_dir}: {e}")
        return None


def restore_workspace_platform_assets(snapshot_dir: str, issue_dir: str) -> dict:
    out = {"ok": False, "restored": [], "error": ""}
    try:
        if not snapshot_dir or not os.path.isdir(snapshot_dir) or not os.path.isdir(issue_dir):
            out["error"] = "snapshot or target dir missing"
            return out
        with open(os.path.join(snapshot_dir, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        names = [d.get("name") for d in (manifest.get("dirs") or []) if d.get("name")]
        if not names:
            out["error"] = "snapshot manifest has no dirs"
            return out
        for name in names:
            src = os.path.join(snapshot_dir, name)
            if not os.path.isdir(src):
                out["error"] = f"snapshot entry missing: {name}"
                return out
            shutil.copytree(src, os.path.join(issue_dir, name),
                            symlinks=True, dirs_exist_ok=True)
            out["restored"].append(name)
        out["ok"] = True
        log.info(f"workspace platform snapshot restored {snapshot_dir} -> {issue_dir} "
                 f"(dirs={', '.join(out['restored'])})")
        return out
    except Exception as e:
        out["error"] = str(e)
        log.warning(f"workspace platform snapshot restore failed {snapshot_dir}: {e}")
        return out


def _drop_fidelity_baseline(agent_dir: str) -> None:
    p = f"{agent_dir.rstrip('/')}.fidelity.json"
    try:
        if os.path.isfile(p):
            os.remove(p)
    except Exception as e:
        log.warning(f"workspace fidelity baseline remove failed {p}: {e}")


def _archive_and_remove_worktree(issue_dir: str, base: str, repo_key: str,
                                 issue_num, agent_type: str, task_id: str = "",
                                 token: str = "", suffix: str = "",
                                 log_range: tuple | None = None) -> dict:
    label = _archive_workspace_label(issue_num, agent_type, task_id)
    if not _archive_workspace_patch(issue_dir, repo_key, task_id=label,
                                    token=token, suffix=suffix,
                                    log_range=log_range,
                                    issue_num=issue_num, agent_type=agent_type):
        return {"ok": False, "reason": "archive_failed"}
    if archive_workspace_platform_assets(issue_dir, repo_key, task_id=label,
                                         suffix=suffix) is None:
        return {"ok": False, "reason": "snapshot_failed"}
    _run_git(["-C", base, "worktree", "remove", "--force", issue_dir], token=token)
    _run_git(["-C", base, "worktree", "prune"], token=token)
    if os.path.isdir(issue_dir):
        shutil.rmtree(issue_dir, ignore_errors=True)
    if os.path.isdir(issue_dir):
        return {"ok": False, "reason": "remove_failed"}
    return {"ok": True, "reason": ""}


def _refuse_reuse(issue_dir, base, repo_key, issue_num, agent_type, reason,
                  dirty_count, token: str = "", task_id: str = "") -> bool:
    log.warning(f"workspace.reuse_refused issue={issue_num} agent={agent_type} "
                f"path={issue_dir} reason={reason} dirty_files={max(dirty_count, 0)}")
    out = _archive_and_remove_worktree(
        issue_dir, base, repo_key, issue_num, agent_type,
        task_id=task_id, token=token, suffix="-reuse-refused")
    if not out.get("ok"):
        log.warning(f"workspace.reuse_refused {out.get('reason')} keep worktree "
                    f"issue={issue_num} path={issue_dir}")
        return False
    return True


def _rebuild_reused_worktree_after_checkout_conflict(
        repo_key: str, issue_dir: str, base: str, branch: str,
        base_branch: str, issue_num, agent_type: str, task_id: str = "",
        token: str = "") -> dict:
    _head = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
    _local_head = ((_head.stdout or "").strip()
                   if _head is not None and _head.returncode == 0 else "")
    _log_range = None
    _start = _unpushed_archive_start(issue_dir, token=token) if _local_head else ""
    if _start and _start != _local_head:
        _log_range = (_start, _local_head)
    out = _archive_and_remove_worktree(
        issue_dir, base, repo_key, issue_num, agent_type, task_id=task_id,
        token=token, suffix="-reuse-checkout-conflict", log_range=_log_range)
    if not out.get("ok"):
        return out
    _br = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                    f"refs/heads/{branch}"], token=token)
    _branch_reused = _br is not None and _br.returncode == 0
    r = _replay_worktree_add(base, issue_dir, branch, base_branch,
                             _branch_reused, baseline_checkout=True, token=token)
    if r is None or r.returncode != 0:
        return {"ok": False,
                "reason": ((r.stderr if r is not None else "git exec failed")
                           or "")[:300]}
    return {"ok": True}


def _resolve_base_branch(base: str, token: str = "", repo_key: str = "",
                         env_work_branch: str = "",
                         issue_id: str = "", scene_id: str = "") -> tuple:
    requested = (env_work_branch or "").strip()
    if not requested and repo_key:
        try:
            requested = (_read_scene_work_branch(
                repo_key, issue_id, scene_id=scene_id) or "").strip()
        except Exception:
            requested = ""
    if is_local_baseline_sentinel(requested):
        log.warning(f"workspace.baseline_sentinel stage=resolve repo={repo_key or '-'} "
                    f"requested={requested} action=fallback_to_real_baseline")
        resolved = _default_base_branch(base, token, repo_key, "")
        log.warning(f"workspace.baseline_fallback requested={requested} "
                    f"resolved={resolved} reason=local_sentinel")
        return resolved, requested, "local_sentinel"
    reason = ""
    if requested:
        r = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                      f"refs/remotes/origin/{requested}"], token=token)
        if r is not None and r.returncode == 0:
            return requested, requested, ""
        reason = "not_in_remote"
    else:
        reason = "no_requested_baseline"
    resolved = _default_base_branch(base, token, repo_key, requested)
    if requested:
        log.warning(f"workspace.baseline_fallback requested={requested} "
                    f"resolved={resolved} reason={reason}")
    return resolved, requested, reason


def _resolve_baseline_commit(base: str, base_branch: str, token: str = "",
                             repo_key: str = "", timeout: int = 120) -> tuple:
    branch = (base_branch or "").strip()
    ref = f"origin/{branch}" if branch else ""

    def _rev_parse(rev: str) -> str:
        if not rev:
            return ""
        r = _run_git(["-C", base, "rev-parse", "--verify", "--quiet",
                      f"{rev}^{{commit}}"], token=token)
        if r is not None and r.returncode == 0:
            return (r.stdout or "").strip()
        return ""

    for cand in (ref, branch):
        sha = _rev_parse(cand)
        if sha:
            return sha, ""
    if branch:
        _run_git_retry(["-C", base, "fetch", "--no-tags", "origin", branch],
                       token=token, timeout=timeout, retries=2, base_delay=0.5,
                       repo_key=repo_key)
        for cand in (ref, branch):
            sha = _rev_parse(cand)
            if sha:
                return sha, ""
    return "", f"baseline ref not resolvable: {ref or branch or '<empty>'}"


def _baseline_tip_info(issue_dir, expected: str, token: str = "") -> tuple:
    sha = ""
    r = _run_git(["-C", issue_dir, "rev-parse", "--verify", "--quiet",
                  f"origin/{expected}"], token=token)
    if r is not None and r.returncode == 0:
        sha = (r.stdout or "").strip()[:12]
    tip_at = ""
    t = _run_git(["-C", issue_dir, "log", "-1", "--format=%cI", f"origin/{expected}"],
                 token=token)
    if t is not None and t.returncode == 0:
        tip_at = (t.stdout or "").strip()
    return sha, tip_at


def _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                           ahead, behind, reason, strict_override,
                           requested: str = "", token: str = "",
                           tip_info=None, baseline_source: str = "") -> None:
    tip_sha, tip_at = tip_info if tip_info else _baseline_tip_info(issue_dir, expected, token)
    err = WorkspaceBaselineError(issue_num, issue_dir, expected, head, ahead, behind,
                                 reason, requested_baseline=requested,
                                 expected_baseline_tip=tip_sha,
                                 expected_baseline_tip_at=tip_at,
                                 expected_baseline_source=baseline_source)
    if _workspace_strict(strict_override):
        _metric_bump("gate_blocked")
        log.error(f"workspace.gate_blocked issue={issue_num} agent={agent_type} "
                  f"reason={reason} path={issue_dir} expected_baseline={expected} "
                  f"expected_baseline_source={baseline_source or '-'} "
                  f"expected_baseline_tip={tip_sha or '-'} "
                  f"expected_baseline_tip_at={tip_at or '-'} actual_head={head} "
                  f"ahead={ahead if ahead is not None else 'unknown'} "
                  f"behind={behind if behind is not None else 'unknown'}")
        log.error(f"workspace baseline blocked: {err}")
        raise err
    log.warning(f"workspace baseline mismatch (strict=off, reuse anyway): {err}")


_FEATURE_BRANCH_PREFIX = "feat/issue-"


_BASELINE_REPLAY_GIT_TIMEOUT = 300


_baseline_self_heal_total = None
try:
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _baseline_self_heal_total = _PC(
        "grape_runtime_baseline_self_heal_total",
        "baseline self-heal attempts by stage and strategy",
        ["stage", "strategy"], registry=_obs_public.prometheus_registry())
except Exception as _e:
    _baseline_self_heal_total = None
    log.warning(f"baseline self-heal counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_self_heal_inc(stage: str, strategy: str) -> None:
    if _baseline_self_heal_total is not None:
        try:
            _baseline_self_heal_total.labels(stage=stage, strategy=strategy).inc()
        except Exception:
            pass


def _latest_failed_event_seq(repo_key: str, issue_id: str):
    try:
        from src.domains.runtime.event_store import get_events
        rows = get_events(repo_key, issue_id=issue_id or "", status="failed", limit=1)
        return rows[0]["seq"] if rows else None
    except Exception as e:
        log.debug(f"disposal: latest failed event lookup failed repo={repo_key}: {e}")
        return None


def _record_workspace_disposal(repo_key: str, issue_num, agent_type: str, *,
                               action_type: str, trigger: str = "auto",
                               actor: str = "system", baseline_before: str = "",
                               baseline_after: str = "", head_before: str = "",
                               head_after: str = "", reason: str = "",
                               source: str = "", task_id: str = "",
                               pr_number: str = "", event_seq=None) -> None:
    if not repo_key:
        return
    try:
        from src.domains.runtime.engine.stall_observe import record_disposal_timeline
        _iid = f"#{issue_num}" if issue_num else ""
        _failed = _latest_failed_event_seq(repo_key, _iid)
        _pr = str(pr_number or "").strip()
        record_disposal_timeline(
            repo_key=repo_key, issue_id=_iid, agent_type=agent_type,
            action_type=action_type, trigger=trigger, actor=actor,
            baseline_before=baseline_before, baseline_after=baseline_after,
            head_before=head_before, head_after=head_after, reason=reason,
            source=source, task_id=task_id, event_seq=event_seq,
            failed_event_seq=_failed,
            extra={"pr_number": _pr} if _pr else None,
            idempotency_key=(f"disposal:{action_type}:{repo_key}:{_iid}:"
                             f"{'pr-' + _pr + ':' if _pr else ''}"
                             f"{task_id or event_seq or 0}:{head_after or ''}"))
    except Exception as e:
        log.warning(f"disposal: record workspace disposal failed repo={repo_key} "
                    f"issue={issue_num} action={action_type}: {e}")


def _preserve_sha(issue_dir: str, ref: str, token: str = "") -> str:
    if not ref:
        return ""
    r = _run_git(["-C", issue_dir, "rev-parse", ref], token=token)
    return (r.stdout or "").strip() if r is not None and r.returncode == 0 else ""


def _self_heal_diverged_branch(issue_dir, issue_num, agent_type, expected, branch_name,
                               head, ahead, behind, token: str = "",
                               task_id: str = "", event_seq=None,
                               repo_key: str = "") -> bool:
    if not (branch_name or "").startswith(_FEATURE_BRANCH_PREFIX):
        return False
    if not expected:
        return False
    dirty, _cur_branch, _cur_head = _worktree_state(issue_dir, token=token)
    if dirty != 0:
        log.warning(f"workspace.baseline_self_heal_skipped issue={issue_num} "
                    f"agent={agent_type} path={issue_dir} dirty={dirty} "
                    f"(not a clean worktree, keep explicit failure)")
        return False
    preserved = _preserve_diverged_branch(issue_dir, branch_name, issue_num, token=token)
    if not preserved:
        log.warning(f"workspace.baseline_self_heal_failed issue={issue_num} "
                    f"agent={agent_type} path={issue_dir} stage=preserve "
                    f"branch={branch_name} head={head} ahead={ahead} behind={behind} "
                    f"(refs/grape-preserved not written, refuse reset/replay)")
        _metrics_self_heal_inc("refused", "no_preserve_ref")
        return False
    rb = _run_git(["-C", issue_dir, "rebase", f"origin/{expected}"], token=token, timeout=_BASELINE_REPLAY_GIT_TIMEOUT)
    if rb is not None and rb.returncode == 0:
        log.info(f"workspace.baseline_self_heal issue={issue_num} agent={agent_type} "
                 f"path={issue_dir} baseline={expected} strategy=rebase "
                 f"preserved={preserved or '-'} head={head} ahead={ahead} behind={behind}")
        _metrics_self_heal_inc("healed", "rebase")
        _after_sha = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
        _record_workspace_disposal(
            repo_key, issue_num, agent_type,
            action_type="baseline_realign", trigger="auto", actor="system",
            baseline_before=expected, baseline_after=expected,
            head_before=(_preserve_sha(issue_dir, preserved, token=token) or head),
            head_after=((_after_sha.stdout or "").strip()
                        if _after_sha is not None and _after_sha.returncode == 0 else ""),
            reason="rebase", source="self_heal", task_id=task_id, event_seq=event_seq)
        return True
    _run_git(["-C", issue_dir, "rebase", "--abort"], token=token)
    tmpdir = tempfile.mkdtemp(prefix="grape-baseline-replay-")
    try:
        fp = _run_git(["-C", issue_dir, "format-patch", "--binary", "-o", tmpdir,
                       f"origin/{expected}..HEAD"], token=token, timeout=_BASELINE_REPLAY_GIT_TIMEOUT)
        if fp is None or fp.returncode != 0:
            log.warning(f"workspace.baseline_self_heal_failed issue={issue_num} "
                        f"agent={agent_type} path={issue_dir} stage=format_patch "
                        f"preserved={preserved or '-'}")
            return False
        patches = sorted(glob.glob(os.path.join(tmpdir, "*.patch")))
        if not patches:
            log.warning(f"workspace.baseline_self_heal_failed issue={issue_num} "
                        f"agent={agent_type} path={issue_dir} stage=no_patches "
                        f"preserved={preserved or '-'}")
            return False
        rs = _run_git(["-C", issue_dir, "reset", "--hard", f"origin/{expected}"], token=token)
        if rs is None or rs.returncode != 0:
            log.warning(f"workspace.baseline_self_heal_failed issue={issue_num} "
                        f"agent={agent_type} path={issue_dir} stage=reset "
                        f"preserved={preserved or '-'}")
            return False
        am = _run_git(["-C", issue_dir, "am", "--3way", *patches], token=token, timeout=_BASELINE_REPLAY_GIT_TIMEOUT)
        if am is not None and am.returncode == 0:
            log.info(f"workspace.baseline_self_heal issue={issue_num} agent={agent_type} "
                     f"path={issue_dir} baseline={expected} strategy=reset_replay "
                     f"commits={len(patches)} preserved={preserved or '-'} "
                     f"head={head} ahead={ahead} behind={behind}")
            _metrics_self_heal_inc("healed", "reset_replay")
            _after_sha = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
            _record_workspace_disposal(
                repo_key, issue_num, agent_type,
                action_type="baseline_realign", trigger="auto", actor="system",
                baseline_before=expected, baseline_after=expected,
                head_before=(_preserve_sha(issue_dir, preserved, token=token) or head),
                head_after=((_after_sha.stdout or "").strip()
                            if _after_sha is not None and _after_sha.returncode == 0
                            else ""),
                reason="reset_replay", source="self_heal", task_id=task_id,
                event_seq=event_seq)
            return True
        _run_git(["-C", issue_dir, "am", "--abort"], token=token)
        if preserved:
            _run_git(["-C", issue_dir, "reset", "--hard", preserved], token=token)
        log.warning(f"workspace.baseline_self_heal_failed issue={issue_num} "
                    f"agent={agent_type} path={issue_dir} stage=replay "
                    f"preserved={preserved or '-'} "
                    f"err={((am.stderr if am is not None else '') or '')[:200]}")
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _refresh_baseline_ref(issue_dir, expected: str, token: str = "",
                          repo_key: str = "", fetch: bool = True) -> tuple:
    if not expected:
        return "", False
    if fetch:
        _f = _run_git_retry(["-C", issue_dir, "fetch", "origin", expected],
                            token=token, timeout=120, repo_key=repo_key)
        if _f is None or _f.returncode != 0:
            log.warning(f"workspace.baseline_ref_fetch_failed path={issue_dir} "
                        f"baseline={expected} (keep existing refs)")
            return "", False
    tip = _run_git(["-C", issue_dir, "rev-parse", "--verify", "--quiet",
                    f"origin/{expected}"], token=token)
    origin_sha = (tip.stdout or "").strip() if tip is not None and tip.returncode == 0 else ""
    if not origin_sha:
        return "", False
    holder = _branch_checked_out_worktree(issue_dir, expected, token=token)
    if holder is None:
        log.warning(f"workspace.baseline_ref_local_skip path={issue_dir} "
                    f"baseline={expected} (worktree probe failed; only origin ref refreshed)")
        return origin_sha, False
    if holder:
        log.warning(f"workspace.baseline_ref_local_skip path={issue_dir} "
                    f"baseline={expected} holder={holder} "
                    f"(branch checked out elsewhere; only origin ref refreshed)")
        return origin_sha, False
    local_tip = _run_git(["-C", issue_dir, "rev-parse", "--verify", "--quiet",
                          f"refs/heads/{expected}"], token=token)
    local_sha = (local_tip.stdout or "").strip() if (
        local_tip is not None and local_tip.returncode == 0) else ""
    if local_sha and local_sha != origin_sha:
        anc = _run_git(["-C", issue_dir, "merge-base", "--is-ancestor",
                        local_sha, origin_sha], token=token)
        if anc is None or anc.returncode != 0:
            preserved_ref = (f"refs/grape-preserved/baseline-"
                             f"{expected.replace('/', '-')}-{local_sha[:12]}")
            pres = _run_git(["-C", issue_dir, "update-ref", preserved_ref, local_sha],
                            token=token)
            if pres is None or pres.returncode != 0:
                log.warning(f"workspace.baseline_ref_preserve_failed path={issue_dir} "
                            f"baseline={expected} sha={local_sha[:12]} "
                            f"(skip local ref rewrite)")
                return origin_sha, False
            log.warning(f"workspace.baseline_ref_preserved path={issue_dir} "
                        f"baseline={expected} sha={local_sha[:12]} ref={preserved_ref}")
    upd = _run_git(["-C", issue_dir, "update-ref", f"refs/heads/{expected}", origin_sha],
                   token=token)
    if upd is None or upd.returncode != 0:
        log.warning(f"workspace.baseline_ref_local_update_failed path={issue_dir} "
                    f"baseline={expected} sha={origin_sha[:12]}")
        return origin_sha, False
    return origin_sha, True


def _shares_ref_store(base: str, issue_dir: str) -> bool:
    try:
        _base_common = git_common_dir(resolve_gitdir(base) or base)
        _dir_common = git_common_dir(resolve_gitdir(issue_dir))
        return bool(_base_common) and bool(_dir_common) and (
            os.path.realpath(_base_common) == os.path.realpath(_dir_common))
    except Exception as _e:
        log.debug(f"repogit: shared refs probe failed base={base} dir={issue_dir}: {_e}")
        return False


def _baseline_validation_snapshot(issue_dir, expected, base_repo: str = "",
                                   token: str = "", head_sha: str = "",
                                   valid: bool = True, reason: str = "") -> dict:
    _base = base_repo or issue_dir
    return {
        "head_sha": head_sha or worktree_head_sha(issue_dir, token=token),
        "base_sha": _repo_ref_sha(_base, f"origin/{expected}", token=token)
                    or _repo_ref_sha(issue_dir, f"origin/{expected}", token=token),
        "valid": bool(valid),
        "reason": reason,
    }


def _validate_issue_baseline(issue_dir, issue_num, agent_type, expected,
                             token: str = "", requested: str = "", repo_key: str = "",
                             strict_override=None, expected_branch: str = "",
                             pre_align_failed: str = "",
                             skip_for_author_pr: bool = False,
                             baseline_refreshed: bool = False,
                             task_id: str = "",
                             event_seq=None,
                             baseline_source: str = "",
                             base_repo: str = ""):
    if skip_for_author_pr:
        log.info(f"workspace baseline gate skipped for author PR agent={agent_type} "
                 f"issue={issue_num} (head aligned to PR head sha)")
        return None
    if not expected:
        return None
    if not baseline_source:
        baseline_source = expected_baseline_source(expected, requested)
    if is_local_baseline_sentinel(expected):
        _validate_baseline_sentinel_workspace(
            issue_dir, issue_num, agent_type, expected,
            requested=requested, repo_key=repo_key)
        return None
    if empty_repo_baseline_state(repo_key, token=token, worktree_dir=issue_dir):
        log.info(f"workspace.baseline_gate_skipped issue={issue_num} "
                 f"agent={agent_type} reason=empty_repo baseline={expected}")
        return None
    if is_inspector_agent(agent_type):
        if baseline_refreshed:
            log.info(f"workspace baseline gate skipped for inspector agent={agent_type} "
                     f"issue={issue_num} baseline={expected} "
                     f"(baseline ref already refreshed after delivery checkout)")
            return None
        _origin_sha, _local_updated = _refresh_baseline_ref(
            issue_dir, expected, token=token, repo_key=repo_key)
        log.info(f"workspace baseline gate skipped for inspector agent={agent_type} "
                 f"issue={issue_num} baseline={expected} "
                 f"origin_sha={(_origin_sha or '-')[:12]} "
                 f"local_updated={_local_updated} (head aligned to delivery)")
        return None
    if not baseline_refreshed:
        _run_git_retry(["-C", issue_dir, "fetch", "origin", expected], token=token, timeout=120,
                       repo_key=repo_key)
    tip_info = _baseline_tip_info(issue_dir, expected, token)
    if not tip_info[0]:
        # Issue #7722：origin/<expected> 尚不存在时若远端为空仓，跳过
        # HEAD...origin/<expected> 比较，避免 ambiguous argument 失败；首次 push
        # 后远端引用出现，下一次校验自然恢复默认分支基线口径。
        if repo_remote_is_empty(repo_key, token=token,
                                worktree_dir=issue_dir) is True:
            log.info(f"workspace.baseline_gate_skipped issue={issue_num} "
                     f"agent={agent_type} reason=empty_repo baseline={expected} "
                     f"(origin ref absent; remote has no refs)")
            return None
    r = _run_git(["-C", issue_dir, "rev-list", "--left-right", "--count",
                  f"HEAD...origin/{expected}"], token=token)
    head = "unknown"
    head_sha_full = ""
    sha = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
    if sha is not None and sha.returncode == 0:
        head_sha_full = (sha.stdout or "").strip()
        head = head_sha_full[:12]
    branch_name = ""
    br = _run_git(["-C", issue_dir, "rev-parse", "--abbrev-ref", "HEAD"], token=token)
    if br is not None and br.returncode == 0:
        branch_name = (br.stdout or "").strip()
        head = f"{branch_name}@{head}"
    if r is None or r.returncode != 0:
        _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                               None, None, "head_unreachable", strict_override, requested,
                               token=token, tip_info=tip_info,
                               baseline_source=baseline_source)
        return _baseline_validation_snapshot(
            issue_dir, expected, base_repo=base_repo, token=token,
            head_sha=head_sha_full or head, valid=False, reason="head_unreachable")
    try:
        counts = (r.stdout or "").split()
        ahead, behind = int(counts[0]), int(counts[1])
    except Exception:
        _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                               None, None, "count_parse_failed", strict_override, requested,
                               token=token, tip_info=tip_info,
                               baseline_source=baseline_source)
        return _baseline_validation_snapshot(
            issue_dir, expected, base_repo=base_repo, token=token,
            head_sha=head_sha_full or head, valid=False, reason="count_parse_failed")
    if ahead == 0 and behind == 0:
        return _baseline_validation_snapshot(
            issue_dir, expected, base_repo=base_repo, token=token,
            head_sha=head_sha_full or head, valid=True)
    if ahead == 0 and behind > 0:
        ff = _run_git(["-C", issue_dir, "merge", "--ff-only", f"origin/{expected}"],
                      token=token)
        if ff is None or ff.returncode != 0:
            _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                                   ahead, behind, "ff_failed", strict_override, requested,
                                   token=token, tip_info=tip_info,
                                   baseline_source=baseline_source)
            return _baseline_validation_snapshot(
                issue_dir, expected, base_repo=base_repo, token=token,
                head_sha=head_sha_full or head, valid=False, reason="ff_failed")
        log.info(f"workspace.baseline_fast_forward issue={issue_num} agent={agent_type} "
                 f"path={issue_dir} baseline={expected} head={head} behind={behind}")
        _ff_after = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
        _record_workspace_disposal(
            repo_key, issue_num, agent_type,
            action_type="baseline_fast_forward", trigger="auto", actor="system",
            baseline_before=expected, baseline_after=expected,
            head_before=head_sha_full or head,
            head_after=((_ff_after.stdout or "").strip()
                        if _ff_after is not None and _ff_after.returncode == 0 else ""),
            reason="fast_forward", source="gate", task_id=task_id,
            event_seq=event_seq)
        return _baseline_validation_snapshot(
            issue_dir, expected, base_repo=base_repo, token=token, valid=True)
    if ahead > 0 and behind > 0:
        if pre_align_failed:
            _reason = ("diverged_unaligned" if pre_align_failed in (
                "rebase_conflict", "dirty", "head_not_aligned", "preserve_failed",
                "no_branch") else "diverged")
            log.warning(f"workspace.gate_pre_align_reused issue={issue_num} agent={agent_type} "
                        f"path={issue_dir} reason={_reason} prior_failure={pre_align_failed} "
                        f"(skip duplicate rebase)")
            _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                                   ahead, behind, _reason, strict_override, requested,
                                   token=token, tip_info=tip_info,
                                   baseline_source=baseline_source)
            return _baseline_validation_snapshot(
                issue_dir, expected, base_repo=base_repo, token=token,
                head_sha=head_sha_full or head, valid=False, reason=_reason)
        _align = align_diverged_worktree(issue_dir, issue_num, agent_type, expected,
                                         token=token, repo_key=repo_key, source="gate",
                                         expected_branch=expected_branch,
                                         task_id=task_id, event_seq=event_seq)
        if _align.get("ok"):
            try:
                from src.domains.runtime.engine.worktree_guard import save_baseline
                save_baseline(issue_dir, token=token)
            except Exception as _fg_e:
                log.warning(f"repogit fidelity baseline refresh failed {repo_key}: {_fg_e}")
            log.warning(
                f"workspace.diverged_aligned issue={issue_num} agent={agent_type} "
                f"path={issue_dir} baseline={expected} "
                f"expected_baseline_tip={tip_info[0] or '-'} "
                f"preserved={_align.get('preserved') or '-'} "
                f"old_head={head} ahead_after={_align.get('ahead')} behind_after=0 "
                f"(self-healed before start)")
            return _baseline_validation_snapshot(
                issue_dir, expected, base_repo=base_repo, token=token, valid=True)
        _reason = "diverged_unaligned" if _align.get("reason") in (
            "rebase_conflict", "dirty", "head_not_aligned", "preserve_failed",
            "no_branch") else "diverged"
        _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                               ahead, behind, _reason, strict_override, requested,
                               token=token, tip_info=tip_info,
                               baseline_source=baseline_source)
        return _baseline_validation_snapshot(
            issue_dir, expected, base_repo=base_repo, token=token,
            head_sha=head_sha_full or head, valid=False, reason=_reason)

_repo_locks = KeyedLockRegistry()

def _lock_for(repo_key: str):
    return _repo_locks.handle(repo_key)


def _repo_lock(base: str):
    return _lock_for(os.path.realpath(base))

class _RepoLockStateChanged(RuntimeError):
    pass


class _BaselineValidationFailed(WorkspaceBaselineError):

    error_code = WORKSPACE_BASELINE_MISMATCH

    def __init__(self, issue_number, path, expected_baseline, actual_head,
                 ahead=None, behind=None, reason="diverged",
                 requested_baseline=""):
        super().__init__(issue_number, path, expected_baseline, actual_head,
                         ahead, behind, reason=reason,
                         requested_baseline=requested_baseline)
        self.args = (f"{self.args[0]} error_code={self.error_code}",)

    def to_dict(self) -> dict:
        data = super().to_dict()
        data["error_code"] = self.error_code
        return data


@contextlib.contextmanager
def _repo_lock_released(base: str):
    with _repo_locks.released(os.path.realpath(base)):
        yield


def _repo_lock_released_retry(base: str, operation, revalidate):
    for _attempt in range(1, _REPO_LOCK_RELEASE_MAX_ATTEMPTS + 1):
        with _repo_lock_released(base):
            result = operation()
        if revalidate(result):
            return result
    raise _RepoLockStateChanged("repo lock state changed while released")


def _repo_ref_sha(base: str, ref: str, token: str = "") -> str:
    r = _run_git(["-C", base, "rev-parse", "--verify", "--quiet", ref], token=token)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def _worktree_present(work_dir: str, token: str = "") -> bool:
    if not work_dir or not os.path.isdir(work_dir):
        return False
    marker = os.path.join(work_dir, ".git")
    if not (os.path.isfile(marker) or os.path.isdir(marker)):
        return False
    return bool(worktree_head_sha(work_dir, token=token))


def _precheck_result_valid(result, base: str, branch: str, base_branch: str,
                           work_dir: str = "", token: str = "") -> bool:
    if work_dir and not _worktree_present(work_dir, token=token):
        return False
    st = _branch_vs_baseline(base, branch, base_branch, token=token, fetch=False)
    action = result.get("action")
    if action == "aligned":
        return bool(st.get("exists")) and st.get("behind") == 0
    if action in ("not_needed", "skipped"):
        return (st.get("ahead") == result.get("ahead")
                and st.get("behind") == result.get("behind"))
    if action == "failed" and work_dir:
        current = worktree_head_ref(work_dir, token=token)
        return not current or current == branch
    return True


def _align_result_valid(result, issue_dir: str, base: str, branch: str,
                        base_branch: str, expected_branch: str = "",
                        token: str = "") -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    if expected_branch and worktree_head_ref(issue_dir, token=token) != expected_branch:
        return False
    if result.get("ok"):
        if result.get("head_sha") and worktree_head_sha(issue_dir, token=token) != result["head_sha"]:
            return False
        st = _branch_vs_baseline(base, expected_branch or branch, base_branch,
                                 token=token, fetch=False)
        return bool(st.get("exists")) and st.get("behind") == 0
    return True


def _self_heal_result_valid(result: bool, issue_dir: str, base: str, branch: str,
                            base_branch: str, token: str = "") -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    current = worktree_head_ref(issue_dir, token=token)
    if current and current != branch:
        return False
    if result:
        st = _branch_vs_baseline(base, branch, base_branch, token=token, fetch=False)
        return bool(st.get("exists")) and st.get("behind") == 0
    return True


def _restore_result_valid(result: dict, issue_dir: str, token: str = "") -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    if result.get("ok") and result.get("head"):
        return worktree_head_sha(issue_dir, token=token) == result["head"]
    return True


def _delivery_result_valid(result, issue_dir: str, token: str = "") -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    if not isinstance(result, dict):
        return True
    head = (result.get("new_sha") or "").strip()
    if result.get("aligned") and head:
        return worktree_head_sha(issue_dir, token=token) == head
    if result.get("head_check") == DELIVERY_HEAD_CHECK_VERIFIED and result.get("sha"):
        return worktree_head_sha(issue_dir, token=token) == result["sha"]
    return True


def _baseline_refresh_result_valid(result: tuple, issue_dir: str,
                                   base_branch: str, token: str = "") -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    origin_sha, local_updated = result
    if not origin_sha:
        return True
    if _repo_ref_sha(issue_dir, f"origin/{base_branch}", token) != origin_sha:
        return False
    if local_updated and _repo_ref_sha(
            issue_dir, f"refs/heads/{base_branch}", token) != origin_sha:
        return False
    return True


def _baseline_validation_valid(result, issue_dir: str, base: str, branch: str,
                               base_branch: str, token: str = "",
                               check_baseline: bool = True,
                               issue_number: str = "") -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    if not (check_baseline and base and branch and base_branch):
        return True
    current_head = worktree_head_sha(issue_dir, token=token)
    origin_sha = (_repo_ref_sha(base, f"origin/{base_branch}", token=token)
                  or _repo_ref_sha(issue_dir, f"origin/{base_branch}", token=token))
    if isinstance(result, dict) and result:
        observed_head = str(result.get("head_sha") or "")
        observed_base = str(result.get("base_sha") or "")
        if observed_head and current_head and current_head != observed_head:
            log.warning(f"workspace.baseline_revalidate_head_changed path={issue_dir} "
                        f"observed={observed_head[:12]} current={current_head[:12]}")
            return False
        if observed_base and origin_sha and origin_sha != observed_base:
            log.warning(f"workspace.baseline_revalidate_base_changed path={issue_dir} "
                        f"baseline={base_branch} observed={observed_base[:12]} "
                        f"current={origin_sha[:12]}")
            return False
        if result.get("valid") is False:
            raise _BaselineValidationFailed(
                issue_number or "unknown", issue_dir, base_branch,
                current_head or observed_head,
                reason=str(result.get("reason") or "unknown"))
    if current_head and origin_sha:
        rel = _run_git(["-C", issue_dir, "rev-list", "--left-right", "--count",
                        f"{current_head}...{origin_sha}"], token=token)
        if rel is not None and rel.returncode == 0:
            try:
                ahead, behind = (int(x) for x in (rel.stdout or "").split()[:2])
            except Exception:
                ahead, behind = 0, 0
            if ahead > 0 and behind > 0:
                raise _BaselineValidationFailed(
                    issue_number or "unknown", issue_dir, base_branch,
                    current_head, ahead, behind, reason="diverged")
    return True


def _precheck_baseline_alignment_locked(base, repo_key, agent_type, issue_num, base_branch, *,
                                        work_branch, token, work_dir, pr_number, task_id, event_seq):
    return _repo_lock_released_retry(
        base,
        partial(precheck_baseline_alignment, repo_key, agent_type, issue_num, base_branch,
                base=base, work_branch=work_branch, token=token, work_dir=work_dir,
                pr_number=pr_number, task_id=task_id, event_seq=event_seq),
        partial(_precheck_result_valid, base=base, branch=_issue_branch(issue_num, pr_number),
                base_branch=base_branch, work_dir=work_dir, token=token))


def _restore_worktree_from_bundle_locked(base, issue_dir, repo_key, issue_num, agent_type,
                                         token, base_branch):
    return _repo_lock_released_retry(
        base,
        partial(restore_worktree_from_bundle, issue_dir, repo_key, issue_num, agent_type,
                token=token, base_branch=base_branch),
        partial(_restore_result_valid, issue_dir=issue_dir, token=token))


def _align_diverged_worktree_locked(base, issue_dir, issue_num, agent_type, base_branch, *,
                                    token, repo_key, source, expected_branch, task_id, event_seq):
    return _repo_lock_released_retry(
        base,
        partial(align_diverged_worktree, issue_dir, issue_num, agent_type, base_branch,
                token=token, repo_key=repo_key, source=source,
                expected_branch=expected_branch, task_id=task_id, event_seq=event_seq),
        partial(_align_result_valid, issue_dir=issue_dir, base=base,
                branch=expected_branch, base_branch=base_branch,
                expected_branch=expected_branch, token=token))


def _self_heal_diverged_branch_locked(base, issue_dir, issue_num, agent_type, base_branch,
                                      branch, ahead, behind, *, token, task_id, event_seq,
                                      repo_key):
    return _repo_lock_released_retry(
        base,
        partial(_self_heal_diverged_branch, issue_dir, issue_num, agent_type, base_branch,
                branch, "", ahead, behind, token=token, task_id=task_id,
                event_seq=event_seq, repo_key=repo_key),
        partial(_self_heal_result_valid, issue_dir=issue_dir, base=base,
                branch=branch, base_branch=base_branch, token=token))


def _align_author_pr_delivery_locked(base, issue_dir, base_repo, issue_num, *,
                                     delivery_info, token, delivery_sha, delivery_ref,
                                     pr_number, repo_key, agent_type, base_branch, task_id):
    return _repo_lock_released_retry(
        base,
        partial(_align_author_pr_delivery, issue_dir, base_repo, issue_num,
                delivery_info=delivery_info, token=token, delivery_sha=delivery_sha,
                delivery_ref=delivery_ref, pr_number=pr_number, repo_key=repo_key,
                agent_type=agent_type, base_branch=base_branch, task_id=task_id),
        partial(_delivery_result_valid, issue_dir=issue_dir, token=token))


def _align_inspector_delivery_locked(base, issue_dir, base_repo, issue_num, delivery_branch,
                                     agent_type, delivery_info, token, delivery_sha,
                                     delivery_ref, pr_number, repo_key, strict_delivery,
                                     branch_missing, event_seq, anchor_attempt):
    inspector = is_inspector_agent(agent_type)
    return _repo_lock_released_retry(
        base,
        partial(_align_inspector_delivery, issue_dir, base_repo, issue_num, delivery_branch,
                delivery_info=delivery_info, token=token,
                delivery_sha=(delivery_sha if inspector else ""),
                delivery_ref=(delivery_ref if inspector else ""),
                pr_number=(pr_number if inspector else ""),
                repo_key=repo_key, strict_delivery=strict_delivery,
                branch_missing=branch_missing, event_seq=event_seq,
                anchor_attempt=anchor_attempt),
        partial(_delivery_result_valid, issue_dir=issue_dir, token=token))


def _refresh_baseline_ref_locked(base, issue_dir, base_branch, *, token, repo_key, fetch):
    return _repo_lock_released_retry(
        base,
        partial(_refresh_baseline_ref, issue_dir, base_branch, token=token,
                repo_key=repo_key, fetch=fetch),
        partial(_baseline_refresh_result_valid, issue_dir=issue_dir,
                base_branch=base_branch, token=token))


def _validate_issue_baseline_locked(base, issue_dir, issue_num, agent_type, base_branch, *,
                                    token, requested, strict_override, expected_branch,
                                    pre_align_failed, skip_for_author_pr, baseline_refreshed,
                                    baseline_source, task_id, event_seq, check_baseline):
    return _repo_lock_released_retry(
        base,
        partial(_validate_issue_baseline, issue_dir, issue_num, agent_type, base_branch,
                token=token, requested=requested, strict_override=strict_override,
                expected_branch=expected_branch, pre_align_failed=pre_align_failed,
                skip_for_author_pr=skip_for_author_pr,
                baseline_refreshed=baseline_refreshed, baseline_source=baseline_source,
                task_id=task_id, event_seq=event_seq, base_repo=base),
        partial(_baseline_validation_valid, issue_dir=issue_dir, base=base,
                branch=expected_branch, base_branch=base_branch, token=token,
                check_baseline=check_baseline, issue_number=issue_num))

def issue_num_from(issue_id: str) -> str:
    s = (issue_id or "").strip().lstrip("#")
    return s if s and s != "0" else ""

def is_git_agent(agent_type: str) -> bool:
    return agent_type in _GIT_AGENTS

def repo_base_dir(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "codebase")

def _pr_dir_key(pr_number) -> str:
    from src.kernel.pr_scope import pr_dir_key
    return pr_dir_key(pr_number)


def _issue_branch(issue_num, pr_number="", pr_head_ref="") -> str:
    _pr_key = _pr_dir_key(pr_number)
    if not _pr_key:
        return f"feat/issue-{issue_num}"
    _ref = (pr_head_ref or "").strip()
    if _ref:
        return _ref
    return f"feat/issue-{issue_num}-{_pr_key}"


def issue_dir_for(repo_key: str, agent_type: str, issue_num, pr_number="") -> str:
    from src.kernel.repo_key import workspace_repo_dir
    _dir = os.path.join(workspace_repo_dir(repo_key), "issues", str(issue_num))
    _pr_key = _pr_dir_key(pr_number)
    if _pr_key:
        _dir = os.path.join(_dir, _pr_key)
    return os.path.join(_dir, agent_type)


REPO_MISMATCH_ENV = "GRAPE_GIT_REPO_MISMATCH"
REPO_MISMATCH_REASON_ENV = "GRAPE_GIT_REPO_MISMATCH_REASON"
REPO_MISMATCH_EXPECTED_ENV = "GRAPE_GIT_REPO_MISMATCH_EXPECTED"
REPO_MISMATCH_ACTUAL_ENV = "GRAPE_GIT_REPO_MISMATCH_ACTUAL"
_REPO_MISMATCH_ENVS = (REPO_MISMATCH_ENV, REPO_MISMATCH_REASON_ENV,
                       REPO_MISMATCH_EXPECTED_ENV, REPO_MISMATCH_ACTUAL_ENV)

REPO_BINDING_REASON_OUTSIDE = "cwd_outside_target_repo"
REPO_BINDING_REASON_MISSING = "cwd_missing"


def normalize_repo_identity(value: str) -> str:
    from src.kernel.repo_key import parse_repo_key
    raw = (value or "").strip()
    if not raw:
        return ""
    provider, owner, repo = parse_repo_key(raw)
    if not owner or not repo:
        return ""
    return f"{(provider or 'gitcode').lower()}:{owner}/{repo}"


def workspace_path_identity(path: str) -> str:
    try:
        ws = os.path.realpath(os.path.abspath(str(config.WORKSPACE_DIR or "")))
        real = os.path.realpath(os.path.abspath(path or ""))
        if not ws or not real or real == ws or not real.startswith(ws + os.sep):
            return ""
        rel = os.path.relpath(real, ws).split(os.sep)
        if len(rel) < 3 or not all(rel[:3]):
            return ""
        return normalize_repo_identity(f"{rel[0]}:{rel[1]}/{rel[2]}")
    except Exception as e:
        log.warning(f"repogit: workspace_path_identity failed {path}: {e}")
        return ""


def identity_from_clone_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    raw = raw.split("?", 1)[0].split("#", 1)[0]
    if "://" in raw:
        scheme = raw.split("://", 1)[0].lower()
        if scheme == "file":
            return ""
        rest = raw.split("://", 1)[1]
    elif re.match(r"^[A-Za-z]:[\\/]", raw) or raw.startswith(("\\\\", "/", "./", "../", "~")):
        return ""
    elif "@" in raw and ":" in raw.split("/", 1)[0]:
        host, _, tail = raw.partition(":")
        rest = f"{host.split('@')[-1]}/{tail}"
    else:
        rest = raw
    segs = [s for s in rest.split("/") if s]
    if len(segs) < 3:
        return ""
    owner_repo = segs[1:]
    if owner_repo and owner_repo[-1].endswith(".git"):
        owner_repo[-1] = owner_repo[-1][:-4]
    if len(owner_repo) < 2 or not all(owner_repo):
        return ""
    return "/".join(owner_repo)


_ANCESTOR_SCAN_MAX_DEPTH = 8
_ORIGIN_PROBE_TIMEOUT = 15


def git_origin_identity(path: str) -> str:
    cur = os.path.realpath(os.path.abspath(path or ""))
    for _ in range(_ANCESTOR_SCAN_MAX_DEPTH):
        if not cur or cur == os.path.dirname(cur):
            break
        if not os.path.exists(os.path.join(cur, ".git")):
            cur = os.path.dirname(cur)
            continue
        try:
            r = _run_git(["-C", cur, "config", "--get", "remote.origin.url"], timeout=_ORIGIN_PROBE_TIMEOUT)
        except Exception as e:
            log.warning(f"repogit: origin url probe failed {cur}: {e}")
            return ""
        if r is None or r.returncode != 0:
            return ""
        return identity_from_clone_url((r.stdout or "").strip())
    return ""


def repo_binding_status(repo_key: str, workdir: str) -> dict:
    expected = normalize_repo_identity(repo_key)
    real = os.path.realpath(os.path.abspath(workdir or "")) if workdir else ""
    out = {"ok": False, "expected": expected, "actual": "", "workdir": real,
           "reason": REPO_BINDING_REASON_MISSING, "source": "none"}
    if not real:
        return out
    if not expected:
        out.update(ok=True, reason="", source="none")
        return out
    try:
        from src.kernel.repo_key import workspace_repo_dir
        root = os.path.realpath(os.path.abspath(workspace_repo_dir(repo_key)))
    except Exception as e:
        log.warning(f"repogit: repo_binding_status root resolve failed {repo_key}: {e}")
        out.update(ok=True, reason="", source="none")
        return out
    if root and (real == root or real.startswith(root + os.sep)):
        out.update(ok=True, actual=expected, reason="", source="path")
        return out
    if not os.path.isdir(real):
        return out
    actual = workspace_path_identity(real)
    source = "path" if actual else ""
    if not actual:
        actual = git_origin_identity(real)
        source = "origin" if actual else "none"
    out.update(actual=actual, source=source, reason=REPO_BINDING_REASON_OUTSIDE)
    if actual and actual == expected:
        out.update(ok=True, reason="")
        return out
    if actual and ":" not in actual:
        if actual == expected.split(":", 1)[-1]:
            out.update(ok=True, reason="")
            return out
    if not actual:
        out.update(ok=True, reason="")
    return out


def repo_binding_message(status: dict) -> str:
    st = status or {}
    return (
        "[repo_session_mismatch] 会话工作目录不属于任务目标仓库："
        f"expected={st.get('expected') or '(unknown)'} "
        f"actual={st.get('actual') or '(unknown)'} "
        f"cwd={st.get('workdir') or '(empty)'} "
        f"source={st.get('source') or 'none'} "
        f"reason={st.get('reason') or REPO_BINDING_REASON_OUTSIDE}；"
        "任务置 failed，不在 foreign repo 上执行 git（该目录下的 git 凭据注入会因作用域"
        "不符返回 403 repo scope mismatch，根因是 CWD 错挂而非缺少凭据）"
    )


def _scene_binding_origin(repo_key: str, workdir: str) -> str:
    origin = ""
    if workdir:
        try:
            origin = git_origin_identity(workdir)
        except Exception as e:
            log.debug(f"repogit: scene binding origin probe failed {workdir}: {e}")
            origin = ""
    if not origin:
        try:
            from src.kernel.repo_key import from_repo_key
            origin = from_repo_key(repo_key or "")
        except Exception as e:
            log.debug(f"repogit: scene binding origin fallback failed {repo_key}: {e}")
            origin = ""
    return origin


def scene_repo_binding_status(repo_key: str, workdir: str, issue_id: str = "") -> dict:
    out = {"ok": True, "origin": "", "bound": [], "mismatches": []}
    try:
        from src.api.session_store import resolve_scene_id, get_scene_advanced_options
        from src.kernel.scene_custom_env import normalize_bind_repo
        scene_id = resolve_scene_id(repo_key, issue_id)
        opts = get_scene_advanced_options(repo_key, scene_id) if scene_id else {}
        for f in (opts.get("custom_fields", []) or []):
            if not isinstance(f, dict):
                continue
            bind = normalize_bind_repo(f.get("bind_repo"))
            if bind:
                out["bound"].append({"name": (f.get("name") or "").strip(), "repo": bind})
    except Exception as e:
        log.debug(f"repogit: scene binding read failed {repo_key} issue={issue_id}: {e}")
        return out
    origin = _scene_binding_origin(repo_key, workdir)
    out["origin"] = origin
    if origin:
        from src.kernel.repo_key import from_repo_key
        origin_bare = (from_repo_key(origin) or "").lower()
        for b in out["bound"]:
            if b["repo"].lower() != origin_bare:
                out["mismatches"].append(b)
    out["ok"] = not out["mismatches"]
    return out


def repo_session_mismatch_block(workdir: str, repo_key: str, agent_type: str = "",
                                issue_num=0, record: bool = True):
    if not is_git_agent(agent_type or "") or not (repo_key or "").strip():
        return None
    status = repo_binding_status(repo_key, workdir)
    if status.get("ok"):
        return None
    if status.get("reason") == REPO_BINDING_REASON_MISSING:
        log.warning(f"repogit workspace.repo_binding_cwd_missing repo={repo_key} "
                    f"agent={agent_type} issue={issue_num} cwd={status.get('workdir')}")
    msg = repo_binding_message(status)
    log.error(f"repogit workspace.repo_binding_mismatch repo={repo_key} agent={agent_type} "
              f"issue={issue_num} expected={status.get('expected') or ''} "
              f"actual={status.get('actual') or ''} cwd={status.get('workdir') or ''} "
              f"source={status.get('source') or 'none'}")
    if record:
        try:
            _record_worktree_failure(
                repo_key, WORKTREE_STAGE_REPO_MISMATCH, msg,
                issue_num=issue_num, agent_type=agent_type)
        except Exception as e:
            log.warning(f"repogit: record repo mismatch failure failed {repo_key}: {e}")
    return {"_error": msg, "_started": False}


def resolve_task_cwd(repo_key: str, agent_type: str = "", issue_id: str = "",
                     raw_cwd: str = "", remap=None) -> tuple:
    _apply = remap or (lambda p: p)
    raw = (raw_cwd or "").strip()
    if raw:
        return _apply(raw), "task"
    num = issue_num_from(issue_id or "")
    if (repo_key or "").strip() and is_git_agent(agent_type or ""):
        try:
            if num:
                return _apply(issue_dir_for(repo_key, agent_type, num)), "issue_worktree"
            from src.kernel.repo_key import workspace_repo_dir
            return _apply(workspace_repo_dir(repo_key)), "repo_root"
        except Exception as e:
            log.warning(f"repogit: resolve_task_cwd derive failed {repo_key}: {e}")
    return _apply(os.getcwd()), "process"


def ensure_feature_branch(wt_dir: str, target_branch: str, base_branch: str,
                          logger=None) -> bool:
    _log = logger or log
    try:
        _r_br = subprocess.run(
            _git_command(["-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"]),
            capture_output=True, text=True, timeout=10)
        _current = (_r_br.stdout or "").strip()
        if _current and _current == target_branch:
            return True
        if _current:
            _log.warning(f"branch guard: on '{_current}', switching to {target_branch}")
        _r_co = subprocess.run(
            _git_command(["-C", wt_dir, "checkout", target_branch]),
            capture_output=True, text=True, timeout=30)
        if _r_co.returncode == 0:
            return True
        _r_co2 = subprocess.run(
            _git_command(["-C", wt_dir, "checkout", "-b", target_branch, f"origin/{base_branch}"]),
            capture_output=True, text=True, timeout=30)
        if _r_co2.returncode != 0:
            _r_co3 = subprocess.run(
                _git_command(["-C", wt_dir, "checkout", "-b", target_branch]),
                capture_output=True, text=True, timeout=30)
            if _r_co3.returncode != 0:
                _log.warning(f"branch guard checkout failed {target_branch}: {(_r_co3.stderr or '')[:200]}")
                return False
        return True
    except Exception as _e:
        _log.warning(f"branch guard check failed {target_branch}: {_e}")
        return False

def clone_url_for(repo_key: str) -> str:
    from src.domains.runtime.vcs.clone_endpoint import CloneEndpointError, clone_url
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError

    try:
        return clone_url(repo_key)
    except CloneEndpointError as e:
        raise PlatformCardMissingError(e.provider, detail=str(e),
                                       code=getattr(e, "code", "") or None) from e

def _basic_auth(token: str, scheme: str = "x_access_token", provider: str = "",
                repo_key: str = "", username: str = "") -> str:
    user = username or _AUTH_USER_BY_SCHEME.get(scheme, "x-access-token")
    if provider and not username:
        from src.domains.runtime.vcs.clone_endpoint import clone_username

        user = clone_username(provider, repo_key, token)
    return base64.b64encode(f"{user}:{token}".encode()).decode()

def _transport_config_for(repo_key: str) -> "tuple[str, str]":
    if not repo_key:
        return "x_access_token", ""
    from src.kernel.repo_key import parse_repo_key
    provider, _, _ = parse_repo_key(repo_key)
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
    except Exception:
        card = None
    if card is None:
        return _clone_auth_scheme_for(repo_key), ""
    return (card.clone_auth or "x_access_token"), (getattr(card, "ca_bundle", "") or "")


_GIT_TIMEOUT_RETURN_CODE = 124


def _credential_scope_url(repo_key: str) -> str:
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError

    if not repo_key:
        return ""
    try:
        raw = clone_url_for(repo_key)
    except (PlatformCardMissingError, ValueError) as e:
        log.warning(f"repogit: credential scope resolve failed "
                    f"repo_key={repo_key} code={getattr(e, 'code', '') or '-'}: {e}")
        return ""
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(str(raw or ""))
    except ValueError as e:
        log.debug(f"repogit: credential scope url malformed "
                  f"repo_key={repo_key}: {e}")
        return ""
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in ("http", "https") or not host:
        return ""
    try:
        port = parsed.port
    except ValueError as e:
        log.debug(f"repogit: credential scope port invalid "
                  f"repo_key={repo_key}: {e}")
        return ""
    origin = f"{scheme}://{host}"
    if port:
        origin += f":{port}"
    return origin + "/"


def _run_git(args: list, token: str = "", timeout: int = 900, scheme: str = "",
             provider: str = "", username: str = "", repo_key: str = "",
             ca_bundle: str = "", binary: bool = False, harden: bool = False,
             input_text: str = ""):
    """执行 git；凭据/TLS 经环境（GIT_CONFIG_COUNT）注入，不进 argv、不进日志。

    ``input_text`` 作为 stdin 送入（`update-ref --stdin` 这类批量写入用），默认空串
    表示不写 stdin。

    鉴权来源沿用 arch-weekly-11 的派生链（clone_params / clone_identity），
    注入机制承接 Issue #3580/R9：token 不落进程参数（`ps`/错误输出均不可见）；
    R4：自建实例 CA 以 `http.sslCAInfo` 注入，`http.followRedirects=false`
    防止凭据随重定向外泄。

    scheme 由平台卡 clone_auth 决定（gitcode/github=x-access-token 现状，
    gitlab=oauth2，gitee=basic_password）；传 repo_key 时自动按卡解析 scheme 与 CA。
    ``binary=True`` 时以字节返回 stdout/stderr（凭据扫描需原始字节，避免文本解码
    漏掉 UTF-16/二进制内容）；默认仍为文本，保持既有调用方语义不变。
    """
    from src.domains.runtime.vcs.clone_endpoint import (
        CloneEndpointError as _CloneEndpointError,
    )

    if token and not scheme:
        scheme = "x_access_token"
        if repo_key:
            from src.domains.runtime.vcs.clone_endpoint import clone_auth as _clone_auth
            from src.kernel.repo_key import parse_repo_key as _parse_rk_git

            provider = provider or _parse_rk_git(repo_key)[0]
            scheme = _clone_auth(provider) or scheme
        if not username and scheme == "basic_password" and repo_key:
            from src.domains.runtime.vcs.clone_endpoint import clone_username as _clone_username

            try:
                username = _clone_username(provider, repo_key, token)
            except _CloneEndpointError as e:
                log.error(f"repogit git cred derive failed, git call skipped "
                          f"repo_key={repo_key} provider={provider} "
                          f"code={getattr(e, 'code', '') or '-'}: {e}")
                return None
    if repo_key:
        _card_scheme, _card_ca = _transport_config_for(repo_key)
        scheme = scheme or _card_scheme
        ca_bundle = ca_bundle or _card_ca
    cmd = _git_command(args)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if harden:
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_SSH_COMMAND"] = "/bin/false"
    _pairs: list[tuple[str, str]] = []
    if token:
        try:
            _auth_header = _basic_auth(token, scheme, provider, repo_key=repo_key, username=username)
        except _CloneEndpointError as e:
            log.error(f"repogit git cred derive failed, git call skipped "
                      f"repo_key={repo_key} provider={provider} "
                      f"code={getattr(e, 'code', '') or '-'}: {e}")
            return None
        _header_val = f"Authorization: Basic {_auth_header}"
        if harden:
            _scope = _credential_scope_url(repo_key)
            if not _scope:
                log.warning(f"repogit hardened git refused unscoped credential "
                            f"repo_key={repo_key or '-'} args={args[:3]}")
                return None
            _pairs.append((f"http.{_scope}.extraHeader", _header_val))
        else:
            _pairs.append(("http.extraHeader", _header_val))
    if ca_bundle:
        _pairs.append(("http.sslCAInfo", str(ca_bundle)))
    _pairs.append(("http.followRedirects", "false"))
    if harden:
        _pairs.extend([
            ("protocol.allow", "never"),
            ("protocol.https.allow", "always"),
            ("protocol.file.allow", "never"),
            ("protocol.ext.allow", "never"),
            ("core.hooksPath", os.devnull),
            ("core.fsmonitor", "false"),
        ])
    _offset = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    for _i, (_k, _v) in enumerate(_pairs, _offset):
        env[f"GIT_CONFIG_KEY_{_i}"] = _k
        env[f"GIT_CONFIG_VALUE_{_i}"] = _v
    env["GIT_CONFIG_COUNT"] = str(_offset + len(_pairs))
    try:
        _stdin = None
        _text_kwargs = {"text": not binary}
        if input_text:
            # refname 必须是 UTF-8；文本模式默认按 locale（Windows zh-CN 为 cp936）
            # 编码 stdin，与 git 期望的编码不一致，故显式固定。
            _stdin = input_text.encode("utf-8") if binary else input_text
            if not binary:
                _text_kwargs["encoding"] = "utf-8"
        return subprocess.run(cmd, env=env, capture_output=True,
                              input=_stdin, timeout=timeout, **_text_kwargs)
    except subprocess.TimeoutExpired as e:
        def _timeout_text(v) -> str:
            if not v:
                return ""
            if isinstance(v, bytes):
                return v.decode("utf-8", errors="replace")
            return str(v)

        _partial = (_timeout_text(getattr(e, "stderr", "")) + "\n"
                    + _timeout_text(getattr(e, "stdout", ""))).strip()
        log.warning(f"repogit git subprocess timed out after {timeout}s {args[:3]}")
        _err_text = f"git subprocess timed out after {timeout}s"
        if _partial:
            _err_text += f"\n{_partial[:4000]}"
        return subprocess.CompletedProcess(
            cmd, _GIT_TIMEOUT_RETURN_CODE,
            b"" if binary else "",
            _err_text.encode("utf-8", errors="replace") if binary else _err_text)
    except Exception as e:
        log.warning(f"repogit git exec failed {args[:3]}: {e}")
        return None


GRAPE_GIT_LARGE_REPO_BYTES_ENV = "GRAPE_GIT_LARGE_REPO_BYTES"
DEFAULT_GIT_LARGE_REPO_BYTES = 256 * 1024 * 1024
GIT_FETCH_TIMEOUT_LARGE_REPO = "large_repo"
GIT_FETCH_TIMEOUT_NETWORK = "network"
GIT_FETCH_TIMEOUT_UNKNOWN = "unknown"

_BASE_PREPARE_MAX_ATTEMPTS = 3
_REPO_LOCK_RELEASE_MAX_ATTEMPTS = _BASE_PREPARE_MAX_ATTEMPTS


DEFAULT_GIT_CLONE_TIMEOUT_RETRIES = int(
    (os.environ.get("GRAPE_GIT_CLONE_TIMEOUT_RETRIES") or "0").strip() or 0)
GIT_CLONE_TIMEOUT_RETRY_FACTOR = 1.5
GIT_CLONE_MIN_ATTEMPT_BUDGET = 1.0

GIT_FETCH_TIMEOUT = "GIT_FETCH_TIMEOUT"
GIT_FETCH_NETWORK = "GIT_FETCH_NETWORK"
GIT_BASE_UNSTABLE = "GIT_BASE_UNSTABLE"
from src.kernel.credential_errors import CredentialErrorCode as _CredentialErrorCode

CREDENTIAL_USERNAME_MISMATCH = _CredentialErrorCode.CREDENTIAL_USERNAME_MISMATCH.value
CREDENTIAL_TOKEN_REJECTED_UPSTREAM = _CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value
CREDENTIAL_PERMISSION_DENIED = _CredentialErrorCode.CREDENTIAL_PERMISSION_DENIED.value
CLONE_USERNAME_UNRESOLVED = "clone_username_unresolved"

from src.kernel.workspace_errors import (
    WorkspaceErrorCode as _WorkspaceErrorCode,
    capacity_errno_reason,
)

GIT_DISK_FULL = _WorkspaceErrorCode.GIT_DISK_FULL.value
WORKSPACE_NO_SPACE = _WorkspaceErrorCode.WORKSPACE_NO_SPACE.value

_CRED_USERNAME_INVALID_RE = re.compile(
    r"(the token username invalid|token username invalid|"
    r"username invalid|invalid username|"
    r"invalid username or password|username or password invalid)",
    re.IGNORECASE)
_CRED_401_RE = re.compile(
    r"(returned error: 401|401 unauthorized|authentication failed|"
    r"bad credentials|invalid credentials|"
    r"could not read (username|password)|the requested url returned error: 401)",
    re.IGNORECASE)
_CRED_403_RE = re.compile(
    r"(returned error: 403|403 forbidden|access denied|permission denied|"
    r"the requested url returned error: 403)", re.IGNORECASE)


def git_clone_timeout_info(task: dict | None = None) -> dict:
    configured = resolve_clone_timeout()
    budget = float(configured)
    try:
        from src.domains.runtime.engine import task_timeout as _tt
        threshold, _src = _tt.no_progress_timeout_sec(
            task or {}, _tt.load_timeout_config())
        budget = max(1.0, float(threshold) - resolve_watchdog_margin())
    except Exception as e:
        log.warning(f"repogit clone timeout resolve from watchdog failed: {e}")
    effective = min(configured, budget)
    return {"configured": float(configured), "effective": float(effective),
            "budget": float(budget), "clamped": effective < configured}


def _git_delivery_align_timeout(task=None) -> int:
    try:
        return max(1, int(git_clone_timeout_info(task)["effective"]))
    except Exception as e:
        log.warning(f"repogit delivery align timeout fallback: {e}")
        return max(1, int(resolve_clone_timeout()))


def git_clone_timeout(task: dict | None = None) -> float:
    return git_clone_timeout_info(task)["effective"]


def git_large_repo_threshold() -> int:
    raw = (os.environ.get(GRAPE_GIT_LARGE_REPO_BYTES_ENV) or "").strip()
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_GIT_LARGE_REPO_BYTES
    return v if v > 0 else DEFAULT_GIT_LARGE_REPO_BYTES


def _dir_size_bytes(path: str) -> "int | None":
    if not path:
        return None
    if not os.path.exists(path):
        return 0
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.stat(os.path.join(root, name)).st_size
                except OSError:
                    continue
    except OSError:
        return None
    return total


def repo_base_scale(base: str) -> dict:
    try:
        return {"repo_bytes": _dir_size_bytes(base)}
    except Exception as e:
        log.debug(f"repogit repo_base scale failed base={base}: {e}")
        return {"repo_bytes": None}


_FETCH_PROGRESS_RE = re.compile(
    r"Receiving objects:\s+\d+%\s+\([^)]*\)\s*,\s*([\d.]+)\s*(bytes|KiB|MiB|GiB)",
    re.IGNORECASE)
_PROGRESS_UNIT_BYTES = {"bytes": 1, "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3}


def _parse_fetch_progress_bytes(text: str) -> "int | None":
    if not text:
        return None
    best = None
    for m in _FETCH_PROGRESS_RE.finditer(text):
        try:
            val = float(m.group(1)) * _PROGRESS_UNIT_BYTES.get(
                (m.group(2) or "").lower(), 1)
        except (TypeError, ValueError):
            continue
        if best is None or val > best:
            best = int(val)
    return best


def classify_fetch_timeout(repo_bytes: "int | None" = None,
                           elapsed_sec: float = 0.0,
                           stderr: str = "",
                           timeout_configured: "float | None" = None,
                           timeout_effective: "float | None" = None) -> dict:
    threshold = git_large_repo_threshold()
    progress_bytes = _parse_fetch_progress_bytes(stderr or "")
    transferred = None
    for _v in (repo_bytes, progress_bytes):
        if _v is None:
            continue
        transferred = int(_v) if transferred is None else max(transferred, int(_v))
    _elapsed = f"{float(elapsed_sec):.1f}s" if elapsed_sec else "超时窗口"
    if transferred is None:
        attribution = GIT_FETCH_TIMEOUT_UNKNOWN
        hint = ("无法探测目标仓库体积，请结合 stderr 原始信息排查；"
                "若为超大仓库可上调 GRAPE_GIT_CLONE_TIMEOUT 后重试")
    elif transferred >= threshold:
        attribution = GIT_FETCH_TIMEOUT_LARGE_REPO
        hint = (f"目标仓库拉取量约 {transferred / (1024 ** 2):.1f} MiB，"
                f"{_elapsed}内未完成，疑似大仓慢：可上调 GRAPE_GIT_CLONE_TIMEOUT、"
                "或对 qa 基线采用浅克隆/缓存复用")
    else:
        attribution = GIT_FETCH_TIMEOUT_NETWORK
        hint = (f"{_elapsed}内仅拉取约 {transferred / (1024 ** 2):.1f} MiB，"
                "疑似网络/连通性慢：请检查网络、代理与远端可连通性，"
                "必要时上调 GRAPE_GIT_CLONE_TIMEOUT 后重试")
    if (timeout_configured is not None and timeout_effective is not None
            and float(timeout_effective) < float(timeout_configured)):
        hint += (f"；配置超时 {float(timeout_configured):.0f}s 已被看门狗下调为 "
                 f"{float(timeout_effective):.0f}s（受总预算约束）")
    hint += "；持续超时仍需排查凭据有效期与代理/连通性"
    return {"attribution": attribution, "hint": hint,
            "repo_bytes": repo_bytes, "fetch_bytes": progress_bytes,
            "threshold_bytes": threshold,
            "timeout_configured": timeout_configured,
            "timeout_effective": timeout_effective}


def _is_git_timeout_result(result) -> bool:
    if result is None:
        return False
    try:
        if int(getattr(result, "returncode", -1)) == _GIT_TIMEOUT_RETURN_CODE:
            return True
    except (TypeError, ValueError):
        pass
    err = ((getattr(result, "stderr", "") or "") + "\n"
           + (getattr(result, "stdout", "") or "")).lower()
    return "git subprocess timed out after" in err


def classify_repo_base_error(result) -> str:
    if _is_git_timeout_result(result):
        return GIT_FETCH_TIMEOUT
    if result is None:
        return GIT_FETCH_NETWORK
    err = ((getattr(result, "stderr", "") or "") + "\n"
           + (getattr(result, "stdout", "") or ""))
    if capacity_errno_reason(err):
        return GIT_DISK_FULL
    if _CRED_USERNAME_INVALID_RE.search(err):
        return CREDENTIAL_USERNAME_MISMATCH
    if _CRED_401_RE.search(err):
        return CREDENTIAL_TOKEN_REJECTED_UPSTREAM
    if _CRED_403_RE.search(err):
        return CREDENTIAL_PERMISSION_DENIED
    return GIT_FETCH_NETWORK


_NETWORK_ERR_RE = re.compile(
    r"(could not resolve|connection (timed out|refused|reset by peer)|failed to connect|"
    r"http/2|rpc failed|the remote end hung up|early eof|operation timed out|"
    r"unable to access|network is unreachable|ssl connect|recv failure|"
    r"could not read from remote repository|"
    r"connection reset by peer|timed out)", re.IGNORECASE)

_AUTH_STATUS_RE = re.compile(r"returned error: (401|403|404)")

def _is_git_network_error(result) -> bool:
    if result is None:
        return True
    err = ((result.stderr or "") + "\n" + (result.stdout or ""))
    if _AUTH_STATUS_RE.search(err):
        return False
    return bool(_NETWORK_ERR_RE.search(err))


def _is_git_retryable_result(result, retry_non_network: bool = False) -> bool:
    if _is_git_network_error(result):
        return True
    if not retry_non_network:
        return False
    err = ((result.stderr or "") + "\n" + (result.stdout or ""))
    if _is_readonly_git_failure(err):
        return False
    return True


def _run_git_retry(args: list, token: str = "", timeout: int = 900,
                       retries: int = 3, base_delay: float = 1.0, scheme: str = "",
                       provider: str = "", username: str = "", repo_key: str = "",
                       ca_bundle: str = "", abort_on_timeout: bool = False,
                       retry_non_network: bool = False,
                       retry_on_timeout: bool = False,
                       timeout_budget: "float | None" = None,
                       timeout_factor: float = GIT_CLONE_TIMEOUT_RETRY_FACTOR):
    delay = base_delay
    last = None
    attempt_timeout = float(timeout)
    deadline = None
    if retry_on_timeout and timeout_budget is not None:
        deadline = time.monotonic() + max(0.0, float(timeout_budget))
    for attempt in range(retries):
        call_timeout = attempt_timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if last is not None and remaining < GIT_CLONE_MIN_ATTEMPT_BUDGET:
                log.warning(f"repogit git retry budget exhausted (attempt "
                            f"{attempt + 1}/{retries}): {args[:3]}")
                return last
            call_timeout = max(GIT_CLONE_MIN_ATTEMPT_BUDGET,
                               min(attempt_timeout, max(remaining, 0.0)))
        last = _run_git(args, token=token, timeout=call_timeout, scheme=scheme,
                            provider=provider, username=username, repo_key=repo_key,
                            ca_bundle=ca_bundle)
        if last is not None and last.returncode == 0:
            return last
        if _is_git_timeout_result(last):
            if retry_on_timeout:
                if attempt >= retries - 1:
                    return last
                remaining = (deadline - time.monotonic()
                             if deadline is not None else float("inf"))
                if remaining < GIT_CLONE_MIN_ATTEMPT_BUDGET:
                    log.warning(f"repogit git timed out (attempt {attempt + 1}/{retries}), "
                                f"retry budget exhausted: {args[:3]}")
                    return last
                _wait = min(delay, remaining)
                _next = min(attempt_timeout * timeout_factor, remaining)
                log.warning(f"repogit git timed out (attempt {attempt + 1}/{retries}), "
                            f"retrying in {_wait:.1f}s with timeout {_next:.0f}s: {args[:3]}")
                time.sleep(_wait)
                delay *= 2
                attempt_timeout *= timeout_factor
                continue
            if abort_on_timeout:
                log.warning(f"repogit git timed out (attempt {attempt + 1}/{retries}), "
                            f"no retry to fail before no_progress watchdog: {args[:3]}")
                return last
        if not _is_git_retryable_result(last, retry_non_network=retry_non_network):
            return last
        if attempt < retries - 1:
            remaining = (deadline - time.monotonic()
                         if deadline is not None else float("inf"))
            if remaining < GIT_CLONE_MIN_ATTEMPT_BUDGET:
                log.warning(f"repogit git retry budget exhausted (attempt "
                            f"{attempt + 1}/{retries}): {args[:3]}")
                return last
            _wait = min(delay, remaining)
            log.warning(
                f"repogit git failed (attempt {attempt + 1}/{retries}), retrying in {_wait:.1f}s: "
                f"{(last.stderr if last else 'git exec failed')[:200]}")
            time.sleep(_wait)
            delay *= 2
    return last


def _repo_base_event_log(event_seq, phase: str, repo_key: str, **fields) -> None:
    if not event_seq:
        return
    try:
        from src.domains.runtime.event_store import append_event_agent_logs
        data = {"phase": phase, "repo_key": repo_key}
        data.update({k: v for k, v in fields.items() if v is not None})
        append_event_agent_logs(int(event_seq), [{
            "type": "repo_base",
            "ts": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }])
    except Exception as e:
        log.debug(f"repogit repo_base event log failed seq={event_seq}: {e}")


def _cleanup_repo_base_dir(base: str, repo_key: str, reason: str = "") -> bool:
    if not base:
        return False
    try:
        from src.kernel.repo_key import workspace_repo_dir
        root = os.path.realpath(workspace_repo_dir(repo_key))
        real = os.path.realpath(base)
        if real == root or not real.startswith(root + os.sep):
            log.warning(f"repogit repo_base cleanup refused (outside workspace): "
                        f"repo={repo_key} base={real} root={root}")
            return False
        if os.path.isdir(real):
            shutil.rmtree(real, ignore_errors=True)
        elif os.path.exists(real):
            os.remove(real)
        ok = not os.path.exists(real)
        log.warning(f"repogit repo_base cleanup repo={repo_key} base={real} "
                    f"reason={reason or '-'} removed={ok}")
        return ok
    except Exception as e:
        log.warning(f"repogit repo_base cleanup failed repo={repo_key} base={base}: {e}")
        return False


def repo_base_integrity(repo_key: str) -> dict:
    out = {"repo_key": repo_key, "base": "", "exists": False,
           "healthy": None, "reason": ""}
    try:
        base = repo_base_dir(repo_key)
    except Exception as e:
        out["reason"] = f"repo_base_dir failed: {e}"
        return out
    out["base"] = base
    if not os.path.exists(base):
        out["reason"] = "missing"
        return out
    out["exists"] = True
    if not os.path.isdir(base):
        out["healthy"] = False
        out["reason"] = "not_a_directory"
        return out
    if not _is_git_dir(base):
        out["healthy"] = False
        out["reason"] = "not_a_git_dir"
        return out
    try:
        bare = _run_git(["-C", base, "rev-parse", "--is-bare-repository"], timeout=30)
        if bare is None or bare.returncode != 0:
            out["healthy"] = False
            out["reason"] = "rev_parse_failed"
            return out
        if (bare.stdout or "").strip().lower() != "true":
            out["healthy"] = False
            out["reason"] = "not_bare"
            return out
        remote = _run_git(["-C", base, "config", "--get", "remote.origin.url"], timeout=30)
        if remote is None or remote.returncode != 0 or not (remote.stdout or "").strip():
            out["healthy"] = False
            out["reason"] = "remote_missing"
            return out
    except Exception as e:
        out["healthy"] = False
        out["reason"] = f"probe_failed: {e}"
        return out
    out["healthy"] = True
    return out


OBJECT_FORMAT_SHA1 = "sha1"
OBJECT_FORMAT_SHA256 = "sha256"
_OID_LEN_TO_OBJECT_FORMAT = {40: OBJECT_FORMAT_SHA1, 64: OBJECT_FORMAT_SHA256}
MIN_SHA256_GIT_VERSION = (2, 29, 0)
GIT_OBJECT_FORMAT_UNSUPPORTED = "GIT_OBJECT_FORMAT_UNSUPPORTED"

_GIT_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")
_MISMATCH_SERVER_FORMAT_RE = re.compile(r"server (sha1|sha256)", re.IGNORECASE)


def parse_git_version(text: str) -> tuple:
    match = _GIT_VERSION_RE.search(str(text or ""))
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def git_version_tuple() -> tuple:
    r = _run_git(["--version"], timeout=30)
    if r is None or r.returncode != 0:
        return (0, 0, 0)
    return parse_git_version(r.stdout or "")


def object_format_supported(fmt: str = OBJECT_FORMAT_SHA256,
                            version: tuple | None = None) -> bool:
    normalized = str(fmt or "").strip().lower()
    if normalized in ("", OBJECT_FORMAT_SHA1):
        return True
    if normalized != OBJECT_FORMAT_SHA256:
        return False
    ver = version if version is not None else git_version_tuple()
    return tuple(ver) >= MIN_SHA256_GIT_VERSION


def oid_object_format(oid: str) -> str:
    return _OID_LEN_TO_OBJECT_FORMAT.get(len(str(oid or "").strip()), "")


def object_format_from_mismatch_stderr(stderr: str) -> str:
    match = _MISMATCH_SERVER_FORMAT_RE.search(str(stderr or ""))
    return match.group(1).lower() if match else ""


def repo_object_format(base: str) -> str:
    if not base or not os.path.isdir(base):
        return ""
    r = _run_git(["-C", base, "rev-parse", "--show-object-format"], timeout=30)
    if r is None or r.returncode != 0:
        return ""
    fmt = (r.stdout or "").strip().lower()
    return fmt if fmt in (OBJECT_FORMAT_SHA1, OBJECT_FORMAT_SHA256) else ""


def detect_remote_object_format(repo_key: str, token: str = "",
                                timeout: int = 30, scheme: str = "",
                                provider: str = "", username: str = "",
                                url: str = "") -> str:
    try:
        target = url or clone_url_for(repo_key)
    except Exception as e:
        log.warning(f"repogit object format: clone url derive failed {repo_key}: {e}")
        return ""
    if not target:
        return ""
    r = _run_git_retry(["ls-remote", "--heads", target], token=token,
                       timeout=timeout, scheme=scheme, provider=provider,
                       username=username, repo_key=repo_key, retries=1,
                       abort_on_timeout=True)
    if r is None or r.returncode != 0:
        return ""
    for line in (r.stdout or "").splitlines():
        oid = line.split("\t", 1)[0].split(" ", 1)[0].strip()
        fmt = oid_object_format(oid)
        if fmt:
            return fmt
    return ""


def heal_repo_base_for_requeue(repo_key: str) -> dict:
    info = repo_base_integrity(repo_key)
    if not info.get("exists"):
        return {"action": "absent", "info": info}
    if info.get("healthy"):
        return {"action": "kept", "info": info}
    with _repo_lock(info.get("base") or repo_base_dir(repo_key)):
        info2 = repo_base_integrity(repo_key)
        if not info2.get("exists"):
            return {"action": "absent", "info": info2}
        if info2.get("healthy"):
            return {"action": "kept", "info": info2}
        removed = _cleanup_repo_base_dir(info2.get("base") or "",
                                        repo_key, info2.get("reason") or "")
        return {"action": "cleaned" if removed else "cleanup_failed", "info": info2}


def ensure_repo_base(repo_key: str, token: str = "", issue_num=None,
                     agent_type: str = "", work_branch: str = "",
                     _resolution_out: list | None = None,
                     no_progress_task: dict | None = None,
                     event_seq=None) -> str | None:
    base = repo_base_dir(repo_key)
    url = clone_url_for(repo_key)
    _scheme = _clone_auth_scheme_for(repo_key)
    _tinfo = git_clone_timeout_info(no_progress_task or {"repo_key": repo_key})
    _timeout = _tinfo["effective"]
    _t0 = time.time()
    _deadline = time.monotonic() + float(_tinfo["budget"])

    def _remaining_budget() -> float:
        return max(0.0, _deadline - time.monotonic())

    _start_bytes = repo_base_scale(base).get("repo_bytes")
    _repo_base_event_log(event_seq, "start", repo_key,
                         base=base, timeout=_timeout, issue=str(issue_num or ""),
                         agent=agent_type or "", repo_bytes=_start_bytes,
                         timeout_configured=_tinfo["configured"],
                         timeout_effective=_tinfo["effective"])
    log.info(f"repo_base start repo_key={repo_key} issue={issue_num or '-'} "
             f"agent={agent_type or '-'} timeout={_timeout:.0f}s "
             f"timeout_configured={_tinfo['configured']:.0f}s "
             f"timeout_effective={_tinfo['effective']:.0f}s "
             f"repo_bytes={_start_bytes if _start_bytes is not None else '-'}")
    if _tinfo["clamped"]:
        log.warning(f"repo_base clone timeout clamped by watchdog repo_key={repo_key} "
                    f"configured={_tinfo['configured']:.0f}s "
                    f"effective={_tinfo['effective']:.0f}s")
    from src.kernel.repo_key import parse_repo_key as _parse_rk

    _provider = _parse_rk(repo_key)[0]
    try:
        from src.domains.runtime.vcs.clone_identity import (
            username_for_token as _user_for_token,
        )

        _clone_user, _clone_user_src = _user_for_token(_provider, token, repo_key)
        log.info(f"repo_base clone_username_source={_clone_user_src} "
                 f"repo_key={repo_key} provider={_provider}")
    except Exception as e:
        _clone_user = ""
        log.error(f"repo_base clone username unresolved repo_key={repo_key} "
                  f"provider={_provider}: {e}")
        _err_text = str(e)
        _code = getattr(e, "code", "") or CLONE_USERNAME_UNRESOLVED
        _record_worktree_failure(repo_key, WORKTREE_STAGE_BASE, _err_text,
                                 issue_num=issue_num, agent_type=agent_type,
                                 error_code=_code)
        _repo_base_event_log(event_seq, "fail", repo_key, op="username_resolve",
                             elapsed_sec=round(time.time() - _t0, 3), git_exit=None,
                             error_code=_code, stderr=_err_text[:300])
        return None

    _pre_integ = repo_base_integrity(repo_key)
    _pre_local_fmt = repo_object_format(base) if _pre_integ.get("exists") else ""
    _origin_url = ""
    if _pre_integ.get("healthy") and _pre_local_fmt:
        _ru = _run_git(["-C", base, "remote", "get-url", "origin"], timeout=30)
        if _ru is not None and _ru.returncode == 0:
            _origin_url = (_ru.stdout or "").strip()
    if _pre_integ.get("healthy") and _pre_local_fmt and _origin_url and _origin_url == url:
        _remote_object_format = _pre_local_fmt
    else:
        _remote_object_format = detect_remote_object_format(
            repo_key, token=token,
            timeout=max(GIT_CLONE_MIN_ATTEMPT_BUDGET,
                        min(_timeout, _remaining_budget())),
            scheme=_scheme, provider=_provider, username=_clone_user)
    log.info(f"repo_base object_format repo_key={repo_key} "
             f"remote={_remote_object_format or 'unknown'}")
    _fail_pending: list = []
    _flush_depth = 0

    def _emit_fail(op: str, r, stderr: str, code: str = ""):
        code = code or classify_repo_base_error(r)
        if code == CREDENTIAL_TOKEN_REJECTED_UPSTREAM:
            _reflow_credential_use(repo_key, 401)
        elif code == CREDENTIAL_PERMISSION_DENIED:
            _reflow_credential_use(repo_key, 403)
        elapsed = round(time.time() - _t0, 3)
        rc = getattr(r, "returncode", None) if r is not None else None
        if _clone_user and str(code).startswith("CREDENTIAL_"):
            stderr = ((stderr or "") + f"\n[repo_key={repo_key} provider={_provider} "
                      f"username_source={_clone_user_src or 'token_derived'}]")
        _scale = repo_base_scale(base)
        _extra = {"repo_bytes": _scale.get("repo_bytes"),
                  "timeout_configured": _tinfo["configured"],
                  "timeout_effective": _tinfo["effective"]}
        _attr = None
        if code == GIT_FETCH_TIMEOUT:
            _attr = classify_fetch_timeout(
                repo_bytes=_scale.get("repo_bytes"), elapsed_sec=elapsed,
                stderr=stderr, timeout_configured=_tinfo["configured"],
                timeout_effective=_tinfo["effective"])
            _extra.update({
                "timeout_attribution": _attr.get("attribution"),
                "fetch_bytes": _attr.get("fetch_bytes"),
                "hint": _attr.get("hint"),
            })
        log.warning(f"repo_base fail repo_key={repo_key} op={op} elapsed={elapsed}s "
                    f"git_exit={rc if rc is not None else '-'} error_code={code} "
                    f"repo_bytes={_scale.get('repo_bytes') if _scale.get('repo_bytes') is not None else '-'} "
                    f"timeout_configured={_tinfo['configured']:.0f}s "
                    f"timeout_effective={_tinfo['effective']:.0f}s "
                    f"provider={_provider} username_source={_clone_user_src or '-'} "
                    f"stderr={(stderr or '')[:400]}"
                    + (f" timeout_attribution={_attr.get('attribution')} "
                       f"hint={_attr.get('hint')}" if _attr else ""))
        _repo_base_event_log(event_seq, "fail", repo_key, op=op, elapsed_sec=elapsed,
                             git_exit=rc, error_code=code, **_extra,
                             stderr=(stderr or "")[:400])
        _record_worktree_failure(repo_key, WORKTREE_STAGE_BASE, stderr,
                                 issue_num=issue_num, agent_type=agent_type,
                                 error_code=code)

    def _fail(op: str, r, stderr: str, code: str = ""):
        nonlocal _flush_depth
        if _flush_depth == 0:
            _emit_fail(op, r, stderr, code)
            return
        _fail_pending.append((op, r, stderr, code))

    @contextlib.contextmanager
    def _repo_lock_with_flush():
        nonlocal _flush_depth
        _flush_depth += 1
        try:
            with _repo_lock(base):
                yield
        finally:
            _flush_depth -= 1
            pending, _fail_pending[:] = list(_fail_pending), []
            for _args in pending:
                try:
                    _emit_fail(*_args)
                except Exception as _e:
                    log.warning(f"repo_base fail settle raised: {_e}")

    def _init_bare_and_remote(fmt: str) -> bool:
        if not object_format_supported(fmt):
            _ver = ".".join(str(x) for x in git_version_tuple())
            _stderr = (f"git {_ver} does not support object-format={fmt} "
                       f"(requires git>=2.29)")
            log.warning(f"repogit init unsupported object format {repo_key}: {_stderr}")
            _fail("init", None, _stderr, code=GIT_OBJECT_FORMAT_UNSUPPORTED)
            return False
        os.makedirs(os.path.dirname(base), exist_ok=True)
        _init_args = ["init", "--bare"]
        if fmt != OBJECT_FORMAT_SHA1:
            _init_args.append(f"--object-format={fmt}")
        _init_args.append(base)
        r = _run_git_retry(_init_args, token=token, scheme=_scheme,
                           provider=_provider, username=_clone_user,
                           timeout=_timeout,
                           retries=DEFAULT_GIT_CLONE_TIMEOUT_RETRIES + 1,
                           retry_on_timeout=True,
                           timeout_budget=_remaining_budget())
        if r is None or r.returncode != 0:
            _stderr = (r.stderr if r is not None else "git exec failed") or ""
            log.warning(f"repogit init failed {repo_key}: {_stderr[:300]}")
            _fail("init", r, _stderr)
            return False
        r = _run_git_retry(["-C", base, "remote", "add", "origin", url], token=token, scheme=_scheme,
                           provider=_provider, username=_clone_user,
                           timeout=_timeout,
                           retries=DEFAULT_GIT_CLONE_TIMEOUT_RETRIES + 1,
                           retry_on_timeout=True,
                           timeout_budget=_remaining_budget())
        if r is None or r.returncode != 0:
            _stderr = (r.stderr if r is not None else "git exec failed") or ""
            log.warning(f"repogit remote add failed {repo_key}: {_stderr[:300]}")
            _fail("remote_add", r, _stderr)
            return False
        return True

    def _fetch_origin():
        return _run_git_retry(
            ["-C", base, "fetch", "--progress", "--prune", "origin",
             "+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*"],
            token=token, scheme=_scheme, provider=_provider, username=_clone_user,
            timeout=_timeout, retries=DEFAULT_GIT_CLONE_TIMEOUT_RETRIES + 1,
            retry_on_timeout=True, timeout_budget=_remaining_budget())

    def _cleanup_for_mismatch(reason: str) -> None:
        log.warning(f"repo_base {reason} repo_key={repo_key} base={base} "
                    f"-> cleanup and rebuild")
        _repo_base_event_log(event_seq, "cleanup", repo_key, reason=reason)
        _cleanup_repo_base_dir(base, repo_key, reason)

    try:
        _attempts = 0
        _healed_fmt = ""
        while True:
            _attempts += 1
            with _repo_lock_with_flush():
                if _is_git_dir(base) and not probe_path_writable(base)[0]:
                    log.warning(f"repogit: shared base is read-only, skip fetch and reuse "
                                f"as read-only object source repo={repo_key} base={base}")
                    return base
                _integ = repo_base_integrity(repo_key)
                if _integ.get("exists") and not _integ.get("healthy"):
                    log.warning(f"repo_base corrupt repo_key={repo_key} base={base} "
                                f"reason={_integ.get('reason') or '-'} -> cleanup and rebuild")
                    _repo_base_event_log(event_seq, "cleanup", repo_key,
                                         reason=_integ.get("reason") or "")
                    _cleanup_repo_base_dir(base, repo_key, _integ.get("reason") or "")
                _current_fmt = repo_object_format(base)
                if (_remote_object_format and _current_fmt
                        and _current_fmt != _remote_object_format):
                    _cleanup_for_mismatch(
                        f"object_format_mismatch local={_current_fmt} "
                        f"remote={_remote_object_format}")
                    _current_fmt = ""
                if not os.path.isdir(base):
                    _target_fmt = _remote_object_format or OBJECT_FORMAT_SHA1
                    if not _init_bare_and_remote(_target_fmt):
                        return None
                    _current_fmt = _target_fmt
            r = _fetch_origin()
            with _repo_lock_with_flush():
                _post = repo_base_integrity(repo_key)
                _post_fmt = repo_object_format(base) if os.path.isdir(base) else ""
                _fmt_mismatch = bool(_remote_object_format and _post_fmt
                                     and _post_fmt != _remote_object_format)
                _base_unstable = (not os.path.isdir(base)
                                  or (_post.get("exists") and not _post.get("healthy"))
                                  or _fmt_mismatch)
                if _base_unstable:
                    if _attempts >= _BASE_PREPARE_MAX_ATTEMPTS:
                        _stderr = (r.stderr if r is not None else "git exec failed") or ""
                        log.warning(f"repogit base unstable after fetch {repo_key}: "
                                    f"{_stderr[:300]}")
                        _fail("fetch", r, _stderr,
                              code=GIT_BASE_UNSTABLE
                              if (r is not None and r.returncode == 0) else "")
                        return None
                    continue
                if r is None or r.returncode != 0:
                    _stderr = (r.stderr if r is not None else "git exec failed") or ""
                    _inferred_fmt = ""
                    if "mismatched algorithms" in _stderr.lower():
                        _inferred_fmt = object_format_from_mismatch_stderr(_stderr)
                    if (_inferred_fmt and _inferred_fmt != _current_fmt
                            and object_format_supported(_inferred_fmt)
                            and _inferred_fmt != _healed_fmt):
                        _healed_fmt = _inferred_fmt
                        _cleanup_for_mismatch(
                            f"object_format_mismatch_fetch local={_current_fmt} "
                            f"remote={_inferred_fmt}")
                        if not _init_bare_and_remote(_inferred_fmt):
                            return None
                        _current_fmt = _inferred_fmt
                        _remote_object_format = _inferred_fmt
                        continue
                    log.warning(f"repogit fetch failed {repo_key}: {_stderr[:300]}")
                    _fail("fetch", r, _stderr)
                    return None
                _reflow_credential_success(repo_key)
                _seeded_branch = _seed_empty_repo_base(
                    base, work_branch or "", repo_key=repo_key, event_seq=event_seq)
                if _seeded_branch:
                    log.info(f"repo_base empty-repo seeded repo_key={repo_key} "
                             f"branch={_seeded_branch}")
                try:
                    _resolved, _req, _reason = _resolve_base_branch(
                        base, token, repo_key, env_work_branch=work_branch,
                        issue_id=str(issue_num or ""))
                except WorkspaceBaselineUnavailableError as _bu:
                    _mark_baseline_unavailable(repo_key, issue_num=issue_num,
                                               agent_type=agent_type, err=_bu)
                    return None
                if _resolution_out is not None:
                    _resolution_out.append((_resolved, _req, _reason))
                _head = ensure_bare_head(
                    base, _resolved, token=token,
                    repo_key=repo_key, stage="ensure_repo_base")
                if not _head.get("ok"):
                    log.warning(f"repogit bare HEAD unusable {repo_key}: {_head.get('detail', '')}")
                elapsed = round(time.time() - _t0, 3)
            _done_bytes = repo_base_scale(base).get("repo_bytes")
            log.info(f"repo_base done repo_key={repo_key} elapsed={elapsed}s git_exit=0 "
                     f"repo_bytes={_done_bytes if _done_bytes is not None else '-'}")
            _repo_base_event_log(event_seq, "done", repo_key, elapsed_sec=elapsed,
                                 git_exit=0, repo_bytes=_done_bytes)
            return base
    except Exception as e:
        elapsed = round(time.time() - _t0, 3)
        _exc_bytes = repo_base_scale(base).get("repo_bytes")
        _exc_code = GIT_DISK_FULL if capacity_errno_reason(str(e)) else GIT_FETCH_NETWORK
        log.warning(f"repogit ensure_repo_base failed {repo_key}: {e}")
        log.warning(f"repo_base fail repo_key={repo_key} op=exception elapsed={elapsed}s "
                    f"error_code={_exc_code} repo_bytes={_exc_bytes if _exc_bytes is not None else '-'} "
                    f"stderr={str(e)[:300]}")
        _repo_base_event_log(event_seq, "fail", repo_key, op="exception",
                             elapsed_sec=elapsed, error_code=_exc_code,
                             repo_bytes=_exc_bytes, stderr=str(e)[:300])
        _record_worktree_failure(repo_key, WORKTREE_STAGE_BASE, f"ensure_repo_base exception: {e}",
                                 issue_num=issue_num, agent_type=agent_type,
                                 error_code=_exc_code)
        return None

def ensure_repo_base_multi(linked_repos: list, token: str = "", env: dict = None) -> dict:
    result = {}
    for lr in (linked_repos or []):
        if not isinstance(lr, dict):
            continue
        rk = lr.get("repo_key") or ""
        if not rk:
            continue
        _repo_token = _linked_repo_token(rk, env)
        if not _repo_token:
            log.warning(f"ensure_repo_base_multi: no token for linked repo {rk}, skipping")
            result[rk] = None
            continue
        base = ensure_repo_base(rk, token=_repo_token)
        if not base:
            _existing = repo_base_dir(rk)
            base = _existing if _is_git_dir(_existing) else None
        result[rk] = base
    return result

def linked_repo_token_from_env(repo_key: str, env: dict = None) -> str:
    import json as _json
    _env = os.environ if env is None else (env or {})
    raw = _env.get("GRAPE_LINKED_REPO_TOKENS", "") or ""
    if not raw:
        return ""
    try:
        m = _json.loads(raw)
        return str(m.get(repo_key, "")) if isinstance(m, dict) else ""
    except Exception:
        return ""

def _linked_repo_token(repo_key: str, env: dict = None) -> str:
    tok = linked_repo_token_from_env(repo_key, env)
    if tok:
        return tok
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).bot_token
    except Exception as e:
        log.warning(f"linked repo token resolve failed for {repo_key}: {e}")
        return ""


def target_linked_repos_from_env(env: dict = None) -> list:
    raw = ((env or {}).get("GRAPE_LINKED_REPOS")
           or os.environ.get("GRAPE_LINKED_REPOS", ""))
    if not raw:
        return []
    try:
        import json
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError("GRAPE_LINKED_REPOS must be a JSON list")
        return [item for item in items
                if isinstance(item, dict) and item.get("target")
                and str(item.get("repo_key") or "").strip()]
    except Exception as e:
        log.warning(f"target linked repos env parse failed: {e}")
        return []


def target_repo_writable_block(target_repos: list, agent_type: str, issue_num,
                                env: dict = None, task_id: str = "",
                                pr_number: str = "", record: bool = True):
    if not is_git_agent(agent_type):
        return None, []
    worktrees = []
    for item in (target_repos or []):
        if not isinstance(item, dict) or not item.get("target"):
            continue
        rk = str((item or {}).get("repo_key") or "").strip()
        if not rk:
            return ({"_error": ("[target_repo_unresolved] 实现仓库声明无效：repo_key 为空；"
                                "任务已在前置阶段阻断。降级交付方式：在 Issue 评论提供内联补丁。"),
                     "_started": False, "target_repo_key": ""},
                    worktrees)
        branch = str((item or {}).get("branch") or "")
        token = _linked_repo_token(rk, env)
        reason = ""
        if not token:
            reason = ("credential_missing（任务未派发该仓库可用 git 凭据；"
                      "可在仓库设置 → 凭据 补绑仓库级 Token 或指定托管人后重跑）")
        else:
            try:
                wt = ensure_issue_worktree(
                    rk, agent_type, issue_num, token=token, work_branch=branch,
                    task_id=task_id, pr_number=pr_number)
                if wt:
                    status = ensure_worktree_git_writable(rk, wt, token=token)
                    if status.get("writable"):
                        worktrees.append({"repo_key": rk, "branch": branch,
                                          "worktree_dir": wt})
                        continue
                    reason = (f"git metadata not writable ({status.get('reason') or 'unknown'})")
                else:
                    reason = worktree_failure_error(
                        rk, issue_num=issue_num, agent_type=agent_type) or "worktree build failed"
            except WorkspaceBaselineError as exc:
                reason = f"workspace baseline guard: {exc}"
            except Exception as exc:
                reason = f"worktree build failed: {exc}"
        msg = (f"[target_repo_unavailable] {rk} 不可写或不可建树：{reason}；"
               "任务已在前置阶段阻断。降级交付方式：在 Issue 评论提供内联补丁。")
        if record:
            _record_worktree_failure(rk, WORKTREE_STAGE_TARGET_WRITABLE, reason,
                                     issue_num=issue_num, agent_type=agent_type)
        log.error(f"repogit workspace.target_repo_unavailable repo={rk} "
                  f"issue={issue_num} agent={agent_type} reason={reason}")
        _block = {"_error": msg, "_started": False, "target_repo_key": rk}
        if reason.startswith("credential_missing"):
            _block["remediation"] = {
                "kind": "bind_credential",
                "repo_key": rk,
                "message": "仓库缺推送凭据：请补绑仓库级 Token 或指定托管人",
            }
        return (_block, worktrees)
    return None, worktrees


def linked_worktrees_env_value(worktrees: list, target_worktrees: list = None) -> str:
    target_entries = [
        {"repo_key": w["repo_key"], "branch": w.get("branch") or "", "dir": w.get("worktree_dir") or ""}
        for w in (target_worktrees or [])]
    preflight_dirs = {w.get("worktree_dir") for w in (target_worktrees or [])}
    ordinary_entries = [
        {"repo_key": w["repo_key"], "branch": w.get("branch") or "", "dir": w.get("worktree_dir") or ""}
        for w in (worktrees or []) if w.get("worktree_dir") not in preflight_dirs]
    return json.dumps(target_entries + ordinary_entries, ensure_ascii=False)


def ensure_linked_repo_worktrees(linked_repos: list, agent_type: str, issue_num,
                                  token: str = "", env: dict = None,
                                  task_id: str = "", pr_number="") -> list:
    if not is_git_agent(agent_type):
        return []
    worktrees = []
    for lr in (linked_repos or []):
        if not isinstance(lr, dict):
            continue
        rk = lr.get("repo_key") or ""
        branch = lr.get("branch") or ""
        if not rk:
            continue
        _repo_token = _linked_repo_token(rk, env)
        if not _repo_token:
            log.warning(f"ensure_linked_repo_worktrees: no token for {rk}, skipping")
            continue
        try:
            _wt_kwargs = {"token": _repo_token, "work_branch": branch,
                          "task_id": task_id, "strict_delivery": False}
            if pr_number:
                _wt_kwargs["pr_number"] = pr_number
            wt = ensure_issue_worktree(rk, agent_type, issue_num, **_wt_kwargs)
        except WorkspaceBaselineError as _wb_err:
            log.error(f"workspace.baseline_blocked_linked repo={rk} issue={issue_num} "
                      f"agent={agent_type}: {_wb_err}")
            continue
        if wt:
            worktrees.append({"repo_key": rk, "branch": branch, "worktree_dir": wt})
        else:
            log.warning(f"repogit: linked repo worktree failed for {rk} issue={issue_num}")
    return worktrees

def _read_scene_work_branch(repo_key: str, issue_id: str = "",
                            scene_id: str = "") -> str:
    from src.api.session_store import get_scene_work_branch
    return get_scene_work_branch(repo_key, scene_id=scene_id, issue_id=issue_id)


_BRANCH_LIST_TTL = 90.0
_BRANCH_LIST_FAIL_TTL = 30.0
_BRANCH_MIRROR_TTL = 120.0
_BRANCH_MIRROR_FETCH_TIMEOUT = 30
_MAX_BRANCH_PAGES = 50
_branch_list_cache = {}
_branch_list_force_remote = set()
_branch_mirror_fresh_at = {}
_branch_list_lock = threading.Lock()


def _mark_mirror_fresh(repo_key: str) -> None:
    with _branch_list_lock:
        _branch_mirror_fresh_at[repo_key] = time.time()


def _mirror_is_stale(repo_key: str) -> bool:
    with _branch_list_lock:
        ts = _branch_mirror_fresh_at.get(repo_key)
    if ts is None:
        base = repo_base_dir(repo_key)
        try:
            ts = os.path.getmtime(base) if base and os.path.isdir(base) else 0.0
        except OSError:
            ts = 0.0
    return (time.time() - ts) > _BRANCH_MIRROR_TTL


def _refresh_local_mirror(repo_key: str, token: str = "",
                          timeout: int = _BRANCH_MIRROR_FETCH_TIMEOUT) -> bool:
    base = repo_base_dir(repo_key)
    if not base or not os.path.isdir(base):
        return False
    r = _run_git_retry(
        ["-C", base, "fetch", "--prune", "origin",
         "+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*"],
        token=token, timeout=timeout)
    if r is None or r.returncode != 0:
        log.warning(f"work_branch: refresh mirror failed repo={repo_key}: "
                    f"{(r.stderr if r else 'git exec failed')[:200]}")
        return False
    with _repo_lock(base):
        _sh = _run_git(["-C", base, "remote", "set-head", "origin", "--auto"],
                       token=token, timeout=60)
    if _sh is None or _sh.returncode != 0:
        log.warning(f"work_branch: refresh mirror set-head failed repo={repo_key}: "
                    f"{(_sh.stderr if _sh is not None else 'git exec failed')[:200]}")
        return False
    if not os.path.isdir(base):
        log.warning(f"work_branch: refresh mirror base vanished repo={repo_key}")
        return False
    _integ = repo_base_integrity(repo_key)
    if not _integ.get("healthy"):
        log.warning(f"work_branch: refresh mirror base unhealthy repo={repo_key}: "
                    f"{_integ.get('reason') or '-'}")
        return False
    _mark_mirror_fresh(repo_key)
    return True


def _branch_list_cache_get(repo_key: str = "", refresh: bool = False):
    now = time.time()
    with _branch_list_lock:
        if refresh:
            return None
        entry = _branch_list_cache.get(repo_key)
        if not entry:
            return None
        ttl = _BRANCH_LIST_TTL if entry[1] is not None else _BRANCH_LIST_FAIL_TTL
        if now - entry[0] < ttl:
            return entry[1], entry[2]
    return None


def _branch_list_cache_put(repo_key: str, branches, default_branch: str = "") -> None:
    with _branch_list_lock:
        _branch_list_cache[repo_key] = (time.time(), branches, default_branch or "")


def _consume_force_remote(repo_key: str) -> bool:
    with _branch_list_lock:
        if repo_key not in _branch_list_force_remote:
            return False
        _branch_list_force_remote.discard(repo_key)
        return True


def invalidate_branch_list_cache(repo_key: str = "", force_remote: bool = True) -> None:
    with _branch_list_lock:
        if repo_key:
            _branch_list_cache.pop(repo_key, None)
            if force_remote:
                _branch_list_force_remote.add(repo_key)
            else:
                _branch_list_force_remote.discard(repo_key)
        else:
            _branch_list_cache.clear()
            _branch_list_force_remote.clear()


def _local_repo_branch_names(repo_key: str):
    base = repo_base_dir(repo_key)
    if not base or not os.path.isdir(base):
        return None, ""
    r = _run_git(["-C", base, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"])
    if r is None or r.returncode != 0:
        return None, ""
    branches = set()
    for line in (r.stdout or "").splitlines():
        name = line.strip()
        if name.startswith("origin/"):
            name = name[len("origin/"):]
        if name and name != "HEAD":
            branches.add(name)
    default = ""
    rh = _run_git(["-C", base, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if rh is not None and rh.returncode == 0:
        default = (rh.stdout or "").strip()
        if default.startswith("origin/"):
            default = default[len("origin/"):]
    return (branches or None), default


def _branch_lookup_token(repo_key: str) -> str:
    try:
        from src.kernel.token_resolver import TokenResolver, create_provider_from_repo_key
        tok = TokenResolver(create_provider_from_repo_key(repo_key)).get_token(repo_key) or ""
    except Exception:
        tok = ""
    if tok:
        return tok
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).bot_token or ""
    except Exception:
        return ""


def fetch_repo_branch_records(repo_key: str, token: str = "",
                              max_pages: int = _MAX_BRANCH_PAGES):
    from src.kernel.repo_key import parse_repo_key
    provider, owner, name = parse_repo_key(repo_key)
    tok = token or _branch_lookup_token(repo_key)
    if not owner or not name or not tok:
        return None, False
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        client = VcsApiClient(provider, tok, owner, name)
        records, truncated = client.list_branches(
            max_pages=max_pages, per_page=100, with_truncation=True)
        return records, truncated
    except (OSError, RuntimeError, TimeoutError) as e:
        log.warning(f"work_branch: list branches failed repo={repo_key}: {e}")
        return None, False


def _fetch_remote_default_branch(repo_key: str, token: str = "") -> str:
    from src.kernel.repo_key import parse_repo_key
    provider, owner, name = parse_repo_key(repo_key)
    tok = token or _branch_lookup_token(repo_key)
    if not owner or not name or not tok:
        return ""
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        return VcsApiClient(provider, tok, owner, name).get_default_branch()
    except (OSError, RuntimeError, TimeoutError) as e:
        log.warning(f"work_branch: read default branch failed repo={repo_key}: {e}")
    return ""


def _fetch_remote_branch_names(repo_key: str, token: str = ""):
    records, truncated = fetch_repo_branch_records(repo_key, token=token)
    if records is None:
        return None, ""
    if truncated:
        log.warning(f"work_branch: branch list truncated at {_MAX_BRANCH_PAGES} pages "
                    f"for repo={repo_key}; treat as unverifiable")
        return None, ""
    branches = {r["name"] for r in records if r.get("name")}
    default = _fetch_remote_default_branch(repo_key, token=token)
    # Issue #7722：成功的空分支列表是「远端确实无引用」的确定事实，不是
    # 「不可核实」；返回空集合让空仓识别与默认分支判定走确定性口径。
    return branches, default


def list_repo_branches(repo_key: str, token: str = "", refresh: bool = False,
                       remote_only: bool = False):
    forced = remote_only or _consume_force_remote(repo_key)
    cached = _branch_list_cache_get(repo_key, refresh=refresh or forced)
    if cached is not None:
        return cached
    branches, default = (None, "")
    if not forced:
        branches, default = _local_repo_branch_names(repo_key)
        if branches is not None and _mirror_is_stale(repo_key):
            if _refresh_local_mirror(repo_key, token=token):
                branches, default = _local_repo_branch_names(repo_key)
    if branches is None:
        branches, default = _fetch_remote_branch_names(repo_key, token=token)
    elif not default:
        default = _fetch_remote_default_branch(repo_key, token=token)
    _branch_list_cache_put(repo_key, branches, default)
    return branches, default


def pick_default_branch(branches: set, default_branch: str = "") -> str:
    if default_branch and (not branches or default_branch in branches):
        return default_branch
    for cand in ("main", "master"):
        if branches and cand in branches:
            return cand
    return ""


def _classify_work_branch(repo_key: str, branch: str, token: str = "",
                          authoritative: bool = False):
    branches, default = list_repo_branches(repo_key, token=token,
                                           remote_only=authoritative)
    if branches is not None and branch not in branches and not authoritative:
        remote_branches, remote_default = list_repo_branches(
            repo_key, token=token, refresh=True, remote_only=True)
        if remote_branches is None:
            return None, default or remote_default, None
        branches, default = remote_branches, remote_default or default
    if branches is None:
        return None, default, None
    return (branch in branches), default, branches


def resolve_work_branch(repo_key: str, configured: str, token: str = "") -> tuple:
    cfg = (configured or "").strip()
    if not cfg:
        return "", ""
    if is_local_baseline_sentinel(cfg):
        try:
            branches, default = list_repo_branches(repo_key, token=token)
        except Exception as _be:
            branches, default = None, ""
            log.warning(f"work_branch: resolve default for local sentinel failed "
                        f"repo={repo_key}: {_be}")
        fallback = pick_default_branch(branches or set(), default)
        if fallback:
            note = (f"configured work_branch '{cfg}' is a local workspace sentinel "
                    f"(local-*), normalized to real baseline '{fallback}'")
            log.warning(f"workspace.baseline_sentinel stage=work_branch repo={repo_key} "
                        f"requested={cfg} normalized={fallback}")
            return fallback, note
        note = (f"configured work_branch '{cfg}' is a local workspace sentinel "
                f"(local-*); real baseline unresolved, cleared configured value")
        log.warning(f"workspace.baseline_sentinel stage=work_branch repo={repo_key} "
                    f"requested={cfg} normalized='' (default branch unresolved)")
        return "", note
    exists, default, branches = _classify_work_branch(repo_key, cfg, token=token)
    if exists is None:
        log.warning(f"work_branch: cannot verify '{cfg}' for repo={repo_key} "
                    f"(branch list unavailable); keep configured value")
        return cfg, ""
    if exists:
        return cfg, ""
    fallback = pick_default_branch(branches, default)
    if not fallback:
        note = (f"configured work_branch '{cfg}' does not exist in repo {repo_key}; "
                f"default branch unknown, keep configured value (unconfirmed)")
        log.warning(note)
        return cfg, note
    note = (f"configured work_branch '{cfg}' does not exist in repo {repo_key}; "
            f"fallback to default branch '{fallback}'")
    log.warning(note)
    return fallback, note


def _delivery_branch_matches(ref: str, issue_num) -> bool:
    try:
        n = int(str(issue_num or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return False
    if n <= 0:
        return False
    _ref = (ref or "").strip()
    if not _ref:
        return False
    _base = f"feat/issue-{n}"
    return _ref == _base or _ref.startswith(_base + "-")


def _probe_remote_delivery_pr_head(repo_key: str, issue_num, token: str = "") -> "bool | None":
    try:
        n = int(str(issue_num or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    if not repo_key:
        return None
    try:
        from src.domains.runtime.engine.delivery_verify import find_delivery_prs
        from src.domains.runtime.issue_closed_autoclose import _pr_source_branch
    except Exception as e:
        log.warning(f"issue6211: pr head probe imports failed repo={repo_key}: {e}")
        return None
    try:
        prs, error = find_delivery_prs(repo_key, n)
    except Exception as e:
        log.warning(f"issue6211: pr list for head probe failed repo={repo_key}: {e}")
        return None
    if error:
        log.warning(f"issue6211: pr list for head probe error repo={repo_key}: "
                    f"{str(error)[:200]}")
        return None
    for pr in prs or []:
        if _delivery_branch_matches(_pr_source_branch(pr), n):
            return True
    return False


def _probe_remote_branch(repo_key: str, branch: str, token: str = "",
                         issue_num="") -> "bool | None":
    if not repo_key or not branch:
        return None
    try:
        exists, _default, branches = _classify_work_branch(
            repo_key, branch, token=token, authoritative=True)
    except Exception as e:
        log.warning(f"issue5139: remote branch probe failed repo={repo_key} "
                    f"branch={branch}: {e}")
        return None
    if exists is None or branches is None:
        return exists
    if exists:
        return True
    if not issue_num:
        return False
    for _ref in branches:
        if _delivery_branch_matches(_ref, issue_num):
            log.info(f"issue6211: delivery branch matched by prefix repo={repo_key} "
                     f"issue={issue_num} ref={_ref} requested={branch}")
            return True
    _pr_probe = _probe_remote_delivery_pr_head(repo_key, issue_num, token)
    if _pr_probe is None:
        log.info(f"issue6211: related PR head unverifiable, defer to criterion-one "
                 f"repo={repo_key} issue={issue_num} requested={branch}")
        return None
    if _pr_probe:
        log.info(f"issue6211: delivery branch matched by related PR head repo={repo_key} "
                 f"issue={issue_num} requested={branch}")
        return True
    return False


def _inspector_delivery_probe(repo_key: str, agent_type: str, issue_num,
                              branch: str, delivery_branch: str = "",
                              token: str = ""):
    _delivery = ((delivery_branch or "").strip()
                 or qa_delivery_ref(issue_num)
                 or (branch or "").strip())
    if not (is_inspector_agent(agent_type) and _delivery):
        return _delivery, None, False
    _probe = _probe_remote_branch(repo_key, _delivery, token, issue_num=issue_num)
    if _probe is None:
        return _delivery, None, False
    return _delivery, bool(_probe), not _probe


def _probe_origin_refs(base: str, token: str = "") -> "bool | None":
    if not base or not os.path.isdir(base):
        return None
    r = _run_git(["-C", base, "for-each-ref", "--count=1", "--format=%(refname)",
                  "refs/remotes/origin"], token=token)
    if r is None or r.returncode != 0:
        return None
    return bool((r.stdout or "").strip())


def _has_any_origin_ref(base: str, token: str = "") -> bool:
    return bool(_probe_origin_refs(base, token=token))


_EMPTY_SEED_AUTHOR = "grape-bot"
_EMPTY_SEED_EMAIL = "bot@grape.local"
_EMPTY_SEED_BRANCH = "main"
_EMPTY_SEED_MESSAGE = "chore: initialize empty repository"
_EMPTY_SEED_DATE = "2000-01-01T00:00:00 +0000"


def _seed_git(base: str, args: list, env: dict):
    try:
        return subprocess.run(
            _git_command(["-C", base] + args),
            input="" if args and args[0] == "mktree" else None,
            capture_output=True, text=True, env=env,
            timeout=_BRANCH_MIRROR_FETCH_TIMEOUT)
    except Exception as e:
        log.warning(f"repogit empty-repo seed git call failed {args[:1]}: {e}")
        return None


def _make_empty_root_commit(base: str, env: dict):
    _tm = _seed_git(base, ["mktree"], env)
    _tree = ((_tm.stdout if _tm is not None else "") or "").strip()
    if _tm is None or _tm.returncode != 0 or not _tree:
        log.warning(f"repogit empty-repo seed: mktree failed: "
                    f"{(_tm.stderr if _tm is not None else 'git exec failed')[:200]}")
        return None
    _cm = _seed_git(base, ["commit-tree", _tree, "-m", _EMPTY_SEED_MESSAGE], env)
    _commit = ((_cm.stdout if _cm is not None else "") or "").strip()
    if _cm is None or _cm.returncode != 0 or not _commit:
        log.warning(f"repogit empty-repo seed: commit-tree failed: "
                    f"{(_cm.stderr if _cm is not None else 'git exec failed')[:200]}")
        return None
    return _commit


def _seed_empty_repo_base(base: str, branch: str = "", repo_key: str = "",
                          event_seq=None) -> "str | None":
    if not base or not os.path.isdir(base):
        return None
    if _probe_origin_refs(base, token="") is not False:
        return None
    br = (branch or "").strip()
    if not br or br.startswith("-") or is_local_baseline_sentinel(br):
        br = _EMPTY_SEED_BRANCH
    ref = f"refs/remotes/origin/{br}"
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": _EMPTY_SEED_AUTHOR,
        "GIT_AUTHOR_EMAIL": _EMPTY_SEED_EMAIL,
        "GIT_COMMITTER_NAME": _EMPTY_SEED_AUTHOR,
        "GIT_COMMITTER_EMAIL": _EMPTY_SEED_EMAIL,
        "GIT_AUTHOR_DATE": _EMPTY_SEED_DATE,
        "GIT_COMMITTER_DATE": _EMPTY_SEED_DATE,
        "GIT_TERMINAL_PROMPT": "0",
    })
    _commit = _make_empty_root_commit(base, env)
    if not _commit:
        _metric_bump("empty_repo_seed_failed")
        return None
    _ur = _seed_git(base, ["update-ref", ref, _commit, ""], env)
    if _ur is None or _ur.returncode != 0:
        _stderr = (_ur.stderr if _ur is not None else "git exec failed") or ""
        if "already exists" in _stderr:
            log.info(f"repogit empty-repo seed skipped ref={ref} {repo_key}: "
                     f"seeded by peer")
            return None
        log.warning(f"repogit empty-repo seed: update-ref failed {repo_key} "
                    f"ref={ref}: {_stderr[:200]}")
        _metric_bump("empty_repo_seed_failed")
        return None
    _sr = _seed_git(base, ["symbolic-ref", "refs/remotes/origin/HEAD", ref], env)
    if _sr is None or _sr.returncode != 0:
        log.warning(f"repogit empty-repo seed: symbolic-ref origin/HEAD failed {repo_key}: "
                    f"{(_sr.stderr if _sr is not None else 'git exec failed')[:200]}")
    _metric_bump("empty_repo_seeded")
    log.info(f"repogit empty-repo seeded root commit repo_key={repo_key} "
             f"branch={br} commit={_commit[:12]} (local mirror only; "
             f"remote branch will be created by the normal delivery push)")
    _repo_base_event_log(event_seq, "empty_repo_seed", repo_key,
                         branch=br, commit=_commit[:12])
    return br


def _origin_head_branch(base: str, token: str = "") -> str:
    if not base or not os.path.isdir(base):
        return ""
    r = _run_git(["-C", base, "symbolic-ref", "--quiet", "--short",
                  "refs/remotes/origin/HEAD"], token=token)
    if r is None or r.returncode != 0:
        return ""
    name = (r.stdout or "").strip()
    if name.startswith("origin/"):
        name = name[len("origin/"):]
    return name


def _repo_default_branch_candidates(base: str, repo_key: str = "",
                                    token: str = ""):
    candidates = []
    sources = {}

    def _add(name, source):
        name = (name or "").strip()
        if name and name not in candidates:
            candidates.append(name)
            sources[name] = source

    _add(_origin_head_branch(base, token), "origin/HEAD")
    if repo_key:
        try:
            _branches, _mirror_default = _local_repo_branch_names(repo_key)
        except Exception:
            _mirror_default = ""
        _add(_mirror_default, "mirror_default")
        try:
            _vcs_default = _fetch_remote_default_branch(repo_key, token=token)
        except Exception as e:
            log.warning(f"repogit: read repo default branch failed repo={repo_key}: {e}")
            _vcs_default = ""
        _add(_vcs_default, "vcs_default")
    return candidates, sources


def _available_origin_branch_names(base: str, repo_key: str = "",
                                   token: str = "", limit: int = 20):
    branches = None
    if repo_key:
        try:
            branches, _default = _local_repo_branch_names(repo_key)
        except Exception:
            branches = None
    if branches is None and base and os.path.isdir(base):
        r = _run_git(["-C", base, "for-each-ref", "--format=%(refname:short)",
                      "refs/remotes/origin"], token=token)
        if r is not None and r.returncode == 0:
            branches = set()
            for line in (r.stdout or "").splitlines():
                name = line.strip()
                if name.startswith("origin/"):
                    name = name[len("origin/"):]
                if name and name != "HEAD":
                    branches.add(name)
    if not branches:
        return ()
    return tuple(sorted(branches)[:max(limit, 0)])


def _default_base_branch(base: str, token: str = "", repo_key: str = "",
                         env_work_branch: str = "") -> str:
    _wb = env_work_branch
    if not _wb and repo_key:
        _wb = _read_scene_work_branch(repo_key)
    if is_local_baseline_sentinel(_wb):
        log.warning(f"workspace.baseline_sentinel stage=default_base repo={repo_key or '-'} "
                    f"requested={_wb} action=ignore_sentinel")
        _wb = ""
    candidates = ("main", "master")
    details = {}
    if _wb:
        r = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                      f"refs/remotes/origin/{_wb}"], token=token)
        details[_wb] = "ok" if (r is not None and r.returncode == 0) else (
            "missing" if r is not None else "probe_failed")
        if r is not None and r.returncode == 0:
            return _wb
        log.warning(f"repogit: scene work_branch '{_wb}' not found in remote, fallback to default")
    _repo_defaults, _sources = _repo_default_branch_candidates(
        base, repo_key, token=token)
    for cand in _repo_defaults:
        r = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                      f"refs/remotes/origin/{cand}"], token=token)
        details[cand] = "ok" if (r is not None and r.returncode == 0) else (
            "missing" if r is not None else "probe_failed")
        if r is not None and r.returncode == 0:
            log.info(f"repogit: baseline resolved by repo default branch "
                     f"base={base} branch={cand} source={_sources.get(cand, '-')}")
            return cand
        log.warning(f"repogit: repo default candidate '{cand}' "
                    f"(source={_sources.get(cand, '-')}) not in mirror "
                    f"status={details[cand]}")
    for cand in candidates:
        r = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                      f"refs/remotes/origin/{cand}"], token=token)
        details[cand] = "ok" if (r is not None and r.returncode == 0) else (
            "missing" if r is not None else "probe_failed")
        if r is not None and r.returncode == 0:
            return cand
    if not _has_any_origin_ref(base, token=token):
        log.warning(f"repogit: no verified default branch in {base} "
                    f"(origin/main, origin/master missing; repository has no origin refs), "
                    f"fallback unverified 'main'")
        return "main"
    _available = _available_origin_branch_names(base, repo_key, token=token)
    log.warning(f"repogit: no verified default branch in {base} "
                f"(repo defaults={_repo_defaults or '-'}, origin/main/master missing), "
                f"raise baseline_unavailable requested={_wb or '-'} "
                f"show_ref={details} available={_available}")
    _cand_list = tuple(dict.fromkeys(
        ([_wb] if _wb else []) + list(_repo_defaults) + list(candidates)))
    raise WorkspaceBaselineUnavailableError(
        base, requested=_wb, candidates=_cand_list, details=details,
        available_branches=_available)


_BASELINE_PUSH_PROBE_CACHE: dict = {}
def _baseline_probe_ttl_seconds() -> float:
    raw = os.environ.get("GRAPE_BASELINE_PUSH_PROBE_TTL", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 300.0
    if val <= 0:
        return 300.0
    return val


def clear_baseline_push_cache() -> None:
    _BASELINE_PUSH_PROBE_CACHE.clear()


def _baseline_probe_cache_get(cache_key):
    entry = _BASELINE_PUSH_PROBE_CACHE.get(cache_key)
    if not entry:
        return None
    ts, state = entry
    if (time.monotonic() - ts) > _baseline_probe_ttl_seconds():
        _BASELINE_PUSH_PROBE_CACHE.pop(cache_key, None)
        return None
    return state


def _baseline_probe_cache_put(cache_key, state) -> None:
    _BASELINE_PUSH_PROBE_CACHE[cache_key] = (time.monotonic(), state)


def resolve_delivery_baseline(repo_key: str, token: str = "",
                              requested_branch: str = "",
                              worktree_dir: str = "",
                              run_git=None) -> dict:
    _g = run_git or _run_git
    base = repo_base_dir(repo_key)
    if not _is_git_dir(base):
        if worktree_dir and (_is_git_dir(worktree_dir)
                             or os.path.isdir(os.path.join(worktree_dir, ".git"))):
            base = worktree_dir
        else:
            return {"ok": False, "baseline": "", "sha": "",
                    "reason": "baseline_base_unavailable"}
    try:
        baseline, _req, _reason = _resolve_base_branch(
            base, token, repo_key, env_work_branch=requested_branch)
    except WorkspaceBaselineUnavailableError:
        return {"ok": False, "baseline": "", "sha": "",
                "reason": "baseline_unavailable"}
    except Exception as e:
        log.warning(f"repogit: resolve delivery baseline failed repo={repo_key}: {e}")
        return {"ok": False, "baseline": "", "sha": "",
                "reason": "baseline_resolve_failed"}
    if not baseline:
        return {"ok": False, "baseline": "", "sha": "",
                "reason": "baseline_unresolved"}
    sha = ""
    for _dir in (worktree_dir, base):
        if not _dir or not os.path.isdir(_dir):
            continue
        for _ref in (f"refs/remotes/origin/{baseline}", f"origin/{baseline}",
                     f"refs/heads/{baseline}"):
            r = _g(["-C", _dir, "rev-parse", "--verify", "--quiet", _ref],
                   token=token, timeout=15, repo_key=repo_key)
            if r is not None and r.returncode == 0 and (r.stdout or "").strip():
                sha = (r.stdout or "").strip().splitlines()[0].strip()
                break
        if sha:
            break
    if not sha:
        return {"ok": False, "baseline": baseline, "sha": "",
                "reason": "baseline_sha_unavailable"}
    return {"ok": True, "baseline": baseline, "sha": sha, "reason": ""}


def _remote_url_has_any_refs(url: str, token: str = "", repo_key: str = "",
                             worktree_dir: str = "",
                             run_git=None) -> "bool | None":
    """远端是否已有任何引用：True/False；探测失败 None（Issue #7722）。

    以远端任意引用（HEAD/分支/标签）是否存在为退出空仓态的唯一判据：先探
    ``HEAD``（单条引用、大仓也只有一个响应条目），空响应再以 ``--heads`` /
    ``--tags`` 兜底确认确实无任何引用。任一步探测失败返回 None，调用方不得把
    「探测失败」误判为空仓。给定工作树时直接探测其 ``origin``（与 push 同源）。
    """
    _g = run_git or _run_git
    use_wt = bool(worktree_dir) and (
        _is_git_dir(worktree_dir)
        or os.path.isdir(os.path.join(worktree_dir, ".git")))
    if use_wt:
        prefix, remote = ["-C", worktree_dir], "origin"
    else:
        prefix, remote = [], url

    def _probe(args):
        try:
            return _g(prefix + args, token=token, timeout=_GIT_TIMEOUT_SECONDS, repo_key=repo_key)
        except Exception:  # noqa: BLE001 - probe failure is not empty
            return None

    # Issue #7722: interface log for each probe — redact token/credentials from URL.
    _log_target = worktree_dir or repo_key or "<remote>"

    r = _probe(["ls-remote", "--symref", remote, "HEAD"])
    if r is None or r.returncode != 0:
        log.info(f"ls-remote probe: target={_log_target} ref=HEAD "
                 f"result={'timeout/error' if r is None else f'rc={r.returncode}'}")
        return None
    if (r.stdout or "").strip():
        log.info(f"ls-remote probe: target={_log_target} ref=HEAD has_refs=True")
        return True
    for flag in ("--heads", "--tags"):
        r2 = _probe(["ls-remote", flag, remote])
        if r2 is None or r2.returncode != 0:
            log.info(f"ls-remote probe: target={_log_target} flag={flag} "
                     f"result={'timeout/error' if r2 is None else f'rc={r2.returncode}'}")
            return None
        if (r2.stdout or "").strip():
            log.info(f"ls-remote probe: target={_log_target} flag={flag} has_refs=True")
            return True
    log.info(f"ls-remote probe: target={_log_target} has_refs=False (empty repo)")
    return False


def repo_remote_is_empty(repo_key: str, token: str = "", worktree_dir: str = "",
                         run_git=None) -> "bool | None":
    """探测远端仓库是否为空仓（无任何引用）：True/False/None (Issue #7722)。"""
    try:
        url = clone_url_for(repo_key)
    except Exception:  # noqa: BLE001 - caller may still have a worktree origin
        url = ""
    if not url and not worktree_dir:
        return None
    return _remote_url_has_any_refs(
        url, token=token, repo_key=repo_key, worktree_dir=worktree_dir,
        run_git=run_git)


def resolve_branch_tip_sha(repo_key: str, branch: str, token: str = "") -> dict:
    """解析远端目标分支 tip sha（Issue #6609，复用于派发 base 快照）。

    `pr_number=0` 的建 PR 类派发卡片没有 PR 可作为 base 来源，只能按目标分支 tip
    解析。只读 ``git ls-remote``，返回 ``{sha, ref, source, error}``：
    - 分支名为空 → ``target_branch_unresolved``；
    - 平台卡缺失/URL 派生失败 → ``repo_not_found``；
    - 网络/鉴权/进程失败 → ``vcs_unreachable``；
    - 远端无任何引用（空仓）→ ``empty_repo``（Issue #7722：显式基线状态，不是
      ``target_branch_not_found``）；
    - 远端非空但无该分支 → ``target_branch_not_found``。
    失败不抛异常、不回落仓库默认分支，由调用方显式落错误码。
    """
    from src.kernel.sha_snapshot import (
        ERROR_EMPTY_REPO, ERROR_REPO_NOT_FOUND, ERROR_TARGET_BRANCH_NOT_FOUND,
        ERROR_TARGET_BRANCH_UNRESOLVED, ERROR_VCS_UNREACHABLE, SOURCE_BRANCH_TIP,
    )

    ref = str(branch or "").strip()
    out = {"sha": "", "ref": ref, "source": SOURCE_BRANCH_TIP, "error": ""}
    if not ref:
        out["error"] = ERROR_TARGET_BRANCH_UNRESOLVED
        return out
    try:
        url = clone_url_for(repo_key)
    except Exception as _e:
        log.warning(f"repogit: branch tip url derive failed repo={repo_key} "
                    f"branch={ref}: {_e}")
        out["error"] = ERROR_REPO_NOT_FOUND
        return out
    tok = token or _branch_lookup_token(repo_key)
    try:
        r = _run_git(["ls-remote", url, f"refs/heads/{ref}"], token=tok,
                     timeout=30, repo_key=repo_key)
    except Exception as _e:
        log.warning(f"repogit: branch tip ls-remote failed repo={repo_key} "
                    f"branch={ref}: {_e}")
        out["error"] = ERROR_VCS_UNREACHABLE
        return out
    if r is None or r.returncode != 0:
        log.warning(f"repogit: branch tip ls-remote failed repo={repo_key} "
                    f"branch={ref} rc={getattr(r, 'returncode', None)}")
        out["error"] = ERROR_VCS_UNREACHABLE
        return out
    target_ref = f"refs/heads/{ref}"
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == target_ref:
            sha = str(parts[0] or "").strip()
            if sha:
                out["sha"] = sha
                out["error"] = ""
                return out
    # 目标分支缺失：先区分「远端尚无任何引用（空仓库）」与「非空仓缺该分支」。
    try:
        _has_refs = _remote_url_has_any_refs(url, token=tok, repo_key=repo_key)
    except Exception as _e:  # noqa: BLE001 - 探测异常不误判空仓
        log.warning(f"repogit: empty-repo probe failed repo={repo_key} "
                    f"branch={ref}: {_e}")
        _has_refs = None
    if _has_refs is False:
        out["error"] = ERROR_EMPTY_REPO
        out["empty_repo"] = True
        return out
    out["error"] = ERROR_TARGET_BRANCH_NOT_FOUND
    return out


_OPEN_PR_BASE_SCAN_MAX_PAGES = 4


def resolve_issue_open_pr_base(repo_key: str, issue_number, token: str = "") -> dict:
    from src.kernel.sha_snapshot import SOURCE_OPEN_PR

    out = {"pr_number": 0, "base_sha": "", "base_ref": "",
           "source": SOURCE_OPEN_PR, "error": ""}
    try:
        num = int(str(issue_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        out["error"] = "invalid_issue_number"
        return out
    if num <= 0:
        out["error"] = "invalid_issue_number"
        return out
    tok = token or _branch_lookup_token(repo_key)
    if not tok:
        out["error"] = "no_repo_token"
        return out
    try:
        from src.domains.runtime.vcs.api_client import create_client
        client = create_client(repo_key, tok)
        prs = client.list_prs(state="open",
                              max_pages=_OPEN_PR_BASE_SCAN_MAX_PAGES)
    except Exception as e:
        log.warning(f"repogit: open PR scan failed repo={repo_key} "
                    f"issue=#{num}: {e}")
        out["error"] = f"pr_query_failed: {e}"
        return out
    if isinstance(prs, dict):
        out["error"] = f"pr_query_failed: {prs.get('error') or prs}"
        return out
    try:
        from src.domains.runtime.vcs.issue_ref_filter import extract_pr_issue_nums
    except Exception:
        out["error"] = "issue_ref_filter_unavailable"
        return out
    first_ref = ""
    first_num = 0
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        if num not in extract_pr_issue_nums(pr):
            continue
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        sha = str(base.get("sha") or pr.get("base_sha") or "").strip()
        ref = str(base.get("ref") or pr.get("target_branch")
                  or pr.get("base_branch") or "").strip()
        try:
            pr_num = int(pr.get("number") or pr.get("iid") or 0)
        except (TypeError, ValueError):
            pr_num = 0
        if sha:
            out.update(pr_number=pr_num, base_sha=sha, base_ref=ref, error="")
            return out
        if ref and not first_ref:
            first_ref, first_num = ref, pr_num
    if first_ref:
        out.update(pr_number=first_num, base_ref=first_ref,
                   error="open_pr_base_sha_missing")
        return out
    return out


def resolve_repo_default_branch(repo_key: str, token: str = "") -> str:
    try:
        return str(_fetch_remote_default_branch(
            repo_key, token=token or _branch_lookup_token(repo_key)) or "").strip()
    except Exception as e:
        log.warning(f"repogit: default branch lookup failed repo={repo_key}: {e}")
        return ""


def _remote_head_names(repo_key: str, token: str = "", run_git=None,
                       worktree_dir: str = ""):
    _g = run_git or _run_git
    try:
        if worktree_dir:
            r = _g(["-C", worktree_dir, "ls-remote", "--heads", "origin"],
                   token=token, timeout=30, repo_key=repo_key)
        else:
            r = _g(["ls-remote", "--heads", clone_url_for(repo_key)],
                   token=token, timeout=30, repo_key=repo_key)
    except Exception as e:
        log.warning(f"repogit: ls-remote heads failed repo={repo_key}: {e}")
        return None
    if r is None or r.returncode != 0:
        return None
    names = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
            names.append(parts[1][len("refs/heads/"):])
    return names


def _baseline_candidates(repo_key: str, requested_branch: str = "") -> set:
    cands = set()
    rb = (requested_branch or "").strip()
    if rb:
        cands.add(rb)
    try:
        base = repo_base_dir(repo_key)
        if base and os.path.isdir(base):
            _default = _origin_head_branch(base)
            if _default:
                cands.add(_default)
    except Exception:
        pass
    try:
        _branches, _mirror_default = _local_repo_branch_names(repo_key)
        if _mirror_default:
            cands.add(_mirror_default)
    except Exception:
        pass
    cands.update(("main", "master"))
    return cands


def _has_baseline_candidate(heads, repo_key: str, requested_branch: str = "") -> bool:
    if not heads:
        return False
    cands = _baseline_candidates(repo_key, requested_branch)
    return any(name in cands for name in heads)


def _delivery_baseline_plan(repo_key: str, token: str = "",
                            requested_branch: str = "",
                            worktree_dir: str = "", head_branch: str = "",
                            run_git=None) -> dict:
    _g = run_git or _run_git
    cache_key = (repo_key, head_branch)
    cached = _baseline_probe_cache_get(cache_key) if head_branch else None
    if cached:
        return {"needed": False, "ok": True, "probe": True,
                "baseline": "", "sha": "", "reason": f"cached_{cached}", "heads": []}
    heads = _remote_head_names(repo_key, token=token, run_git=_g,
                               worktree_dir=worktree_dir)
    if heads is None:
        return {"needed": False, "ok": True, "probe": False,
                "baseline": "", "sha": "", "reason": "baseline_probe_unavailable",
                "heads": []}
    if _has_baseline_candidate(heads, repo_key, requested_branch):
        if head_branch:
            _baseline_probe_cache_put(cache_key, "present")
        return {"needed": False, "ok": True, "probe": True,
                "baseline": "", "sha": "", "reason": "baseline_present",
                "heads": heads}
    info = resolve_delivery_baseline(
        repo_key, token=token, requested_branch=requested_branch,
        worktree_dir=worktree_dir, run_git=_g)
    info = dict(info)
    info.update({"needed": True, "probe": True, "heads": heads})
    return info


def ensure_delivery_baseline(repo_key: str, worktree_dir: str, head_branch: str = "",
                             token: str = "", requested_branch: str = "",
                             run_git=None, use_no_verify: bool = True) -> dict:
    _g = run_git or _run_git
    plan = _delivery_baseline_plan(
        repo_key, token=token, requested_branch=requested_branch,
        worktree_dir=worktree_dir, head_branch=head_branch, run_git=_g)
    if not plan.get("needed"):
        return {"ok": True, "needed": False, "baseline": "", "sha": "",
                "reason": plan.get("reason", "baseline_present")}
    if not plan.get("ok"):
        reason = plan.get("reason") or "baseline_unavailable"
        return {"ok": False, "needed": True,
                "baseline": plan.get("baseline", ""), "sha": "",
                "reason": reason,
                "message": f"{reason}: cannot resolve delivery baseline for {repo_key}"}
    baseline = plan.get("baseline") or ""
    baseline_sha = plan.get("sha") or ""
    baseline_refspec = f"{baseline_sha}:refs/heads/{baseline}"
    r = _push_refspecs(repo_key, worktree_dir, [baseline_refspec], token,
                       use_no_verify, False, run_git=_g)
    if r is None or r.returncode != 0:
        err = (r.stderr[:300] if r is not None and r.stderr else "git exec failed")
        recheck = _remote_head_names(repo_key, token=token, run_git=_g,
                                     worktree_dir=worktree_dir)
        if recheck is not None and baseline in recheck:
            if head_branch:
                _baseline_probe_cache_put((repo_key, head_branch), "present")
            return {"ok": True, "needed": True, "baseline": baseline,
                    "sha": baseline_sha, "reason": "baseline_present_after_recheck"}
        return {"ok": False, "needed": True, "baseline": baseline, "sha": "",
                "reason": "baseline_push_failed",
                "message": f"baseline_push_failed: push {baseline} failed: {err}"}
    if head_branch:
        _baseline_probe_cache_put((repo_key, head_branch), "pushed")
    return {"ok": True, "needed": True, "baseline": baseline,
            "sha": baseline_sha, "reason": "baseline_pushed"}


def _atomic_push_unsupported(stderr: str) -> bool:
    text = (stderr or "").lower()
    return "atomic" in text and any(
        k in text for k in ("not support", "unsupported", "does not support",
                            "unknown option", "not recognized"))


def _reflow_credential_use(repo_key: str, http_status) -> None:
    if not repo_key:
        return
    if str(http_status) in ("401", "403"):
        from src.kernel.vcs_token_metrics import record_auth_failure_safe
        record_auth_failure_safe("legacy_env", http_status)
    try:
        from src.domains.mgmt.public import record_repo_credential_failure_any
        record_repo_credential_failure_any(repo_key, http_status)
    except Exception as _e:
        log.warning(f"credential reflow failed repo={repo_key} status={http_status}: {_e}")


def _reflow_credential_success(repo_key: str) -> None:
    if not repo_key:
        return
    try:
        from src.domains.mgmt.public import record_repo_credential_success_any
        record_repo_credential_success_any(repo_key)
    except Exception as _e:
        log.warning(f"credential self-heal failed repo={repo_key}: {_e}")


def _push_refspecs(repo_key: str, worktree_dir: str, refspecs: list,
                   token: str, use_no_verify: bool, use_atomic: bool,
                   run_git=None):
    _g = run_git or _run_git
    args = ["-C", worktree_dir, "push"]
    if use_no_verify:
        args.append("--no-verify")
    if use_atomic:
        args.append("--atomic")
    args.append("origin")
    args.extend(refspecs)
    r = _g(args, token=token, timeout=120, repo_key=repo_key)
    if r is not None and getattr(r, "returncode", None) == 0:
        _reflow_credential_success(repo_key)
    elif r is not None:
        _err = ((getattr(r, "stderr", "") or "") + "\n" + (getattr(r, "stdout", "") or ""))
        if _CRED_401_RE.search(_err):
            _reflow_credential_use(repo_key, 401)
        elif _CRED_403_RE.search(_err):
            _reflow_credential_use(repo_key, 403)
    return r


def push_branch_with_baseline(repo_key: str, worktree_dir: str, head_branch: str,
                              token: str = "", requested_branch: str = "",
                              run_git=None, use_no_verify: bool = True,
                              use_atomic: bool = True) -> dict:
    _g = run_git or _run_git
    head_refspec = f"HEAD:refs/heads/{head_branch}"
    cache_key = (repo_key, head_branch)

    def _push_head_only(stage: str = "pushed", reason: str = "ok"):
        r = _push_refspecs(repo_key, worktree_dir, [head_refspec], token,
                           use_no_verify, False, run_git=_g)
        if r is None or r.returncode != 0:
            err = (r.stderr[:300] if r is not None and r.stderr else "git exec failed")
            return {"ok": False, "stage": "push", "reason": "push_failed",
                    "message": f"git push failed: {err}", "sha": "", "baseline": "",
                    "error_code": DELIVERY_FAILED}
        sha = _local_head_sha(worktree_dir, token=token, run_git=_g)
        return {"ok": True, "stage": stage, "reason": reason,
                "message": "", "sha": sha, "baseline": ""}

    plan = _delivery_baseline_plan(
        repo_key, token=token, requested_branch=requested_branch,
        worktree_dir=worktree_dir, head_branch=head_branch, run_git=_g)
    if not plan.get("needed"):
        return _push_head_only()
    if not plan.get("ok"):
        reason = plan.get("reason") or "baseline_unavailable"
        return {"ok": False, "stage": "baseline_resolve", "reason": reason,
                "message": f"{reason}: cannot resolve delivery baseline for {repo_key}",
                "sha": "", "baseline": plan.get("baseline", ""),
                "error_code": DELIVERY_FAILED}

    baseline = plan.get("baseline") or ""
    baseline_sha = plan.get("sha") or ""
    baseline_refspec = f"{baseline_sha}:refs/heads/{baseline}"

    r = _push_refspecs(repo_key, worktree_dir, [baseline_refspec, head_refspec],
                       token, use_no_verify, use_atomic, run_git=_g)
    if r is not None and r.returncode != 0 and use_atomic and _atomic_push_unsupported(
            r.stderr if r.stderr else ""):
        log.warning(f"repogit: atomic push unsupported repo={repo_key}, "
                    f"fallback to sequential baseline push")
        rb = _push_refspecs(repo_key, worktree_dir, [baseline_refspec], token,
                            use_no_verify, False, run_git=_g)
        if rb is None or rb.returncode != 0:
            err = (rb.stderr[:300] if rb is not None and rb.stderr else "git exec failed")
            return {"ok": False, "stage": "baseline_push",
                    "reason": "baseline_push_failed",
                    "message": f"baseline_push_failed: push {baseline} failed: {err}",
                    "sha": "", "baseline": baseline,
                    "error_code": DELIVERY_FAILED}
        r = _push_refspecs(repo_key, worktree_dir, [head_refspec], token,
                           use_no_verify, False, run_git=_g)
    if r is None or r.returncode != 0:
        err = (r.stderr[:300] if r is not None and r.stderr else "git exec failed")
        if baseline:
            recheck = _remote_head_names(repo_key, token=token, run_git=_g,
                                         worktree_dir=worktree_dir)
            if recheck is not None and baseline in recheck:
                rb = _push_refspecs(repo_key, worktree_dir, [head_refspec], token,
                                    use_no_verify, False, run_git=_g)
                if rb is not None and rb.returncode == 0:
                    _baseline_probe_cache_put(cache_key, "present")
                    sha = _local_head_sha(worktree_dir, token=token, run_git=_g)
                    return {"ok": True, "stage": "pushed", "reason": "ok",
                            "message": "", "sha": sha, "baseline": ""}
        return {"ok": False, "stage": "baseline_push",
                "reason": "baseline_push_failed",
                "message": f"baseline_push_failed: push {baseline} + {head_branch} "
                           f"failed: {err}", "sha": "", "baseline": baseline,
                "error_code": DELIVERY_FAILED}
    _baseline_probe_cache_put(cache_key, "pushed")
    sha = _local_head_sha(worktree_dir, token=token, run_git=_g)
    return {"ok": True, "stage": "pushed", "reason": "ok",
            "message": "", "sha": sha, "baseline": baseline}


def _local_head_sha(worktree_dir: str, token: str = "", run_git=None) -> str:
    _g = run_git or _run_git
    r = _g(["-C", worktree_dir, "rev-parse", "HEAD"], token=token, timeout=15)
    if r is not None and r.returncode == 0:
        return (r.stdout or "").strip().splitlines()[0].strip() if (r.stdout or "").strip() else ""
    return ""


def _askpass_script_text(repo_key: str = "") -> str:
    from src.kernel.repo_key import parse_repo_key
    _provider, _, _ = parse_repo_key(repo_key) if ":" in (repo_key or "") else ("gitcode", "", "")
    if repo_key.startswith("github:"):
        token_var = "${BOT_GITHUB_TOKEN:-${USER_GITHUB_TOKEN:-${BOT_TOKEN:-$BOT_GITCODE_TOKEN}}}"
    elif repo_key.startswith("gitcode:") or ":" not in (repo_key or ""):
        token_var = "${BOT_GITCODE_TOKEN:-${USER_GITCODE_TOKEN:-${BOT_TOKEN:-$BOT_GITHUB_TOKEN}}}"
    else:
        _bot = f"BOT_{_provider.upper()}_TOKEN"
        _user = f"USER_{_provider.upper()}_TOKEN"
        token_var = "${" + _bot + ":-${" + _user + ":-${BOT_TOKEN:-$BOT_GITCODE_TOKEN}}}"
    return f'#!/bin/sh\necho "{token_var}"\n'


def _write_askpass_script(directory: str, repo_key: str = "") -> str:
    script = os.path.join(directory, ".git-askpass.sh")
    try:
        with open(script, "w", encoding="utf-8") as f:
            f.write(_askpass_script_text(repo_key))
        try:
            os.chmod(script, 0o700)
        except Exception:
            pass
        if os.access(script, os.X_OK):
            return script
        wrapper = os.path.join(directory, ".git-askpass-wrapper.sh")
        with open(wrapper, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\nsh "{script}"\n')
        try:
            os.chmod(wrapper, 0o700)
        except Exception:
            pass
        if os.access(wrapper, os.X_OK):
            log.warning(f"_write_askpass_script: script not executable, "
                        f"using sh wrapper: {wrapper}")
            return wrapper
        log.warning(f"_write_askpass_script: neither script nor wrapper executable: "
                    f"{script}")
        return ""
    except Exception as e:
        log.warning(f"_write_askpass_script: write failed {directory}: {e}")
        return ""


def _write_askpass(issue_dir: str, repo_key: str = "") -> str:
    _exclude_in_git(issue_dir, ".git-askpass.sh", ".git-askpass-wrapper.sh")
    return _write_askpass_script(issue_dir, repo_key)


def askpass_path(issue_dir: str) -> str:
    wrapper = os.path.join(issue_dir, ".git-askpass-wrapper.sh")
    if os.path.isfile(wrapper):
        return wrapper
    return os.path.join(issue_dir, ".git-askpass.sh")


def _configured_core_askpass(issue_dir: str) -> str:
    _cfg = _run_git(["-C", issue_dir, "config", "--get", "core.askpass"], timeout=_GIT_CONFIG_TIMEOUT)
    if _cfg is None or _cfg.returncode != 0:
        return ""
    return (_cfg.stdout or "").strip()


def workspace_credential_channel(issue_dir: str, askpass_script=None) -> dict:
    out = {"ok": False, "askpass": "", "gitdir": "", "reason": "", "detail": ""}
    if not issue_dir or not os.path.isdir(issue_dir):
        out.update(reason="issue_dir_missing",
                   detail=f"worktree 目录不存在: {issue_dir or '<empty>'}")
        return out
    _gitdir = resolve_gitdir(issue_dir)
    out["gitdir"] = _gitdir
    if not _gitdir:
        out.update(reason="gitdir_missing",
                   detail=f"gitdir 无法解析: {issue_dir}")
        return out
    if not os.path.isdir(_gitdir):
        out.update(reason="gitdir_unreadable",
                   detail=f"gitdir 不存在: {_gitdir}")
        return out
    _session = os.path.join(issue_dir, _SESSION_GITDIR_NAME)
    if os.path.isdir(_session) and not os.access(_session, os.R_OK | os.X_OK):
        out.update(reason="gitdir_unreadable",
                   detail=f"会话 gitdir 不可读: {_session}")
        return out
    if askpass_script is not None and not askpass_script:
        out.update(reason="askpass_unset",
                   detail="core.askpass 写入/回读失败（_configure_worktree_askpass 返回空）")
        return out
    _configured = _configured_core_askpass(issue_dir)
    _expected = askpass_script or _configured
    out["askpass"] = _expected
    if not _expected:
        out.update(reason="askpass_unset",
                   detail=f"core.askpass 未配置，push 无凭据通道: {issue_dir}")
        return out
    if askpass_script and _configured != askpass_script:
        out.update(reason="askpass_mismatch",
                   detail=(f"core.askpass 回读不一致: expected={askpass_script} "
                           f"got={_configured or '-'}"))
        return out
    if not os.path.isfile(_expected):
        out.update(reason="askpass_missing",
                   detail=f"askpass 脚本缺失: {_expected}")
        return out
    if not os.access(_expected, os.X_OK):
        out.update(reason="askpass_not_executable",
                   detail=f"askpass 脚本不可执行: {_expected}")
        return out
    out["ok"] = True
    out["reason"] = ""
    out["detail"] = ""
    return out


def credential_channel_failure(issue_dir: str, askpass_script=None) -> str:
    chk = workspace_credential_channel(issue_dir, askpass_script=askpass_script)
    if chk.get("ok"):
        return ""
    return (f"error_code={CREDENTIAL_UNAVAILABLE} "
            f"reason={chk.get('reason') or 'credential_unavailable'}: "
            f"{chk.get('detail') or ''}").strip()


def _configure_worktree_askpass(issue_dir: str, repo_key: str = "") -> str:
    if not issue_dir or not os.path.exists(os.path.join(issue_dir, ".git")):
        log.warning(f"issue6549: not a git worktree, skip core.askpass "
                    f"{repo_key}:{issue_dir}")
        return ""
    _common = _run_git(["-C", issue_dir, "rev-parse", "--git-common-dir"], timeout=15)
    common_dir = ((_common.stdout or "").strip()
                  if _common is not None and _common.returncode == 0 else "")
    if not common_dir:
        log.warning(f"issue6549: git common dir unresolved, skip core.askpass "
                    f"{repo_key}:{issue_dir}")
        return ""
    if not os.path.isabs(common_dir):
        common_dir = os.path.normpath(os.path.join(issue_dir, common_dir))
    script = _write_askpass_script(common_dir, repo_key)
    if not script:
        log.warning(f"issue6549: shared askpass not executable {repo_key}:{common_dir}")
        return ""
    _set = _run_git(["-C", issue_dir, "config", "core.askpass", script], timeout=15)
    if _set is None or _set.returncode != 0:
        _err = ((_set.stderr if _set is not None else "git exec failed") or "")[:200]
        log.warning(f"issue6549: core.askpass write failed {repo_key}:{issue_dir}: {_err}")
        return ""
    _chk = _run_git(["-C", issue_dir, "config", "--get", "core.askpass"], timeout=15)
    _val = ((_chk.stdout or "").strip()
            if _chk is not None and _chk.returncode == 0 else "")
    if _val != script:
        log.warning(f"issue6549: core.askpass readback mismatch "
                    f"{repo_key}:{issue_dir} expected={script} got={_val or '-'}")
        return ""
    return script

def _install_branch_guard_hook(issue_dir: str, repo_key: str, branch: str) -> None:
    try:
        from src.domains.runtime.engine.branch_guard import install_pre_push_hook
        if not install_pre_push_hook(issue_dir, repo_key):
            log.debug(
                f"repogit branch guard hook install returned False "
                f"{repo_key}:{branch}")
    except Exception as e:
        log.warning(f"repogit branch guard hook install error {repo_key}:{branch}: {e}")

_SESSION_GITDIR_NAME = ".git-session"
_GIT_WRITE_PROBE_TIMEOUT = 60
_DELIVERY_CLONE_SUFFIX = "-delivery-clone"
DELIVERY_CLONE_ENV = "GRAPE_GIT_DELIVERY_CLONE"
DELIVERY_CLONE_REASON_ENV = "GRAPE_GIT_DELIVERY_CLONE_REASON"


def _is_git_dir(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    return (os.path.isfile(os.path.join(path, "HEAD"))
            and os.path.isdir(os.path.join(path, "objects")))


def resolve_gitdir(wt_dir: str) -> str:
    if not wt_dir:
        return ""
    dot = os.path.join(wt_dir, ".git")
    if os.path.isdir(dot):
        return os.path.abspath(dot)
    if not os.path.isfile(dot):
        return ""
    try:
        with open(dot, "r", encoding="utf-8") as f:
            first = (f.readline() or "").strip()
    except OSError:
        return ""
    if not first.lower().startswith("gitdir:"):
        return ""
    target = first.split(":", 1)[1].strip()
    if not target:
        return ""
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(wt_dir, target))
    return target


_SESSION_GITDIR_PREF_ENV = "GRAPE_PRESET_GITDIR_SESSION"


def _session_gitdir_preference_enabled() -> bool:
    return (os.environ.get(_SESSION_GITDIR_PREF_ENV, "1") or "1").strip() != "0"


def gitdir_in_shared_base(repo_key: str, gitdir: str, common_dir: str = "") -> bool:
    if not repo_key or not gitdir:
        return False
    base = repo_base_dir(repo_key)
    if not base:
        return False
    real_base = os.path.realpath(base)
    real_gitdir = os.path.realpath(gitdir)
    if real_gitdir == real_base or not real_gitdir.startswith(real_base + os.sep):
        return False
    common = common_dir or git_common_dir(gitdir)
    return bool(common) and os.path.realpath(common) == real_base


def git_common_dir(gitdir: str) -> str:
    if not gitdir:
        return ""
    pointer = os.path.join(gitdir, "commondir")
    if os.path.isfile(pointer):
        try:
            with open(pointer, "r", encoding="utf-8") as f:
                rel = (f.readline() or "").strip()
        except OSError:
            return ""
        if rel:
            if not os.path.isabs(rel):
                rel = os.path.normpath(os.path.join(gitdir, rel))
            return rel
    return gitdir


def _git_path(wt_dir: str, name: str, token: str = "") -> str:
    if not wt_dir:
        return ""
    r = _run_git(["-C", wt_dir, "rev-parse", "--git-path", name],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return ""
    path = (r.stdout or "").strip()
    if not path:
        return ""
    if not os.path.isabs(path):
        path = os.path.normpath(os.path.join(wt_dir, path))
    return os.path.abspath(path)


def resolve_git_context(wt_dir: str, token: str = "") -> dict:
    out = {"work_tree": os.path.abspath(wt_dir) if wt_dir else "",
           "gitdir": "", "common_dir": "", "mode": "missing",
           "stash_ref": "", "stash_log": "", "stash_shared": False,
           "stash_writable": False, "stash_reason": "",
           "other_worktrees": []}
    gitdir = resolve_gitdir(wt_dir)
    if not gitdir:
        return out
    out["gitdir"] = gitdir
    common = git_common_dir(gitdir)
    out["common_dir"] = common
    real_gd = os.path.realpath(gitdir)
    real_common = os.path.realpath(common)
    real_wt = os.path.realpath(out["work_tree"])
    if real_gd == real_wt or real_gd.startswith(real_wt + os.sep):
        out["mode"] = "session"
    elif real_common != real_gd:
        out["mode"] = "linked"
    else:
        out["mode"] = "native"
    stash_ref = _git_path(wt_dir, "refs/stash", token=token)
    out["stash_ref"] = stash_ref
    out["stash_log"] = _git_path(wt_dir, "logs/refs/stash", token=token)
    if stash_ref:
        real_stash = os.path.realpath(stash_ref)
        out["stash_shared"] = bool(
            real_common != real_gd and real_stash.startswith(real_common + os.sep))
        ok, why = probe_path_writable(os.path.dirname(stash_ref) or gitdir)
        out["stash_writable"] = ok
        out["stash_reason"] = "" if ok else f"stash ref dir not writable: {why}"
    else:
        out["stash_reason"] = "cannot resolve refs/stash path"
    try:
        paths = _registered_worktree_paths(wt_dir, token=token)
    except Exception:
        paths = set()
    excluded = {real_common, real_wt}
    if os.path.basename(real_common.rstrip(os.sep)) == ".git":
        excluded.add(os.path.realpath(os.path.dirname(real_common)))
    others = [p for p in paths if os.path.realpath(p) not in excluded]
    out["other_worktrees"] = sorted(others)
    return out


def _stash_context_stale_reason(ctx: dict) -> str:
    ctx = ctx or {}
    if not ctx.get("stash_writable"):
        return ctx.get("stash_reason") or "stash ref is not writable"
    return ""


_READONLY_ERRNOS = (errno.EROFS, errno.EACCES, errno.EPERM)


def _write_probe(probe: str, *, classify_errno: bool = False,
                 readonly_only: bool = False,
                 unlink_failure_fatal: bool = False) -> tuple:
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            os.unlink(probe)
        except OSError as e:
            log.warning(f"repogit write probe: failed to remove residual probe {probe}: {e}")
            if unlink_failure_fatal:
                if classify_errno:
                    code = errno.errorcode.get(e.errno, str(e.errno))
                    return False, f"{code}: {e.strerror or e}"
                return False, (e.strerror or str(e))
        return True, ""
    except OSError as e:
        if readonly_only and e.errno not in _READONLY_ERRNOS:
            return False, ""
        if classify_errno:
            code = errno.errorcode.get(e.errno, str(e.errno))
            return False, f"{code}: {e.strerror or e}"
        return False, (e.strerror or str(e))


def probe_path_writable(path: str) -> tuple:
    if not path or not os.path.isdir(path):
        return False, f"not a directory: {path or '-'}"
    probe = os.path.join(path, f".grape-write-probe-{os.getpid()}-{threading.get_ident()}")
    return _write_probe(probe, unlink_failure_fatal=True)


def _probe_git_write_errno(probe: str) -> tuple:
    return _write_probe(probe, classify_errno=True)


def _errno_surface_name(e: OSError) -> str:
    return errno.errorcode.get(getattr(e, "errno", None) or 0, "")


def _probe_existing_file_write(path: str, label: str) -> tuple:
    if not os.path.exists(path):
        return True, "", ""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    except OSError as e:
        return False, f"{label} not writable: {e.strerror or e}", _errno_surface_name(e)
    os.close(fd)
    return True, "", ""


def _aggregate_probe_surfaces(surfaces: list) -> str:
    if len(surfaces) <= 1:
        return surfaces[0][1]
    names = []
    for s in surfaces:
        if s[0] not in names:
            names.append(s[0])
    enames = sorted({s[2] for s in surfaces if s[2]})
    head = f"surfaces={','.join(names)}"
    if len(enames) == 1:
        head += f" errno={enames[0]}"
    return f"{head} ({surfaces[0][1]})"


def _git_write_surfaces(gitdir: str) -> tuple:
    return (
        (os.path.join(gitdir, "FETCH_HEAD"), "FETCH_HEAD", "FETCH_HEAD"),
        (os.path.join(gitdir, "config.lock"), "config.lock", "config lock"),
    )


def probe_git_write(gitdir: str) -> tuple:
    if not gitdir or not os.path.isdir(gitdir):
        return False, f"git dir missing: {gitdir or '-'}"
    surfaces = []
    lock = os.path.join(gitdir, "index.lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            os.unlink(lock)
        except OSError as e:
            log.warning(f"repogit write probe: failed to remove residual index.lock at {lock}: {e}")
    except FileExistsError:
        ok, why = probe_path_writable(gitdir)
        if not ok:
            surfaces.append(("index.lock",
                             f"index.lock not writable (lock held; parent dir): {why}", ""))
    except OSError as e:
        code = errno.errorcode.get(e.errno, str(e.errno))
        surfaces.append(("index.lock", f"index.lock not writable: {code}: {e.strerror or e}", code))
    refs = os.path.join(gitdir, "refs", "heads")
    if not os.path.isdir(refs):
        refs = os.path.join(gitdir, "refs")
    if os.path.isdir(refs):
        ok, why = _probe_git_write_errno(
            os.path.join(refs, f".grape-refs-probe-{os.getpid()}-{threading.get_ident()}"))
        if not ok:
            _ename = why.split(":", 1)[0].strip() if ":" in why else ""
            surfaces.append(("refs", f"refs not writable: {why}", _ename))
    ok, why = _probe_git_write_errno(
        os.path.join(gitdir, f".grape-fetch-probe-{os.getpid()}-{threading.get_ident()}"))
    if not ok:
        _ename = why.split(":", 1)[0].strip() if ":" in why else ""
        surfaces.append(("FETCH_HEAD", f"FETCH_HEAD not writable: {why}", _ename))
    for path, name, label in _git_write_surfaces(gitdir):
        ok, why, ename = _probe_existing_file_write(path, label)
        if not ok:
            surfaces.append((name, why, ename))
    if surfaces:
        return False, _aggregate_probe_surfaces(surfaces)
    return True, ""


def probe_common_write(common_dir: str) -> tuple:
    if not common_dir or not os.path.isdir(common_dir):
        return False, f"common git dir missing: {common_dir or '-'}"
    ok, why = probe_path_writable(common_dir)
    if not ok:
        return False, f"config lock not writable (common dir): {why}"
    checks = (
        ("objects", os.path.join(common_dir, "objects")),
        ("refs", os.path.join(common_dir, "refs")),
    )
    for name, path in checks:
        ok, why = probe_path_writable(path)
        if not ok:
            return False, f"{name} not writable: {why}"
    return True, ""


def _is_readonly_git_failure(stderr: str) -> bool:
    text = (stderr or "").lower()
    if not text:
        return False
    markers = (
        "read-only file system",
        "operation not permitted",
        "permission denied",
    )
    return any(marker in text for marker in markers)


def _probe_dir_ro_errno_reason(probe_dir: str) -> str:
    if not probe_dir or not os.path.isdir(probe_dir):
        return ""
    probe = os.path.join(probe_dir, f".grape-ro-probe-{os.getpid()}-{threading.get_ident()}")
    _ok, reason = _write_probe(probe, classify_errno=True, readonly_only=True)
    return reason


def readonly_errno_reason(target_dir: str, base_dir: str = "") -> str:
    try:
        _probe_target = target_dir if os.path.isdir(target_dir) else (
            os.path.dirname(target_dir) or target_dir)
    except OSError:
        _probe_target = os.path.dirname(target_dir) or target_dir
    _reason = _probe_dir_ro_errno_reason(_probe_target)
    if _reason:
        return f"target: {_reason}"
    if base_dir:
        _reason = _probe_dir_ro_errno_reason(
            base_dir if os.path.isdir(base_dir) else (os.path.dirname(base_dir) or base_dir))
        if _reason:
            return f"base: {_reason}"
    return ""


def _is_already_exists_collision(stderr: str) -> bool:
    text = (stderr or "").lower()
    return ("already exists" in text) or ("missing but locked worktree" in text)


def _is_checkout_would_overwrite(stderr: str) -> bool:
    text = (stderr or "").lower()
    return "would be overwritten by checkout" in text


def _is_missing_registered_worktree(stderr: str) -> bool:
    return "missing but already registered worktree" in (stderr or "").lower()


def _session_git_config_args(repo_key: str, session: str, worktree: str) -> list:
    return [
        ["-C", session, "config", "core.bare", "false"],
        ["-C", session, "config", "core.worktree", worktree],
        ["-C", session, "config", "remote.origin.url", clone_url_for(repo_key)],
        ["-C", session, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"],
    ]


def _prepare_session_gitdir(repo_key: str, session: str, worktree: str,
                            token: str = "", hooks_dir: str = "") -> str:
    for args in _session_git_config_args(repo_key, session, worktree):
        r = _run_git(args, token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is None or r.returncode != 0:
            return f"configure session git dir failed: {args[-2:]}"
    if hooks_dir and os.path.isdir(hooks_dir):
        r = _run_git(["-C", session, "config", "core.hooksPath", hooks_dir],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is None or r.returncode != 0:
            return "configure session hooks path failed"
    for key in ("user.name", "user.email", "user.signingkey"):
        r = _run_git(["-C", worktree, "config", "--get", key],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        value = (r.stdout or "").strip() if r is not None and r.returncode == 0 else ""
        if not value:
            continue
        r = _run_git(["-C", session, "config", key, value],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is None or r.returncode != 0:
            return f"copy session git config {key} failed"
    try:
        info = os.path.join(session, "info")
        from src.domains.runtime.engine.worktree_guard import (
            WORKSPACE_EXCLUDE_PATTERNS,
            append_exclude_patterns,
        )
        append_exclude_patterns(os.path.join(info, "exclude"),
                                WORKSPACE_EXCLUDE_PATTERNS)
    except OSError as e:
        return f"prepare session git dir failed: {e}"
    return ""


def _write_session_alternates(session: str, source_common: str) -> str:
    if not session or not source_common:
        return "session alternates: empty source"
    target = os.path.join(source_common, "objects")
    if not os.path.isdir(target):
        return f"session alternates: source objects missing: {target}"
    alt_path = os.path.join(session, "objects", "info", "alternates")
    try:
        os.makedirs(os.path.dirname(alt_path), exist_ok=True)
        tmp = alt_path + ".grape-tmp"
        # 行尾必须只有 LF：Windows 文本模式会把换行写成 CRLF，而 git 解析
        # alternates 时只按 LF 断行、不裁尾随的 CR，路径多带一个 CR 会让整个
        # 对象库被判为不存在（对象查询全失败）。
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(target + "\n")
        os.replace(tmp, alt_path)
    except OSError as e:
        return f"write session alternates failed: {e}"
    return ""


def _copy_base_tracking_refs(session: str, source_common: str,
                             token: str = "") -> None:
    r = _run_git(["-C", source_common, "for-each-ref",
                  "--format=%(objectname) %(refname) %(symref)",
                  "refs/remotes", "refs/tags", "refs/grape-preserved"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        log.warning(f"repogit relocate: list base tracking refs failed "
                    f"{source_common}: "
                    f"{((r.stderr if r is not None else 'git exec failed') or '')[:200]}")
        return
    # 逐条 update-ref 会在单个会话上拉起上千个 git 进程（Windows 下密集进程创建
    # 偶发 DLL 初始化失败，弹硬错误框并卡住），改为 `--stdin` 批量写入。命令用
    # `-z` 的 NUL 分隔形式，因为文本模式的 stdin 会把换行写成 CRLF、git 不认。
    updates = []
    symrefs = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        sha, ref = parts[0], parts[1]
        if not ref.startswith(("refs/remotes/", "refs/tags/", "refs/grape-preserved/")):
            continue
        # 符号引用（clone 形态的 refs/remotes/origin/HEAD）不能直接 update：同一
        # 事务里经 symref 解引用更新同一目标会被 git 整批拒绝，故先把目标 ref
        # 写入，再用 symbolic-ref 重建指针。见下方 symrefs。
        if len(parts) >= 3 and parts[2]:
            symrefs.append((ref, parts[2]))
            continue
        updates.append((ref, sha))
    if not updates and not symrefs:
        return
    # `-z` 下 update 需给出 oldvalue，空值表示不校验当前指向。
    cmds = [f"update {ref}\0{sha}\0\0" for ref, sha in updates]
    if cmds:
        upd = _run_git(["-C", session, "update-ref", "--stdin", "-z"],
                       token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT,
                       input_text="".join(cmds))
        if upd is None or upd.returncode != 0:
            # --stdin 是单事务：任一条失败整批都不落盘。回退到逐条写入，让一个坏
            # ref（对象缺失/名字非法）只丢自身，而不是把可用 ref 一起丢掉。
            _batch_err = ((upd.stderr if upd is not None else "git exec failed") or "")[:200]
            failed = []
            for ref, sha in updates:
                u = _run_git(["-C", session, "update-ref", ref, sha],
                             token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
                if u is None or u.returncode != 0:
                    failed.append(ref)
            if failed:
                log.warning(f"repogit relocate: copy base tracking refs failed "
                            f"session={session}: {len(failed)} refs: "
                            f"batch={_batch_err} first={failed[0]}")
    # 目标 ref 已写入后再重建符号引用，避免 clone 形态下 origin/HEAD 连同目标
    # 一起被整批拒绝。
    for ref, target in symrefs:
        sr = _run_git(["-C", session, "symbolic-ref", ref, target],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if sr is None or sr.returncode != 0:
            _err = ((sr.stderr if sr is not None else "git exec failed") or "").strip()
            log.warning(f"repogit relocate: recreate symbolic ref failed {ref} "
                        f"session={session}: {_err[:200]}")


def _alternates_missing_targets(gitdir: str, common_dir: str = "") -> list:
    candidates = []
    for d in (gitdir, common_dir):
        if d and d not in candidates:
            candidates.append(d)
    missing = []
    for d in candidates:
        alt_path = os.path.join(d, "objects", "info", "alternates")
        if not os.path.isfile(alt_path):
            continue
        objects_dir = os.path.join(d, "objects")
        try:
            # newline="" 保留 CR：git 只按 LF 断行、不裁尾随 CR，文本模式的通用换行
            # 会在判定前吃掉 CR，使仅由 CRLF 造成的脏行逃过闸门。尾随 CR 视为需
            # 修复，交给 _repair_session_alternates 以 LF 重写。
            with open(alt_path, "r", encoding="utf-8", newline="") as f:
                raw = f.read()
        except OSError:
            continue
        for line in raw.split("\n"):
            if not line or line.startswith("#"):
                continue
            target = line if os.path.isabs(line) else os.path.join(objects_dir, line)
            if line.endswith("\r") or not os.path.isdir(target):
                missing.append(target)
    return missing


def _repair_session_alternates(repo_key: str, gitdir: str, common_dir: str = "") -> str:
    base = repo_base_dir(repo_key) if repo_key else ""
    base_objects = os.path.join(base, "objects") if base else ""
    if not base or not os.path.isdir(base_objects):
        return f"alternates target missing and base objects unavailable: {base or '-'}"
    link_dir = gitdir
    if common_dir and os.path.isfile(
            os.path.join(common_dir, "objects", "info", "alternates")):
        link_dir = common_dir
    if os.path.abspath(link_dir) == os.path.abspath(base):
        return "shared base alternates must not be rewritten in place"
    err = _write_session_alternates(link_dir, base)
    if err:
        return err
    log.warning(f"repogit: repaired dangling session alternates {repo_key}: "
                f"gitdir={link_dir} -> {base_objects}")
    return ""


def _relocate_fail(code: str, error: str) -> dict:
    return {"ok": False, "error": error, "reason_code": code}


def _relocate_gitdir_to_session(repo_key: str, wt_dir: str, gitdir: str,
                                common_dir: str, token: str = "") -> dict:
    dot = os.path.join(wt_dir, ".git")
    dot_is_file = os.path.isfile(dot)
    dot_is_dir = os.path.isdir(dot)
    if not dot_is_file and not dot_is_dir:
        return _relocate_fail(
            "gitdir_pointer_missing",
            "worktree .git is neither a directory nor a gitdir pointer file")
    source_common = common_dir
    if not source_common or not os.path.isdir(os.path.join(source_common, "objects")):
        if dot_is_dir and _is_git_dir(gitdir):
            source_common = common_dir or gitdir
        else:
            return _relocate_fail("shared_gitdir_invalid",
                                  f"shared git dir invalid: {common_dir or '-'}")
    ok, why = probe_path_writable(wt_dir)
    if not ok:
        return _relocate_fail("worktree_readonly", f"worktree is read-only: {why}")
    head_sha = worktree_head_sha(wt_dir, token=token)
    if not head_sha:
        return _relocate_fail("cannot_resolve_head", "cannot resolve worktree HEAD")
    head_ref = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                        token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    branch = (head_ref.stdout or "").strip() if head_ref is not None and head_ref.returncode == 0 else ""
    original_pointer = ""
    if dot_is_file:
        try:
            with open(dot, "r", encoding="utf-8") as f:
                original_pointer = f.read()
        except OSError as e:
            return _relocate_fail("dot_git_read_failed",
                              f"read .git pointer failed: {e}")
    session = os.path.join(wt_dir, _SESSION_GITDIR_NAME)
    backup = ""
    if dot_is_dir:
        backup = os.path.join(wt_dir, f"{_SESSION_GITDIR_NAME}-original-{_utc_stamp()}")
        try:
            os.rename(dot, backup)
        except OSError as e:
            return _relocate_fail(
                "dot_git_replacement_failed",
                "worktree .git directory is on a read-only mount and cannot be "
                f"replaced: {e}")
        if os.path.abspath(source_common) == os.path.abspath(gitdir):
            source_common = backup

    restore_error = {"msg": ""}

    def _restore_dot() -> bool:
        try:
            if dot_is_dir:
                if backup and not os.path.isdir(backup):
                    raise OSError("backup .git directory is missing")
                if os.path.isfile(dot):
                    os.remove(dot)
                if backup:
                    os.rename(backup, dot)
            elif original_pointer:
                with open(dot, "w", encoding="utf-8") as f:
                    f.write(original_pointer)
            return True
        except OSError as e:
            restore_error["msg"] = str(e)
            log.error(f"repogit relocate: failed to restore .git at {dot}: {e}")
            return False

    def _fail(message: str, code: str = "relocate_failed") -> dict:
        restored = _restore_dot()
        try:
            if os.path.isdir(session):
                shutil.rmtree(session, ignore_errors=True)
        except Exception as e:
            log.warning(f"repogit relocate: failed to clean session git dir "
                        f"{session}: {e}")
        if not restored:
            return {"ok": False, "workspace_git_lost": True,
                    "error": f"{message}; failed to restore .git: "
                             f"{restore_error['msg']}", "reason_code": code}
        return {"ok": False, "error": message, "reason_code": code}

    try:
        if os.path.isdir(session):
            shutil.rmtree(session, ignore_errors=True)
        r = _run_git(["clone", "--shared", "--bare", source_common, session],
                     timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is None or r.returncode != 0:
            return _fail("clone --shared failed: "
                         + (((r.stderr if r is not None else "git exec failed") or "")[:200]),
                         "clone_shared_failed")
        _alt_err = _write_session_alternates(session, source_common)
        if _alt_err:
            return _fail(_alt_err, "session_alternates_write_failed")
        _copy_base_tracking_refs(session, source_common, token=token)
        err = _prepare_session_gitdir(repo_key, session, wt_dir, token=token,
                                      hooks_dir=os.path.join(common_dir, "hooks"))
        if err:
            return _fail(err, "session_config_failed")
        for _sub in ("refs", os.path.join("logs", "refs")):
            _sp = os.path.join(session, _sub)
            try:
                os.makedirs(_sp, exist_ok=True)
            except OSError as e:
                return _fail(f"session stash metadata not creatable ({_sub}): {e}",
                             "session_stash_metadata_uncreatable")
            _sok, _swhy = probe_path_writable(_sp)
            if not _sok:
                return _fail(f"session stash metadata not writable ({_sub}): {_swhy}",
                             "session_stash_metadata_readonly")
        if branch and branch != "HEAD":
            _run_git(["-C", session, "update-ref", f"refs/heads/{branch}", head_sha],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
            _run_git(["-C", session, "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        else:
            _run_git(["-C", session, "update-ref", "--no-deref", "HEAD", head_sha],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        pinned = _run_git(["-C", session, "rev-parse", "HEAD"],
                          token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if (pinned is None or pinned.returncode != 0
                or (pinned.stdout or "").strip() != head_sha):
            return _fail("session HEAD mismatch after relocate",
                         "session_head_mismatch")
        try:
            with open(os.path.join(session, "grape-origin-gitdir"), "w", encoding="utf-8") as f:
                f.write(gitdir + "\n")
        except OSError as e:
            log.warning(f"repogit relocate: failed to record origin gitdir in session {session}: {e}")
        if dot_is_dir:
            with open(dot, "w", encoding="utf-8") as f:
                f.write(f"gitdir: {session}\n")
        else:
            tmp = dot + ".grape-tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(f"gitdir: {session}\n")
            os.replace(tmp, dot)
        rr = _run_git(["-C", wt_dir, "reset", "--mixed", "-q", "HEAD"],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if rr is None or rr.returncode != 0:
            return _fail("rebuild index failed: "
                         + (((rr.stderr if rr is not None else "git exec failed") or "")[:200]),
                         "index_rebuild_failed")
        moved_head = _run_git(["-C", wt_dir, "rev-parse", "HEAD"],
                              token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if (moved_head is None or moved_head.returncode != 0
                or (moved_head.stdout or "").strip() != head_sha):
            got = (moved_head.stdout or "").strip() if moved_head is not None else "-"
            return _fail(
                f"HEAD mismatch after relocate (expected {head_sha}, got {got})",
                "relocate_head_mismatch")
    except Exception as e:
        return _fail(f"relocate failed: {e}", "relocate_exception")
    ok2, why2 = probe_git_write(session)
    if not ok2:
        return _fail(f"session git dir not writable: {why2}", "session_gitdir_readonly")
    if backup:
        log.info(f"repogit relocate: original .git directory kept at {backup} "
                 f"(not deleted; worktree switched to session gitdir {session})")
    return {"ok": True, "gitdir": session, "reason_code": ""}


def _stash_disabled_hint(reason: str, wt_dir: str = "") -> str:
    return (
        f"git stash is DISABLED for this worktree (refs/stash not safely writable: "
        f"{reason or 'unknown'}). Do NOT run `grape git stash push`: git may clear the "
        "worktree before the record becomes durable, losing local changes. Actionable: "
        "save changes with `grape git diff > /tmp/wip.patch` (plus `grape git diff --cached "
        "> /tmp/wip-staged.patch` for staged content), or move the session to a writable "
        "git dir (Issue #5027).")


def _gitdir_workspace_local_enabled() -> bool:
    raw = (os.environ.get("GRAPE_GITDIR_IN_WORKSPACE") or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    try:
        from src.domains.runtime.agents.sandbox import sandbox_enabled
        return bool(sandbox_enabled())
    except Exception:
        return False


def _gitdir_outside_worktree(wt_dir: str, gitdir: str) -> bool:
    if not wt_dir or not gitdir:
        return False
    try:
        _wt = os.path.realpath(wt_dir)
        _gd = os.path.realpath(gitdir)
    except OSError:
        return False
    return _gd != _wt and not _gd.startswith(_wt + os.sep)


def _stash_isolation_enabled() -> bool:
    return (os.environ.get("GRAPE_STASH_ISOLATION", "1") or "1").strip() != "0"


def _stash_status_fields(out: dict, ctx: dict) -> dict:
    if ctx.get("stash_writable"):
        out.update(stash_isolated=True, stash_ref=ctx.get("stash_ref") or "",
                   stash_scope=("worktree" if out.get("mode") == "relocated"
                                else "shared"))
    else:
        out.update(stash_disabled=True,
                   stash_reason=_stash_context_stale_reason(ctx),
                   hint=_stash_disabled_hint(_stash_context_stale_reason(ctx),
                                             out.get("gitdir") or ""))
    return out


def _join_hints(*parts: str) -> str:
    return "\n\n".join((p or "").strip() for p in parts if (p or "").strip())


def _preset_relocation_failure_hint(gitdir: str, reason: str) -> str:
    return (
        "Preset worktree gitdir relocation to the session git dir FAILED "
        f"({reason or 'unknown'}); the git dir still lives inside the shared codebase "
        f"({gitdir or '?'}). This process can write to it, but the session sandbox may "
        "mount that volume read-only, so `grape git fetch/commit/push` may still fail "
        "with `Read-only file system`. Actionable: fix the relocation cause and retry with "
        "GRAPE_PRESET_GITDIR_SESSION=1, or clone into a controlled writable directory and "
        "push with an explicit lease baseline (Issue #6014).")


def _mark_relocated(out: dict, wt_dir: str, moved: dict, reason: str,
                    token: str = "", reason_code: str = "") -> None:
    ctx2 = resolve_git_context(wt_dir, token=token)
    out.update(writable=True, mode="relocated", gitdir_mode="relocated",
               degraded=False,
               gitdir=moved.get("gitdir", ""), reason=reason,
               reason_code=reason_code or "admin_gitdir_readonly")
    _stash_status_fields(out, ctx2)


_REBUILDABLE_REASON_CODES = frozenset((
    "gitdir_pointer_missing",
    "shared_gitdir_invalid",
    "cannot_resolve_head",
    "dot_git_read_failed",
    "clone_shared_failed",
    "session_config_failed",
    "session_alternates_write_failed",
    "session_head_mismatch",
    "index_rebuild_failed",
    "relocate_head_mismatch",
    "relocate_exception",
))

_gitdir_status_cache = {}


def gitdir_status_for(wt_dir: str) -> dict:
    if not wt_dir:
        return {}
    return dict(_gitdir_status_cache.get(os.path.abspath(wt_dir)) or {})


def _record_gitdir_status(wt_dir: str, status: dict) -> None:
    if wt_dir:
        _gitdir_status_cache[os.path.abspath(wt_dir)] = dict(status)


def _log_gitdir_status(repo_key: str, wt_dir: str, status: dict, event: str) -> None:
    log.warning(
        f"repogit: gitdir {event} repo={repo_key} worktree={wt_dir} "
        f"mode={status.get('gitdir_mode') or status.get('mode') or '-'} "
        f"reason_code={status.get('reason_code') or '-'} "
        f"head_source={status.get('head_source') or '-'} "
        f"head_sha={status.get('head_sha') or '-'} "
        f"base_branch={status.get('base_branch') or '-'} "
        f"reason={status.get('reason') or '-'} "
        f"gitdir={status.get('gitdir') or '-'}")


def _rollback_dot_git(dot: str, original_pointer, backup: str = "",
                      dot_is_dir: bool = False) -> None:
    try:
        if dot_is_dir:
            if backup and os.path.isdir(backup):
                if os.path.isfile(dot):
                    os.remove(dot)
                os.rename(backup, dot)
        elif original_pointer is not None:
            with open(dot, "w", encoding="utf-8") as f:
                f.write(original_pointer)
    except OSError:
        pass


def _object_reachable(session: str, sha: str, token: str = "") -> bool:
    r = _run_git(["-C", session, "cat-file", "-e", f"{sha}^{{commit}}"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    return r is not None and r.returncode == 0


def _ensure_object_reachable(session: str, wt_dir: str, sha: str, token: str = "") -> bool:
    if _object_reachable(session, sha, token=token):
        return True
    old_gitdir = resolve_gitdir(wt_dir)
    old_common = git_common_dir(old_gitdir) if old_gitdir else ""
    if old_common and os.path.isdir(os.path.join(old_common, "objects")):
        try:
            info = os.path.join(session, "objects", "info")
            os.makedirs(info, exist_ok=True)
            # 追加行同样只能带 LF：CRLF 会让 git 把整行当成不存在的对象库路径。
            with open(os.path.join(info, "alternates"), "a", encoding="utf-8",
                      newline="\n") as f:
                f.write(os.path.join(old_common, "objects") + "\n")
        except OSError:
            return False
        return _object_reachable(session, sha, token=token)
    return False


def _rebuild_worktree_gitdir_in_place(repo_key: str, wt_dir: str, base: str,
                                      branch: str, base_branch: str,
                                      token: str = "") -> dict:
    ok, why = probe_path_writable(wt_dir)
    if not ok:
        return _relocate_fail("worktree_readonly", f"worktree is read-only: {why}")
    if not base or not _is_git_dir(base):
        return _relocate_fail("base_unavailable", f"shared base unavailable: {base or '-'}")
    head_source, sha = "", ""
    sha = worktree_head_sha(wt_dir, token=token)
    if sha:
        head_source = "preserved"
    else:
        for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{base_branch}"):
            rr = _run_git(["-C", base, "rev-parse", "--verify", "--quiet", ref],
                          token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
            if rr is not None and rr.returncode == 0 and (rr.stdout or "").strip():
                sha = rr.stdout.strip()
                head_source = "from_base"
                break
    if not sha:
        return _relocate_fail("cannot_resolve_head",
                              f"cannot resolve base sha for {branch} from {base_branch}")
    session = os.path.join(wt_dir, _SESSION_GITDIR_NAME)
    dot = os.path.join(wt_dir, ".git")
    dot_is_file = os.path.isfile(dot)
    dot_is_dir = os.path.isdir(dot)
    original_pointer = None
    if dot_is_file:
        try:
            with open(dot, "r", encoding="utf-8") as f:
                original_pointer = f.read()
        except OSError:
            original_pointer = None
    backup = ""
    swapped = False

    def _fail(message: str, code: str) -> dict:
        if swapped:
            _rollback_dot_git(dot, original_pointer, backup, dot_is_dir)
        try:
            if os.path.isdir(session):
                shutil.rmtree(session, ignore_errors=True)
        except Exception:
            pass
        return _relocate_fail(code, message)

    try:
        if os.path.isdir(session):
            shutil.rmtree(session, ignore_errors=True)
        r = _run_git(["clone", "--shared", "--bare", base, session],
                     timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is None or r.returncode != 0:
            return _fail("clone --shared failed: "
                         + (((r.stderr if r is not None else "git exec failed") or "")[:200]),
                         "clone_shared_failed")
        _alt_err = _write_session_alternates(session, base)
        if _alt_err:
            return _fail(_alt_err, "session_alternates_write_failed")
        _copy_base_tracking_refs(session, base, token=token)
        _old_gitdir = resolve_gitdir(wt_dir) or ""
        _hooks_dir = (os.path.join(git_common_dir(_old_gitdir), "hooks")
                      if _old_gitdir else "")
        err = _prepare_session_gitdir(repo_key, session, wt_dir, token=token,
                                      hooks_dir=_hooks_dir)
        if err:
            return _fail(err, "session_config_failed")
        if not _ensure_object_reachable(session, wt_dir, sha, token=token):
            return _fail(f"HEAD object {sha[:12]} not reachable from base "
                         f"or previous gitdir objects", "rebuild_head_object_missing")
        rr = _run_git(["-C", session, "update-ref", f"refs/heads/{branch}", sha],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if rr is None or rr.returncode != 0:
            return _fail("update-ref failed: "
                         + (((rr.stderr if rr is not None else "git exec failed") or "")[:200]),
                         "rebuild_update_ref_failed")
        rr = _run_git(["-C", session, "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if rr is None or rr.returncode != 0:
            return _fail("symbolic-ref failed: "
                         + (((rr.stderr if rr is not None else "git exec failed") or "")[:200]),
                         "rebuild_symbolic_ref_failed")
        pinned = _run_git(["-C", session, "rev-parse", "--verify", "HEAD"],
                          token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if (pinned is None or pinned.returncode != 0
                or (pinned.stdout or "").strip() != sha):
            return _fail("session HEAD mismatch after rebuild", "rebuild_head_mismatch")
        if dot_is_dir:
            backup = os.path.join(wt_dir, f"{_SESSION_GITDIR_NAME}-original-{_utc_stamp()}")
            os.rename(dot, backup)
        tmp = dot + ".grape-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"gitdir: {session}\n")
        os.replace(tmp, dot)
        swapped = True
        rr = _run_git(["-C", wt_dir, "reset", "--mixed", "-q", "HEAD"],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if rr is None or rr.returncode != 0:
            return _fail("rebuild index failed: "
                         + (((rr.stderr if rr is not None else "git exec failed") or "")[:200]),
                         "index_rebuild_failed")
    except Exception as e:
        return _fail(f"rebuild failed: {e}", "rebuild_exception")
    ok2, why2 = probe_git_write(session)
    if not ok2:
        return _fail(f"session git dir not writable: {why2}", "session_gitdir_readonly")
    return {"ok": True, "gitdir": session,
            "reason_code": ("rebuilt_head_preserved" if head_source == "preserved"
                            else "rebuilt_head_from_base"),
            "head_source": head_source, "head_sha": sha, "base_branch": base_branch}

def ensure_worktree_git_writable(repo_key: str, wt_dir: str, token: str = "",
                                 prefer_session: bool = False, base: str = "",
                                 branch: str = "", base_branch: str = "") -> dict:
    out = {"writable": False, "mode": "readonly", "gitdir_mode": "readonly",
           "gitdir": "", "common_dir": "", "reason": "", "reason_code": "",
           "degraded": True, "hint": "",
           "head_source": "", "head_sha": "", "base_branch": base_branch or ""}
    gitdir = resolve_gitdir(wt_dir)
    out["gitdir"] = gitdir
    if not gitdir:
        out["mode"] = "missing"
        out["reason"] = "git dir not found"
        out["reason_code"] = "gitdir_missing"
        out["hint"] = ("No .git directory or gitdir pointer found in the worktree; "
                       "git baseline sync/commit/push are unavailable. Actionable: provide a "
                       "preset worktree with a valid .git, or run a read-only session.")
        _record_gitdir_status(wt_dir, out)
        _log_gitdir_status(repo_key, wt_dir, out, "degraded")
        return out
    common = git_common_dir(gitdir)
    out["common_dir"] = common
    _missing_alt = _alternates_missing_targets(gitdir, common)
    if _missing_alt:
        _rep_err = _repair_session_alternates(repo_key, gitdir, common)
        if _rep_err:
            out["mode"] = "readonly"
            out["reason"] = f"session alternates target missing: {_missing_alt[:2]} ({_rep_err})"
            out["reason_code"] = "session_alternates_dangling"
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    readonly_gitdir_degradation_hint)
                out["hint"] = readonly_gitdir_degradation_hint(gitdir, out["reason"], "")
            except Exception:
                out["hint"] = (
                    "Degradation path: migrate to a session-writable git dir via "
                    "ensure_worktree_git_writable, rebuild the shared base, or clone into a "
                    "controlled writable directory before delivering (Issue #5284).")
            log.warning(f"repogit: session alternates dangling, degrade to read-only "
                        f"{repo_key}: {wt_dir}: {out['reason']}")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "degraded")
            return out
    _preset_moved = None
    _preset_fail_reason = ""
    if (prefer_session and _session_gitdir_preference_enabled()
            and gitdir_in_shared_base(repo_key, gitdir, common)):
        _preset_moved = _relocate_gitdir_to_session(
            repo_key, wt_dir, gitdir, common, token=token)
        if _preset_moved.get("ok"):
            _mark_relocated(
                out, wt_dir, _preset_moved,
                "preset gitdir relocated out of shared base (Issue #6014)",
                token=token,
                reason_code="preset_gitdir_relocated")
            log.warning(f"repogit: preset worktree gitdir inside shared base relocated "
                        f"to session git dir {repo_key}: {gitdir} -> "
                        f"{_preset_moved.get('gitdir', '')}")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "relocated")
            return out
        _preset_fail_reason = _preset_moved.get("error") or "unknown"
        out["preset_gitdir_relocation_failed"] = True
        out["preset_gitdir_relocation_error"] = _preset_fail_reason
        out["hint"] = _preset_relocation_failure_hint(gitdir, _preset_fail_reason)
        log.warning(f"repogit: preset gitdir relocation failed, fall back to writability "
                    f"probe {repo_key}: {wt_dir}: {_preset_fail_reason}")
    ok, why = probe_git_write(gitdir)
    if ok and common and os.path.abspath(common) != os.path.abspath(gitdir):
        ok, why = probe_common_write(common)
    if ok and _gitdir_workspace_local_enabled() and _gitdir_outside_worktree(wt_dir, gitdir):
        moved = _relocate_gitdir_to_session(repo_key, wt_dir, gitdir, common, token=token)
        if moved.get("ok"):
            ctx2 = resolve_git_context(wt_dir, token=token)
            out.update(writable=True, mode="relocated", gitdir_mode="relocated",
                       degraded=False,
                       gitdir=moved.get("gitdir", ""),
                       reason="gitdir relocated into session workspace "
                              "(sandbox workspace-write)",
                       reason_code="workspace_local_gitdir_relocated")
            _stash_status_fields(out, ctx2)
            log.warning(f"repogit: gitdir was outside session workspace ({gitdir}); "
                        f"relocated into workspace for sandbox writes: "
                        f"{moved.get('gitdir', '')}")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "relocated")
            return out
        if moved.get("workspace_git_lost"):
            out["mode"] = "missing"
            out["gitdir"] = resolve_gitdir(wt_dir) or ""
            out["reason"] = (moved.get("error")
                             or "git dir lost during workspace-local gitdir relocation")
            out["reason_code"] = "gitdir_missing_after_relocate"
            out["hint"] = (
                "Relocating the gitdir into the session workspace failed AND the original "
                ".git could not be restored; the worktree has no usable git dir. Treat this "
                "as a missing workspace (GRAPE_GIT_WORKSPACE_MISSING), not a read-only "
                "session; provision a preset worktree with a valid .git or rebuild it.")
            log.error(f"repogit: workspace-local gitdir relocation lost the .git dir: "
                      f"{wt_dir}: {out['reason']}")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "degraded")
            return out
        out["mode"] = "readonly"
        out["reason"] = (
            "workspace-local gitdir relocation failed; gitdir still outside the session "
            f"workspace: {moved.get('error') or 'unknown'}")
        out["reason_code"] = "workspace_local_gitdir_relocation_failed"
        try:
            from src.domains.runtime.engine.worktree_guard import (
                readonly_gitdir_degradation_hint)
            out["hint"] = readonly_gitdir_degradation_hint(gitdir, out["reason"])
        except Exception:
            out["hint"] = (
                "Git metadata could not be relocated into the session workspace; the gitdir "
                "stays outside the writable workspace and sandbox writes are refused. "
                "Degradation path: migrate to a session-writable git dir, or clone into a "
                "controlled writable directory then rebase/push (Issue #5176/#4972).")
        log.error(f"repogit: workspace-local gitdir relocation failed, marking git "
                  f"read-only (fail-closed) {repo_key}: {out['reason']}")
        _record_gitdir_status(wt_dir, out)
        _log_gitdir_status(repo_key, wt_dir, out, "degraded")
        return out
    if ok:
        ctx = resolve_git_context(wt_dir, token=token)
        stale = _stash_context_stale_reason(ctx)
        shared_stash = bool(ctx.get("stash_shared") and ctx.get("other_worktrees"))
        if shared_stash and _stash_isolation_enabled():
            moved = _relocate_gitdir_to_session(repo_key, wt_dir, gitdir, common,
                                                token=token)
            if moved.get("ok"):
                _mark_relocated(
                    out, wt_dir, moved,
                    "isolated shared refs/stash across worktrees", token=token,
                    reason_code="stash_isolated")
                log.warning(
                    f"repogit: shared refs/stash detected ({len(ctx.get('other_worktrees') or [])} "
                    f"other worktree(s)); relocated to session git dir for stash isolation: "
                    f"{moved.get('gitdir', '')}")
                _record_gitdir_status(wt_dir, out)
                _log_gitdir_status(repo_key, wt_dir, out, "relocated")
                return out
            _stash_reason = moved.get("error") or "stash isolation failed"
            out.update(writable=True, mode="native", gitdir_mode="native",
                       degraded=False, stash_disabled=True,
                       stash_reason=_stash_reason,
                       reason_code="stash_isolation_failed",
                       hint=_join_hints(
                           _stash_disabled_hint(_stash_reason, wt_dir),
                           out.get("hint") if _preset_fail_reason else ""))
            log.warning(f"repogit: stash isolation failed, keep native git dir and "
                        f"disable stash {repo_key}: {out['stash_reason']}")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "native")
            return out
        if stale:
            out.update(writable=True, mode="native", gitdir_mode="native",
                       degraded=False, stash_disabled=True,
                       stash_reason=stale,
                       reason_code="stash_metadata_readonly",
                       hint=_join_hints(_stash_disabled_hint(stale, wt_dir),
                                        out.get("hint") if _preset_fail_reason else ""))
            log.warning(f"repogit: stash disabled (metadata not writable) {repo_key}: {stale}")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "native")
            return out
        out.update(writable=True, mode="native", gitdir_mode="native",
                   degraded=False, reason_code="")
        if _preset_fail_reason:
            out["reason"] = (
                f"preset gitdir relocation failed; probe reports writable: "
                f"{_preset_fail_reason}")
            out["reason_code"] = "preset_gitdir_relocation_failed"
        _record_gitdir_status(wt_dir, out)
        return out
    if _preset_moved is not None and _preset_moved.get("workspace_git_lost"):
        moved = _preset_moved
    elif _preset_moved is not None and _preset_moved.get("ok"):
        moved = _preset_moved
    else:
        moved = _relocate_gitdir_to_session(
            repo_key, wt_dir, gitdir, common, token=token)
    if moved.get("ok"):
        _mark_relocated(out, wt_dir, moved, why, token=token,
                        reason_code="admin_gitdir_readonly")
        log.warning(f"repogit: worktree git metadata was read-only ({why}); "
                    f"relocated to session git dir: {moved.get('gitdir', '')}")
        _record_gitdir_status(wt_dir, out)
        _log_gitdir_status(repo_key, wt_dir, out, "relocated")
        return out
    if moved.get("workspace_git_lost"):
        out["mode"] = "missing"
        out["gitdir"] = resolve_gitdir(wt_dir) or ""
        out["reason"] = (moved.get("error")
                         or "git dir lost during read-only gitdir relocation")
        out["reason_code"] = "gitdir_missing_after_relocate"
        out["hint"] = ("Relocating the read-only git metadata failed AND the original .git "
                       "could not be restored; the worktree has no usable git dir. Treat this "
                       "as a missing workspace (GRAPE_GIT_WORKSPACE_MISSING), not a read-only "
                       "session; provision a preset worktree with a valid .git or rebuild it.")
        log.error(f"repogit: worktree git dir lost after failed relocation: "
                  f"{wt_dir}: {out['reason']}")
        _record_gitdir_status(wt_dir, out)
        _log_gitdir_status(repo_key, wt_dir, out, "degraded")
        return out
    rebuilt = {}
    if base and moved.get("reason_code") in _REBUILDABLE_REASON_CODES:
        rebuilt = _rebuild_worktree_gitdir_in_place(
            repo_key, wt_dir, base, branch, base_branch, token=token)
        if rebuilt.get("ok"):
            out.update(writable=True, mode="rebuilt", gitdir_mode="rebuilt",
                       degraded=False, gitdir=rebuilt.get("gitdir", ""),
                       reason=moved.get("error") or why,
                       reason_code=rebuilt.get("reason_code") or "rebuilt_in_place",
                       head_source=rebuilt.get("head_source") or "",
                       head_sha=rebuilt.get("head_sha") or "",
                       base_branch=rebuilt.get("base_branch") or base_branch or "")
            _record_gitdir_status(wt_dir, out)
            _log_gitdir_status(repo_key, wt_dir, out, "rebuilt")
            return out
    _fallback_reason = moved.get("error") or why
    if _preset_fail_reason:
        out["reason"] = (f"preset gitdir relocation failed ({_preset_fail_reason}); "
                         f"fallback relocation also failed ({_fallback_reason})")
    else:
        out["reason"] = _fallback_reason
    out["reason_code"] = moved.get("reason_code") or "probe_failed"
    if rebuilt:
        out["reason"] += (f"; rebuild failed ({rebuilt.get('reason_code') or '-'}): "
                          f"{rebuilt.get('error') or '-'}")
    _branch = ""
    try:
        _br = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                       token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if _br is not None and _br.returncode == 0:
            _branch = (_br.stdout or "").strip()
    except Exception:
        _branch = ""
    try:
        from src.domains.runtime.engine.worktree_guard import (
            readonly_gitdir_degradation_hint)
        out["hint"] = readonly_gitdir_degradation_hint(gitdir, out["reason"], _branch)
    except Exception:
        out["hint"] = (
            f"Git metadata directory is read-only: {gitdir} ({out['reason']}). "
            "Degradation path: migrate to a session-writable git dir, or clone into a "
            "controlled writable directory, rebase and push to the PR head with an explicit "
            "lease baseline: git push --force-with-lease=refs/heads/"
            f"{_branch or '<branch>'}:<remote-sha> origin HEAD (Issue #4972).")
    log.warning(f"repogit: worktree git metadata is read-only, fallback to read-only mode: "
                f"{wt_dir}: {out['reason']} reason_code={out['reason_code']}")
    _record_gitdir_status(wt_dir, out)
    _log_gitdir_status(repo_key, wt_dir, out, "degraded")
    return out

def _create_worktree_with_session_gitdir(repo_key: str, issue_dir: str, base: str,
                                         branch: str, base_branch: str,
                                         token: str = "") -> bool:
    try:
        ok, why = probe_path_writable(os.path.dirname(issue_dir) or issue_dir)
        if not ok:
            log.warning(f"repogit: session worktree parent is read-only: {why}")
            return False
        os.makedirs(issue_dir, exist_ok=True)
        session = os.path.join(issue_dir, _SESSION_GITDIR_NAME)
        if os.path.isdir(session):
            shutil.rmtree(session, ignore_errors=True)
        r = _run_git(["clone", "--shared", "--bare", base, session],
                     timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is None or r.returncode != 0:
            log.warning(f"repogit: session worktree clone failed: "
                        f"{((r.stderr if r is not None else 'git exec failed') or '')[:200]}")
            return False
        _alt_err = _write_session_alternates(session, base)
        if _alt_err:
            log.warning(f"repogit: session worktree alternates failed: {_alt_err}")
            return False
        _copy_base_tracking_refs(session, base, token=token)
        err = _prepare_session_gitdir(repo_key, session, issue_dir, token=token,
                                      hooks_dir=os.path.join(base, "hooks"))
        if err:
            log.warning(f"repogit: session worktree config failed: {err}")
            return False
        has = _run_git(["-C", session, "show-ref", "--verify", "--quiet",
                        f"refs/heads/{branch}"],
                       token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if has is None or has.returncode != 0:
            sha = ""
            for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{base_branch}"):
                rr = _run_git(["-C", base, "rev-parse", "--verify", "--quiet", ref],
                              token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
                if rr is not None and rr.returncode == 0 and (rr.stdout or "").strip():
                    sha = rr.stdout.strip()
                    break
            if not sha:
                log.warning(f"repogit: cannot resolve base sha for {branch} from {base_branch}")
                return False
            _run_git(["-C", session, "update-ref", f"refs/heads/{branch}", sha],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        _run_git(["-C", session, "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        with open(os.path.join(issue_dir, ".git"), "w", encoding="utf-8") as f:
            f.write(f"gitdir: {session}\n")
        rr = _run_git(["-C", issue_dir, "reset", "--hard", "-q", "HEAD"],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if rr is None or rr.returncode != 0:
            log.warning(f"repogit: session worktree checkout failed: "
                        f"{((rr.stderr if rr is not None else 'git exec failed') or '')[:200]}")
            return False
        return probe_git_write(session)[0]
    except Exception as e:
        log.warning(f"repogit: session worktree create failed: {e}")
        return False


def delivery_clone_dir_for(wt_dir: str) -> str:
    return (wt_dir or "").rstrip(os.sep) + _DELIVERY_CLONE_SUFFIX


def _ensure_delivery_origin(dest: str, repo_key: str, token: str = "") -> tuple:
    try:
        url = clone_url_for(repo_key)
    except Exception as e:
        return False, f"cannot resolve clone url: {e}"
    if not url:
        return False, "cannot resolve clone url: empty"
    r = _run_git(["-C", dest, "remote", "set-url", "origin", url],
                 token=token, repo_key=repo_key, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        err = (((r.stderr if r is not None else "git exec failed") or "").strip())[:200]
        return False, err or "git exec failed"
    return True, ""


def _checkout_delivery_branch(dest: str, br: str, base_branch: str = "",
                              token: str = "") -> tuple:
    if not br:
        return True, ""
    cur = _run_git(["-C", dest, "rev-parse", "--abbrev-ref", "HEAD"],
                   token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    cur_br = ((cur.stdout or "").strip()
              if cur is not None and cur.returncode == 0 else "")
    if cur_br == br:
        return True, ""
    has = _run_git(["-C", dest, "show-ref", "--verify", "--quiet",
                    f"refs/heads/{br}"],
                   token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if has is not None and has.returncode == 0:
        r = _run_git(["-C", dest, "checkout", br],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    else:
        has_origin = _run_git(["-C", dest, "show-ref", "--verify", "--quiet",
                               f"refs/remotes/origin/{br}"],
                              token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if has_origin is not None and has_origin.returncode == 0:
            r = _run_git(["-C", dest, "checkout", "-B", br, f"origin/{br}"],
                         token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        elif base_branch:
            r = _run_git(["-C", dest, "checkout", "-B", br, f"origin/{base_branch}"],
                         token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        else:
            r = _run_git(["-C", dest, "checkout", "-B", br],
                         token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        err = (((r.stderr if r is not None else "") or "").strip())[:200]
        return False, err or "unknown"
    return True, ""


def create_task_private_clone(repo_key: str, wt_dir: str, branch: str = "",
                              base_branch: str = "", token: str = "",
                              dest: str = "") -> dict:
    out = {"ok": False, "dir": "", "gitdir": "", "branch": (branch or "").strip(),
           "reason": "", "hint": ""}
    if not wt_dir:
        out["reason"] = "no worktree dir for delivery clone"
        return out
    parent = os.path.dirname(wt_dir.rstrip(os.sep)) or wt_dir
    ok, why = probe_path_writable(parent)
    if not ok:
        out["reason"] = f"delivery clone parent is read-only: {why}"
        out["hint"] = ("Task-private writable clone cannot be created because the workspace "
                       "parent is not writable; report the read-only gitdir and stop.")
        return out
    dest = dest or delivery_clone_dir_for(wt_dir)
    dot = os.path.join(dest, ".git")
    reuse = os.path.isdir(dest) and probe_git_write(dot)[0]
    if not reuse:
        if os.path.isdir(dest):
            shutil.rmtree(dest, ignore_errors=True)
        base = ""
        try:
            _base = repo_base_dir(repo_key)
            if _is_git_dir(_base):
                base = _base
        except Exception:
            base = ""
        if base:
            r = _run_git(["clone", "--shared", base, dest],
                         timeout=git_clone_timeout())
        else:
            try:
                url = clone_url_for(repo_key)
            except Exception as e:
                out["reason"] = f"cannot resolve clone url: {e}"
                return out
            r = _run_git(["clone", url, dest], token=token, repo_key=repo_key,
                         timeout=git_clone_timeout())
        if r is None or r.returncode != 0:
            err = (((r.stderr if r is not None else "git exec failed") or "").strip())[:300]
            out["reason"] = f"task-private clone failed: {err or 'git exec failed'}"
            shutil.rmtree(dest, ignore_errors=True)
            return out
    ok, why = _ensure_delivery_origin(dest, repo_key, token=token)
    if not ok:
        log.warning(f"repogit delivery clone: set origin url failed {repo_key}: {why}")
        out["reason"] = f"delivery clone origin repair failed: {why}"
        if not reuse:
            shutil.rmtree(dest, ignore_errors=True)
        return out
    _br = (branch or "").strip()
    if not _br:
        r = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        _br = ((r.stdout or "").strip() if r is not None and r.returncode == 0 else "")
    if not _br or _br == "HEAD":
        _br = (base_branch or "").strip()
    ok, why = _checkout_delivery_branch(dest, _br, base_branch=base_branch, token=token)
    if not ok:
        out["reason"] = f"delivery clone checkout failed: {why}"
        if not reuse:
            shutil.rmtree(dest, ignore_errors=True)
        return out
    ok, why = probe_path_writable(dest)
    if not ok:
        out["reason"] = f"delivery clone dir not writable: {why}"
        return out
    ok, why = probe_git_write(dot)
    if not ok:
        out["reason"] = f"delivery clone git dir not writable: {why}"
        return out
    out.update(ok=True, dir=dest, gitdir=dot, branch=_br,
               hint=("Write-type work can proceed in this task-private writable clone; "
                     "its origin points at the real remote, so `grape git push` uses the "
                     "existing credential injection."))
    return out


def _utc_stamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _merge_collided_assets(backup_dir: str, target_dir: str) -> bool:
    leftover = False
    try:
        for name in os.listdir(backup_dir):
            if name == ".git":
                continue
            src = os.path.join(backup_dir, name)
            dst = os.path.join(target_dir, name)
            if os.path.exists(dst):
                if os.path.isdir(src) and os.path.isdir(dst):
                    if not _merge_collided_assets(src, dst):
                        leftover = True
                    continue
                leftover = True
                log.warning(f"repogit: collided asset kept in backup (same name as baseline) "
                            f"{src}")
                continue
            try:
                os.rename(src, dst)
            except OSError as e:
                leftover = True
                log.warning(f"repogit: merge collided asset failed "
                            f"{src} -> {dst}: {e}")
        if leftover:
            log.warning(f"repogit: collided assets not fully merged, keep backup for audit: "
                        f"{backup_dir}")
        else:
            shutil.rmtree(backup_dir, ignore_errors=True)
        return not leftover
    except Exception as e:
        log.warning(f"repogit: merge collided assets failed "
                    f"{backup_dir} -> {target_dir}: {e} (backup kept: {backup_dir})")
        return False


def _is_platform_asset_name(name: str) -> bool:
    if name in _PLATFORM_ASSET_NAMES:
        return True
    return name.startswith(_PLATFORM_ASSET_PREFIXES)


def _is_platform_asset_path(path: str) -> bool:
    p = (path or "").strip()
    if not p:
        return False
    head = p.replace("\\", "/").split("/", 1)[0]
    return _is_platform_asset_name(head)


def stage_linked_worktree_changes(wt_dir: str, session_token: str = "") -> dict:
    from src.domains.runtime.engine import worktree_guard as _wtg

    _specs = [f":(exclude){p}*" for p in _PLATFORM_ASSET_PREFIXES]
    _wtg.ensure_workspace_git_excludes(wt_dir)
    _r_add = subprocess.run(
        _git_command(["-C", wt_dir, "add", "-A", *_specs]),
        capture_output=True, text=True, timeout=60)
    if _r_add.returncode != 0:
        log.warning(f"stage_linked_worktree_changes: git add failed rc="
                    f"{_r_add.returncode} wt_dir={wt_dir}: "
                    f"{(_r_add.stderr or '').strip()[:300]}")
        return {"ok": False, "has_staged": False, "staged": [], "assets": [],
                "reason": "git_add_failed",
                "error": (_r_add.stderr or "").strip()[:300], "hits": []}
    _r = subprocess.run(
        _git_command(["-C", wt_dir, "diff", "--cached", "--name-only"]),
        capture_output=True, text=True, timeout=30)
    if _r.returncode != 0:
        log.warning(f"stage_linked_worktree_changes: git diff --cached failed rc="
                    f"{_r.returncode} wt_dir={wt_dir}: "
                    f"{(_r.stderr or '').strip()[:300]}")
        return {"ok": False, "has_staged": False, "staged": [], "assets": [],
                "reason": "git_diff_failed",
                "error": (_r.stderr or "").strip()[:300], "hits": []}
    _names = [ln for ln in (_r.stdout or "").splitlines() if ln.strip()]
    _assets = [n for n in _names if _is_platform_asset_path(n)]
    _gd_rel = _wtg._workspace_gitdir_rel(wt_dir)
    _sensitive = [n for n in _names
                  if _wtg.is_sensitive_commit_path(n, _gd_rel)]
    _remove = list(dict.fromkeys(_assets + _sensitive))
    if _remove:
        _r_reset = subprocess.run(
            _git_command(["-C", wt_dir, "reset", "-q", "--", *_remove]),
            capture_output=True, text=True, timeout=30)
        if _r_reset.returncode != 0:
            raise RuntimeError(
                f"stage_linked_worktree_changes: git reset failed rc="
                f"{_r_reset.returncode} wt_dir={wt_dir} paths={_remove}: "
                f"{(_r_reset.stderr or '').strip()[:300]}")
    _cred = _wtg.scan_staged_credentials(wt_dir, session_token=session_token)
    if not _cred.get("ok"):
        return {"ok": False, "has_staged": False, "staged": [], "assets": _assets,
                "reason": "credential_scan_failed",
                "hits": _cred.get("hits") or [],
                "error": _cred.get("error") or ""}
    if _cred.get("hits"):
        return {"ok": False, "has_staged": False, "staged": [], "assets": _assets,
                "reason": "credential_detected", "hits": _cred["hits"], "error": ""}
    _r2 = subprocess.run(
        _git_command(["-C", wt_dir, "diff", "--cached", "--name-only"]),
        capture_output=True, text=True, timeout=30)
    if _r2.returncode != 0:
        return {"ok": False, "has_staged": False, "staged": [], "assets": _assets,
                "reason": "git_diff_failed",
                "error": (_r2.stderr or "").strip()[:300], "hits": []}
    _names2 = [ln for ln in (_r2.stdout or "").splitlines() if ln.strip()]
    _staged = [n for n in _names2 if not _is_platform_asset_path(n)]
    return {"ok": True, "has_staged": bool(_staged), "staged": _staged,
            "assets": _assets, "reason": "", "hits": [], "error": ""}


def dispose_occupied_workdir_target(repo_key: str, issue_dir: str,
                                   suffix: str = "") -> dict:
    out = {"action": "none", "stale_path": "", "unknown": [], "reason": ""}
    if not os.path.isdir(issue_dir):
        return out
    try:
        names = sorted(os.listdir(issue_dir))
    except OSError as e:
        out.update(action="failed", reason=f"list target dir failed: {e}")
        return out
    names = [n for n in names if n != ".git"]
    if not names:
        return out
    unknown = [n for n in names if not _is_platform_asset_name(n)]
    if not unknown:
        try:
            for n in names:
                p = os.path.join(issue_dir, n)
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.unlink(p)
        except OSError as e:
            out.update(action="failed", reason=f"clear platform assets failed: {e}",
                       unknown=list(names))
            return out
        out["action"] = "cleared"
        return out
    stale = f"{issue_dir}.stale-{suffix or _utc_stamp()}"
    try:
        os.rename(issue_dir, stale)
    except OSError as e:
        out.update(action="failed", reason=f"quarantine target dir failed: {e}",
                   unknown=unknown)
        return out
    out.update(action="quarantined", stale_path=stale, unknown=unknown)
    return out


def _registered_worktree_paths(base: str, token: str = "") -> set:
    r = _run_git(["-C", base, "worktree", "list", "--porcelain"], token=token,
                 timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return set()
    out = set()
    for line in (r.stdout or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
            if path:
                out.add(os.path.realpath(path))
    return out


def _registered_worktree_locks(base: str, token: str = "") -> dict:
    r = _run_git(["-C", base, "worktree", "list", "--porcelain"], token=token,
                 timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return {}
    out = {}
    current = ""
    for line in (r.stdout or "").splitlines():
        if line.startswith("worktree "):
            current = os.path.realpath(line[len("worktree "):].strip())
            continue
        if current and (line == "locked" or line.startswith("locked ")):
            out[current] = line[len("locked"):].strip()
    return out


def _unlock_worktree_registration(base: str, issue_dir: str,
                                  token: str = "") -> dict:
    target = os.path.realpath(issue_dir)
    locks = _registered_worktree_locks(base, token=token)
    if target not in locks:
        return {"locked": False, "unlocked": False, "reason": ""}
    r = _run_git(["-C", base, "worktree", "unlock", issue_dir], token=token,
                 timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is not None and r.returncode == 0:
        return {"locked": True, "unlocked": True, "reason": ""}
    stderr = ((r.stderr if r is not None else "git exec failed") or "").strip()
    if "not locked" in stderr.lower():
        return {"locked": True, "unlocked": True, "reason": stderr}
    return {"locked": True, "unlocked": False, "reason": stderr[:200]}


def _gitdir_belongs_to_repo(gitdir: str, base: str, issue_dir: str) -> bool:
    if not gitdir or not os.path.isdir(gitdir):
        return False
    _real = os.path.realpath(gitdir)
    if _real.startswith(os.path.realpath(issue_dir) + os.sep):
        return os.path.isfile(os.path.join(_real, "HEAD"))
    common = git_common_dir(gitdir)
    return bool(common) and os.path.realpath(common) == os.path.realpath(base)


def classify_worktree_target(repo_key: str, base: str, issue_dir: str,
                             token: str = "") -> dict:
    out = {"decision": "absent", "reason": "", "registered": False, "gitdir": "",
           "lock_reason": ""}
    if not os.path.lexists(issue_dir):
        locks = _registered_worktree_locks(base, token=token)
        _real = os.path.realpath(issue_dir)
        if _real in locks:
            out.update(decision="locked_missing", registered=True,
                       reason="missing but locked worktree registration",
                       lock_reason=locks.get(_real) or "")
        return out
    if not os.path.isdir(issue_dir):
        out.update(decision="conflict",
                   reason="target path occupied by a non-directory (file/symlink)")
        return out
    out["registered"] = os.path.realpath(issue_dir) in _registered_worktree_paths(
        base, token=token)
    gitdir = resolve_gitdir(issue_dir)
    out["gitdir"] = gitdir
    if _gitdir_belongs_to_repo(gitdir, base, issue_dir):
        out.update(decision="legal")
        return out
    if gitdir and os.path.isdir(gitdir):
        out.update(decision="conflict", reason=f"foreign git dir: {gitdir}")
        return out
    out.update(decision="residual",
               reason="stale gitdir pointer" if gitdir else "no .git")
    return out


def _prune_worktree_registrations(base: str, token: str = "") -> int:
    r = _run_git(["-C", base, "worktree", "prune", "-v"], token=token,
                 timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        log.warning(f"repogit: worktree prune failed {base}: "
                    f"{(((r.stderr if r is not None else '') or 'git exec failed'))[:200]}")
        return 0
    return sum(1 for line in (r.stdout or "").splitlines()
               if line.strip().lower().startswith("removing "))


def _prune_worktrees_after_removal(base: str, token: str = "") -> None:
    """Prune stale worktree registrations under the repo lock (#5380 QA)."""
    if not base or not os.path.isdir(base):
        return
    try:
        with _repo_lock(base):
            _prune_worktree_registrations(base, token=token)
    except Exception as e:
        log.debug(f"repogit: worktree prune after removal skipped {base}: {e}")


def _quarantine_worktree_dir(issue_dir: str, suffix: str = "") -> str:
    stale = f"{issue_dir}.stale-{suffix or _utc_stamp()}"
    if os.path.exists(stale):
        stale = f"{stale}-{os.getpid()}-{threading.get_ident()}"
    try:
        os.rename(issue_dir, stale)
        return stale
    except OSError as e:
        log.warning(f"repogit: quarantine worktree target failed "
                    f"{issue_dir} -> {stale}: {e}")
        return ""


def prepare_worktree_target(repo_key: str, base: str, issue_dir: str,
                            token: str = "", issue_num=None,
                            agent_type: str = "", task_id: str = "") -> dict:
    ctx = (f"repo={repo_key or '-'} issue={issue_num or '-'} "
           f"agent={agent_type or '-'} task={task_id or '-'} path={issue_dir}")
    out = {"ok": True, "action": "absent", "stale_path": "", "reason": "",
           "decision": ""}
    cls = classify_worktree_target(repo_key, base, issue_dir, token=token)
    out["decision"] = cls["decision"]
    if cls["decision"] == "absent":
        log.info(f"repogit workspace.worktree_target_absent {ctx} decision=absent")
        return out
    if cls["decision"] == "legal":
        log.info(f"repogit workspace.worktree_target_legal {ctx} decision=legal "
                 f"registered={cls['registered']} gitdir={cls['gitdir'] or '-'}")
        out["action"] = "legal"
        return out
    if cls["decision"] == "conflict":
        log.error(f"repogit workspace.worktree_target_conflict {ctx} decision=conflict "
                  f"reason={cls['reason']} error_code={WORKSPACE_WORKTREE_CONFLICT}")
        out.update(ok=False, action="conflict", reason=cls["reason"])
        return out
    if cls["decision"] == "locked_missing":
        _reg = cls.get("lock_reason") or ""
        log.warning(f"repogit workspace.worktree_target_locked_detected {ctx} "
                    f"decision=locked_missing registered=true locked=true "
                    f"lock_reason={_reg or '-'}")
        _ul = _unlock_worktree_registration(base, issue_dir, token=token)
        if not _ul.get("unlocked"):
            reason = _ul.get("reason") or "git worktree unlock failed"
            log.error(f"repogit workspace.worktree_target_locked_failed {ctx} "
                      f"decision=locked_missing reason={reason} "
                      f"error_code={WORKSPACE_WORKTREE_LOCKED} "
                      f"hint='git worktree unlock {issue_dir} && git worktree prune'")
            out.update(ok=False, action="locked_failed", reason=reason,
                       error_code=WORKSPACE_WORKTREE_LOCKED)
            return out
        _pruned = _prune_worktree_registrations(base, token=token)
        log.warning(f"repogit workspace.worktree_target_locked_cleaned {ctx} "
                    f"decision=locked_missing unlocked={issue_dir} registered=true "
                    f"pruned={_pruned}")
        out.update(action="locked_cleaned")
        return out
    pruned = _prune_worktree_registrations(base, token=token)
    disp = dispose_occupied_workdir_target(repo_key, issue_dir,
                                           suffix=task_id or _utc_stamp())
    if disp.get("action") == "failed":
        reason = disp.get("reason") or "dispose residual target failed"
        log.error(f"repogit workspace.worktree_target_conflict {ctx} decision=conflict "
                  f"reason={reason} error_code={WORKSPACE_WORKTREE_CONFLICT}")
        out.update(ok=False, action="conflict", reason=reason)
        return out
    stale = disp.get("stale_path") or ""
    if os.path.isdir(issue_dir) and (cls["registered"] or os.listdir(issue_dir)):
        stale = stale or _quarantine_worktree_dir(issue_dir,
                                                 suffix=task_id or _utc_stamp())
        if not stale:
            reason = "quarantine residual target failed"
            log.error(f"repogit workspace.worktree_target_conflict {ctx} "
                      f"decision=conflict reason={reason} "
                      f"error_code={WORKSPACE_WORKTREE_CONFLICT}")
            out.update(ok=False, action="conflict", reason=reason)
            return out
    _pruned_after = _prune_worktree_registrations(base, token=token)
    if stale and os.path.isdir(stale) and not os.listdir(stale):
        shutil.rmtree(stale, ignore_errors=True)
        stale = ""
    log.warning(f"repogit workspace.worktree_target_residual_cleaned {ctx} "
                f"decision=residual reason={cls['reason']} "
                f"registered={cls['registered']} stale={stale or '-'} "
                f"pruned={pruned}+{_pruned_after}")
    out.update(action="residual_cleaned", stale_path=stale)
    return out


def _replay_worktree_add(base: str, issue_dir: str, branch: str, base_branch: str,
                         branch_reused: bool, baseline_checkout: bool = False,
                         token: str = ""):
    if baseline_checkout:
        return _run_git(["-C", base, "worktree", "add", "--detach", issue_dir,
                         f"origin/{base_branch}"], token=token)
    if branch_reused:
        return _run_git(["-C", base, "worktree", "add", "--force", issue_dir,
                         branch], token=token)
    return _run_git(["-C", base, "worktree", "add", issue_dir, "-b", branch,
                     f"origin/{base_branch}"], token=token)


def _recover_missing_registered_worktree(repo_key: str, issue_dir: str, base: str,
                                         branch: str, base_branch: str,
                                         branch_reused: bool,
                                         baseline_checkout: bool = False,
                                         token: str = "") -> dict:
    ctx = f"repo={repo_key or '-'} path={issue_dir}"
    _ul = _unlock_worktree_registration(base, issue_dir, token=token)
    if _ul.get("locked") and not _ul.get("unlocked"):
        reason = (_ul.get("reason") or "git worktree unlock failed")[:200]
        log.warning(f"repogit workspace.worktree_missing_registered_failed {ctx} "
                    f"unlocked=false pruned=0 retried=0 reason={reason}")
        return {"ok": False, "unlocked": False, "pruned": 0, "stderr": reason}
    pruned = _prune_worktree_registrations(base, token=token)
    if not baseline_checkout:
        _br = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                        f"refs/heads/{branch}"], token=token)
        branch_reused = _br is not None and _br.returncode == 0
    log.warning(f"repogit workspace.worktree_missing_registered_replay {ctx} "
                f"locked={bool(_ul.get('locked'))} "
                f"unlocked={bool(_ul.get('unlocked'))} pruned={pruned} "
                f"branch_reused={branch_reused} retried=1")
    r = _replay_worktree_add(base, issue_dir, branch, base_branch, branch_reused,
                             baseline_checkout=baseline_checkout, token=token)
    if r is not None and r.returncode == 0:
        log.warning(f"repogit workspace.worktree_missing_registered_recovered {ctx} "
                    f"pruned={pruned} retried=1")
        return {"ok": True, "unlocked": bool(_ul.get("unlocked")),
                "pruned": pruned, "stderr": ""}
    stderr = ((r.stderr if r is not None else "git exec failed") or "")[:300]
    log.warning(f"repogit workspace.worktree_missing_registered_failed {ctx} "
                f"pruned={pruned} retried=1 stderr={stderr}")
    return {"ok": False, "unlocked": bool(_ul.get("unlocked")),
            "pruned": pruned, "stderr": stderr}


def _ensure_baseline_tracking_ref(issue_dir: str, base: str, base_branch: str,
                                  token: str = "") -> str:
    ref = f"refs/remotes/origin/{base_branch}"
    target = f"{ref}^{{commit}}"
    probe = _run_git(["-C", issue_dir, "rev-parse", "--verify", "--quiet", target],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if probe is not None and probe.returncode == 0:
        return ""
    sources = (
        (base, ref, "base-remote"),
        (base, f"refs/heads/{base_branch}", "base-head"),
    )
    for repo_dir, src_ref, label in sources:
        if not repo_dir:
            continue
        got = _run_git(["-C", repo_dir, "rev-parse", "--verify", "--quiet",
                        f"{src_ref}^{{commit}}"], token=token,
                       timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if got is None or got.returncode != 0:
            continue
        sha = (got.stdout or "").strip()
        if not sha:
            continue
        upd = _run_git(["-C", issue_dir, "update-ref", ref, sha],
                       token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if upd is not None and upd.returncode == 0:
            log.warning(f"issue5139: repaired missing baseline ref {ref} "
                        f"path={issue_dir} source={label} sha={sha[:12]}")
            return ""
        _err = ((upd.stderr if upd is not None else "git exec failed") or "").strip()
        log.warning(f"issue5139: repair baseline ref failed {ref} "
                    f"path={issue_dir} source={label}: {_err[:200]}")
        break
    return (f"baseline ref {ref} missing and not repairable "
            f"(base={base or '-'} branch={base_branch})")


def _recover_worktree_already_exists(repo_key: str, issue_dir: str, base: str,
                                      branch: str, base_branch: str,
                                      branch_reused: bool, token: str = "") -> bool:
    backup = issue_dir + ".grape-collide-backup"
    try:
        if os.path.isdir(backup):
            _prev_stale = f"{backup}.stale-{_utc_stamp()}"
            try:
                os.rename(backup, _prev_stale)
                log.warning(f"repogit: previous collided-asset backup quarantined "
                            f"{repo_key}: {backup} -> {_prev_stale}")
            except OSError as e:
                log.warning(f"repogit: quarantine previous collided-asset backup failed "
                            f"{repo_key}: {e}")
        _pre_absent = not os.path.isdir(issue_dir)
        moved = False
        if _pre_absent:
            moved = True
            log.warning(f"repogit: worktree target already moved aside by preflight, "
                        f"replay after prune {repo_key}: {issue_dir}")
        else:
            try:
                os.rename(issue_dir, backup)
                moved = True
                log.warning(f"repogit: worktree target occupied by non-git assets "
                            f"(no .git), moved aside for rebuild {repo_key}: "
                            f"{issue_dir} -> {backup}")
            except OSError as e:
                log.warning(f"repogit: move occupied dir aside failed, fallback to "
                           f"session gitdir {repo_key}: {e}")
        if moved:
            _unlock_worktree_registration(base, issue_dir, token=token)
            _prune_worktree_registrations(base, token=token)
            r = _replay_worktree_add(base, issue_dir, branch, base_branch,
                                     branch_reused, token=token)
            if r is not None and r.returncode == 0:
                if not _pre_absent:
                    _merge_collided_assets(backup, issue_dir)
                log.warning(f"repogit: worktree rebuilt after already-exists "
                            f"collision {repo_key}: {issue_dir} "
                            f"(assets merged back)")
                return True
            _re_err = ((r.stderr if r is not None else "git exec failed") or "")[:200]
            log.warning(f"repogit: worktree re-add after collision failed, "
                        f"rollback {repo_key}: {_re_err}")
            if not _pre_absent:
                try:
                    if os.path.isdir(issue_dir):
                        shutil.rmtree(issue_dir, ignore_errors=True)
                    os.rename(backup, issue_dir)
                except OSError as e:
                    log.warning(f"repogit: rollback collided dir failed {repo_key}: {e}")
        if _create_worktree_with_session_gitdir(
                repo_key, issue_dir, base, branch, base_branch, token=token):
            if os.path.isdir(backup):
                _merge_collided_assets(backup, issue_dir)
            log.warning(f"repogit: worktree recovered via session gitdir after "
                        f"already-exists collision {repo_key}: {issue_dir}")
            return True
        return False
    except Exception as e:
        log.warning(f"repogit: already-exists recovery failed {repo_key}: {e}")
        return False


_STASH_ENV_KEYS = ("GRAPE_GIT_STASH_REF", "GRAPE_GIT_STASH_SCOPE",
                   "GRAPE_GIT_STASH_DISABLED", "GRAPE_GIT_STASH_DISABLED_REASON")

_PRESET_ENV_KEYS = ("GRAPE_GIT_PRESET_RELOCATE_FAILED",
                    "GRAPE_GIT_PRESET_RELOCATE_ERROR")


def _clear_stash_env(env: dict) -> None:
    for _k in _STASH_ENV_KEYS:
        env.pop(_k, None)


def _clear_preset_env(env: dict) -> None:
    for _k in _PRESET_ENV_KEYS:
        env.pop(_k, None)


WORKTREE_DIR_ENV = "GRAPE_WORKTREE_DIR"
WORKTREE_CHECK_ENV = "GRAPE_GIT_WORKTREE_CHECK"
WORKTREE_CHECK_REASON_ENV = "GRAPE_GIT_WORKTREE_CHECK_REASON"
_WORKTREE_ENV_KEYS = ("GRAPE_GIT_DIR", WORKTREE_DIR_ENV,
                      WORKTREE_CHECK_ENV, WORKTREE_CHECK_REASON_ENV)


def _clear_worktree_env(env: dict) -> None:
    for _k in _WORKTREE_ENV_KEYS:
        env.pop(_k, None)
    env["GRAPE_GIT_DIR"] = ""
    env[WORKTREE_DIR_ENV] = ""


def _inject_worktree_env(env: dict, wt: str) -> None:
    root = os.path.abspath(wt) if wt else ""
    env["GRAPE_GIT_DIR"] = root
    env[WORKTREE_DIR_ENV] = root


def worktree_checkout_selfcheck(worktree_dir: str, injected_dir: str = "",
                                token: str = "") -> dict:
    wt = os.path.abspath(worktree_dir) if worktree_dir else ""
    injected = os.path.abspath(injected_dir) if injected_dir else wt
    out = {"ok": False, "state": "missing", "inside": False,
           "worktree": wt, "injected": injected, "gitdir": "", "reason": ""}
    if not wt or not os.path.isdir(wt):
        out["reason"] = f"worktree dir missing: {wt or '<empty>'}"
        return out
    gitdir = resolve_gitdir(wt)
    out["gitdir"] = gitdir
    inside = ""
    if injected and os.path.isdir(injected):
        r = _run_git(["-C", injected, "rev-parse", "--is-inside-work-tree"],
                     token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if r is not None and r.returncode == 0:
            inside = (r.stdout or "").strip().lower()
    if inside == "true":
        out.update(ok=True, state="ok", inside=True)
        return out
    if gitdir and os.path.isfile(os.path.join(gitdir, "HEAD")):
        out.update(ok=True, state="recovered", inside=False,
                   reason=(f"rev-parse --is-inside-work-tree false for injected root "
                           f"{injected or '<empty>'}; case dir resolves a valid "
                           f"worktree gitdir {gitdir}"))
        return out
    out["reason"] = (f"not a worktree: rev-parse false for injected root "
                     f"{injected or '<empty>'}, gitdir={gitdir or '-'}")
    return out


def _inject_worktree_check_env(env: dict, check: dict) -> None:
    state = (check or {}).get("state") or "missing"
    env[WORKTREE_CHECK_ENV] = state if state in ("ok", "recovered") else "failed"
    env[WORKTREE_CHECK_REASON_ENV] = (check or {}).get("reason") or ""


def _preset_prompt_block(reason: str, gitdir: str) -> str:
    if not (reason or "").strip():
        return ""
    return (
        "\n\n[grape runtime] WARNING: preset worktree gitdir relocation to the session "
        f"git dir failed (reason: {reason}). The git dir remains inside the shared "
        f"codebase ({gitdir or '?'}). This process can write to it, but the session "
        "sandbox may mount that volume read-only, so `grape git fetch/commit/push` may "
        "still fail with `Read-only file system`. Machine-readable: "
        "GRAPE_GIT_PRESET_RELOCATE_FAILED=true.\n")


def _stash_prompt_block(status: dict) -> str:
    if not (status or {}).get("stash_disabled"):
        return ""
    reason = status.get("stash_reason") or "refs/stash not safely writable"
    return (
        "\n\n[grape runtime] NOTE: git stash is DISABLED for this worktree "
        f"(reason: {reason}). Do NOT run `grape git stash push`: it can clear the "
        "worktree before the record is durable and lose local changes. Save work with "
        "`grape git diff > /tmp/wip.patch` (and `grape git diff --cached > "
        "/tmp/wip-staged.patch` for staged content), then restore with `git apply`. "
        "Machine-readable: GRAPE_GIT_STASH_DISABLED=true.\n"
    )


def _inject_stash_env(env: dict, status: dict, wt: str, token: str = "") -> None:
    _clear_stash_env(env)
    status = status or {}
    if status.get("stash_disabled"):
        env["GRAPE_GIT_STASH_DISABLED"] = "true"
        env["GRAPE_GIT_STASH_DISABLED_REASON"] = status.get("stash_reason") or ""
        return
    if not status.get("writable") or not wt:
        return
    ctx = resolve_git_context(wt, token=token)
    if ctx.get("stash_ref"):
        env["GRAPE_GIT_STASH_REF"] = ctx["stash_ref"]
        env["GRAPE_GIT_STASH_SCOPE"] = ("worktree"
                                        if status.get("mode") == "relocated"
                                        else "shared")


def inject_git_write_context(task: dict, env: dict, prompt: str,
                             token: str = "") -> tuple:
    try:
        _clear_preset_env(env)
        rk = (task or {}).get("repo_key") or ""
        ag = (task or {}).get("agent_type") or ""
        if not rk or not is_git_agent(ag):
            for _k in _REPO_MISMATCH_ENVS:
                env.pop(_k, None)
            return prompt, {}
        env.pop(DELIVERY_CLONE_ENV, None)
        env.pop(DELIVERY_CLONE_REASON_ENV, None)
        num = issue_num_from((task or {}).get("issue_id") or "")
        refused = degrade_refused(rk, issue_num=num, agent_type=ag)
        if refused:
            _clear_stash_env(env)
            _clear_worktree_env(env)
            env["GRAPE_GIT_WRITABLE"] = "false"
            env.pop("GRAPE_GIT_READONLY", None)
            env.pop("GRAPE_GIT_READONLY_REASON", None)
            env["GRAPE_GIT_WORKSPACE_MISSING"] = "true"
            env["GRAPE_GIT_WORKSPACE_CONFLICT"] = "true"
            env["GRAPE_GIT_WORKSPACE_CONFLICT_REASON"] = refused.get("reason") or ""
            _refused_code = refused.get("code")
            env["GRAPE_GIT_WORKSPACE_ERROR_CODE"] = _refused_code
            _locked_hint = (
                "; manual recovery: git worktree unlock <path> && git worktree prune"
                if _refused_code == WORKSPACE_WORKTREE_LOCKED else "")
            status = {"writable": False, "mode": "conflict",
                      "gitdir": "", "common_dir": "",
                      "reason": refused.get("reason") or "",
                      "hint": ("workspace build refused to degrade: "
                               f"error_code={_refused_code}")}
            block = (
                "\n\n[grape runtime] ERROR: workspace build REFUSED to degrade "
                f"(error_code={_refused_code}: "
                f"{status['reason'] or 'worktree target conflict'}{_locked_hint}). "
                "This is NOT a read-only session and must NOT be reported as one: the "
                "workspace never got a usable git dir. Report the conflict error and stop "
                "git work (machine-readable: GRAPE_GIT_WRITABLE=false, "
                "GRAPE_GIT_WORKSPACE_CONFLICT=true).\n"
            )
            return prompt + block, status
        wt = (task or {}).get("worktree_dir") or ""
        if not wt and num:
            wt = issue_dir_for(rk, ag, num, pr_number=(task or {}).get("pr_number") or "")
        if not wt or not os.path.isdir(wt):
            _clear_worktree_env(env)
            return prompt, {}
        binding = repo_binding_status(rk, wt)
        if not binding.get("ok"):
            _clear_stash_env(env)
            for _k in _REPO_MISMATCH_ENVS:
                env.pop(_k, None)
            env["GRAPE_GIT_WRITABLE"] = "false"
            _clear_worktree_env(env)
            env[REPO_MISMATCH_ENV] = "true"
            env[REPO_MISMATCH_REASON_ENV] = binding.get("reason") or ""
            env[REPO_MISMATCH_EXPECTED_ENV] = binding.get("expected") or ""
            env[REPO_MISMATCH_ACTUAL_ENV] = binding.get("actual") or ""
            env.pop("GRAPE_GIT_READONLY", None)
            env.pop("GRAPE_GIT_READONLY_REASON", None)
            env.pop("GRAPE_GIT_WORKSPACE_MISSING", None)
            env.pop("GRAPE_GIT_WORKSPACE_MISSING_REASON", None)
            binding.update(writable=False, mode="repo_mismatch",
                           gitdir="", hint=repo_binding_message(binding))
            block = (
                "\n\n[grape runtime] ERROR: session working directory is NOT the task "
                f"repository: expected={binding.get('expected') or '?'} "
                f"actual={binding.get('actual') or 'unknown'} "
                f"cwd={binding.get('workdir') or '?'}. "
                "This is NOT a read-only session and NOT a missing credential: do NOT run "
                "git analysis/commit/push here. Git credential injection is scoped to the "
                "task repository, so running git inside this foreign working directory "
                "surfaces a misleading 403 `repo scope mismatch`. "
                "Report this mismatch instead of a read-only conclusion "
                "(machine-readable: GRAPE_GIT_WRITABLE=false, "
                "GRAPE_GIT_REPO_MISMATCH=true).\n"
            )
            return prompt + block, binding
        for _k in _REPO_MISMATCH_ENVS:
            env.pop(_k, None)
        _prefer_session = False
        if not is_inspector_agent(ag):
            _pre_gitdir = resolve_gitdir(wt)
            if (gitdir_in_shared_base(rk, _pre_gitdir)
                    and probe_git_write(_pre_gitdir)[0]):
                _prefer_session = True
        if _prefer_session:
            status = ensure_worktree_git_writable(
                rk, wt, token=token, prefer_session=True)
        else:
            status = ensure_worktree_git_writable(rk, wt, token=token)
        _inject_worktree_env(env, wt)
        _wt_check = worktree_checkout_selfcheck(
            wt, injected_dir=env.get(WORKTREE_DIR_ENV) or "", token=token)
        if _wt_check.get("state") == "missing" and status.get("writable"):
            log.warning(f"repogit: worktree self-check failed, degrade to missing "
                        f"{rk}: wt={wt} reason={_wt_check.get('reason') or '-'}")
            status.update(writable=False, mode="missing",
                          reason=(_wt_check.get("reason")
                                  or "worktree checkout self-check failed"),
                          reason_code="worktree_selfcheck_missing")
        elif _wt_check.get("state") == "recovered":
            log.warning(f"repogit: worktree self-check recovered "
                        f"{rk}: wt={wt} gitdir={_wt_check.get('gitdir') or '-'} "
                        f"(rev-parse false for injected root; case dir is a valid "
                        f"worktree — not absent)")
        _inject_worktree_check_env(env, _wt_check)
        env["GRAPE_GIT_WRITABLE"] = "true" if status.get("writable") else "false"
        env["GRAPE_GIT_DIR_MODE"] = (status.get("gitdir_mode")
                                      or status.get("mode") or "")
        _inject_stash_env(env, status, wt, token=token)
        _status_gitdir = status.get("gitdir") or resolve_gitdir(wt) or ""
        _preset_residual = gitdir_in_shared_base(rk, _status_gitdir)
        _preset_fail_reason = (status.get("preset_gitdir_relocation_error") or "").strip()
        _preset_failed = _preset_residual and (
            bool(status.get("preset_gitdir_relocation_failed"))
            or bool(_preset_fail_reason))
        if not _preset_failed and wt and _preset_residual:
            _preset_marker = _read_workspace_marker(wt)
            if _preset_marker.get("preset_gitdir_relocation_failed"):
                _preset_failed = True
                _preset_fail_reason = (
                    _preset_marker.get("preset_gitdir_relocation_error") or "").strip()
        if _preset_failed:
            env["GRAPE_GIT_PRESET_RELOCATE_FAILED"] = "true"
            env["GRAPE_GIT_PRESET_RELOCATE_ERROR"] = _preset_fail_reason or "unknown"
        _preset_block = _preset_prompt_block(
            _preset_fail_reason if _preset_failed else "", _status_gitdir)
        if status.get("writable"):
            env.pop("GRAPE_GIT_READONLY", None)
            env.pop("GRAPE_GIT_READONLY_REASON", None)
            env.pop("GRAPE_GIT_READONLY_REASON_CODE", None)
            try:
                _br = _run_git(["-C", wt, "rev-parse", "--abbrev-ref", "HEAD"],
                               token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
                _branch = ((_br.stdout or "").strip()
                           if _br is not None and _br.returncode == 0 else "")
                if _branch and _branch != "HEAD":
                    from src.domains.runtime.engine.branch_guard import (
                        reconcile_remote_tracking_ref)
                    _lease = reconcile_remote_tracking_ref(
                        rk, _branch, wt, token=token)
                    status["lease"] = _lease
                    if _lease.get("applicable") and not _lease.get("aligned"):
                        prompt = prompt + (
                            "\n\n[grape runtime] NOTE: push lease baseline could not be "
                            "aligned with the real remote ref "
                            f"({_lease.get('reason') or 'unknown'}). If "
                            "`grape git push --force-with-lease` reports `stale info`, retry "
                            f"with an explicit lease: {_lease.get('hint') or ''}\n")
            except Exception as _lease_e:
                log.warning(f"repogit: align push lease baseline failed {wt}: {_lease_e}")
            return prompt + _stash_prompt_block(status) + _preset_block, status
        if status.get("mode") == "missing":
            env.pop("GRAPE_GIT_READONLY", None)
            env.pop("GRAPE_GIT_READONLY_REASON", None)
            env.pop("GRAPE_GIT_READONLY_REASON_CODE", None)
            env["GRAPE_GIT_WORKSPACE_MISSING"] = "true"
            env["GRAPE_GIT_WORKSPACE_MISSING_REASON"] = status.get("reason") or ""
            env["GRAPE_GIT_DIR"] = ""
            env[WORKTREE_DIR_ENV] = ""
            block = (
                "\n\n[grape runtime] ERROR: workspace git dir is MISSING "
                f"({status.get('gitdir') or '?'}: {status.get('reason') or 'unknown'}). "
                "This is NOT a read-only session: the workspace baseline was never created. "
                "Do NOT deliver a read-only conclusion; report this error "
                "(machine-readable: GRAPE_GIT_WRITABLE=false, GRAPE_GIT_WORKSPACE_MISSING=true).\n"
            )
            return prompt + block, status
        env["GRAPE_GIT_READONLY"] = "true"
        env["GRAPE_GIT_READONLY_REASON"] = status.get("reason") or ""
        env["GRAPE_GIT_READONLY_REASON_CODE"] = status.get("reason_code") or ""
        _ro_branch = ""
        try:
            _br = _run_git(["-C", wt, "rev-parse", "--abbrev-ref", "HEAD"],
                           token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
            _ro_branch = ((_br.stdout or "").strip()
                          if _br is not None and _br.returncode == 0 else "")
        except Exception:
            _ro_branch = ""
        _fb_block = ""
        _fb_base = (env.get("GRAPE_WORK_BRANCH") or "").strip()
        try:
            _fb = create_task_private_clone(
                rk, wt, branch=_ro_branch, base_branch=_fb_base, token=token)
        except Exception as _fb_e:
            _fb = {"ok": False, "reason": f"delivery clone exception: {_fb_e}"}
            log.warning(f"repogit: task-private delivery clone failed {rk}: {_fb_e}")
        if _fb.get("ok"):
            env[DELIVERY_CLONE_ENV] = _fb.get("dir") or ""
            env[DELIVERY_CLONE_REASON_ENV] = status.get("reason") or ""
            status["delivery_clone"] = _fb
            _fb_block = (
                "\n\n[grape runtime] FALLBACK DELIVERY CLONE: a task-private writable clone "
                f"is ready at {_fb.get('dir')} (branch {_fb.get('branch') or '?'}). Use it for "
                "write-type work (add/commit/fetch/push -> PR); its origin points at the real "
                "remote so `grape git push` uses the existing credential injection. "
                f"Machine-readable: {DELIVERY_CLONE_ENV}={_fb.get('dir')}.\n")
        elif _fb.get("reason"):
            env[DELIVERY_CLONE_REASON_ENV] = _fb.get("reason")
            log.warning(f"repogit: task-private delivery clone unavailable {rk}: "
                        f"{_fb.get('reason')}")
        _degrade_hint = (status.get("hint") or "").strip()
        if not _degrade_hint:
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    readonly_gitdir_degradation_hint)
                _degrade_hint = readonly_gitdir_degradation_hint(
                    status.get("gitdir") or "", status.get("reason") or "")
            except Exception:
                _degrade_hint = (
                    "Degradation path: migrate to a session-writable git dir via "
                    "ensure_worktree_git_writable, or clone into a controlled writable "
                    "directory, rebase onto the real remote baseline, then push to the PR "
                    "head with an explicit lease baseline (Issue #4972).")
        env["GRAPE_GIT_STASH_DISABLED"] = "true"
        env["GRAPE_GIT_STASH_DISABLED_REASON"] = status.get("reason") or ""
        block = (
            "\n\n[grape runtime] NOTE: READ-ONLY git session: the gitdir exists but is not "
            "writable (a missing gitdir is reported separately as a workspace error, not as "
            "read-only). "
            f"{_degrade_hint} "
            "grape git config/fetch/commit/push stay unavailable until a writable git "
            "directory is available; write-type work must follow the degradation path above. "
            "Do NOT retry git add/commit/fetch/push in this read-only worktree: every write "
            "attempt fails with EROFS/EACCES/EPERM, and retries waste the session without "
            "changing the "
            "mount semantics. Issue #5492: switch to the provided writable target (delivery "
            "clone if present) and perform git writes there exactly once. "
            "Machine-readable context: GRAPE_GIT_WRITABLE=false, GRAPE_GIT_READONLY=true.\n"
        )
        block += _fb_block
        block += _stash_prompt_block(
            {"stash_disabled": True, "stash_reason": status.get("reason") or ""})
        block += _preset_block
        return prompt + block, status
    except Exception as e:
        log.warning(f"repogit: git write context inject failed: {e}")
        return prompt, {}


def describe_git_write_mode(status: dict) -> tuple:
    status = status or {}
    mode = status.get("mode") or ""
    reason = status.get("reason") or ""
    if mode == "conflict":
        return "error", (f"workspace refuse degrade ({WORKSPACE_WORKTREE_CONFLICT}), "
                         f"error_code={WORKSPACE_WORKTREE_CONFLICT} reason={reason or '-'} "
                         f"read_only_marked=false")
    if mode == "missing":
        return "error", (f"workspace git dir missing (not read-only), reason={reason or '-'} "
                         f"read_only_marked=false")
    return "warning", f"git worktree is read-only ({reason or '-'}), read-only mode marked"


DELIVERY_HEAD_CHECK_VERIFIED = "verified"
DELIVERY_HEAD_CHECK_DEGRADED_READONLY = "degraded_readonly"
DELIVERY_HEAD_CHECK_DEGRADED_UNVERIFIED = "degraded_unverified"
DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE = "degraded"
DELIVERY_ALT_OBJECT_PRESENT = "object_present_checkout_blocked"
DELIVERY_ALT_OBJECT_MISSING = "object_missing_api_ref"
DELIVERY_ALT_API_ONLY = "api_only"
DELIVERY_REASON_READONLY_UNREFRESHABLE = "readonly_unrefreshable"
DELIVERY_REASON_PR_QUERY_FAILED = "pr_query_failed"
DELIVERY_REASON_NO_WORKTREE = "no_worktree"
DELIVERY_REASON_UNREFRESHABLE = "delivery_head_unrefreshable"
DELIVERY_REASON_HEAD_DIVERGED = "delivery_head_diverged"

DELIVERY_ALTERNATIVE_KIND_ENV = "GRAPE_DELIVERY_ALTERNATIVE_KIND"
DELIVERY_HEAD_CHECK_ENV = "GRAPE_DELIVERY_HEAD_CHECK"
DELIVERY_DEGRADED_REASON_ENV = "GRAPE_DELIVERY_DEGRADED_REASON"

DELIVERY_TREE_ENV = "GRAPE_DELIVERY_TREE"
DELIVERY_ALIGN_ENV = "GRAPE_DELIVERY_ALIGN"
DELIVERY_ALIGN_ALIGNED = "aligned"
DELIVERY_ALIGN_READONLY = "readonly"
DELIVERY_ALIGN_DIRTY_SKIP = "dirty_skip"
DELIVERY_ALIGN_NO_WORKTREE = "no_worktree"
DELIVERY_ALIGN_UNVERIFIED = "unverified"
DELIVERY_HEAD_CHECK_DEGRADED_DIRTY = "degraded_dirty"
DELIVERY_TREE_MANIFEST = ".grape-delivery-tree.json"


def _delivery_tree_dir(wt_dir: str, sha: str) -> str:
    parent = os.path.dirname((wt_dir or "").rstrip("/"))
    if not parent:
        parent = tempfile.gettempdir()
    return os.path.join(parent, "delivery-tree", (sha or "")[:12])


def _tree_rel_path(base: str, raw) -> str:
    path = str(raw or "").replace("\\", "/").strip("/")
    if not path:
        return ""
    if base and (path == base or path.startswith(base + "/")):
        return path
    return (f"{base}/{path}" if base else path).strip("/")


def _safe_tree_target(root: str, rel: str) -> str | None:
    norm = os.path.normpath(rel or "")
    if not norm or norm == "." or os.path.isabs(norm) or norm.split(os.sep)[0] == "..":
        return None
    target = os.path.normpath(os.path.join(root, norm))
    if not (target == root or target.startswith(root + os.sep)):
        return None
    return target


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _write_delivery_git_head(root: str, sha: str) -> str:
    git_dir = os.path.join(root, ".git")
    os.makedirs(git_dir, exist_ok=True)
    os.makedirs(os.path.join(git_dir, "objects"), exist_ok=True)
    os.makedirs(os.path.join(git_dir, "refs"), exist_ok=True)
    with open(os.path.join(git_dir, "HEAD"), "w", encoding="utf-8") as f:
        f.write(f"{sha}\n")
    with open(os.path.join(git_dir, "config"), "w", encoding="utf-8") as f:
        f.write("[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
    return git_dir


def _materialized_head(root: str) -> str:
    r = _run_git(["-C", root, "rev-parse", "HEAD"], timeout=30)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def materialize_delivery_tree(repo_key: str, sha: str, target_dir: str,
                              token: str = "", pr_number="") -> dict:
    sha = (sha or "").strip()
    target = os.path.abspath(str(target_dir or ""))
    out = {"ok": False, "sha": sha, "dir": target, "files": 0, "bytes": 0,
           "content_digest": "", "skipped": 0, "content_verified": False,
           "measured_sha": "", "reason": "", "live_head_sha": "",
           "head_drift": False}
    if not repo_key or not sha:
        out["reason"] = "no_delivery_sha"
        return out
    if not target:
        out["reason"] = "no_target_dir"
        return out
    if not token:
        out["reason"] = "no_token"
        return out
    if str(pr_number or "").strip():
        try:
            live = resolve_pr_head_from_api(repo_key, pr_number, token=token)
        except Exception:
            live = {}
        live_sha = str((live or {}).get("sha") or "").strip()
        if live_sha:
            out["live_head_sha"] = live_sha
            out["head_drift"] = bool(live_sha != sha)
    manifest_path = os.path.join(target, DELIVERY_TREE_MANIFEST)
    if os.path.isdir(target) and os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}
        if str(old.get("sha") or "") == sha:
            out.update(ok=True, files=int(old.get("files") or 0),
                       bytes=int(old.get("bytes") or 0),
                       content_digest=str(old.get("content_digest") or ""),
                       skipped=int(old.get("skipped") or 0),
                       content_verified=bool(old.get("content_verified")),
                       measured_sha=str(old.get("measured_sha") or sha),
                       reason="already_materialized")
            return out
    if os.path.isdir(target) and os.listdir(target):
        out["reason"] = "dir_not_empty"
        return out
    from src.domains.runtime.vcs.api_client import create_client
    try:
        client = create_client(repo_key, token)
    except Exception as e:
        out["reason"] = f"client_failed:{e}"
        return out
    tmp = f"{target}.tmp-{os.getpid()}-{int(time.time() * 1000)}"
    stats = {"n": 0, "bytes": 0, "skipped": 0, "lines": []}
    try:
        os.makedirs(tmp, exist_ok=True)
        _walk_materialize_tree(client, sha, tmp, stats)
        if stats["n"] == 0:
            raise RuntimeError("materialized tree has no files")
        digest = hashlib.sha256(
            "\n".join(sorted(stats["lines"])).encode("utf-8")).hexdigest()
        _write_delivery_git_head(tmp, sha)
        manifest = {"sha": sha, "files": stats["n"], "bytes": stats["bytes"],
                    "content_digest": digest, "content_verified": stats["skipped"] == 0,
                    "skipped": stats["skipped"], "repo_key": repo_key,
                    "pr_number": str(pr_number or ""),
                    "measured_sha": _materialized_head(tmp) or sha}
        with open(os.path.join(tmp, DELIVERY_TREE_MANIFEST), "w",
                  encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        if os.path.isdir(target):
            os.rmdir(target)
        os.replace(tmp, target)
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        out["reason"] = f"materialize_failed:{e}"[:300]
        log.warning(f"repogit delivery tree materialize failed repo={repo_key} "
                    f"sha={sha[:12]} dir={target}: {e}")
        return out
    measured = _materialized_head(target)
    out.update(ok=True, files=stats["n"], bytes=stats["bytes"],
               content_digest=digest,
               content_verified=stats["skipped"] == 0,
               skipped=stats["skipped"], measured_sha=measured or "")
    log.info(f"repogit delivery tree materialized repo={repo_key} sha={sha[:12]} "
             f"dir={target} files={stats['n']} verified={out['content_verified']} "
             f"measured={measured[:12] or '-'} drift={out['head_drift']}")
    return out


def _delivery_tree_fallback(issue_dir: str, repo_key: str, sha: str, token: str,
                            pr_number="", align: str = "") -> dict:
    want = align or DELIVERY_ALIGN_UNVERIFIED
    if not (repo_key and sha):
        return {"align": DELIVERY_ALIGN_UNVERIFIED,
                "tree": "", "tree_error": "no_repo_or_sha"}
    target = _delivery_tree_dir(issue_dir, sha)
    res = materialize_delivery_tree(repo_key, sha, target, token=token,
                                    pr_number=pr_number)
    if res.get("ok") and res.get("content_verified"):
        return {"align": want, "tree": res.get("dir") or target,
                "tree_files": int(res.get("files") or 0),
                "tree_measured_sha": res.get("measured_sha") or "",
                "tree_content_digest": res.get("content_digest") or "",
                "tree_verified": True}
    if res.get("ok"):
        return {"align": DELIVERY_ALIGN_UNVERIFIED, "tree": "",
                "tree_files": int(res.get("files") or 0),
                "tree_skipped": int(res.get("skipped") or 0),
                "tree_error": "tree_not_content_verified"}
    return {"align": DELIVERY_ALIGN_UNVERIFIED, "tree": "",
            "tree_error": str(res.get("reason") or "materialize_failed")[:200]}


def _walk_materialize_tree(client, sha: str, root: str, stats: dict) -> None:
    stack = [(sha, "")]
    seen: set = set()
    while stack:
        tree_sha, base = stack.pop()
        if not tree_sha or (tree_sha, base) in seen:
            continue
        seen.add((tree_sha, base))
        page = 1
        prev_keys: set = set()
        while True:
            try:
                data = client.get_tree(tree_sha, page=page, per_page=100)
            except TypeError:
                data = client.get_tree(tree_sha)
            if isinstance(data, dict):
                if data.get("unsupported"):
                    raise RuntimeError("tree api unsupported for this provider")
                if data.get("error"):
                    raise RuntimeError(f"tree api error: {data.get('error')}")
                if data.get("truncated"):
                    raise RuntimeError("tree api truncated; tree incomplete")
                entries = data.get("tree")
                if entries is None:
                    entries = data.get("entries")
                if entries is None:
                    raise RuntimeError("tree api response missing entries")
            elif isinstance(data, list):
                entries = data
            else:
                raise RuntimeError(
                    f"tree api unexpected response type {type(data).__name__}")
            if not isinstance(entries, list):
                raise RuntimeError("tree api entries is not a list")
            if not entries:
                break
            new_keys = set()
            blob_items = []
            for e in entries:
                if not isinstance(e, dict):
                    continue
                name = e.get("path") or e.get("name") or ""
                kind = str(e.get("type") or "").lower()
                rel = _tree_rel_path(base, name)
                entry_sha = str(e.get("sha") or e.get("id") or "").strip()
                key = (rel, kind, entry_sha)
                if key in prev_keys:
                    continue
                new_keys.add(key)
                if kind == "tree":
                    if rel:
                        stack.append((entry_sha, rel))
                    continue
                if kind and kind not in ("blob", "file"):
                    stats["skipped"] += 1
                    continue
                if not rel or not entry_sha:
                    raise RuntimeError(f"tree entry missing path/sha: {e!r}"[:300])
                target = _safe_tree_target(root, rel)
                if target is None:
                    raise RuntimeError(f"unsafe tree path rejected: {rel!r}")
                blob_items.append((rel, entry_sha, e.get("size"),
                                   str(e.get("mode") or ""), target))
            if blob_items:
                import os as _b2_os
                _max_w = int(_b2_os.environ.get("GRAPE_LEDGER_MAX_WORKERS", "8") or "8")
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(
                        max_workers=min(_max_w, len(blob_items))) as pool:
                    blobs = list(pool.map(
                        lambda item: client.get_blob_bytes(item[1]), blob_items))
                for (rel, entry_sha, size, mode, target), blob in zip(blob_items, blobs):
                    blob = blob or b""
                    try:
                        size_n = int(size) if size is not None else None
                    except (TypeError, ValueError):
                        size_n = None
                    if not blob and size_n:
                        raise RuntimeError(
                            f"blob content missing: {rel} ({entry_sha[:12]})")
                    actual = _git_blob_sha(blob)
                    if actual != entry_sha:
                        raise RuntimeError(
                            f"blob content mismatch: {rel} expected "
                            f"{entry_sha[:12]} got {actual[:12]}")
                    os.makedirs(os.path.dirname(target) or root, exist_ok=True)
                    with open(target, "wb") as f:
                        f.write(blob)
                    if mode in ("100755", "755"):
                        try:
                            os.chmod(target, 0o755)
                        except OSError:
                            pass
                    stats["n"] += 1
                    stats["bytes"] += len(blob)
                    stats["lines"].append(f"{rel}\0{mode}\0{entry_sha}")
            if not new_keys or len(entries) < 100:
                break
            prev_keys |= new_keys
            page += 1

def _readonly_degrade(base: str, sha: str, *, ref: str = "", old_sha: str = "",
                      new_sha: str = "", token: str = "") -> dict:
    if _delivery_commit_present(base, sha, token=token):
        alternative = f"git show {sha}:<path>（repogit.read_file_at_sha）"
        alt_kind = DELIVERY_ALT_OBJECT_PRESENT
    else:
        alternative = f"VCS API ref={sha} 读取文件（repogit.read_file_at_ref_via_api）"
        alt_kind = DELIVERY_ALT_OBJECT_MISSING
    deg = _delivery_info(sha=sha, aligned=False, old_sha=old_sha,
                         new_sha=new_sha, reason=DELIVERY_REASON_READONLY_UNREFRESHABLE,
                         ref=ref)
    deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_READONLY
    deg["alternative"] = alternative
    deg["alternative_kind"] = alt_kind
    return deg


def _align_inspector_delivery(issue_dir: str, base: str, issue_num, delivery_branch: str,
                              delivery_info=None, token: str = "",
                              delivery_sha: str = "", delivery_ref: str = "",
                              pr_number="", repo_key: str = "",
                              strict_delivery: bool = True,
                              branch_missing: bool = False,
                              event_seq=None, anchor_attempt: int = 0) -> dict:
    info = _delivery_info(ref=(delivery_ref or delivery_branch or ""))
    if not (delivery_branch or delivery_info is not None or delivery_sha or pr_number):
        return info
    injected = (delivery_sha or "").strip()
    expected = injected
    _ref = (delivery_ref or "").strip()
    strict = bool(strict_delivery and (expected or pr_number))
    api_reason = ""
    pr_query_failed = False
    live_verified = False
    sha_source = ""
    from src.domains.runtime.engine import review_anchor as _ra
    anchor = {"injected_sha": injected, "live_sha": "", "drift": False,
              "anchor_expected_sha": injected, "anchor_actual_sha": "",
              "anchor_drift": False,
              "anchor_redispatch_count": int(anchor_attempt or 0)}
    _head_diverged = False
    if pr_number and strict_delivery:
        _pr_head = resolve_pr_head_from_api(repo_key, pr_number, token=token)
        _live_sha = (_pr_head.get("sha") or "").strip()
        _live_ref = (_pr_head.get("ref") or "").strip()
        api_reason = _pr_head.get("reason") or ""
        pr_query_failed = str(api_reason).startswith(DELIVERY_REASON_PR_QUERY_FAILED)
        _authority_sha = _live_sha
        _reconcile = {}
        if _live_sha and not pr_query_failed:
            def _read_live_tip():
                try:
                    from src.api.git_repo_api import resolve_live_pr_head_tip
                    return resolve_live_pr_head_tip(
                        repo_key, pr_number, token=token) or {}
                except Exception as _te:
                    log.warning(
                        f"repogit delivery branch tip unresolved issue={issue_num} "
                        f"pr=#{pr_number}: {_te}")
                    return {}

            def _recheck_sources():
                _tip2 = _read_live_tip()
                try:
                    _pulls2 = resolve_pr_head_from_api(
                        repo_key, pr_number, token=token, attempts=1) or {}
                except Exception as _pe:
                    log.warning(
                        f"repogit delivery recheck pulls head failed issue={issue_num} "
                        f"pr=#{pr_number}: {_pe}")
                    _pulls2 = {}
                return {"branch_tip_sha": _tip2.get("sha") or "",
                        "pulls_head_sha": _pulls2.get("sha") or ""}

            _tip = _read_live_tip()
            _reconcile = _ra.reconcile_head_sources(
                str(_tip.get("sha") or ""), _live_sha,
                current_sha=injected,
                tip_source=str(_tip.get("source") or ""),
                recheck=_recheck_sources)
            anchor["head_reconcile"] = _reconcile["status"]
            anchor["head_evidence"] = _reconcile["evidence"]
            if _reconcile["status"] == _ra.HEAD_RECONCILE_TIP_UNRESOLVED:
                log.warning(
                    f"repogit delivery head reconcile tip unresolved issue={issue_num} "
                    f"pr=#{pr_number} pulls_head={_live_sha[:12] or '-'} "
                    f"(fallback to pulls head, not cross-checked)")
            elif _reconcile["pass"]:
                _authority_sha = (_reconcile["authoritative_sha"] or _live_sha).strip()
                if _reconcile["status"] == _ra.HEAD_RECONCILE_PULLS_LAG:
                    live_verified = False
                    sha_source = "remote_branch_tip"
                log.info(
                    f"repogit delivery head reconcile issue={issue_num} "
                    f"pr=#{pr_number} status={_reconcile['status']} "
                    f"tip={_reconcile['evidence'].get('branch_tip_sha', '')[:12] or '-'} "
                    f"pulls={_live_sha[:12] or '-'} "
                    f"current={injected[:12] or '-'} rechecked={_reconcile['rechecked']}")
            else:
                _head_diverged = True
        _eval = _ra.evaluate_anchor(injected, _authority_sha, api_reason)
        anchor.update({"live_sha": _eval["live_sha"], "drift": _eval["drift"],
                       "anchor_actual_sha": _eval["live_sha"],
                       "anchor_drift": _eval["drift"]})
        if _live_sha:
            expected = _live_sha if _head_diverged else _authority_sha
            if not _head_diverged:
                live_verified = True
            _ref = _live_ref or _ref
            if _eval["drift"]:
                _obs = _ra.drift_observation(
                    _eval, repo_key=repo_key, pr_number=pr_number,
                    issue_number=issue_num, agent="qa",
                    redispatch_count=anchor_attempt)
                _ra.record_anchor_observation(event_seq, _ra.OBS_KEY_ANCHOR_DRIFT, _obs)
                log.warning(
                    f"repogit review anchor drift issue={issue_num} pr=#{pr_number} "
                    f"enqueued_sha={injected[:12] or '-'} live_head={_authority_sha[:12] or '-'} "
                    f"-> refresh worktree/env anchor to live head")
        elif pr_query_failed:
            log.warning(
                f"repogit review anchor live head unverified issue={issue_num} "
                f"pr=#{pr_number} enqueued_sha={injected[:12] or '-'} "
                f"reason={api_reason[:160]} (use enqueued anchor, NOT verified)")
        log.info(f"repogit delivery pr head resolved issue={issue_num} "
                 f"pr=#{pr_number} enqueued_sha={injected[:12] or '-'} "
                 f"live_head={_live_sha[:12] or '-'} ref={_ref or '-'} "
                 f"drift={anchor['anchor_drift']} reason={api_reason or 'ok'}")

    def _anchor_failure(reason: str, actual_head: str = "") -> "WorkspaceBaselineError":
        _a = dict(anchor)
        _a["anchor_expected_sha"] = injected or expected
        _a["anchor_actual_sha"] = (_a.get("anchor_actual_sha")
                                   or actual_head
                                   or worktree_head_sha(issue_dir, token=token) or "")
        _a["anchor_fallback"] = bool(pr_number and strict_delivery)
        _wt_head = actual_head or worktree_head_sha(issue_dir, token=token) or ""
        return WorkspaceBaselineError(
            issue_num, issue_dir, expected, _wt_head,
            None, None, reason=reason, anchor=_a)

    if _head_diverged:
        raise _anchor_failure(DELIVERY_REASON_HEAD_DIVERGED)

    if (not issue_dir
            or (not os.path.exists(os.path.join(issue_dir, ".git"))
                and not worktree_head_sha(issue_dir, token=token))):
        _sha = expected
        if not _sha and not (strict and not pr_query_failed):
            _sha, _src = resolve_delivery_sha(
                base, delivery_branch, token=token,
                allow_origin_branch=not branch_missing)
            sha_source = _src
        if not _sha:
            _deg = _delivery_info(reason=DELIVERY_REASON_NO_WORKTREE,
                                  ref=(_ref or delivery_branch or ""))
            _deg["align"] = DELIVERY_ALIGN_NO_WORKTREE
            _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE
            _record_delivery_info(delivery_info, _deg)
            log.warning(f"repogit delivery no worktree issue={issue_num} "
                        f"agent_workdir={issue_dir} (no delivery sha to materialize)")
            return dict(delivery_info or _deg)
        _want = DELIVERY_ALIGN_NO_WORKTREE
        _reason = DELIVERY_REASON_NO_WORKTREE
        _head_check = DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE
        if pr_query_failed:
            _want = DELIVERY_ALIGN_UNVERIFIED
            _reason = api_reason or DELIVERY_REASON_PR_QUERY_FAILED
            _head_check = DELIVERY_HEAD_CHECK_DEGRADED_UNVERIFIED
        _deg = _delivery_info(sha=_sha, aligned=False, reason=_reason,
                              ref=(_ref or delivery_branch or ""))
        _deg.update(_delivery_tree_fallback(
            issue_dir, repo_key, _sha, token, pr_number=pr_number, align=_want))
        _deg["head_check"] = _head_check
        _deg["live_verified"] = live_verified
        if sha_source:
            _deg["sha_source"] = sha_source
        _record_delivery_info(delivery_info, _deg)
        log.warning(
            f"repogit delivery no worktree fallback issue={issue_num} "
            f"pr=#{pr_number or '-'} head={_sha[:12]} align={_deg.get('align')} "
            f"tree={_deg.get('tree') or '-'}")
        return dict(delivery_info or _deg)

    if expected:
        avail = ensure_delivery_commit(base, expected, ref=_ref, pr_number=pr_number,
                                       token=token, target_dir=issue_dir,
                                       repo_key=repo_key)
        if not avail.get("ok"):
            if avail.get("readonly"):
                _deg = _readonly_degrade(base, expected, ref=_ref, token=token)
                _deg.update(_delivery_tree_fallback(
                    issue_dir, repo_key, expected, token, pr_number=pr_number,
                    align=DELIVERY_ALIGN_READONLY))
                _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_READONLY
                _record_delivery_info(delivery_info, _deg)
                log.warning(
                    f"repogit delivery readonly degrade issue={issue_num} "
                    f"pr=#{pr_number or '-'} expected_head={expected[:12]} "
                    f"worktree_head={worktree_head_sha(issue_dir, token=token)[:12] or '-'} "
                    f"reason={avail.get('reason')} tree={_deg.get('tree') or '-'} "
                    f"alternative={_deg['alternative']}")
                return dict(delivery_info or _deg)
            raise _anchor_failure(DELIVERY_REASON_UNREFRESHABLE)
        sha = expected
    else:
        if strict and not pr_query_failed:
            raise WorkspaceBaselineError(
                issue_num, issue_dir, "", worktree_head_sha(issue_dir, token=token) or "",
                None, None, reason="delivery_head_unresolved")
        sha, _src = resolve_delivery_sha(
            base, delivery_branch, token=token,
            allow_origin_branch=not branch_missing)
        sha_source = _src
        if pr_query_failed:
            _head_now = worktree_head_sha(issue_dir, token=token)
            _deg = _delivery_info(sha=sha, aligned=False, old_sha=_head_now,
                                  new_sha=_head_now, reason=api_reason,
                                  ref=(_ref or delivery_branch or ""))
            _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_UNVERIFIED
            _deg["alternative"] = (
                "先重取 `grape git-repo pulls get` 的 head.sha 再对齐/判定；"
                "不得把分支 tip 当作已核验 head")
            _deg.update(_delivery_tree_fallback(
                issue_dir, repo_key, sha, token, pr_number=pr_number,
                align=DELIVERY_ALIGN_UNVERIFIED))
            _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_UNVERIFIED
            _record_delivery_info(delivery_info, _deg)
            log.warning(
                f"repogit delivery head unverified issue={issue_num} "
                f"pr=#{pr_number or '-'} branch={delivery_branch or '-'} "
                f"branch_sha={sha[:12] or '-'} worktree_head={_head_now[:12] or '-'} "
                f"reason={api_reason[:160]} (pulls get failed; NOT verified)")
            return dict(delivery_info or _deg)
        if not sha:
            log.warning(f"repogit delivery sha unresolved {issue_dir} "
                        f"delivery_branch={delivery_branch} (reuse as-is)")
            _record_delivery_info(delivery_info, _delivery_info(reason="no_delivery_sha"))
            return dict(delivery_info or info)
        strict = False
    align = align_worktree_to_delivery(
        issue_dir, sha, token=token, base=base, repo_key=repo_key)
    new_sha = align.get("new_sha") or worktree_head_sha(issue_dir, token=token)
    try:
        from src.domains.runtime.engine.worktree_guard import verify_inspector_head
        head_check = verify_inspector_head(issue_dir, sha, token=token)
    except Exception as e:
        head_check = {"ok": False, "reason": "head_check_error", "message": str(e),
                      "head_sha": new_sha}
    if (align.get("reason") or "") == "dirty_skip":
        _deg = _delivery_info(
            sha=sha, aligned=False, old_sha=align.get("old_sha") or "",
            new_sha=new_sha, reason="dirty_skip", ref=_ref)
        _deg.update(_delivery_tree_fallback(
            issue_dir, repo_key, sha, token, pr_number=pr_number,
            align=DELIVERY_ALIGN_DIRTY_SKIP))
        _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_DIRTY
        _deg["anchor_expected_sha"] = injected
        _deg["anchor_actual_sha"] = sha
        _deg["anchor_drift"] = bool(anchor.get("anchor_drift"))
        _deg["live_verified"] = live_verified
        if sha_source:
            _deg["sha_source"] = sha_source
        _record_delivery_info(delivery_info, _deg)
        log.warning(
            f"repogit delivery dirty fallback issue={issue_num} pr=#{pr_number or '-'} "
            f"expected_head={sha[:12]} worktree_head={new_sha[:12] or '-'} "
            f"tree={_deg.get('tree') or '-'} align={_deg.get('align')}")
        return dict(delivery_info or _deg)
    if not head_check.get("ok"):
        _ro = readonly_errno_reason(issue_dir, base)
        if _ro:
            _deg = _readonly_degrade(
                base, sha, ref=_ref, old_sha=align.get("old_sha") or "",
                new_sha=new_sha, token=token)
            _deg.update(_delivery_tree_fallback(
                issue_dir, repo_key, sha, token, pr_number=pr_number,
                align=DELIVERY_ALIGN_READONLY))
            _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_READONLY
            _record_delivery_info(delivery_info, _deg)
            log.warning(
                f"repogit delivery readonly degrade issue={issue_num} "
                f"expected_head={sha[:12]} worktree_head={new_sha[:12] or '-'} "
                f"reason={head_check.get('reason')} tree={_deg.get('tree') or '-'} "
                f"alternative={_deg['alternative']}")
            return dict(delivery_info or _deg)
        if strict:
            _align_reason = (align.get("reason") or "").strip()
            _check_reason = head_check.get("reason") or "delivery_head_mismatch"
            if _align_reason in ("checkout_failed", "status_failed"):
                _err_reason = f"delivery_align_{_align_reason}:{_check_reason}"
            else:
                _err_reason = _check_reason
            raise _anchor_failure(_err_reason, new_sha or "")
        log.warning(f"repogit delivery head check degraded {issue_dir}: "
                    f"{head_check.get('message')}")
    aligned = bool(align.get("aligned")) and bool(head_check.get("ok"))
    if not aligned and strict:
        _reason = align.get("reason") or head_check.get("reason") or "delivery_align_failed"
        _ro = readonly_errno_reason(issue_dir, base)
        if _ro:
            _deg = _readonly_degrade(
                base, sha, ref=_ref, old_sha=align.get("old_sha") or "",
                new_sha=new_sha, token=token)
            _deg.update(_delivery_tree_fallback(
                issue_dir, repo_key, sha, token, pr_number=pr_number,
                align=DELIVERY_ALIGN_READONLY))
            _deg["head_check"] = DELIVERY_HEAD_CHECK_DEGRADED_READONLY
            _record_delivery_info(delivery_info, _deg)
            log.warning(f"repogit delivery readonly degrade issue={issue_num} "
                        f"reason={_reason} tree={_deg.get('tree') or '-'} "
                        f"alternative={_deg['alternative']}")
            return dict(delivery_info or _deg)
        raise _anchor_failure(f"delivery_align_{_reason}", new_sha or "")
    _info = _delivery_info(
        sha=sha, aligned=aligned,
        old_sha=align.get("old_sha") or "", new_sha=new_sha,
        reason=(align.get("reason") or head_check.get("reason") or ""), ref=_ref)
    _info["align"] = (DELIVERY_ALIGN_ALIGNED if aligned
                      else DELIVERY_ALIGN_UNVERIFIED)
    if not aligned:
        _info.update(_delivery_tree_fallback(
            issue_dir, repo_key, sha, token, pr_number=pr_number,
            align=DELIVERY_ALIGN_UNVERIFIED))
    _info["anchor_expected_sha"] = injected
    _info["anchor_actual_sha"] = sha
    _info["anchor_drift"] = bool(anchor.get("anchor_drift"))
    _info["anchor_redispatch_count"] = int(anchor_attempt or 0)
    if anchor.get("head_reconcile"):
        _info["head_reconcile"] = anchor.get("head_reconcile")
    if anchor.get("head_evidence"):
        _info["head_evidence"] = dict(anchor.get("head_evidence") or {})
    _info["live_verified"] = live_verified
    if sha_source:
        _info["sha_source"] = sha_source
    if aligned:
        _info["head_check"] = DELIVERY_HEAD_CHECK_VERIFIED
    _record_delivery_info(delivery_info, _info)
    log.info(f"repogit delivery head check issue={issue_num} pr=#{pr_number or '-'} "
             f"expected={sha[:12]} head={new_sha[:12] or '-'} "
             f"aligned={aligned} reason={_info['reason'] or '-'}")
    return dict(delivery_info or _info)


def _align_author_worktree_to_sha(issue_dir: str, delivery_sha: str, base: str = "",
                                  token: str = "", repo_key: str = "",
                                  issue_num=None, agent_type: str = "coding",
                                  base_branch: str = "", task_id: str = "") -> dict:
    """把 author（coding）PR 工位当前分支同步到被审 PR head sha（Issue #6038）。

    与 inspector 的 ``align_worktree_to_delivery`` 不同：coding 需要在工位分支上
    继续提交/推送，因此用 ``reset --hard <sha>`` 同步**当前本地分支**（不 detach）；
    本地分支名由物化层对齐到 PR head ref（Issue #6873），使推送直接写回 PR head。
    平台物化目录/askpass 等忽略项不视为脏，不阻断对齐。

    Issue #2041 回归：干净工位但本地 HEAD 含 PR head 之外的未推送提交（非快进）时，
    ``reset --hard`` 会静默丢提交。重置前先走 ``archive_worktree_before_reset`` 保全
    （HEAD 链 bundle + manifest 归档记录），归档失败 fail-closed 拒绝重置。

    Returns {"ok", "old_sha", "new_sha", "reason", "stderr"}。
    """
    out = {"ok": False, "old_sha": "", "new_sha": "", "reason": "", "stderr": ""}
    if not issue_dir or not delivery_sha:
        out["reason"] = "no_delivery_sha"
        return out
    old_sha = worktree_head_sha(issue_dir, token=token)
    out["old_sha"] = old_sha
    if old_sha == delivery_sha:
        out.update(ok=True, new_sha=old_sha, reason="already_aligned")
        return out
    entries = _porcelain_entries(issue_dir, token=token)
    if entries is None:
        out["reason"] = "status_failed"
        log.warning(f"repogit: author worktree {issue_dir} git status unreadable, "
                    f"skip PR head alignment old={(old_sha or '?')[:12]} "
                    f"target={delivery_sha[:12]}")
        return out
    dirty_paths = [path for _flag, path in entries if not _is_ignored_dirt(path)]
    if dirty_paths:
        out["reason"] = "dirty_skip"
        log.warning(f"repogit: author worktree {issue_dir} dirty, skip PR head alignment "
                    f"old={(old_sha or '?')[:12]} target={delivery_sha[:12]} "
                    f"files={dirty_paths[:5]}")
        return out
    _delivery_ready = _delivery_object_present(issue_dir, delivery_sha, token=token)
    if not _delivery_ready:
        _ok, _detail = _bring_delivery_object_to_worktree(
            issue_dir, delivery_sha, base=base, token=token, repo_key=repo_key)
        _delivery_ready = bool(_ok)
        if not _ok:
            out["stderr"] = _detail
            log.warning(f"repogit: author head {delivery_sha[:12]} missing in "
                        f"{issue_dir}; fetch from base failed: {_detail}")
    if old_sha and _delivery_ready:
        _anc = _run_git(["-C", issue_dir, "merge-base", "--is-ancestor",
                         old_sha, delivery_sha], token=token)
        if _anc is None or _anc.returncode != 0:
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    archive_worktree_before_reset)
                _arch = archive_worktree_before_reset(
                    issue_dir, repo_key, issue_num if issue_num is not None else "",
                    agent_type, token=token, base_branch=base_branch,
                    reason="author_pr_head_align", task_id=task_id)
            except Exception as _ae:
                out["reason"] = "reset_archive_failed"
                out["stderr"] = f"archive guard exception: {_ae}"
                log.warning(f"repogit: author reset archive guard failed {issue_dir} "
                            f"old={(old_sha or '?')[:12]} "
                            f"target={delivery_sha[:12]}: {_ae}")
                return out
            if _arch.get("risk") and not _arch.get("ok"):
                out["reason"] = "reset_archive_failed"
                out["stderr"] = (_arch.get("error") or "archive incomplete")
                log.warning(f"repogit: author reset refused (archive incomplete) "
                            f"{issue_dir} old={old_sha[:12]} "
                            f"target={delivery_sha[:12]} "
                            f"error={out['stderr'][:300]}")
                return out
    r = _run_git(["-C", issue_dir, "reset", "--hard", delivery_sha],
                 token=token, timeout=_git_delivery_align_timeout())
    if r is None or r.returncode != 0:
        out["reason"] = "reset_failed"
        out["stderr"] = out["stderr"] or (
            ((r.stderr if r is not None else "git exec failed") or "")[:300])
        log.warning(f"repogit: author PR head reset failed {issue_dir} "
                    f"old={(old_sha or '?')[:12]} target={delivery_sha[:12]} "
                    f"stderr={(out['stderr'] or '-')[:300]}")
        return out
    out["ok"] = True
    out["new_sha"] = worktree_head_sha(issue_dir, token=token)
    out["reason"] = "aligned"
    log.info(f"repogit: author worktree {issue_dir} aligned to PR head "
             f"old={(old_sha or '?')[:12]} new={(out['new_sha'] or '?')[:12]}")
    return out


def _align_author_pr_delivery(issue_dir: str, base: str, issue_num,
                              delivery_info=None, token: str = "",
                              delivery_sha: str = "", delivery_ref: str = "",
                              pr_number="", repo_key: str = "",
                              agent_type: str = "coding",
                              base_branch: str = "", task_id: str = "") -> dict:
    expected = (delivery_sha or "").strip()
    ref = (delivery_ref or "").strip()
    api_reason = ""
    if not expected and pr_number:
        _pr_head = resolve_pr_head_from_api(repo_key, pr_number, token=token)
        expected = (_pr_head.get("sha") or "").strip()
        ref = ref or (_pr_head.get("ref") or "").strip()
        api_reason = _pr_head.get("reason") or ""
        log.info(f"repogit author PR head resolved issue={issue_num} "
                 f"pr=#{pr_number} sha={expected[:12] or '-'} ref={ref or '-'} "
                 f"reason={api_reason or 'ok'}")
    if not expected:
        raise WorkspaceBaselineError(
            issue_num, issue_dir, "", worktree_head_sha(issue_dir, token=token) or "",
            None, None, reason=(api_reason or "delivery_head_unresolved"))
    avail = ensure_delivery_commit(base, expected, ref=ref, pr_number=pr_number,
                                   token=token, target_dir=issue_dir, repo_key=repo_key)
    if not avail.get("ok"):
        if avail.get("readonly"):
            _deg = _readonly_degrade(base, expected, ref=ref, token=token)
            _record_delivery_info(delivery_info, _deg)
            log.warning(f"repogit author delivery readonly degrade issue={issue_num} "
                        f"pr=#{pr_number or '-'} expected_head={expected[:12]} "
                        f"worktree_head={worktree_head_sha(issue_dir, token=token)[:12] or '-'} "
                        f"reason={avail.get('reason')} alternative={_deg['alternative']}")
            return dict(delivery_info or _deg)
        raise WorkspaceBaselineError(
            issue_num, issue_dir, expected,
            worktree_head_sha(issue_dir, token=token) or "",
            None, None, reason="delivery_head_unrefreshable")
    align = _align_author_worktree_to_sha(
        issue_dir, expected, base=base, token=token, repo_key=repo_key,
        issue_num=issue_num, agent_type=agent_type, base_branch=base_branch,
        task_id=task_id)
    if not align.get("ok"):
        _ro = readonly_errno_reason(issue_dir, base)
        if _ro:
            _deg = _readonly_degrade(
                base, expected, ref=ref, old_sha=align.get("old_sha") or "",
                new_sha=worktree_head_sha(issue_dir, token=token), token=token)
            _record_delivery_info(delivery_info, _deg)
            log.warning(f"repogit author delivery readonly degrade issue={issue_num} "
                        f"expected_head={expected[:12]} reason={align.get('reason')} "
                        f"alternative={_deg['alternative']}")
            return dict(delivery_info or _deg)
        raise WorkspaceBaselineError(
            issue_num, issue_dir, expected,
            worktree_head_sha(issue_dir, token=token) or "",
            None, None,
            reason=f"delivery_align_{align.get('reason') or 'failed'}")
    try:
        from src.domains.runtime.engine.worktree_guard import verify_inspector_head
        head_check = verify_inspector_head(issue_dir, expected, token=token)
    except Exception as e:
        head_check = {"ok": False, "reason": "head_check_error", "message": str(e)}
    if not head_check.get("ok"):
        _ro = readonly_errno_reason(issue_dir, base)
        if _ro:
            _deg = _readonly_degrade(
                base, expected, ref=ref, old_sha=align.get("old_sha") or "",
                new_sha=worktree_head_sha(issue_dir, token=token), token=token)
            _record_delivery_info(delivery_info, _deg)
            log.warning(f"repogit author delivery readonly degrade issue={issue_num} "
                        f"expected_head={expected[:12]} reason={head_check.get('reason')} "
                        f"alternative={_deg['alternative']}")
            return dict(delivery_info or _deg)
        raise WorkspaceBaselineError(
            issue_num, issue_dir, expected,
            worktree_head_sha(issue_dir, token=token) or "",
            None, None, reason=head_check.get("reason") or "delivery_head_mismatch")
    _info = _delivery_info(
        sha=expected, aligned=True, old_sha=align.get("old_sha") or "",
        new_sha=worktree_head_sha(issue_dir, token=token),
        reason=(align.get("reason") or ""), ref=ref)
    _info["head_check"] = DELIVERY_HEAD_CHECK_VERIFIED
    _info["author_pr"] = True
    _record_delivery_info(delivery_info, _info)
    log.info(f"repogit author delivery head check issue={issue_num} "
             f"pr=#{pr_number or '-'} expected={expected[:12]} "
             f"aligned=verified ref={ref or '-'}")
    return dict(delivery_info or _info)


def _branch_vs_baseline(base: str, branch: str, base_branch: str,
                        token: str = "", repo_key: str = "", fetch: bool = True) -> dict:
    st = {"exists": False, "ahead": -1, "behind": -1, "pushed": False}
    if not base or not branch or not base_branch:
        return st
    if fetch:
        _run_git(["-C", base, "fetch", "origin", base_branch], token=token, timeout=30,
                 repo_key=repo_key)
    r = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                  f"refs/heads/{branch}"], token=token)
    st["exists"] = r is not None and r.returncode == 0
    if not st["exists"]:
        return st
    rel = _run_git(["-C", base, "rev-list", "--left-right", "--count",
                    f"refs/heads/{branch}...origin/{base_branch}"], token=token)
    if rel is not None and rel.returncode == 0:
        try:
            _a, _b = (rel.stdout or "").split()[:2]
            st["ahead"], st["behind"] = int(_a), int(_b)
        except Exception:
            pass
    remote = _run_git(["-C", base, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}"], token=token)
    if remote is not None and remote.returncode == 0 and (remote.stdout or "").strip():
        anc = _run_git(["-C", base, "merge-base", "--is-ancestor",
                        f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"], token=token)
        st["pushed"] = anc is not None and anc.returncode == 0
    return st


def _preserve_diverged_branch(base: str, branch: str, issue_num, token: str = "") -> str:
    tip = _run_git(["-C", base, "rev-parse", "--verify", "--quiet",
                    f"refs/heads/{branch}"], token=token)
    sha = (tip.stdout or "").strip() if tip is not None and tip.returncode == 0 else ""
    if not sha:
        return ""
    ref = f"refs/grape-preserved/issue-{issue_num}-{sha[:12]}"
    upd = _run_git(["-C", base, "update-ref", ref, sha], token=token)
    if upd is None or upd.returncode != 0:
        log.warning(f"workspace.preserve_branch_failed issue={issue_num} "
                    f"branch={branch} sha={sha[:12]}")
        return ""
    log.warning(f"workspace.branch_preserved issue={issue_num} agent_branch={branch} "
                f"sha={sha[:12]} ref={ref}")
    return ref


def _branch_checked_out_worktree(base: str, branch: str,
                                  token: str = "") -> "str | None":
    r = _run_git(["-C", base, "worktree", "list", "--porcelain"], token=token,
                 timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return None
    path = ""
    for line in (r.stdout or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.strip() == f"branch refs/heads/{branch}":
            return path
    return ""


def _reset_branch_to_baseline(base: str, branch: str, base_branch: str,
                              issue_num, token: str = "", agent_type: str = "") -> bool:
    def _force_reset():
        return _run_git(["-C", base, "branch", "-f", branch, f"origin/{base_branch}"],
                        token=token)

    r = _force_reset()
    if r is None or r.returncode != 0:
        holder = _branch_checked_out_worktree(base, branch, token=token)
        if holder:
            det = _run_git(["-C", holder, "checkout", "--detach"], token=token)
            if det is not None and det.returncode == 0:
                log.warning(f"workspace.branch_holder_detached issue={issue_num} "
                            f"agent={agent_type or '-'} branch={branch} path={holder} "
                            f"(kept its tree, branch ref freed for baseline reset)")
                r = _force_reset()
    if r is None or r.returncode != 0:
        log.warning(f"workspace.branch_reset_failed issue={issue_num} branch={branch}: "
                    f"{((r.stderr if r is not None else '') or '')[:200]}")
        return False
    log.warning(f"workspace.branch_baseline_reset issue={issue_num} branch={branch} "
                f"baseline={base_branch} (diverged branch aligned before reuse)")
    return True


_PRECHECK_BEHIND_DEFAULT = 50

_WORKSPACE_METRICS = {
    "reuse_branch_aligned": 0,
    "diverged_preserved": 0,
    "diverged_align_failed": 0,
    "precheck_aligned": 0,
    "gate_blocked": 0,
    "empty_repo_seeded": 0,
    "empty_repo_seed_failed": 0,
    "precheck_rebuild": 0,
    "baseline_recovery_attempted": 0,
    "baseline_recovery_succeeded": 0,
    "baseline_recovery_failed": 0,
}
_WORKSPACE_METRICS_LOCK = threading.Lock()


def _metric_bump(name: str, n: int = 1) -> None:
    with _WORKSPACE_METRICS_LOCK:
        _WORKSPACE_METRICS[name] = int(_WORKSPACE_METRICS.get(name, 0)) + n


def workspace_metrics() -> dict:
    with _WORKSPACE_METRICS_LOCK:
        return dict(_WORKSPACE_METRICS)


def _reset_workspace_metrics_for_tests() -> None:
    with _WORKSPACE_METRICS_LOCK:
        for _k in _WORKSPACE_METRICS:
            _WORKSPACE_METRICS[_k] = 0


def note_baseline_escalated() -> None:
    _metric_bump("baseline_escalated")


def _precheck_behind_threshold(override=None) -> int:
    if override is not None:
        try:
            return max(1, int(override))
        except (TypeError, ValueError):
            pass
    try:
        return max(1, int(os.environ.get("GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD", "")
                          or _PRECHECK_BEHIND_DEFAULT))
    except (TypeError, ValueError):
        return _PRECHECK_BEHIND_DEFAULT


def _preserve_tip_ref(work_dir: str, issue_num, token: str = "") -> dict:
    out = {"ref": "", "sha": ""}
    tip = _run_git(["-C", work_dir, "rev-parse", "--verify", "--quiet", "HEAD"], token=token)
    sha = (tip.stdout or "").strip() if tip is not None and tip.returncode == 0 else ""
    if not sha:
        return out
    out["sha"] = sha
    ref = f"refs/grape-preserved/issue-{issue_num}-{sha[:12]}"
    upd = _run_git(["-C", work_dir, "update-ref", ref, sha], token=token)
    if upd is None or upd.returncode != 0:
        log.warning(f"workspace.preserve_branch_failed issue={issue_num} "
                    f"path={work_dir} sha={sha[:12]}")
        return out
    out["ref"] = ref
    _metric_bump("diverged_preserved")
    log.warning(f"workspace.branch_preserved issue={issue_num} path={work_dir} "
                f"sha={sha[:12]} ref={ref}")
    return out


def align_diverged_worktree(work_dir: str, issue_num, agent_type: str, base_branch: str,
                            token: str = "", repo_key: str = "",
                            source: str = "reuse", expected_branch: str = "",
                            task_id: str = "", event_seq=None) -> dict:
    out = {"ok": False, "reason": "", "preserved": "", "old_sha": "", "head_sha": "",
           "ahead": -1, "behind": -1, "source": source}
    if not work_dir or not base_branch:
        out["reason"] = "no_workdir"
        return out
    dirty, _branch, _head = _worktree_state(work_dir, token=token)
    if dirty > 0:
        out["reason"] = "dirty"
        _metric_bump("diverged_align_failed")
        log.warning(f"workspace.diverged_align_failed issue={issue_num} agent={agent_type} "
                    f"source={source} path={work_dir} reason=dirty dirty_files={dirty} "
                    f"(keep old tree, baseline gate decides)")
        return out
    if expected_branch and _branch != expected_branch:
        out["reason"] = "no_branch"
        out["head_sha"] = worktree_head_sha(work_dir, token=token)
        _metric_bump("diverged_align_failed")
        log.warning(f"workspace.diverged_align_failed issue={issue_num} agent={agent_type} "
                    f"source={source} path={work_dir} reason=no_branch "
                    f"expected_branch={expected_branch} actual_branch={_branch or '-'} "
                    f"(branch mismatch, do not rebase)")
        return out
    pres = _preserve_tip_ref(work_dir, issue_num, token=token)
    out["preserved"] = pres.get("ref") or ""
    out["old_sha"] = pres.get("sha") or ""
    if not out["preserved"]:
        out["reason"] = "preserve_failed"
        _metric_bump("diverged_align_failed")
        log.warning(f"workspace.diverged_align_failed issue={issue_num} agent={agent_type} "
                    f"source={source} path={work_dir} reason=preserve_failed")
        return out
    rb = _run_git(["-C", work_dir, "rebase", f"origin/{base_branch}"], token=token)
    if rb is None or rb.returncode != 0:
        stderr = ((rb.stderr if rb is not None else "") or "")[:300]
        abort = _run_git(["-C", work_dir, "rebase", "--abort"], token=token)
        abort_ok = abort is not None and abort.returncode == 0
        _recovered = ""
        if not abort_ok and out["old_sha"]:
            _rst = _run_git(["-C", work_dir, "reset", "--hard", out["old_sha"]], token=token)
            _recovered = "reset_old_sha" if _rst is not None and _rst.returncode == 0 else "reset_failed"
        out["reason"] = "rebase_conflict"
        out["head_sha"] = worktree_head_sha(work_dir, token=token)
        _metric_bump("diverged_align_failed")
        log.warning(f"workspace.diverged_align_failed issue={issue_num} agent={agent_type} "
                    f"source={source} path={work_dir} reason=rebase_conflict "
                    f"preserved={out['preserved']} "
                    f"abort={'ok' if abort_ok else 'failed'} "
                    f"recover={_recovered or '-'} "
                    f"head={out['head_sha'][:12]} stderr={stderr}")
        _record_workspace_disposal(
            repo_key, issue_num, agent_type,
            action_type="baseline_realign", trigger="auto", actor="system",
            baseline_before=base_branch, baseline_after=base_branch,
            head_before=out["old_sha"], head_after=out["head_sha"],
            reason="rebase_conflict", source=source, task_id=task_id,
            event_seq=event_seq)
        return out
    rel = _run_git(["-C", work_dir, "rev-list", "--left-right", "--count",
                    f"HEAD...origin/{base_branch}"], token=token)
    if rel is not None and rel.returncode == 0:
        try:
            _a, _b = (rel.stdout or "").split()[:2]
            out["ahead"], out["behind"] = int(_a), int(_b)
        except (ValueError, IndexError):
            pass
    out["head_sha"] = worktree_head_sha(work_dir, token=token)
    if out["behind"] != 0:
        out["reason"] = "head_not_aligned"
        _metric_bump("diverged_align_failed")
        log.warning(f"workspace.diverged_align_failed issue={issue_num} agent={agent_type} "
                    f"source={source} path={work_dir} reason=head_not_aligned "
                    f"preserved={out['preserved']} ahead={out['ahead']} behind={out['behind']}")
        return out
    out["ok"] = True
    _metric_bump("reuse_branch_aligned")
    log.warning(f"workspace.reuse_branch_aligned issue={issue_num} agent={agent_type} "
                f"source={source} path={work_dir} baseline={base_branch} "
                f"preserved={out['preserved']} old_sha={out['old_sha'][:12]} "
                f"head={out['head_sha'][:12]} ahead_after={out['ahead']} behind_after=0")
    _record_workspace_disposal(
        repo_key, issue_num, agent_type,
        action_type="baseline_realign", trigger="auto", actor="system",
        baseline_before=base_branch, baseline_after=base_branch,
        head_before=out["old_sha"], head_after=out["head_sha"],
        reason="rebase", source=source, task_id=task_id, event_seq=event_seq)
    return out


def empty_repo_baseline_state(repo_key: str, token: str = "",
                              worktree_dir: str = "") -> bool:
    """当前是否处于空仓基线口径（Issue #7722）：env 标记 + 远端确实无引用。

    首次 push 建立远端分支后远端探测为 False（非空），即使同进程 env 仍残留
    标记也会自动退出空仓口径，恢复默认分支基线比较。
    """
    from src.kernel.sha_snapshot import empty_repo_env_enabled
    if not empty_repo_env_enabled():
        return False
    return repo_remote_is_empty(repo_key, token=token,
                                worktree_dir=worktree_dir) is True


def precheck_baseline_alignment(repo_key: str, agent_type: str, issue_num, base_branch: str,
                                base: str = "", work_branch: str = "", token: str = "",
                                threshold=None, work_dir: str = "", pr_number="",
                                task_id: str = "", event_seq=None) -> dict:
    thr = _precheck_behind_threshold(threshold)
    out = {"ok": True, "action": "not_needed", "reason": "", "ahead": -1, "behind": -1,
           "threshold": thr, "aligned": False}
    if not base or not base_branch:
        out["reason"] = "no_repo_or_baseline"
        return out
    if is_inspector_agent(agent_type):
        out["reason"] = "inspector"
        log.info(f"workspace.precheck_skipped issue={issue_num} agent={agent_type} "
                 f"reason=inspector (head aligned to delivery, no baseline gate)")
        return out
    _empty_repo = empty_repo_baseline_state(
        repo_key, token=token, worktree_dir=work_dir)
    if not _empty_repo and base and os.path.isdir(base) \
            and not _has_any_origin_ref(base, token=token):
        _empty_repo = (repo_remote_is_empty(
            repo_key, token=token, worktree_dir=work_dir) is True)
    if _empty_repo:
        out["reason"] = "empty_repo"
        log.info(f"workspace.precheck_skipped issue={issue_num} agent={agent_type} "
                 f"reason=empty_repo (no remote refs yet; skip origin/<baseline> comparison)")
        return out
    branch = _issue_branch(issue_num, pr_number)
    st = _branch_vs_baseline(base, branch, base_branch, token=token, repo_key=repo_key)
    out.update({"ahead": st.get("ahead", -1), "behind": st.get("behind", -1)})
    if not st.get("exists") or st.get("behind", -1) < thr:
        return out
    if st.get("ahead", -1) <= 0:
        _wt_ok = bool(work_dir) and os.path.exists(os.path.join(work_dir, ".git"))
        _head_before_ff = worktree_head_sha(work_dir, token=token) if _wt_ok else ""
        if _wt_ok:
            _cur = _run_git(["-C", work_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                            token=token)
            _cur_b = ((_cur.stdout or "").strip()
                      if _cur is not None and _cur.returncode == 0 else "")
            if _cur_b != branch:
                out.update({"ok": False, "action": "failed", "reason": "no_branch"})
                log.warning(f"workspace.precheck_failed issue={issue_num} "
                            f"agent={agent_type} reason=no_branch expected_branch={branch} "
                            f"actual_branch={_cur_b or '-'} (do not fast-forward)")
                return out
            _ff = _run_git(["-C", work_dir, "merge", "--ff-only", f"origin/{base_branch}"],
                           token=token)
            _ok = _ff is not None and _ff.returncode == 0
        else:
            _ok = _reset_branch_to_baseline(base, branch, base_branch, issue_num,
                                            token=token, agent_type=agent_type)
        if _ok:
            _after = _branch_vs_baseline(base, branch, base_branch, token=token,
                                         repo_key=repo_key)
            out.update({"ahead": _after.get("ahead", -1), "behind": _after.get("behind", -1),
                        "action": "aligned", "aligned": True})
            _metric_bump("precheck_aligned")
            log.warning(f"workspace.precheck_aligned issue={issue_num} agent={agent_type} "
                        f"mode=ff baseline={base_branch} behind_before={st.get('behind')} "
                        f"behind_after={out['behind']} threshold={thr}")
            _record_workspace_disposal(
                repo_key, issue_num, agent_type,
                action_type="baseline_fast_forward", trigger="auto", actor="system",
                baseline_before=base_branch, baseline_after=base_branch,
                head_before=_head_before_ff,
                head_after=(worktree_head_sha(work_dir, token=token) if _wt_ok else ""),
                reason="fast_forward", source="precheck", task_id=task_id,
                event_seq=event_seq)
        else:
            out.update({"ok": False, "action": "failed", "reason": "reset_failed"})
        return out
    if not work_dir or not os.path.exists(os.path.join(work_dir, ".git")):
        out.update({"action": "skipped", "reason": "no_worktree"})
        log.info(f"workspace.precheck_skipped issue={issue_num} agent={agent_type} "
                 f"baseline={base_branch} behind={st.get('behind')} threshold={thr} "
                 f"reason=no_worktree (aligns at build time)")
        return out
    res = align_diverged_worktree(work_dir, issue_num, agent_type, base_branch,
                                  token=token, repo_key=repo_key, source="precheck",
                                  expected_branch=branch, task_id=task_id,
                                  event_seq=event_seq)
    out.update({"ahead": res.get("ahead", -1), "behind": res.get("behind", -1),
                "reason": res.get("reason") or ""})
    if res.get("ok"):
        out.update({"action": "aligned", "aligned": True})
        _metric_bump("precheck_aligned")
        log.warning(f"workspace.precheck_aligned issue={issue_num} agent={agent_type} "
                    f"mode=rebase baseline={base_branch} "
                    f"behind_before={st.get('behind')} threshold={thr} "
                    f"preserved={res.get('preserved') or '-'}")
    else:
        out.update({"ok": False, "action": "failed"})
    return out


def bare_head_ref(base: str, token: str = "") -> str:
    r = _run_git(["-C", base, "symbolic-ref", "-q", "HEAD"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def _repair_branch_candidates(base: str, preferred: str, token: str = "") -> list:
    candidates: list = []

    def _add(name: str) -> None:
        name = (name or "").strip()
        if name and name not in candidates:
            candidates.append(name)

    _add(preferred)
    r = _run_git(["-C", base, "for-each-ref", "--format=%(refname:short)",
                  "refs/remotes/origin"], token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is not None and r.returncode == 0:
        for name in (r.stdout or "").splitlines():
            name = (name or "").strip()
            if not name or name.endswith("/HEAD"):
                continue
            _add(name.split("/", 1)[-1])
    r = _run_git(["-C", base, "for-each-ref", "--format=%(refname:short)",
                  "refs/heads"], token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is not None and r.returncode == 0:
        for name in (r.stdout or "").splitlines():
            _add(name)
    return candidates


def _ensure_local_branch_for_head(base: str, branch: str, token: str = "") -> str:
    head_ref = f"refs/heads/{branch}"
    has_local = _run_git(["-C", base, "show-ref", "--verify", "--quiet", head_ref],
                         token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if has_local is not None and has_local.returncode == 0:
        return ""
    remote_ref = f"refs/remotes/origin/{branch}"
    has_remote = _run_git(["-C", base, "show-ref", "--verify", "--quiet", remote_ref],
                          token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if has_remote is None or has_remote.returncode != 0:
        return f"分支 {branch} 本地与远端都不存在"
    cr = _run_git(["-C", base, "update-ref", head_ref, remote_ref],
                  token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if cr is None or cr.returncode != 0:
        return (f"从 {remote_ref} 建本地分支 {branch} 失败："
                f"{((cr.stderr if cr is not None else '') or 'git exec failed')[:200]}")
    return ""


def ensure_bare_head(base: str, preferred_branch: str = "", token: str = "",
                     repo_key: str = "", stage: str = "") -> dict:
    out = {"ok": False, "previous": "", "current": "", "repaired": False,
           "branch": "", "detail": ""}
    if not base or not _is_git_dir(base):
        out["detail"] = "bare base not found"
        return out
    previous = bare_head_ref(base, token=token)
    out["previous"] = previous
    valid = previous.startswith("refs/heads/")
    if valid:
        chk = _run_git(["-C", base, "show-ref", "--verify", "--quiet", previous],
                       token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if chk is not None and chk.returncode == 0:
            out.update(ok=True, current=previous, branch=previous[len("refs/heads/"):])
            return out
        valid = False
    candidates = _repair_branch_candidates(base, preferred_branch, token=token)
    if not candidates:
        out["detail"] = (f"HEAD={previous or 'unreadable'} 不在 refs/heads/* 下，"
                         f"且仓库没有可用于修复的分支")
        log.warning(f"repogit head repair impossible repo={repo_key or '-'} "
                    f"stage={stage or '-'} {out['detail']}")
        return out
    details = []
    for branch in candidates:
        err = _ensure_local_branch_for_head(base, branch, token=token)
        if err:
            details.append(err)
            continue
        head_ref = f"refs/heads/{branch}"
        sr = _run_git(["-C", base, "symbolic-ref", "HEAD", head_ref],
                      token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if sr is None or sr.returncode != 0:
            details.append(f"HEAD 指回 {head_ref} 失败："
                           f"{((sr.stderr if sr is not None else '') or 'git exec failed')[:200]}")
            continue
        out.update(ok=True, current=head_ref, repaired=True, branch=branch)
        log.warning(f"repogit head repaired repo={repo_key or '-'} stage={stage or '-'} "
                    f"previous={previous or 'unreadable'} current={head_ref} "
                    f"(bare HEAD must live under refs/heads/*, Issue #3923)")
        return out
    out["detail"] = ("HEAD " + (previous or "unreadable") + " 非法，修复失败："
                     + "；".join(details)[:400])
    log.warning(f"repogit head repair failed repo={repo_key or '-'} "
                f"stage={stage or '-'} {out['detail']}")
    return out


WORKSPACE_WORKTREE_CONFLICT = "WORKSPACE_WORKTREE_CONFLICT"

CREDENTIAL_UNAVAILABLE = _WorkspaceErrorCode.CREDENTIAL_UNAVAILABLE.value

DELIVERY_FAILED = _WorkspaceErrorCode.DELIVERY_FAILED.value

WORKSPACE_WORKTREE_LOCKED = "WORKSPACE_WORKTREE_LOCKED"

WORKSPACE_REUSE_RACE = "WORKSPACE_REUSE_RACE"

WORKSPACE_REUSE_BUSY = "WORKSPACE_REUSE_BUSY"

WORKSPACE_WORKTREE_REBUILD_FAILED = "WORKSPACE_WORKTREE_REBUILD_FAILED"

WORKSPACE_UNCLASSIFIED = "WORKSPACE_UNCLASSIFIED"

WORKTREE_STAGE_ADD = "worktree_add"
WORKTREE_STAGE_HEAD_REPAIR = "worktree_add_head_repair"
WORKTREE_STAGE_BASE = "repo_base"
WORKTREE_STAGE_BASELINE = "repo_baseline_unresolved"
WORKTREE_STAGE_BUILD_EXCEPTION = "worktree_build_exception"
WORKTREE_STAGE_REPO_MISMATCH = "repo_session_mismatch"
WORKTREE_STAGE_TARGET_WRITABLE = "target_repo_writable"
WORKTREE_STAGE_CREDENTIAL = "workspace_credential"

_WORKTREE_STAGE_FAILURE_TEXT = {
    WORKTREE_STAGE_BASE: "基线 fetch/clone 失败",
    WORKTREE_STAGE_BASELINE: "无可校验基线（origin/main、origin/master 均缺失）",
    WORKTREE_STAGE_ADD: "git worktree add 失败",
    WORKTREE_STAGE_HEAD_REPAIR: "HEAD 自愈后重试仍失败",
    WORKTREE_STAGE_BUILD_EXCEPTION: "建树过程异常（目录/文件系统）",
    WORKTREE_STAGE_REPO_MISMATCH: "会话 CWD 不属于任务目标仓库",
    WORKTREE_STAGE_TARGET_WRITABLE: "目标实现仓库不可写",
    WORKTREE_STAGE_CREDENTIAL: "git 凭据通道不可用（askpass/gitdir）",
}

WORKTREE_STAGE_PRIORITY = {
    WORKTREE_STAGE_BASELINE: 5,
    WORKTREE_STAGE_BASE: 3,
    WORKTREE_STAGE_HEAD_REPAIR: 2,
    WORKTREE_STAGE_ADD: 1,
    WORKTREE_STAGE_BUILD_EXCEPTION: 1,
    WORKTREE_STAGE_REPO_MISMATCH: 4,
    WORKTREE_STAGE_TARGET_WRITABLE: 5,
    WORKTREE_STAGE_CREDENTIAL: 6,
}

_LAST_WORKTREE_FAILURE: dict = {}
_LAST_WORKTREE_FAILURE_MAX = 200
_LAST_WORKTREE_FAILURE_REPO_TTL = 900


def _record_worktree_failure(repo_key: str, stage: str, stderr: str,
                             head_repair: dict = None, issue_num=None,
                             agent_type: str = "", error_code: str = "") -> None:
    key = _failure_key(repo_key, issue_num, agent_type)
    prev = _LAST_WORKTREE_FAILURE.get(key) or {}
    prev_stage = prev.get("stage") or ""
    if prev_stage and (WORKTREE_STAGE_PRIORITY.get(stage, 0)
                       < WORKTREE_STAGE_PRIORITY.get(prev_stage, 0)):
        log.info(f"repogit keep earlier failure scene repo={repo_key or '-'} "
                 f"issue={issue_num or '-'} agent={agent_type or '-'} "
                 f"kept_stage={prev_stage} dropped_stage={stage} "
                 f"dropped_stderr={(stderr or '')[:160]}")
        return
    _LAST_WORKTREE_FAILURE[key] = {
        "stage": stage,
        "stderr": (stderr or "").strip()[:600],
        "error_code": (error_code or "").strip(),
        "head_repair": dict(head_repair or {}),
        "issue_num": str(issue_num or ""),
        "agent_type": agent_type or "",
        "at": time.time(),
    }
    if len(_LAST_WORKTREE_FAILURE) > _LAST_WORKTREE_FAILURE_MAX:
        for _k, _ in sorted(_LAST_WORKTREE_FAILURE.items(),
                            key=lambda kv: kv[1].get("at", 0))[:len(_LAST_WORKTREE_FAILURE)
                                                          - _LAST_WORKTREE_FAILURE_MAX]:
            _LAST_WORKTREE_FAILURE.pop(_k, None)


def _failure_key(repo_key: str, issue_num=None, agent_type: str = "") -> str:
    if issue_num or agent_type:
        return f"{repo_key}|{issue_num or ''}|{agent_type or ''}"
    return repo_key


def worktree_last_failure(repo_key: str, issue_num=None, agent_type: str = "") -> dict:
    rk = repo_key or ""
    if not rk:
        return {}
    if issue_num or agent_type:
        hit = _LAST_WORKTREE_FAILURE.get(_failure_key(rk, issue_num, agent_type))
        if hit:
            return dict(hit)
    repo_hit = _LAST_WORKTREE_FAILURE.get(rk, {}) or {}
    if not repo_hit:
        return {}
    if time.time() - float(repo_hit.get("at") or 0) > _LAST_WORKTREE_FAILURE_REPO_TTL:
        return {}
    return dict(repo_hit)


_DEGRADE_REFUSED_TTL = 900
_DEGRADE_REFUSED: dict = {}
_DEGRADE_REFUSED_MAX = 200


def mark_degrade_refused(repo_key: str, issue_num=None, agent_type: str = "",
                         reason: str = "", code: str = "") -> None:
    if not repo_key:
        return
    key = _failure_key(repo_key, issue_num, agent_type)
    _DEGRADE_REFUSED[key] = {
        "code": (code or "").strip() or WORKSPACE_UNCLASSIFIED,
        "reason": (reason or "").strip()[:300],
        "at": time.time(),
    }
    if len(_DEGRADE_REFUSED) > _DEGRADE_REFUSED_MAX:
        for _k, _ in sorted(_DEGRADE_REFUSED.items(),
                            key=lambda kv: kv[1].get("at", 0))[:len(_DEGRADE_REFUSED)
                                                          - _DEGRADE_REFUSED_MAX]:
            _DEGRADE_REFUSED.pop(_k, None)


def degrade_refused(repo_key: str, issue_num=None, agent_type: str = "") -> dict:
    if not repo_key:
        return {}
    key = _failure_key(repo_key, issue_num, agent_type)
    hit = _DEGRADE_REFUSED.get(key)
    if not hit:
        return {}
    if time.time() - float(hit.get("at") or 0) > _DEGRADE_REFUSED_TTL:
        _DEGRADE_REFUSED.pop(key, None)
        return {}
    return dict(hit)


def _mark_baseline_unavailable(repo_key: str, issue_num=None, agent_type: str = "",
                               err=None) -> None:
    text = str(err) if err is not None else "无可校验基线"
    mark_degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type,
                         reason=text, code=WORKSPACE_BASELINE_UNAVAILABLE)
    _record_worktree_failure(repo_key, WORKTREE_STAGE_BASELINE, text,
                             issue_num=issue_num, agent_type=agent_type)
    log.warning(f"repogit workspace.baseline_unavailable repo={repo_key or '-'} "
                f"issue={issue_num or '-'} agent={agent_type or '-'} "
                f"error_code={WORKSPACE_BASELINE_UNAVAILABLE} {text}")


def clear_worktree_failure(repo_key: str = "", issue_num=None,
                           agent_type: str = "") -> None:
    if not repo_key:
        _LAST_WORKTREE_FAILURE.clear()
        _DEGRADE_REFUSED.clear()
        return
    if issue_num or agent_type:
        _LAST_WORKTREE_FAILURE.pop(_failure_key(repo_key, issue_num, agent_type), None)
        _DEGRADE_REFUSED.pop(_failure_key(repo_key, issue_num, agent_type), None)
        return
    for key in [k for k in list(_LAST_WORKTREE_FAILURE)
                if k == repo_key or k.startswith(f"{repo_key}|")]:
        _LAST_WORKTREE_FAILURE.pop(key, None)
    for key in [k for k in list(_DEGRADE_REFUSED)
                if k == repo_key or k.startswith(f"{repo_key}|")]:
        _DEGRADE_REFUSED.pop(key, None)


_CREDENTIAL_STAGE_HINTS = {
    "empty": "仓库 bot 凭据值为空或被撤销",
    "undecryptable": "仓库 bot 凭据密文无法解密（密钥不匹配或行被破坏）",
    "expired": "仓库 bot 凭据已标记过期",
    "not_configured": "该仓库未配置任何可用凭据（无 bot，也无归属者/会话用户凭据）",
}


def repo_base_has_refs(repo_key: str) -> "bool | None":
    try:
        base = repo_base_dir(repo_key)
    except Exception:
        return None
    return _probe_origin_refs(base, token="")


def worktree_credential_error(repo_key: str, token_result=None,
                              failure_scene=None) -> str:
    if not repo_key:
        return ""
    scene_stage = (failure_scene or {}).get("stage") or ""
    if scene_stage != WORKTREE_STAGE_BASE and repo_base_has_refs(repo_key) is False:
        return ("empty_repo: 仓库还没有任何提交（远端 0 条分支）；"
                "请先在仓库放置一个初始提交后再派任务（这不是凭据问题）")
    try:
        from src.kernel.token_resolver import (
            CREDENTIAL_ATTRIBUTION_UNAVAILABLE, CREDENTIAL_ATTRIBUTION_UNATTRIBUTED,
            resolve_exec_token,
        )
        sel = token_result if token_result is not None else resolve_exec_token(repo_key)
    except Exception as e:
        log.warning(f"repogit: credential attribution failed {repo_key}: {e}")
        return ""
    if getattr(sel, "token", ""):
        return ""
    stage = getattr(sel, "stage", "") or ""
    attribution = getattr(sel, "attribution", "") or ""
    if not stage and attribution in (CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                                     CREDENTIAL_ATTRIBUTION_UNATTRIBUTED):
        log.warning(f"repogit: credential attribution {attribution} for {repo_key}: "
                    f"{getattr(sel, 'attribution_detail', '') or '-'}")
        return ""
    stage = stage or "not_configured"
    hint = _CREDENTIAL_STAGE_HINTS.get(stage, "凭据不可用")
    return (f"credential_{stage}: {hint}；建树取 token 为空，本轮无法 clone/fetch")


def _worktree_error_code(fail: dict, refused: dict) -> str:
    stage_code = str((fail or {}).get("error_code") or "").strip()
    if stage_code:
        return stage_code
    return str((refused or {}).get("code") or "").strip()


def worktree_failure_error(repo_key: str, issue_num=None, agent_type: str = "",
                           token_result=None, failure_scene=None) -> str:
    fail = (failure_scene if failure_scene is not None
            else worktree_last_failure(repo_key, issue_num=issue_num,
                                       agent_type=agent_type))
    cred = worktree_credential_error(repo_key, token_result=token_result,
                                     failure_scene=fail)
    if cred:
        return cred
    if not fail:
        return ""
    stage = fail.get("stage") or WORKTREE_STAGE_ADD
    stderr = (fail.get("stderr") or "").strip()
    repair = fail.get("head_repair") or {}
    failure_text = _WORKTREE_STAGE_FAILURE_TEXT.get(stage, "git worktree add 失败")
    parts = [f"{stage}: {failure_text}"]
    if repair:
        prev = repair.get("previous") or "unreadable"
        cur = repair.get("current") or "-"
        if repair.get("repaired"):
            parts.append(f"已执行 HEAD 自愈：{prev} → {cur}")
        elif repair.get("detail"):
            parts.append(f"HEAD 自愈未成功：{repair.get('detail')}")
    if stderr:
        parts.append(f"git 原文：{stderr}")
    try:
        from src.kernel.token_resolver import (
            CREDENTIAL_ATTRIBUTION_UNAVAILABLE, CREDENTIAL_ATTRIBUTION_UNATTRIBUTED,
            resolve_exec_token,
        )
        _sel = token_result if token_result is not None else resolve_exec_token(repo_key)
        if (getattr(_sel, "attribution", "") in (CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                                                 CREDENTIAL_ATTRIBUTION_UNATTRIBUTED)
                and not getattr(_sel, "token", "")):
            parts.append("凭据归因不可用（未据此判定为凭据问题）")
    except Exception as e:
        log.warning(f"repogit: worktree failure attribution note failed {repo_key}: {e}")
    _refused = degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type)
    _code = _worktree_error_code(fail, _refused)
    if _code:
        parts.append(f"error_code={_code}")
    return "；".join(parts)


def worktree_add_error_code(stderr: str) -> str:
    if capacity_errno_reason(stderr):
        return WORKSPACE_NO_SPACE
    return WORKSPACE_WORKTREE_CONFLICT


def worktree_failure_code(repo_key: str, issue_num=None, agent_type: str = "") -> str:
    fail = worktree_last_failure(repo_key, issue_num=issue_num, agent_type=agent_type)
    refused = degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type)
    return _worktree_error_code(fail, refused)


def _ensure_repo_base_with_context(repo_key: str, token: str, issue_num, agent_type: str,
                                   no_progress_task: dict | None = None,
                                   event_seq=None, work_branch: str = "",
                                   resolution_out: list | None = None) -> str | None:
    kwargs = {}
    try:
        params = inspect.signature(ensure_repo_base).parameters
        if "no_progress_task" in params:
            kwargs["no_progress_task"] = no_progress_task
        if "event_seq" in params:
            kwargs["event_seq"] = event_seq
        if "work_branch" in params:
            kwargs["work_branch"] = work_branch
        if "_resolution_out" in params:
            kwargs["_resolution_out"] = resolution_out
    except (TypeError, ValueError):
        pass
    return ensure_repo_base(repo_key, token, issue_num=issue_num,
                            agent_type=agent_type, **kwargs)


def _auto_reset_delivery_workspace(repo_key: str, agent_type: str, issue_num,
                                   token: str = "", pr_number="", task_id: str = "",
                                   event_seq=None, detail: str = "") -> dict:
    out = {"ok": False, "removed": False, "reason": ""}
    try:
        removed = cleanup_issue_worktree(
            repo_key, agent_type, issue_num, token=token,
            reason=DELIVERY_REASON_UNREFRESHABLE, task_id=task_id,
            pr_number=pr_number)
    except Exception as e:
        out["reason"] = f"workspace_reset_failed: {e}"
        log.warning(f"repogit delivery recovery workspace reset failed "
                    f"issue={issue_num} agent={agent_type}: {e}")
        return out
    out["removed"] = bool(removed)
    out["ok"] = bool(removed)
    if not removed:
        out["reason"] = "workspace_reset_refused"
    log.warning(
        f"repogit delivery recovery auto-reset issue={issue_num} "
        f"agent={agent_type} pr=#{pr_number or '-'} removed={out['removed']} "
        f"reason={detail or DELIVERY_REASON_UNREFRESHABLE} "
        f"recovery_endpoint={WORKSPACE_RESET_ENDPOINT}")
    if event_seq:
        try:
            from src.domains.runtime.event_store import append_event_agent_logs
            append_event_agent_logs(int(event_seq), [{
                "type": "workspace_recovery",
                "ts": datetime.now(timezone.utc).isoformat(),
                "data": {
                    "action": "workspace_reset",
                    "reason": DELIVERY_REASON_UNREFRESHABLE,
                    "agent": agent_type,
                    "pr_number": str(pr_number or ""),
                    "removed": out["removed"],
                    "ok": out["ok"],
                    "recovery_endpoint": WORKSPACE_RESET_ENDPOINT,
                },
            }])
        except Exception as e:
            log.debug(f"repogit delivery recovery event log failed seq={event_seq}: {e}")
    return out


def _handle_reuse_baseline_checkout_failure(
        repo_key: str, agent_type: str, issue_num, issue_dir: str, base: str,
        branch: str, base_branch: str, delivery_branch: str, delivery_info,
        task_id: str, token: str, pr_number="", co_err: str = "",
        session_id: str = "") -> dict:
    """复用基线 checkout 失败的三种处置：在飞竞态 / 真脏重建 / 只读降级。

    Issue #6118：命中 ``would be overwritten by checkout`` 时先判断是否同工位
    另有在飞任务（租约或同 Issue 同 PR 的 DB 兄弟任务）——是则竞态 fail-closed
    保留现场；否则按真脏树损坏存档 + 重建。非 checkout 冲突按只读/普通失败处置。
    """
    if _is_checkout_would_overwrite(co_err):
        if workspace_in_flight(issue_dir, repo_key, issue_num, agent_type,
                               exclude_task_id=task_id, pr_number=pr_number,
                               session_id=session_id):
            mark_degrade_refused(repo_key, issue_num=issue_num,
                                 agent_type=agent_type, reason=co_err,
                                 code=WORKSPACE_REUSE_RACE)
            _record_worktree_failure(
                repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
                f"ensure_issue_worktree reuse checkout race "
                f"({WORKSPACE_REUSE_RACE}): {co_err}",
                issue_num=issue_num, agent_type=agent_type,
                error_code=WORKSPACE_REUSE_RACE)
            log.warning(f"issue6118: reuse checkout race "
                        f"error_code={WORKSPACE_REUSE_RACE} "
                        f"issue={issue_num} agent={agent_type} "
                        f"path={issue_dir}: {co_err[:200]}")
            return {"ok": False, "error_code": WORKSPACE_REUSE_RACE}
        _rebuild = _rebuild_reused_worktree_after_checkout_conflict(
            repo_key, issue_dir, base, branch, base_branch,
            issue_num, agent_type, task_id=task_id, token=token)
        if _rebuild.get("ok"):
            log.warning(f"issue6118: reuse checkout conflict, dirty worktree "
                        f"archived and rebuilt issue={issue_num} "
                        f"agent={agent_type} path={issue_dir}")
            return {"ok": True}
        _rebuild_reason = _rebuild.get("reason") or "unknown"
        mark_degrade_refused(repo_key, issue_num=issue_num,
                             agent_type=agent_type, reason=_rebuild_reason,
                             code=WORKSPACE_WORKTREE_REBUILD_FAILED)
        _record_worktree_failure(
            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
            f"ensure_issue_worktree checkout conflict rebuild "
            f"failed ({_rebuild_reason}): {co_err}",
            issue_num=issue_num, agent_type=agent_type,
            error_code=WORKSPACE_WORKTREE_REBUILD_FAILED)
        log.warning(f"issue6118: checkout conflict rebuild failed "
                    f"error_code={WORKSPACE_WORKTREE_REBUILD_FAILED} "
                    f"reason={_rebuild_reason} "
                    f"issue={issue_num} path={issue_dir}")
        return {"ok": False, "error_code": WORKSPACE_WORKTREE_REBUILD_FAILED}
    if not readonly_errno_reason(issue_dir, base):
        _record_worktree_failure(
            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
            f"ensure_issue_worktree baseline checkout failed: {co_err}",
            issue_num=issue_num, agent_type=agent_type)
        return {"ok": False}
    _hint = (f"远端目标分支 {delivery_branch} 不存在；工作区 gitdir 只读，"
             f"未能检出基线分支 {base_branch}，HEAD 保持原样，请勿视为已交付。")
    if isinstance(delivery_info, dict):
        delivery_info["branch_delivered"] = False
        delivery_info["branch_delivered_hint"] = _hint
    return {"ok": True, "branch_delivered_hint": _hint}


def _guard_reuse_baseline_checkout(repo_key: str, agent_type: str, issue_num,
                                   issue_dir: str, base: str, branch: str,
                                   base_branch: str, delivery_branch: str,
                                   delivery_info, task_id: str, token: str,
                                   pr_number="", session_id: str = "") -> dict:
    """Issue #6118：复用 worktree 执行基线 checkout 前的在飞/脏树闸门。

    返回 ``{"ok": True}`` = 已检出基线（或存档重建）完成，可把工位当就绪返回；
    ``{"ok": False, "error_code": ...}`` = 不得把该共用工位作为就绪工作区返回，
    调用方 fail-closed（不检出、不写 askpass、不返回目录）。

    QA 复审 Spec#1：命中在飞任务（有效租约或同 Issue 同 PR 的 DB 兄弟任务）时不再
    「跳过检出后继续返回同一 ``issue_dir``」——那会让第二个任务与在飞任务并发写同
    一目录。此处显式记录 ``WORKSPACE_REUSE_BUSY`` 并 fail-closed，由调度按失败重试/
    重派处置。在飞判定按 ``pr_number`` 限定当前工位，异 PR 兄弟任务不误判本工位忙。
    """
    if workspace_in_flight(issue_dir, repo_key, issue_num, agent_type,
                           exclude_task_id=task_id, pr_number=pr_number,
                           session_id=session_id):
        _busy_reason = (f"reuse baseline checkout refused: workspace in flight "
                        f"(lease or sibling task) at {issue_dir}")
        mark_degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type,
                             reason=_busy_reason, code=WORKSPACE_REUSE_BUSY)
        _record_worktree_failure(
            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION, _busy_reason,
            issue_num=issue_num, agent_type=agent_type,
            error_code=WORKSPACE_REUSE_BUSY)
        if isinstance(delivery_info, dict):
            delivery_info["branch_delivered"] = False
            delivery_info["branch_delivered_hint"] = (
                f"远端目标分支 {delivery_branch} 不存在；工作区仍有在飞任务，"
                f"不返回该共用旧工位（HEAD 保持原样），待其释放后重试。")
        log.warning(f"issue6118: refuse shared worktree while workspace in flight "
                    f"issue={issue_num} agent={agent_type} path={issue_dir} "
                    f"error_code={WORKSPACE_REUSE_BUSY}")
        return {"ok": False, "error_code": WORKSPACE_REUSE_BUSY}

    _dirty2, _b2, _h2 = _worktree_state(issue_dir, token=token)
    if _dirty2 > 0:
        _race_reason = (
            f"reuse checkout race: worktree became dirty "
            f"({_dirty2} files) between reuse gate and baseline "
            f"checkout at {issue_dir}")
        mark_degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type,
                             reason=_race_reason, code=WORKSPACE_REUSE_RACE)
        _record_worktree_failure(
            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION, _race_reason,
            issue_num=issue_num, agent_type=agent_type,
            error_code=WORKSPACE_REUSE_RACE)
        log.warning(f"issue6118: {_race_reason} "
                    f"error_code={WORKSPACE_REUSE_RACE} "
                    f"branch={_b2 or '-'} head={_h2 or '-'}")
        return {"ok": False, "error_code": WORKSPACE_REUSE_RACE}

    _ref_err = _ensure_baseline_tracking_ref(
        issue_dir, base, base_branch, token=token)
    if _ref_err:
        log.warning(f"issue5139: baseline tracking ref unavailable "
                    f"issue={issue_num} agent={agent_type} "
                    f"path={issue_dir}: {_ref_err[:200]}")
    _reuse_sha, _reuse_err = _resolve_baseline_commit(
        base, base_branch, token=token, repo_key=repo_key)
    if _reuse_sha:
        _co = _run_git(["-C", issue_dir, "checkout", "--detach",
                        _reuse_sha], token=token)
        _co_err = ((_co.stderr if _co is not None else "git exec failed")
                   or "").strip()
    else:
        _co = None
        _co_err = _reuse_err
    if _co is None or _co.returncode != 0:
        if _co is not None:
            _co_err = ((_co.stderr if _co is not None else "git exec failed")
                       or "").strip()
        log.warning(f"issue5139: reused inspector baseline checkout failed "
                    f"issue={issue_num} agent={agent_type} path={issue_dir}: "
                    f"{_co_err[:300]}")
        return _handle_reuse_baseline_checkout_failure(
            repo_key, agent_type, issue_num, issue_dir, base, branch,
            base_branch, delivery_branch, delivery_info, task_id, token,
            pr_number=pr_number, co_err=_co_err, session_id=session_id)
    log.info(f"issue5139: reused inspector checked out baseline "
             f"issue={issue_num} agent={agent_type} baseline={base_branch}")
    return {"ok": True}


def ensure_issue_worktree(repo_key: str, agent_type: str, issue_num, token: str = "",
                          work_branch: str = "", task_id: str = "",
                          strict_override=None, delivery_branch: str = "",
                          delivery_info=None, pr_number="",
                          delivery_sha: str = "", delivery_ref: str = "",
                          strict_delivery: bool = True,
                          author_pr_head: bool = False,
                          no_progress_task: dict | None = None,
                          event_seq=None,
                          _delivery_reset_attempted: bool = False,
                          _baseline_recovery_attempted: bool = False,
                          session_id: str = "") -> str | None:
    """确保共享基线 + Issue 级 worktree；基线类失败自动重建后重试一次。

    Issue #6096：``delivery_head_unrefreshable`` 不再直接终态——按
    ``WORKSPACE_RESET_ENDPOINT`` 同源动作（``cleanup_issue_worktree``，先归档再移除）
    自动重建工位后重试一次；仍失败才把原 ``WorkspaceBaselineError``（含
    ``recovery_endpoint``）上抛，保持 fail-closed 语义（不静默复用旧树）。

    Issue #6500：其余可自愈的基线失败（HEAD 不可解析/锁占用/脏树/纯落后/ff 失败/
    stale_*）不再直接判死——决定与执行分离：``worktree_guard.decide_baseline_recovery_reconcile``
    只读产出决定，``apply_baseline_recovery_reconcile`` 存档（dirty.patch/untracked）
    → 重置基线 → 重放 dirty patch → 校验；成功后返回已对齐的工作区。重试上限一次，
    仍失败才原样上抛（有未推送本地提交的分叉仍按 #4410/#4429 语义 fail-closed）。

    重试有界：``_delivery_reset_attempted`` / ``_baseline_recovery_attempted`` 保证
    同一次调用每类恢复最多一次，避免无限「失败 → reset → 失败」循环。
    """
    try:
        return _ensure_issue_worktree_impl(
            repo_key, agent_type, issue_num, token=token,
            work_branch=work_branch, task_id=task_id,
            strict_override=strict_override, delivery_branch=delivery_branch,
            delivery_info=delivery_info, pr_number=pr_number,
            delivery_sha=delivery_sha, delivery_ref=delivery_ref,
            strict_delivery=strict_delivery, author_pr_head=author_pr_head,
            no_progress_task=no_progress_task, event_seq=event_seq,
            session_id=session_id)
    except WorkspaceBaselineError as _ws_err:
        if (not _delivery_reset_attempted
                and getattr(_ws_err, "reason", "") == DELIVERY_REASON_UNREFRESHABLE):
            _rec = _auto_reset_delivery_workspace(
                repo_key, agent_type, issue_num, token=token,
                pr_number=pr_number, task_id=task_id, event_seq=event_seq,
                detail=str(_ws_err))
            if not _rec.get("ok"):
                raise
            log.warning(
                f"repogit delivery recovery retry issue={issue_num} "
                f"agent={agent_type} pr=#{pr_number or '-'} after workspace reset")
            return ensure_issue_worktree(
                repo_key, agent_type, issue_num, token=token,
                work_branch=work_branch, task_id=task_id,
                strict_override=strict_override, delivery_branch=delivery_branch,
                delivery_info=delivery_info, pr_number=pr_number,
                delivery_sha=delivery_sha, delivery_ref=delivery_ref,
                strict_delivery=strict_delivery, author_pr_head=author_pr_head,
                no_progress_task=no_progress_task, event_seq=event_seq,
                _delivery_reset_attempted=True,
                _baseline_recovery_attempted=_baseline_recovery_attempted,
                session_id=session_id)
        if not _baseline_recovery_attempted:
            _recovered = _try_baseline_recovery(
                repo_key, agent_type, issue_num, _ws_err, token=token,
                pr_number=pr_number, task_id=task_id)
            if _recovered:
                return _recovered
        raise


def _try_baseline_recovery(repo_key: str, agent_type: str, issue_num,
                           ws_err, token: str = "", pr_number="",
                           task_id: str = "") -> str | None:
    from src.domains.runtime.engine import worktree_guard as _wg
    _dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    _expected = (getattr(ws_err, "expected_baseline", "") or "").strip()
    try:
        _dec = _wg.decide_baseline_recovery_reconcile(
            _dir, expected_baseline=_expected,
            actual_head=getattr(ws_err, "actual_head", "") or "",
            ahead=getattr(ws_err, "ahead", None),
            behind=getattr(ws_err, "behind", None),
            reason=getattr(ws_err, "reason", "") or "",
            token=token)
    except Exception as e:
        log.warning(f"repogit baseline recovery decide failed issue={issue_num} "
                    f"agent={agent_type}: {e}")
        return None
    if _dec.get("action") != _wg.BASELINE_RECOVERY_RESET_REPLAY:
        log.warning(f"repogit baseline recovery not_applicable issue={issue_num} "
                    f"agent={agent_type} reason={getattr(ws_err, 'reason', '')} "
                    f"action={_dec.get('action')}")
        return None
    _metric_bump("baseline_recovery_attempted")
    _metrics_self_heal_inc("attempted", "reset_replay")
    try:
        _base = repo_base_dir(repo_key)
        with _repo_lock(_base):
            _res = _wg.apply_baseline_recovery_reconcile(
                _dir, repo_key, issue_num, agent_type, _dec, token=token,
                reason="baseline_mismatch_rebuild", task_id=task_id)
    except Exception as e:
        log.warning(f"repogit baseline recovery apply failed issue={issue_num} "
                    f"agent={agent_type}: {e}")
        _res = {"ok": False, "reason": str(e)[:200]}
    if _res.get("ok"):
        _metric_bump("baseline_recovery_succeeded")
        _metrics_self_heal_inc("healed", "reset_replay")
        log.warning(
            f"repogit baseline recovery retry issue={issue_num} agent={agent_type} "
            f"reason={getattr(ws_err, 'reason', '')} "
            f"head={(getattr(ws_err, 'actual_head', '') or '-')[:12]}->"
            f"{(_res.get('head_after') or '-')[:12]} "
            f"replay={_res.get('replay_status') or 'skipped'} "
            f"archive={_res.get('archive_dir') or '-'}")
        return _dir
    _metric_bump("baseline_recovery_failed")
    _metrics_self_heal_inc("refused", "reset_replay")
    log.warning(
        f"repogit baseline recovery failed issue={issue_num} agent={agent_type} "
        f"reason={getattr(ws_err, 'reason', '')} "
        f"apply_reason={_res.get('reason') or '-'} (fail-closed, re-raise)")
    return None


ANCHOR_TERMINAL_PR_STATES = ("closed", "merged")
ANCHOR_QUERY_ERROR_CLASSES = ("missing", "transient", "rejected", "invalid")


def _anchor_unbind_decision(issue_num, pr_number, pr_head_ref: str,
                            pr_state_info: dict) -> str:
    """Return an unbind reason only for a confirmed wrong-issue head or terminal PR.

    PR state query failures (missing/transient/rejected/invalid) must keep the
    PR-scoped workstation; they only emit a warning.
    """
    try:
        from src.domains.runtime.engine.branch_guard import branch_issue_number
    except ImportError as _hi_e:
        log.warning(f"anchor head ownership check failed "
                    f"issue={issue_num} pr=#{pr_number}: {_hi_e}")
        _head_issue = ""
    else:
        _head_issue = branch_issue_number(pr_head_ref) if pr_head_ref else ""
    _issue_ref = str(issue_num or "").strip().lstrip("#")
    _state = str((pr_state_info or {}).get("state") or "").strip().lower()
    _err = str((pr_state_info or {}).get("error_class") or "")
    if _head_issue and _issue_ref and _head_issue != _issue_ref:
        return "anchor_head_other_issue"
    if _state in ANCHOR_TERMINAL_PR_STATES:
        return f"anchor_pr_{_state}"
    if _err in ANCHOR_QUERY_ERROR_CLASSES:
        log.warning(f"workspace.anchor_kept issue={issue_num} pr=#{pr_number} "
                    f"head_ref={pr_head_ref or '-'} error_class={_err} "
                    f"(PR state query failed, keep PR workstation)")
    return ""


def _audit_anchor_unbind(repo_key: str, issue_num, agent_type: str,
                         pr_number, pr_head_ref: str, reason: str) -> None:
    try:
        from src.domains.runtime.engine.branch_guard import _audit_anchor_change
    except ImportError as _au_e:
        log.warning(f"workspace.anchor_unbind audit unavailable "
                    f"issue={issue_num} pr=#{pr_number}: {_au_e}")
        return
    _audit_anchor_change(
        "unbind", repo_key=repo_key, issue=str(issue_num or ""),
        old_head_ref=pr_head_ref, new_head_ref="",
        reason=reason, agent=agent_type, pr_number=str(pr_number or ""))


def _apply_anchor_unbind(repo_key: str, agent_type: str, issue_num, pr_number,
                         pr_head_ref: str, reason: str) -> dict:
    """Single exit applying anchor unbind state reset + audit."""
    log.warning(f"workspace.anchor_unbound issue={issue_num} agent={agent_type} "
                f"pr=#{pr_number} head_ref={pr_head_ref} "
                f"reason={reason} (fallback to baseline branch)")
    _audit_anchor_unbind(repo_key, issue_num, agent_type, pr_number,
                         pr_head_ref, reason)
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number="")
    branch = _issue_branch(issue_num)
    try:
        os.makedirs(os.path.dirname(issue_dir), exist_ok=True)
    except OSError as _ae:
        log.warning(f"repogit unbound issue dir create failed "
                    f"{repo_key}: {_ae}")
    return {
        "pr_number": "",
        "pr_head_ref": "",
        "pr_head_sha": "",
        "pr_head_available": None,
        "pr_head_mode": False,
        "pr_head_reason": reason,
        "delivery_ref": "",
        "delivery_sha": "",
        "author_pr": False,
        "issue_dir": issue_dir,
        "branch": branch,
    }


def _ensure_issue_worktree_impl(repo_key: str, agent_type: str, issue_num, token: str = "",
                          work_branch: str = "", task_id: str = "",
                          strict_override=None, delivery_branch: str = "",
                          delivery_info=None, pr_number="",
                          delivery_sha: str = "", delivery_ref: str = "",
                          strict_delivery: bool = True,
                          author_pr_head: bool = False,
                          no_progress_task: dict | None = None,
                          event_seq=None,
                          session_id: str = "") -> str | None:
    """确保共享基线 + Issue 级 worktree（任务 cwd）。已存在则**过闸门后**复用。

    work_branch 由调用方从 env_extra["GRAPE_WORK_BRANCH"] 传入（API 服务器从 MySQL 读取后注入）。

    Issue #2514 复用三道闸门（标记 → 分支 → 脏），任一命中拒绝复用并隔离重建：
    - stale_marker：归属标记缺失/与本 Issue 不符（历史 Issue 残留，#2506/#1931 的形态）；
    - wrong_branch：HEAD 不在 feat/issue-{N} 上（inspector 的 detached HEAD 放行）；
    - dirty：git status --porcelain 非空（平台轻文件/askpass 白名单除外）。
    拒绝处置 = 证据存档 patch → worktree remove --force → prune → 重建干净工作区
    （日志 `workspace.reuse_refused reason=... dirty_files=N`）。

    随后闸门三（基线校验）：`_resolve_base_branch` 锁定的 resolved 基线与 HEAD 比对，
    分叉/不可达抛 WorkspaceBaselineError（STRICT=0 降级 warn）。基线错误**不**在此吞掉。

    Issue #2245：基线/gitdir 只读时不再直接失败——只读基线跳过 fetch 复用，worktree 建/复用时
    自检 git 写权限，不可写则迁移到会话可写 gitdir（或降级标注只读）。
    Issue #2281：分支 ref 仍在时复用分支并标记「已找回」；ref 消失时从归档 bundle 恢复上一轮
    未推送 commit（仅在新建的基线 worktree 上执行，无归档/失败仅告警）。
    Issue #3375：pr_number 有值时 worktree 落 issues/<n>/pr-<pr>/<agent_type>，
    与 get_agent_workdir 的 PR 维度隔离键保持同构（同 Issue 多 PR 不共用工位）。
    Issue #4842：inspector（qa）工位以被审 PR head sha 为检出锚点（delivery_sha /
    pulls get），物化后校验 HEAD == head.sha，非只读不一致显式抛
    WorkspaceBaselineError，只读 gitdir 显式降级并给按 sha 取文件的替代。
    Issue #6038：PR 触发的 author（coding，带 pr_number 且 strict_delivery）工位
    同样按被审 PR head sha 同步本地 PR 维度分支并校验 HEAD == head.sha，避免在
    仅含基线的分支上静默开工；不破坏无 PR 的单仓 Issue 工位既有行为。
    """
    if not is_git_agent(agent_type):
        return None
    clear_worktree_failure(repo_key, issue_num=issue_num, agent_type=agent_type)
    _base_dir = repo_base_dir(repo_key)
    _base_resolution = []
    if _is_git_dir(_base_dir) and not probe_path_writable(_base_dir)[0]:
        base = _base_dir
        log.warning(f"repogit: shared base is read-only, reuse as-is: {_base_dir}")
    else:
        base = _ensure_repo_base_with_context(
                                repo_key, token, issue_num, agent_type,
                                no_progress_task=no_progress_task,
                                event_seq=event_seq,
                                work_branch=work_branch,
                                resolution_out=_base_resolution) or (_base_dir if _is_git_dir(_base_dir) else None)
    if not base:
        return None
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    try:
        os.makedirs(os.path.dirname(issue_dir), exist_ok=True)
    except Exception as e:
        log.warning(f"repogit worktree dir create failed {repo_key}: {e}")
        _record_worktree_failure(
            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
            f"ensure_issue_worktree dir create failed: {e}",
            issue_num=issue_num, agent_type=agent_type,
            error_code=(WORKSPACE_NO_SPACE if capacity_errno_reason(str(e)) else ""))
        return None
    branch = _issue_branch(issue_num, pr_number)
    _author_pr = bool(agent_type == "coding" and _pr_dir_key(pr_number)
                      and strict_delivery
                      and (author_pr_head or delivery_sha or delivery_ref))
    _delivery_branch, _branch_delivered, _baseline_checkout = _inspector_delivery_probe(
        repo_key, agent_type, issue_num, branch, delivery_branch, token)
    if _base_resolution:
        base_branch, requested_branch, _fb_reason = _base_resolution[0]
    else:
        try:
            base_branch, requested_branch, _fb_reason = _resolve_base_branch(
                base, token, repo_key, env_work_branch=work_branch,
                issue_id=str(issue_num or ""))
        except WorkspaceBaselineUnavailableError as _bu:
            _mark_baseline_unavailable(repo_key, issue_num=issue_num,
                                       agent_type=agent_type, err=_bu)
            return None
    _baseline_source = expected_baseline_source(
        base_branch, requested_branch, _fb_reason)
    log.info(f"workspace.baseline_resolved issue={issue_num} agent={agent_type} "
             f"expected_baseline={base_branch or '-'} "
             f"expected_baseline_source={_baseline_source} "
             f"requested_baseline={requested_branch or '-'} "
             f"fallback_reason={_fb_reason or '-'}")
    _branch_delivered_hint = ""
    if _baseline_checkout:
        _branch_delivered_hint = branch_not_delivered_hint(
            issue_num, base_branch, branch=_delivery_branch)
        branch = base_branch
        if isinstance(delivery_info, dict):
            delivery_info["branch_delivered"] = False
            delivery_info["branch_delivered_hint"] = _branch_delivered_hint
        log.warning(f"issue5139: delivery branch missing on remote, checkout baseline "
                    f"issue={issue_num} agent={agent_type} "
                    f"missing_branch={_delivery_branch} baseline={base_branch}")
    elif _branch_delivered is not None and isinstance(delivery_info, dict):
        delivery_info["branch_delivered"] = True
    # Issue #5241：PR 优化场景（场景 B）承接到作者类（coding）时，worktree 预置的检出
    # 内容必须对齐 PR head——本地分支基于 PR head tip 创建并 tracking
    # `origin/<PR head ref>`。PR head 无法解析/拉取时**显式告警降级**到基线，
    # 不静默回退 origin/main（避免再次「读旧内容」）。非 PR（issue）工作流 pr_number
    # 为空，检出基准维持原行为不变。
    _pr_head_ref = (delivery_ref or "").strip()
    _pr_head_sha = (delivery_sha or "").strip()
    _pr_head_reason = ""
    _pr_head_mode = False
    _pr_head_available = None
    _pr_head_unresolved_hint = ""
    _pr_state_info = {}
    if _pr_dir_key(pr_number) and strict_delivery and not is_inspector_agent(agent_type):
        _pr_head_available = True
        if not _pr_head_sha:
            _prh = resolve_pr_head_from_api(repo_key, pr_number, token=token)
            _pr_state_info = _prh
            _pr_head_sha = (_prh.get("sha") or "").strip()
            _pr_head_ref = _pr_head_ref or (_prh.get("ref") or "").strip()
            _pr_head_reason = _prh.get("reason") or ""
        else:
            _pr_state_info = resolve_pr_state_from_api(
                repo_key, pr_number, token=token)
        if not _pr_head_sha:
            _pr_head_available = False
            _pr_head_reason = _pr_head_reason or "pr_head_unresolved"
    _pr_head_ref = _pr_head_ref.strip()
    if _pr_head_ref.startswith("refs/heads/"):
        _pr_head_ref = _pr_head_ref[len("refs/heads/"):].strip()
    # 分支 ref 归一成短名（去掉 `refs/heads/`）：工位分支名、tracking
    # `origin/<ref>` 与 marker 共用同一形态，带前缀输入不再让 tracking 落空。
    _pr_head_ref = _pr_head_ref.strip()
    if _pr_head_ref.startswith("refs/heads/"):
        _pr_head_ref = _pr_head_ref[len("refs/heads/"):].strip()
    if (agent_type == "coding" and _pr_dir_key(pr_number) and strict_delivery
            and not is_inspector_agent(agent_type)):
        _unbind_reason = _anchor_unbind_decision(
            issue_num, pr_number, _pr_head_ref, _pr_state_info)
        if _unbind_reason:
            _unbound = _apply_anchor_unbind(
                repo_key, agent_type, issue_num, pr_number,
                _pr_head_ref, _unbind_reason)
            pr_number = _unbound["pr_number"]
            _pr_head_ref = _unbound["pr_head_ref"]
            _pr_head_sha = _unbound["pr_head_sha"]
            _pr_head_available = _unbound["pr_head_available"]
            _pr_head_mode = _unbound["pr_head_mode"]
            _pr_head_reason = _unbound["pr_head_reason"]
            delivery_ref = _unbound["delivery_ref"]
            delivery_sha = _unbound["delivery_sha"]
            _author_pr = _unbound["author_pr"]
            issue_dir = _unbound["issue_dir"]
            branch = _unbound["branch"]
    # Issue #5241：PR head 提交对象拉取（远端 fetch + 本地对象/ref 写）是锁外重活，
    # 移出 `_repo_lock` 临界区；进锁后再用本地 `cat-file` 复核对象仍可用，不可用则按
    # 既有降级路径处理，不静默用 origin/main 冒充 PR head。
    if _pr_head_available and _pr_head_sha:
        _ph_avail = ensure_delivery_commit(
            base, _pr_head_sha, ref=_pr_head_ref, pr_number=pr_number,
            token=token, target_dir=base, repo_key=repo_key)
        if _ph_avail.get("ok"):
            _pr_head_mode = True
        else:
            _pr_head_available = False
            _pr_head_reason = (_ph_avail.get("reason")
                               or _pr_head_reason or "pr_head_unreachable")
    _base_prefetched = False
    try:
        _pf = _run_git(["-C", base, "fetch", "origin", base_branch], token=token,
                       timeout=30, repo_key=repo_key)
        _base_prefetched = _pf is not None and _pf.returncode == 0
    except Exception as _pfe:
        log.warning(f"repogit baseline prefetch failed {repo_key} base={base_branch}: {_pfe}")
    with _repo_lock(base):
        try:
            if _pr_head_mode and not _object_reachable(base, _pr_head_sha, token=token):
                _pr_head_mode = False
                _pr_head_available = False
                _pr_head_reason = _pr_head_reason or "pr_head_unreachable_after_lock"
            if _pr_head_mode and _pr_head_ref:
                branch = _issue_branch(issue_num, pr_number, _pr_head_ref)
            if _pr_head_available is not None and not _pr_head_mode:
                _pr_head_unresolved_hint = (
                    f"PR #{pr_number} head 未能解析/拉取（{_pr_head_reason or 'unknown'}）；"
                    f"worktree 已降级为基线 {base_branch} 检出，HEAD 不代表 PR head，"
                    f"请先 fetch/checkout PR head 再修改。")
                log.warning(f"issue5241: pr head unavailable, explicit degrade to baseline "
                            f"issue={issue_num} pr=#{pr_number} agent={agent_type} "
                            f"reason={_pr_head_reason or 'unknown'} baseline={base_branch}")
            elif _pr_head_mode:
                log.info(f"issue5241: pr head checkout mode issue={issue_num} "
                         f"pr=#{pr_number} sha={_pr_head_sha[:12]} "
                         f"ref={_pr_head_ref or '-'} agent={agent_type}")
            if _pr_head_mode and _pr_head_ref:
                # 不把基线分支名当作工位分支（无效输入保护）：否则会把共享基线 checkout
                # 进工位，reset 时会移动基线 ref。
                if (_pr_head_ref not in ("HEAD", "detached")
                        and _pr_head_ref != base_branch
                        and _pr_head_ref != branch):
                    log.info(f"issue6873: pr worktree branch aligned to head ref "
                             f"issue={issue_num} pr=#{pr_number} "
                             f"branch={_pr_head_ref} previous={branch}")
                    branch = _pr_head_ref
            # Issue #4087：建树前 prune 失效 worktree 登记（目录已删除的旧条目），
            # 避免陈旧登记把分支/路径判定成「已占用」而升级为 refuse degrade；
            # prune 只清失效元数据，不影响活的工作树（Issue #4353 统一辅助函数）。
            _prune_worktree_registrations(base, token=token)
            _prep = prepare_worktree_target(repo_key, base, issue_dir, token=token,
                                            issue_num=issue_num, agent_type=agent_type,
                                            task_id=task_id)
            if not _prep.get("ok"):
                _conflict_reason = _prep.get("reason") or "worktree target conflict"
                _conflict_code = (_prep.get("error_code")
                                  or WORKSPACE_WORKTREE_CONFLICT)
                mark_degrade_refused(repo_key, issue_num=issue_num,
                                     agent_type=agent_type,
                                     reason=_conflict_reason,
                                     code=_conflict_code)
                _record_worktree_failure(
                    repo_key, WORKTREE_STAGE_ADD,
                    (f"worktree target conflict ({_conflict_reason}) at {issue_dir}"
                     + (f"; manual recovery: git worktree unlock {issue_dir} "
                        "&& git worktree prune"
                        if _conflict_code == WORKSPACE_WORKTREE_LOCKED else "")),
                    issue_num=issue_num, agent_type=agent_type,
                    error_code=_conflict_code)
                log.error(f"repogit workspace.worktree_target_conflict {repo_key} "
                          f"issue={issue_num} agent={agent_type} task={task_id or '-'} "
                          f"path={issue_dir} reason={_conflict_reason} "
                          f"error_code={_conflict_code} "
                          f"refuse=true read_only_marked=false")
                return None
            _has_git = _prep.get("action") == "legal"
            reuse = False
            _diverged_st = None
            _align_failed = ""
            foreign_kept = False
            if _has_git:
                dirty, cur_branch, _cur_head = _worktree_state(issue_dir, token=token)
                marker = _read_workspace_marker(issue_dir)
                reason = ""
                if not _pr_head_mode:
                    try:
                        from src.domains.runtime.engine import worktree_guard as _wg_pc
                        _pc = _wg_pc.precheck_workspace_consistency(issue_dir, token=token)
                        if _pc.get("action") == _wg_pc.PRECHECK_REBUILD:
                            reason = f"precheck_{_pc.get('reason') or 'rebuild'}"
                            _metric_bump("precheck_rebuild")
                            if _pc.get("lock_files"):
                                _wg_pc._clear_stale_git_locks(issue_dir)
                            log.warning(f"workspace.precheck_rebuild issue={issue_num} "
                                        f"agent={agent_type} path={issue_dir} "
                                        f"reason={_pc.get('reason') or 'rebuild'} "
                                        f"head_resolvable={_pc.get('head_resolvable')} "
                                        f"locks={len(_pc.get('lock_files') or [])}")
                    except Exception as _pc_e:
                        log.debug(f"workspace.precheck consistency skipped: {_pc_e}")
                if not reason and (not marker
                        or str(marker.get("issue_number", "")) != str(issue_num)
                        or str(marker.get("agent", "")) != str(agent_type)):
                    reason = "stale_marker"
                elif not reason and cur_branch and cur_branch != branch and not (
                        is_inspector_agent(agent_type) and cur_branch == "HEAD"):
                    reason = "wrong_branch"
                elif not reason and dirty > 0:
                    reason = "dirty"
                elif dirty < 0:
                    log.warning(f"workspace.reuse_status_unreadable issue={issue_num} "
                                f"agent={agent_type} path={issue_dir} (git status failed)")
                if not reason:
                    if not _pr_head_mode:
                        _st = _branch_vs_baseline(base, branch, base_branch, token=token, repo_key=repo_key, fetch=False)
                        if (_st["ahead"] > 0 and _st["behind"] > 0
                                and not is_inspector_agent(agent_type)
                                and (agent_type in _REUSE_CLEAN_AGENTS or _st["pushed"])):
                            reason = "diverged_ahead"
                        elif _st["ahead"] > 0 and _st["behind"] > 0:
                            _diverged_st = dict(_st)
                if reason:
                    if not _refuse_reuse(issue_dir, base, repo_key, issue_num,
                                         agent_type, reason, dirty,
                                         token=token, task_id=task_id):
                        reuse = True
                        foreign_kept = True
                else:
                    if (not is_inspector_agent(agent_type) and not _author_pr
                            and not _pr_head_mode):
                        try:
                            _pre = _precheck_baseline_alignment_locked(base, repo_key, agent_type, issue_num, base_branch, work_branch=work_branch, token=token, work_dir=issue_dir, pr_number=pr_number, task_id=task_id, event_seq=event_seq)
                            if _pre.get("action") == "aligned":
                                _diverged_st = None
                            elif _pre.get("action") == "failed":
                                _align_failed = _pre.get("reason") or "rebase_conflict"
                                _diverged_st = None
                            if _pre.get("action") not in ("not_needed",):
                                log.info(f"workspace.precheck issue={issue_num} "
                                         f"agent={agent_type} action={_pre.get('action')} "
                                         f"baseline={base_branch} behind={_pre.get('behind')} "
                                         f"threshold={_pre.get('threshold')} "
                                         f"reason={_pre.get('reason') or '-'}")
                        except _RepoLockStateChanged:
                            raise
                        except Exception as _pre_e:
                            log.warning(f"workspace.precheck_failed issue={issue_num} "
                                        f"agent={agent_type}: {_pre_e}")
                    log.info(f"workspace.reuse_ok issue={issue_num} agent={agent_type} "
                             f"path={issue_dir} baseline={base_branch}")
                    reuse = True
            elif (not is_inspector_agent(agent_type) and not _author_pr
                    and not _pr_head_mode):
                try:
                    _pre = _precheck_baseline_alignment_locked(base, repo_key, agent_type, issue_num, base_branch, work_branch=work_branch, token=token, work_dir="", pr_number=pr_number, task_id=task_id, event_seq=event_seq)
                    if _pre.get("action") not in ("not_needed",):
                        log.info(f"workspace.precheck issue={issue_num} agent={agent_type} "
                                 f"action={_pre.get('action')} baseline={base_branch} "
                                 f"behind={_pre.get('behind')} "
                                 f"threshold={_pre.get('threshold')} "
                                 f"reason={_pre.get('reason') or '-'}")
                except _RepoLockStateChanged:
                    raise
                except Exception as _pre_e:
                    log.warning(f"workspace.precheck_failed issue={issue_num} "
                                f"agent={agent_type}: {_pre_e}")
            _branch_reused = False
            _baseline_sha = ""
            if not reuse:
                if _pr_head_mode:
                    br = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                                   f"refs/heads/{branch}"], token=token)
                    _branch_reused = br is not None and br.returncode == 0
                    if _branch_reused:
                        _preserve_diverged_branch(base, branch, issue_num, token=token)
                        r = _run_git(["-C", base, "worktree", "add", "--force",
                                      issue_dir, branch], token=token)
                    else:
                        r = _run_git(["-C", base, "worktree", "add", issue_dir,
                                      "-b", branch, _pr_head_sha], token=token)
                elif _baseline_checkout:
                    _baseline_sha, _baseline_err = _resolve_baseline_commit(
                        base, base_branch, token=token, repo_key=repo_key)
                    if not _baseline_sha:
                        log.warning(f"repogit baseline ref unresolvable {repo_key}: "
                                    f"{_baseline_err}")
                        _record_worktree_failure(
                            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
                            f"ensure_issue_worktree baseline checkout failed: "
                            f"{_baseline_err}",
                            issue_num=issue_num, agent_type=agent_type)
                        return None
                    r = _run_git(["-C", base, "worktree", "add", "--detach", issue_dir,
                                  _baseline_sha], token=token)
                else:
                    br = _run_git(["-C", base, "show-ref", "--verify", "--quiet",
                                   f"refs/heads/{branch}"], token=token)
                    _branch_reused = br is not None and br.returncode == 0
                    if _branch_reused:
                        _st = _branch_vs_baseline(base, branch, base_branch, token=token, repo_key=repo_key, fetch=False)
                        if _st["ahead"] > 0 and _st["behind"] > 0:
                            if not is_inspector_agent(agent_type) and (
                                    agent_type in _REUSE_CLEAN_AGENTS or _st["pushed"]):
                                _pres_ref = _preserve_diverged_branch(
                                    base, branch, issue_num, token=token)
                                if _pres_ref and _reset_branch_to_baseline(
                                        base, branch, base_branch, issue_num,
                                        token=token, agent_type=agent_type):
                                    _st = _branch_vs_baseline(base, branch, base_branch, token=token, repo_key=repo_key, fetch=False)
                                if _st["behind"] == 0:
                                    _metric_bump("reuse_branch_aligned")
                                log.warning(
                                    f"workspace.reuse_branch_aligned issue={issue_num} "
                                    f"agent={agent_type} mode=reset preserved={_pres_ref or '-'} "
                                    f"ahead_after={_st['ahead']} behind_after={_st['behind']}")
                            else:
                                _diverged_st = dict(_st)
                                log.warning(
                                    f"workspace.diverged_pending_align issue={issue_num} "
                                    f"agent={agent_type} ahead={_st['ahead']} behind={_st['behind']} "
                                    f"(unpushed commits; preserve then rebase after worktree add)")
                        r = _run_git(["-C", base, "worktree", "add", "--force", issue_dir,
                                      branch], token=token)
                    else:
                        r = _run_git(["-C", base, "worktree", "add", issue_dir, "-b", branch,
                                      f"origin/{base_branch}"], token=token)
                stderr = ""
                if r is None or r.returncode != 0:
                    stderr = (r.stderr if r is not None else "git exec failed") or ""
                    log.warning(f"repogit worktree add failed {repo_key}: {stderr[:300]}")
                    _repair = {"ok": False}
                    if "head not found below refs/heads" in stderr.lower():
                        _repair = ensure_bare_head(
                            base, base_branch, token=token, repo_key=repo_key,
                            stage=WORKTREE_STAGE_HEAD_REPAIR)
                    if _repair.get("ok"):
                        log.warning(f"repogit worktree add retrying after HEAD repair "
                                    f"{repo_key} issue={issue_num} agent={agent_type} "
                                    f"previous={_repair.get('previous') or '-'} "
                                    f"current={_repair.get('current')}")
                        if _baseline_checkout:
                            r = _run_git(["-C", base, "worktree", "add", "--detach",
                                          issue_dir, _baseline_sha], token=token)
                        elif _pr_head_mode and _branch_reused:
                            r = _run_git(["-C", base, "worktree", "add", "--force",
                                          issue_dir, branch], token=token)
                        elif _pr_head_mode:
                            r = _run_git(["-C", base, "worktree", "add", issue_dir,
                                          "-b", branch, _pr_head_sha], token=token)
                        elif _branch_reused:
                            r = _run_git(["-C", base, "worktree", "add", "--force",
                                          issue_dir, branch], token=token)
                        else:
                            r = _run_git(["-C", base, "worktree", "add", issue_dir,
                                          "-b", branch, f"origin/{base_branch}"], token=token)
                        if r is not None and r.returncode == 0:
                            stderr = ""
                        else:
                            stderr = (r.stderr if r is not None else "git exec failed") or ""
                    if stderr and _is_missing_registered_worktree(stderr):
                        _heal = _recover_missing_registered_worktree(
                            repo_key, issue_dir, base, branch, base_branch,
                            _branch_reused, baseline_checkout=_baseline_checkout,
                            token=token)
                        if _heal.get("ok"):
                            stderr = ""
                        else:
                            log.warning(
                                f"repogit worktree add missing-registered self-heal "
                                f"failed {repo_key} issue={issue_num} "
                                f"agent={agent_type} task={task_id or '-'} "
                                f"(keep original error)")
                    if stderr:
                        _add_code = worktree_add_error_code(stderr)
                        _record_worktree_failure(
                            repo_key,
                            WORKTREE_STAGE_ADD if not _repair.get("ok")
                            else WORKTREE_STAGE_HEAD_REPAIR,
                            stderr, head_repair=_repair,
                            issue_num=issue_num, agent_type=agent_type,
                            error_code=_add_code)
                if stderr:
                    _ro_reason = readonly_errno_reason(issue_dir, base)
                    _stderr_hint = ("readonly-keyword"
                                    if _is_readonly_git_failure(stderr) else "no-readonly-keyword")
                    log.warning(f"repogit worktree add failed {repo_key}: {stderr[:300]} "
                                f"(readonly_probe={_ro_reason or 'none'}, "
                                f"stderr_hint={_stderr_hint})")
                    if _is_already_exists_collision(stderr):
                        if not _recover_worktree_already_exists(
                                repo_key, issue_dir, base, branch, base_branch,
                                _branch_reused, token=token):
                            mark_degrade_refused(repo_key, issue_num=issue_num,
                                                 agent_type=agent_type,
                                                 reason=stderr[:300],
                                                 code=WORKSPACE_WORKTREE_CONFLICT)
                            log.warning(f"repogit worktree add non-readonly failure, "
                                        f"refuse degrade {repo_key} "
                                        f"error_code={WORKSPACE_WORKTREE_CONFLICT} "
                                        f"refuse=true read_only_marked=false "
                                        f"(already-exists recovery failed)")
                            return None
                        _git_status = ensure_worktree_git_writable(repo_key, issue_dir, token=token, base=base, branch=branch, base_branch=base_branch)
                        if not _git_status.get("writable"):
                            log.warning(f"repogit: recovered worktree in read-only git mode "
                                        f"{repo_key}: {_git_status.get('reason', '')}")
                    elif not _ro_reason:
                        _fail_code = worktree_add_error_code(stderr)
                        mark_degrade_refused(repo_key, issue_num=issue_num,
                                             agent_type=agent_type,
                                             reason=stderr[:300],
                                             code=_fail_code)
                        log.warning(f"repogit worktree add non-readonly failure, refuse degrade "
                                    f"{repo_key} issue={issue_num} agent={agent_type} "
                                    f"task={task_id or '-'} "
                                    f"(errno=non-readonly) "
                                    f"error_code={_fail_code} "
                                    f"refuse=true read_only_marked=false")
                        return None
                    elif not _create_worktree_with_session_gitdir(
                            repo_key, issue_dir, base, branch, base_branch, token=token):
                        return None
                else:
                    _git_status = ensure_worktree_git_writable(repo_key, issue_dir, token=token, base=base, branch=branch, base_branch=base_branch)
                    if not _git_status.get("writable"):
                        log.warning(f"repogit: new worktree in read-only git mode {repo_key}: "
                                    f"{_git_status.get('reason', '')}")
            else:
                _git_status = ensure_worktree_git_writable(repo_key, issue_dir, token=token, base=base, branch=branch, base_branch=base_branch)
                if not _git_status.get("writable"):
                    log.warning(f"repogit: reuse worktree in read-only git mode {repo_key}: "
                                f"{_git_status.get('reason', '')}")
            if _pr_head_mode:
                _cur_pr_head = worktree_head_sha(issue_dir, token=token)
                if _cur_pr_head != _pr_head_sha:
                    _pdirty, _pbranch, _ = _worktree_state(issue_dir, token=token)
                    if _pdirty == 0 and _pbranch == branch:
                        _preserve_diverged_branch(base, branch, issue_num, token=token)

                        _pr_align = _align_author_worktree_to_sha(
                            issue_dir, _pr_head_sha, base=base, token=token,
                            repo_key=repo_key, issue_num=issue_num,
                            agent_type=agent_type, base_branch=base_branch,
                            task_id=task_id)
                        if not _pr_align.get("ok") and _pr_align.get("reason") not in (
                                "already_aligned", "dirty_skip"):
                            raise WorkspaceBaselineError(
                                issue_num, issue_dir, _pr_head_sha,
                                worktree_head_sha(issue_dir, token=token) or "",
                                None, None,
                                reason=f"delivery_align_{_pr_align.get('reason') or 'failed'}")
                        _cur_pr_head = worktree_head_sha(issue_dir, token=token)
                        log.warning(f"issue5241: worktree reset to pr head issue={issue_num} "
                                    f"pr=#{pr_number} path={issue_dir} "
                                    f"head={_cur_pr_head[:12] or '-'} "
                                    f"reason={_pr_align.get('reason') or 'aligned'}")
                    else:
                        log.warning(f"issue5241: worktree head != pr head, dirty/unreadable, "
                                    f"skip reset issue={issue_num} pr=#{pr_number} "
                                    f"head={_cur_pr_head[:12] or '-'} "
                                    f"expected={_pr_head_sha[:12]} branch={_pbranch or '-'} "
                                    f"dirty={_pdirty}")
                if _cur_pr_head == _pr_head_sha and _pr_head_ref:
                    _ref_ok = _run_git(
                        ["-C", base, "show-ref", "--verify", "--quiet",
                         f"refs/remotes/origin/{_pr_head_ref}"], token=token)
                    if _ref_ok is not None and _ref_ok.returncode == 0:
                        _up = _run_git(
                            ["-C", issue_dir, "branch", "--set-upstream-to",
                             f"origin/{_pr_head_ref}", branch], token=token)
                        if _up is None or _up.returncode != 0:
                            log.warning(f"issue5241: set upstream origin/{_pr_head_ref} "
                                        f"failed issue={issue_num} pr=#{pr_number}: "
                                        f"{((_up.stderr if _up is not None else 'git exec failed') or '')[:200]}")
                        else:
                            log.info(f"issue5241: tracking set to origin/{_pr_head_ref} "
                                     f"issue={issue_num} pr=#{pr_number} branch={branch}")
                    else:
                        log.warning(f"issue5241: origin/{_pr_head_ref} absent, "
                                    f"cannot set tracking issue={issue_num} pr=#{pr_number}")
            if _baseline_checkout and reuse:
                _guard = _guard_reuse_baseline_checkout(
                    repo_key, agent_type, issue_num, issue_dir, base, branch,
                    base_branch, _delivery_branch, delivery_info,
                    task_id, token, pr_number=pr_number, session_id=session_id)
                if not _guard.get("ok"):
                    return None
                if _guard.get("branch_delivered_hint"):
                    _branch_delivered_hint = _guard["branch_delivered_hint"]
                _ref_err = _ensure_baseline_tracking_ref(
                    issue_dir, base, base_branch, token=token)
                if _ref_err:
                    log.warning(f"issue5139: baseline tracking ref unavailable "
                                f"issue={issue_num} agent={agent_type} "
                                f"path={issue_dir}: {_ref_err[:200]}")
                _reuse_sha, _reuse_err = _resolve_baseline_commit(
                    base, base_branch, token=token, repo_key=repo_key)
                if _reuse_sha:
                    with _repo_lock_released(base):
                        _co = _run_git(["-C", issue_dir, "checkout", "--detach",
                                        _reuse_sha], token=token)
                    _co_err = ((_co.stderr if _co is not None else "git exec failed")
                               or "").strip()
                else:
                    _co = None
                    _co_err = _reuse_err
                if _co is None or _co.returncode != 0:
                    log.warning(f"issue5139: reused inspector baseline checkout failed "
                                f"issue={issue_num} agent={agent_type} path={issue_dir}: "
                                f"{_co_err[:300]}")
                    if not readonly_errno_reason(issue_dir, base):
                        _record_worktree_failure(
                            repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
                            f"ensure_issue_worktree baseline checkout failed: {_co_err}",
                            issue_num=issue_num, agent_type=agent_type)
                        return None
                    _branch_delivered_hint = (
                        f"远端目标分支 {_delivery_branch} 不存在；工作区 gitdir 只读，"
                        f"未能检出基线分支 {base_branch}，HEAD 保持原样，请勿视为已交付。")
                    if isinstance(delivery_info, dict):
                        delivery_info["branch_delivered"] = False
                        delivery_info["branch_delivered_hint"] = _branch_delivered_hint
                else:
                    log.info(f"issue5139: reused inspector checked out baseline "
                             f"issue={issue_num} agent={agent_type} baseline={base_branch}")
            _write_askpass(issue_dir, repo_key)
            _askpass_script = _configure_worktree_askpass(issue_dir, repo_key)
            if agent_type == "coding":
                _cred_fail = credential_channel_failure(
                    issue_dir, askpass_script=_askpass_script)
                if _cred_fail:
                    mark_degrade_refused(
                        repo_key, issue_num=issue_num, agent_type=agent_type,
                        reason=_cred_fail, code=CREDENTIAL_UNAVAILABLE)
                    _record_worktree_failure(
                        repo_key, WORKTREE_STAGE_CREDENTIAL, _cred_fail,
                        issue_num=issue_num, agent_type=agent_type,
                        error_code=CREDENTIAL_UNAVAILABLE)
                    log.warning(
                        f"repogit: credential channel unavailable, fail-fast "
                        f"repo={repo_key} issue={issue_num} agent={agent_type} "
                        f"path={issue_dir} error_code={CREDENTIAL_UNAVAILABLE} "
                        f"reason={_cred_fail}")
                    return None
            _archive_stale = False
            if not reuse and _branch_reused and not _pr_head_mode:
                _br_head = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
                _mark_auto_restored(
                    repo_key, issue_num, agent_type,
                    head=((_br_head.stdout or "").strip()
                          if _br_head is not None and _br_head.returncode == 0 else ""),
                    source="branch")
            elif not reuse and not _baseline_checkout and not _pr_head_mode:
                _restore = _restore_worktree_from_bundle_locked(base, issue_dir, repo_key, issue_num, agent_type, token, base_branch)
                _archive_stale = bool(_restore.get("stale"))
                if _restore.get("ok"):
                    _mark_auto_restored(repo_key, issue_num, agent_type,
                                        head=_restore.get("head", ""),
                                        bundle_path_arg=_restore.get("bundle_path", ""))
                    log.warning(
                        f"repogit: worktree rebuilt from archived bundle "
                        f"{repo_key} issue={issue_num} agent={agent_type} "
                        f"head={_restore.get('head', '')[:12]} "
                        f"bundle={_restore.get('bundle_path', '')}")
                elif _restore.get("bundle_path"):
                    log.warning(
                        f"repogit: bundle recovery failed, keep baseline worktree "
                        f"{repo_key} issue={issue_num} agent={agent_type} "
                        f"reason={_restore.get('reason', '')} "
                        f"bundle={_restore.get('bundle_path', '')}")
                else:
                    log.info(f"repogit: no archived bundle to recover "
                             f"{repo_key} issue={issue_num} agent={agent_type}")
            if (not reuse and not foreign_kept and not _baseline_checkout
                    and not is_inspector_agent(agent_type) and not _archive_stale):
                try:
                    from src.domains.runtime.engine.worktree_guard import (
                        reconcile_archived_worktree_changes as _reconcile_changes)
                    _rr = _reconcile_changes(
                        issue_dir, repo_key, issue_num, agent_type, token=token,
                        task_id=task_id)
                    if _rr.get("replay_ok"):
                        log.warning(
                            f"repogit: archived worktree changes replayed "
                            f"{repo_key} issue={issue_num} agent={agent_type} "
                            f"files={len(_rr.get('replayed_files') or [])}")
                    else:
                        log.warning(
                            f"repogit: archived worktree restore incomplete "
                            f"{repo_key} issue={issue_num} agent={agent_type} "
                            f"conflicts={', '.join(_rr.get('conflict_files') or [])} "
                            f"verify={_rr.get('reason', '')} "
                            f"steps={' ; '.join(_rr.get('recovery_steps') or [])}")
                except Exception as _rr_e:
                    log.warning(f"repogit: worktree restore reconcile error "
                                f"{repo_key} issue={issue_num}: {_rr_e}")
            if not foreign_kept:
                try:
                    _plat = restore_latest_platform_assets(
                        issue_dir, repo_key, issue_num, agent_type)
                    if not _plat.get("ok") and _plat.get("source"):
                        log.warning(
                            f"repogit: platform asset restore failed after rebuild "
                            f"{repo_key} issue={issue_num} agent={agent_type} "
                            f"reason={_plat.get('error', '')} "
                            f"source={_plat.get('source', '')}")
                except Exception as _plat_e:
                    log.warning(f"repogit: platform asset restore error "
                                f"{repo_key} issue={issue_num}: {_plat_e}")
            if (not foreign_kept and not is_inspector_agent(agent_type)
                    and not _author_pr and _diverged_st and not _align_failed):
                _align_ok = False
                _fail_reason = "rebase_conflict"
                try:
                    _align_res = _align_diverged_worktree_locked(base, issue_dir, issue_num, agent_type, base_branch, token=token, repo_key=repo_key, source="reuse", expected_branch=branch, task_id=task_id, event_seq=event_seq)
                    _align_ok = bool(_align_res.get("ok"))
                    _fail_reason = _align_res.get("reason") or "rebase_conflict"
                except _RepoLockStateChanged:
                    raise
                except Exception as _al_e:
                    log.warning(f"workspace.diverged_align_failed issue={issue_num} "
                                f"agent={agent_type} reason=exception: {_al_e}")
                if not _align_ok:
                    try:
                        _self_heal_ok = _self_heal_diverged_branch_locked(base, issue_dir, issue_num, agent_type, base_branch, branch, _diverged_st.get("ahead"), _diverged_st.get("behind"), token=token, task_id=task_id, event_seq=event_seq, repo_key=repo_key)
                        if _self_heal_ok:
                            _align_ok = True
                        else:
                            _align_failed = _fail_reason
                    except _RepoLockStateChanged:
                        raise
                    except Exception as _sh_e:
                        _align_failed = _fail_reason
                        log.warning(f"workspace.diverged_self_heal_failed issue={issue_num} "
                                    f"agent={agent_type} reason=exception: {_sh_e}")
            if not foreign_kept:
                _preset_reloc_failed = False
                _preset_reloc_error = ""
                if (reuse and not _align_failed and _session_gitdir_preference_enabled()
                        and gitdir_in_shared_base(repo_key, resolve_gitdir(issue_dir))):
                    _preset_status = ensure_worktree_git_writable(
                        repo_key, issue_dir, token=token, prefer_session=True)
                    if (_preset_status.get("preset_gitdir_relocation_failed")
                            or not _preset_status.get("writable")):
                        _preset_reloc_failed = True
                        _preset_reloc_error = (
                            _preset_status.get("preset_gitdir_relocation_error")
                            or _preset_status.get("reason") or "unknown")
                        log.warning(
                            f"repogit: preset gitdir relocation after align failed "
                            f"{repo_key} issue={issue_num} agent={agent_type}: "
                            f"{_preset_reloc_error}")
                try:
                    from src.domains.runtime.engine.worktree_guard import save_baseline
                    save_baseline(issue_dir, token=token)
                except Exception as _fg_e:
                    log.warning(f"repogit fidelity baseline failed {repo_key}: {_fg_e}")
                _install_branch_guard_hook(issue_dir, repo_key, branch)
            _base_ref_visible = bool(_base_prefetched
                                     and _shares_ref_store(base, issue_dir))
            _bs_refreshed = False
            if _author_pr:
                _align_res = _align_author_pr_delivery_locked(base, issue_dir, base, issue_num, delivery_info=delivery_info, token=token, delivery_sha=delivery_sha or _pr_head_sha, delivery_ref=delivery_ref or _pr_head_ref, pr_number=pr_number, repo_key=repo_key, agent_type=agent_type, base_branch=base_branch, task_id=task_id)
                if not foreign_kept and isinstance(_align_res, dict) and (
                        _align_res.get("aligned")):
                    try:
                        from src.domains.runtime.engine.worktree_guard import save_baseline
                        save_baseline(issue_dir, token=token)
                    except Exception as _fg2_e:
                        log.warning(f"repogit fidelity baseline refresh after author "
                                    f"align failed {repo_key}: {_fg2_e}")
            else:
                _anchor_attempt = 0
                while True:
                    try:
                        _align_res = _align_inspector_delivery_locked(base, issue_dir, base, issue_num, delivery_branch, agent_type, delivery_info, token, delivery_sha, delivery_ref, pr_number, repo_key, strict_delivery, _baseline_checkout, event_seq, _anchor_attempt)
                        break
                    except WorkspaceBaselineError as _abe:
                        if (getattr(_abe, "anchor_fallback", False)
                                and _anchor_attempt < 1):
                            _anchor_attempt += 1
                            from src.domains.runtime.engine import review_anchor as _ra
                            _obs = _ra.redispatch_observation(
                                {"injected_sha": getattr(_abe, "expected_baseline", "") or "",
                                 "live_sha": (getattr(_abe, "anchor", {}) or {}).get(
                                     "anchor_actual_sha", ""),
                                 "reason": getattr(_abe, "reason", "")},
                                repo_key=repo_key, pr_number=pr_number,
                                issue_number=issue_num, agent=agent_type,
                                attempt=_anchor_attempt,
                                reason=getattr(_abe, "reason", "") or "")
                            _ra.record_anchor_observation(
                                event_seq, _ra.OBS_KEY_ANCHOR_REDISPATCH, _obs)
                            log.warning(
                                f"repogit review anchor in-process re-align retry "
                                f"#{_anchor_attempt} (re-fetch pulls head, not a new A2A "
                                f"dispatch) issue={issue_num} agent={agent_type} "
                                f"enqueued_sha={(getattr(_abe, 'expected_baseline', '') or '')[:12] or '-'} "
                                f"reason={getattr(_abe, 'reason', '-')}")
                            continue
                        raise
                if is_inspector_agent(agent_type):
                    _bs_origin, _bs_local = _refresh_baseline_ref_locked(base, issue_dir, base_branch, token=token, repo_key=repo_key, fetch=not _base_ref_visible)
                    _bs_refreshed = bool(_bs_origin)
                    log.info(f"workspace.inspector_baseline_refreshed issue={issue_num} "
                             f"agent={agent_type} baseline={base_branch} "
                             f"attempted=True succeeded={_bs_refreshed} "
                             f"origin_sha={(_bs_origin or '-')[:12]} "
                             f"local_updated={_bs_local}")
            _branch_delivered_aligned = None
            _branch_delivered_head_check = ""
            _aligned_final = False
            if is_inspector_agent(agent_type) and isinstance(_align_res, dict):
                _aligned_sha = ((_align_res.get("sha") or "").strip()
                                or (_align_res.get("new_sha") or "").strip())
                _aligned_final = bool(_align_res.get("aligned")) and bool(_aligned_sha)
                _branch_delivered_aligned = _aligned_final
                _branch_delivered_head_check = (
                    (_align_res.get("head_check") or "").strip())
            if _baseline_checkout and isinstance(_align_res, dict):
                if _aligned_final:
                    _branch_delivered = True
                    _branch_delivered_hint = ""
                    if isinstance(delivery_info, dict):
                        delivery_info["branch_delivered"] = True
                        delivery_info.pop("branch_delivered_hint", None)
                    log.warning(f"issue5139: delivery branch missing but aligned to "
                                f"reviewed head; treat as delivered issue={issue_num} "
                                f"agent={agent_type} head={_aligned_sha[:12]}")
                else:
                    _branch_delivered = False
                    if isinstance(delivery_info, dict):
                        delivery_info["branch_delivered"] = False
            _pr_head_head_check = ""
            _pr_head_hint = _pr_head_unresolved_hint
            if _pr_head_available is not None:
                if _pr_head_mode:
                    _final_pr_head = worktree_head_sha(issue_dir, token=token)
                    if _final_pr_head == _pr_head_sha:
                        _pr_head_head_check = "verified"
                        _pr_head_hint = ""
                    else:
                        _pr_head_head_check = "mismatch"
                        _pr_head_hint = (
                            f"worktree HEAD {_final_pr_head[:12] or '-'} != PR #{pr_number} "
                            f"head {_pr_head_sha[:12]}；请先 `git fetch origin "
                            f"{_pr_head_ref or '<head-ref>'}` 并 checkout/reset 到 PR head 再修改。")
                        log.warning(f"issue5241: pr head mismatch issue={issue_num} "
                                    f"pr=#{pr_number} head={_final_pr_head[:12] or '-'} "
                                    f"expected={_pr_head_sha[:12]}")
                else:
                    _pr_head_head_check = "degraded_unresolved"
            _fresh_skip = bool(is_inspector_agent(agent_type) or _author_pr
                               or _pr_head_mode
                               or is_local_baseline_sentinel(base_branch))
            if not foreign_kept:
                ensure_workspace_baseline_materialized(
                    repo_key, issue_dir, base_branch, token=token,
                    issue_num=issue_num, agent_type=agent_type,
                    task_id=task_id, skip=_fresh_skip)
            if foreign_kept:
                log.warning(f"workspace.reuse_refused keep_foreign_unmarked "
                            f"issue={issue_num} agent={agent_type} path={issue_dir}")
            else:
                _ws_sub = apply_workspace_submodule_strategy(
                    issue_dir, token=token, repo_key=repo_key, skip=_fresh_skip)
                if _ws_sub.get("applied") and not _ws_sub.get("ok"):
                    log.warning(f"workspace.submodule_strategy_failed "
                                f"issue={issue_num} agent={agent_type} "
                                f"strategy={_ws_sub.get('strategy')} "
                                f"reason={_ws_sub.get('reason') or '-'}")
                _ws_identity = workspace_identity(
                    issue_dir, base_branch=base_branch, token=token, submodule=_ws_sub)
                _write_workspace_marker(issue_dir, issue_num, agent_type,
                                        baseline=base_branch, task_id=task_id,
                                        baseline_source=_baseline_source,
                                        branch_delivered=_branch_delivered,
                                        branch_delivered_hint=_branch_delivered_hint,
                                        branch_delivered_aligned=_branch_delivered_aligned,
                                        branch_delivered_head_check=_branch_delivered_head_check,
preset_gitdir_relocation_failed=_preset_reloc_failed,
                                        preset_gitdir_relocation_error=_preset_reloc_error
                                        if _preset_reloc_failed else "",
                                        pr_head_ref=_pr_head_ref,
                                        pr_head_sha=_pr_head_sha,
                                        pr_head_available=_pr_head_available,
                                        pr_head_head_check=_pr_head_head_check,
                                        pr_head_hint=_pr_head_hint,
                                        branch=branch,
                                        workspace_identity=_ws_identity,
                                        pr_number=pr_number)
                _exclude_marker_in_git(issue_dir, token=token)
            if not _pr_head_mode:
                _check_baseline = not (is_inspector_agent(agent_type) or _author_pr or is_local_baseline_sentinel(base_branch))
                _validate_issue_baseline_locked(base, issue_dir, issue_num, agent_type, base_branch, token=token, requested=requested_branch, strict_override=strict_override, expected_branch=branch, pre_align_failed=_align_failed, skip_for_author_pr=_author_pr, baseline_refreshed=(_bs_refreshed or _base_ref_visible), baseline_source=_baseline_source, task_id=task_id, event_seq=event_seq, check_baseline=_check_baseline)
            try:
                _srb = scene_repo_binding_status(repo_key, issue_dir, issue_num)
                if not _srb.get("ok"):
                    import json as _json
                    log.warning(f"repogit scene repo binding mismatch repo={repo_key} "
                                f"issue={issue_num} agent={agent_type} "
                                f"detail={_json.dumps(_srb, ensure_ascii=False, sort_keys=True)}")
            except Exception as _srb_e:
                log.debug(f"repogit: scene repo binding check skipped: {_srb_e}")
            clear_worktree_failure(repo_key, issue_num=issue_num, agent_type=agent_type)
            return issue_dir
        except WorkspaceBaselineError:
            raise
        except Exception as e:
            log.warning(f"repogit worktree failed {repo_key}: {e}")
            _record_worktree_failure(
                repo_key, WORKTREE_STAGE_BUILD_EXCEPTION,
                f"ensure_issue_worktree exception: {e}",
                issue_num=issue_num, agent_type=agent_type)
            return None


_BUNDLE_CREATE_TIMEOUT = 1800
_BUNDLE_FETCH_TIMEOUT = 600
_GIT_CONFIG_TIMEOUT = 15
_REV_PARSE_TIMEOUT = 15
_LS_REMOTE_TIMEOUT = 30


_BUNDLE_BASE_REF_CANDIDATES = ("@{upstream}", "refs/remotes/origin/HEAD",
                               "refs/remotes/origin/main", "refs/remotes/origin/master")


def bundle_base_ref(wt_dir: str, token: str = "") -> str:
    for ref in _BUNDLE_BASE_REF_CANDIDATES:
        r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                      f"{ref}^{{commit}}"], token=token)
        if r is None or r.returncode != 0:
            continue
        if ref == "refs/remotes/origin/HEAD":
            s = _run_git(["-C", wt_dir, "symbolic-ref", "--quiet",
                          "refs/remotes/origin/HEAD"], token=token)
            if s is not None and s.returncode == 0 and (s.stdout or "").strip():
                pointed = (s.stdout or "").strip()
                if pointed.startswith("refs/remotes/"):
                    return pointed[len("refs/remotes/"):]
        return ref
    return ""


def bundle_create(wt_dir: str, bundle_path: str, token: str = "",
                  rev_args: "list | None" = None) -> tuple:
    info = {"status": "created", "mode": "incremental", "bytes": 0,
            "unpushed": 0, "base_ref": ""}
    if rev_args is not None:
        info["mode"] = "explicit"
        info["base_ref"] = ""
        r = _run_git(["-C", wt_dir, "bundle", "create", bundle_path] + list(rev_args),
                     token=token, timeout=_BUNDLE_CREATE_TIMEOUT)
        if r is None:
            return False, "git exec failed", info
        if r.returncode != 0:
            return False, (r.stderr or "")[:300], info
        try:
            info["bytes"] = os.path.getsize(bundle_path)
        except Exception:
            info["bytes"] = 0
        return True, "", info
    base = bundle_base_ref(wt_dir, token=token)
    info["base_ref"] = base
    rev_args = None
    if base:
        cnt = _run_git(["-C", wt_dir, "rev-list", "--count", f"{base}..HEAD"],
                       token=token)
        if cnt is not None and cnt.returncode == 0:
            try:
                n = int((cnt.stdout or "0").strip() or 0)
            except ValueError:
                n = -1
            if n == 0:
                info["status"] = "skipped"
                return True, "", info
            if n > 0:
                info["unpushed"] = n
                rev_args = [f"{base}..HEAD"]
    if rev_args is None:
        info["mode"] = "full-fallback"
        rev_args = ["HEAD"]
    r = _run_git(["-C", wt_dir, "bundle", "create", bundle_path] + rev_args,
                 token=token, timeout=_BUNDLE_CREATE_TIMEOUT)
    if r is None:
        return False, "git exec failed", info
    if r.returncode != 0:
        return False, (r.stderr or "")[:300], info
    try:
        info["bytes"] = os.path.getsize(bundle_path)
    except Exception:
        info["bytes"] = 0
    return True, "", info


def unpushed_commits(wt_dir: str, token: str = "", limit: int = 0) -> "list | None":
    """HEAD 上远端引用不可达的提交 SHA（新→旧）；命令失败返回 None。

    范围与 ``bundle_create(exclude_remotes=True)`` 一致，是「哪些提交只在本地、
    bundle 才需要保全」的唯一事实来源。``limit`` 截断返回条数（仅用于展示），
    计数场景传 0 取全量。
    """
    r = _run_git(["-C", wt_dir, "rev-list", "HEAD", "--not", "--remotes"],
                 token=token, timeout=_REV_PARSE_TIMEOUT)
    if r is None or r.returncode != 0:
        return None
    shas = [s for s in (r.stdout or "").split() if s]
    return shas[:limit] if limit else shas


def bundle_verify(wt_dir: str, bundle_path: str, token: str = "") -> bool:
    r = _run_git(["-C", wt_dir, "bundle", "verify", bundle_path], token=token)
    return r is not None and r.returncode == 0


def fetch_from_bundle(wt_dir: str, bundle_path: str, token: str = "") -> tuple:
    r = _run_git(["-C", wt_dir, "fetch", bundle_path], token=token,
                 timeout=_BUNDLE_FETCH_TIMEOUT)
    if r is None:
        return False, "git exec failed"
    if r.returncode != 0:
        return False, (r.stderr or "")[:300]
    return True, ""


def latest_archived_bundle(repo_key: str, issue_num, agent_type: str = "") -> str:
    try:
        from src.domains.runtime.engine.worktree_guard import (
            BUNDLE_NAME, load_reset_record, reset_archive_root)
        rec = load_reset_record(repo_key, issue_num, agent_type) if agent_type else None
        if rec:
            p = str(rec.get("bundle_path") or "")
            return p if p and os.path.isfile(p) else ""
        cands = []
        if agent_type:
            root = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
            if os.path.isdir(root):
                for name in os.listdir(root):
                    p = os.path.join(root, name, BUNDLE_NAME)
                    if os.path.isfile(p):
                        cands.append((os.path.getmtime(p), p))
        return max(cands)[1] if cands else ""
    except Exception as e:
        log.warning(f"repogit: latest archived bundle lookup failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")
        return ""


_REPUSH_PROTECTED_BRANCHES = frozenset(("main", "master", "dev", "develop", "trunk"))


def _repush_branch_allowed(target_branch: str, issue_num,
                           record_branch: str) -> bool:
    b = (target_branch or "").strip()
    if not b or b in ("HEAD", "detached"):
        return False
    low = b.lower()
    if low in _REPUSH_PROTECTED_BRANCHES:
        return False
    if low.startswith(("release/", "releases/", "hotfix/", "weekly-")):
        return False
    issue_branch = _issue_branch(issue_num)
    return b.startswith("feat/") or b in (record_branch, issue_branch)


def _repush_resolve_bundle_head(repo_key, issue_num, agent_type, token,
                                base, bundle_path):
    import uuid
    _gkw = {"repo_key": repo_key} if token else {}
    _verify = _run_git(["-C", base, "bundle", "verify", bundle_path],
                       token=token, timeout=_BUNDLE_FETCH_TIMEOUT, **_gkw)
    if _verify is None or _verify.returncode != 0:
        return "", "", ("bundle_verify_failed",
                        ((_verify.stderr if _verify is not None else "")
                         or "git exec failed")[:300])
    temp_ref = f"refs/grape-repush/{issue_num}/{uuid.uuid4().hex}"
    _fetch = _run_git(["-C", base, "fetch", bundle_path, f"HEAD:{temp_ref}"],
                      token=token, timeout=_BUNDLE_FETCH_TIMEOUT, **_gkw)
    if _fetch is None or _fetch.returncode != 0:
        return "", temp_ref, ("fetch_failed",
                              ((_fetch.stderr if _fetch is not None else "")
                               or "git exec failed")[:300])
    _head = _run_git(["-C", base, "rev-parse", temp_ref], token=token,
                     timeout=_REV_PARSE_TIMEOUT, **_gkw)
    head_sha = ((_head.stdout or "").strip()
                if _head is not None and _head.returncode == 0 else "")
    if not head_sha:
        return "", temp_ref, ("ref_unresolved", "bundle HEAD 无法解析")
    return head_sha, temp_ref, None


def _repush_check_remote_tip(base, url, target_branch, head_sha, token, repo_key,
                             temp_remote_ref):
    _gkw = {"repo_key": repo_key} if token else {}
    _ls = _run_git(["-C", base, "ls-remote", url,
                    f"refs/heads/{target_branch}"],
                   token=token, timeout=_LS_REMOTE_TIMEOUT, **_gkw)
    if _ls is None or _ls.returncode != 0:
        return "", None, ("vcs_unreachable",
                          ((_ls.stderr if _ls is not None else "")
                           or "git ls-remote failed")[:300])
    remote_tip = ""
    for line in (_ls.stdout or "").splitlines():
        _parts = line.split()
        if len(_parts) >= 2 and _parts[1] == f"refs/heads/{target_branch}":
            remote_tip = _parts[0].strip()
            break
    if remote_tip:
        _fetch_tip = _run_git(
            ["-C", base, "fetch", url,
             f"refs/heads/{target_branch}:{temp_remote_ref}"],
            token=token, timeout=_BUNDLE_FETCH_TIMEOUT, **_gkw)
        if _fetch_tip is None or _fetch_tip.returncode != 0:
            return "", None, ("vcs_unreachable",
                              ((_fetch_tip.stderr if _fetch_tip is not None else "")
                               or "git fetch remote tip failed")[:300])
        _rt = _run_git(["-C", base, "rev-parse", temp_remote_ref], token=token,
                       timeout=_REV_PARSE_TIMEOUT, **_gkw)
        if _rt is not None and _rt.returncode == 0 and (_rt.stdout or "").strip():
            remote_tip = _rt.stdout.strip()
    from src.domains.runtime.engine import branch_guard
    if remote_tip:
        if remote_tip == head_sha:
            try:
                branch_guard.record_remote_sha(repo_key, target_branch, head_sha)
            except Exception as e:
                log.debug(f"repush: refresh lease expected skipped: {e}")
            return remote_tip, "远端分支已包含该提交（幂等）", None
        _contains = _run_git(["-C", base, "merge-base", "--is-ancestor",
                              head_sha, remote_tip], token=token, timeout=30, **_gkw)
        if _contains is not None and _contains.returncode == 0:
            try:
                branch_guard.record_remote_sha(repo_key, target_branch, remote_tip)
            except Exception as e:
                log.debug(f"repush: refresh lease expected skipped: {e}")
            return remote_tip, "远端分支已包含该提交（后代，幂等）", None
        _ff = _run_git(["-C", base, "merge-base", "--is-ancestor",
                        remote_tip, head_sha], token=token, timeout=30, **_gkw)
        if _ff is None or _ff.returncode != 0:
            return remote_tip, None, ("non_fast_forward",
                                      ("远端分支包含 bundle 之外的提交，拒绝非 fast-forward "
                                       f"推送: remote={remote_tip[:12]} head={head_sha[:12]}"))
    return remote_tip, None, None


def _apply_repush_error(out: dict, err: tuple) -> dict:
    out.update(code=err[0], reason=err[1])
    if len(err) > 2 and err[2]:
        out["reason_code"] = err[2]
    return out


def _repush_guarded_push(base, url, head_sha, target_branch, remote_tip, token,
                         repo_key, dry_run):
    _gkw = {"repo_key": repo_key} if token else {}
    from src.domains.runtime.engine import branch_guard
    try:
        _pr_state = ""
        if token:
            _pr_state = str((branch_guard.fetch_pr_state(
                repo_key, target_branch, token=token) or {}).get("state") or "")
        _verdict = branch_guard.check_push_allowed(
            repo_key, target_branch,
            remote_sha=remote_tip,
            pr_state=_pr_state, local_sha=head_sha, repo_dir=base,
            token=token)
    except Exception as e:
        return None, ("guard_blocked", f"push guard check failed: {e}"[:300],
                      getattr(e, "reason_code", "") or "")
    if not _verdict.get("allowed"):
        if not dry_run:
            branch_guard.apply_marker_pr_head_cleanup(
                _verdict, base, repo_key=repo_key)
        return None, ("guard_blocked",
                      (_verdict.get("message")
                       or f"push guard blocked: {_verdict.get('reason') or ''}")[:300],
                      _verdict.get("reason_code") or "")
    _refresh = _verdict.get("refresh_expected")
    if _refresh:
        try:
            branch_guard.record_remote_sha(repo_key, target_branch, _refresh)
        except Exception as e:
            log.debug(f"repush: refresh lease expected skipped: {e}")
    _fail_open = bool(_verdict.get("fail_open"))
    if dry_run:
        out = {"ok": True, "code": "dry_run", "pushed": False,
               "reason": (f"dry-run：将推送 {target_branch} @ {head_sha[:12]}"
                          + ("（远端为空，新建分支）" if not remote_tip
                             else "（fast-forward）"))}
        if _fail_open:
            out.update(branch_guard.lock_store_fail_open_payload(_verdict))
        return out, None
    branch_guard.apply_marker_pr_head_cleanup(_verdict, base, repo_key=repo_key)
    _push = _run_git(["-C", base, "push", url,
                      f"{head_sha}:refs/heads/{target_branch}"],
                     token=token, timeout=_BUNDLE_FETCH_TIMEOUT, **_gkw)
    if _push is None or _push.returncode != 0:
        _err = ((_push.stderr if _push is not None else "") or "git exec failed")
        _code = ("non_fast_forward" if "non-fast-forward" in _err.lower()
                 else "push_failed")
        return None, (_code, _err[:300])
    if not _fail_open:
        try:
            branch_guard.record_remote_sha(repo_key, target_branch, head_sha)
        except Exception as e:
            log.debug(f"repush: refresh lease expected skipped: {e}")
    out = {"ok": True, "code": "ok", "pushed": True,
           "reason": f"已推送 {target_branch} @ {head_sha[:12]}"}
    if _fail_open:
        out.update(branch_guard.lock_store_fail_open_payload(_verdict))
    return out, None


def repush_archived_bundle(repo_key: str, issue_num, agent_type: str = "coding",
                           token: str = "", branch: str = "",
                           open_mr: bool = False, dry_run: bool = False,
                           origin_task: str = "") -> dict:
    import uuid

    out = {"ok": False, "code": "", "reason": "", "branch": "", "head": "",
           "pushed": False, "already": False, "dry_run": bool(dry_run),
           "mr": {}, "error": ""}
    if not repo_key or not str(issue_num or "").strip():
        out.update(code="invalid_target", reason="缺少 repo_key 或 issue 编号")
        return out
    base = repo_base_dir(repo_key)
    if not _is_git_dir(base):
        out.update(code="no_base", reason=f"共享基线不存在: {base}")
        return out
    bundle_path = latest_archived_bundle(repo_key, issue_num, agent_type)
    if not bundle_path:
        out.update(code="no_bundle", reason="未找到归档 worktree.bundle")
        return out

    head_sha, temp_ref, _err = _repush_resolve_bundle_head(
        repo_key, issue_num, agent_type, token, base, bundle_path)
    if _err:
        _apply_repush_error(out, _err)
        return out
    out["head"] = head_sha
    temp_remote_ref = f"refs/grape-repush/{issue_num}/remote-{uuid.uuid4().hex}"
    _gkw = {"repo_key": repo_key} if token else {}
    _lease_cm = None
    try:
        _record = {}
        try:
            from src.domains.runtime.engine.worktree_guard import load_reset_record
            _record = load_reset_record(repo_key, issue_num, agent_type) or {}
        except Exception as e:
            log.debug(f"repush: reset record lookup skipped: {e}")
        target_branch = (str(branch or "").strip()
                         or str(_record.get("branch") or "").strip()
                         or _issue_branch(issue_num))
        if target_branch in ("HEAD", "detached"):
            target_branch = _issue_branch(issue_num)
        out["branch"] = target_branch
        _record_branch = str(_record.get("branch") or "").strip()
        if not _repush_branch_allowed(target_branch, issue_num, _record_branch):
            out.update(code="branch_not_allowed",
                       reason=("目标分支不在允许范围（feat/* 或归档/Issue 分支），拒绝"
                               f"向受保护基线或未知分支推送: {target_branch}"))
            return out
        try:
            url = clone_url_for(repo_key)
        except Exception as e:
            out.update(code="vcs_unreachable", reason=f"仓库地址解析失败: {e}"[:300])
            return out
        from src.domains.runtime.engine import branch_guard
        try:
            _cm = branch_guard.branch_lease(repo_key, target_branch)
            _lease = _cm.__enter__()
            _lease_cm = _cm
        except Exception as e:
            _code = getattr(e, "reason_code", "") or "guard_unavailable"
            out.update(code="guard_blocked", reason=f"分支租约不可用（{_code}）: {e}"[:300],
                       reason_code=_code)
            return out
        if not _lease.get("ok"):
            _why = (_lease.get("message") or _lease.get("reason")
                    or f"分支 {target_branch} 正被其它任务占用")
            _rc = _lease.get("reason_code") or ""
            out.update(code=("guard_blocked" if _rc not in ("", "guard_lease_rejected")
                             else "branch_locked"),
                       reason=_why, reason_code=_rc)
            return out

        remote_tip, _idempotent_reason, _err = _repush_check_remote_tip(
            base, url, target_branch, head_sha, token, repo_key, temp_remote_ref)
        if _err:
            _apply_repush_error(out, _err)
            return out
        if _idempotent_reason:
            out.update(ok=True, code="ok", already=True, reason=_idempotent_reason)
            out["mr"] = _existing_repush_mr(repo_key, issue_num, target_branch)
            if open_mr and not out["mr"]:
                out["mr"] = _open_repush_mr(repo_key, issue_num, target_branch,
                                            head_sha, token, origin_task)
            return out

        _push_update, _err = _repush_guarded_push(
            base, url, head_sha, target_branch, remote_tip, token,
            repo_key, dry_run)
        if _err:
            _apply_repush_error(out, _err)
            return out
        out.update(_push_update)
        if open_mr and out.get("ok"):
            out["mr"] = _open_repush_mr(repo_key, issue_num, target_branch,
                                        head_sha, token, origin_task)
        return out
    finally:
        if _lease_cm is not None:
            _lease_cm.__exit__(None, None, None)
        try:
            _run_git(["-C", base, "update-ref", "-d", temp_ref],
                     token=token, timeout=15, **_gkw)
            _run_git(["-C", base, "update-ref", "-d", temp_remote_ref],
                     token=token, timeout=15, **_gkw)
        except Exception as e:
            log.warning(f"repush: temp ref cleanup failed {temp_ref}: {e}")


def _existing_repush_mr(repo_key: str, issue_num, branch: str) -> dict:
    try:
        from src.domains.runtime.issue_closed_autoclose import _pr_source_branch
        from src.domains.runtime.engine.delivery_verify import find_delivery_prs
        prs, _err = find_delivery_prs(repo_key, int(issue_num))
        for pr in prs or []:
            if _pr_source_branch(pr) == branch:
                return {"number": pr.get("number") or pr.get("iid") or 0,
                        "url": pr.get("html_url") or pr.get("web_url") or "",
                        "existing": True}
    except Exception as e:
        log.warning(f"repush: existing MR lookup failed {repo_key} "
                    f"issue={issue_num} branch={branch}: {e}")
    return {}


def _open_repush_mr(repo_key: str, issue_num, branch: str, head_sha: str,
                    token: str, origin_task: str = "") -> dict:
    try:
        from src.domains.runtime.vcs.api_client import create_pr_for_repo
        baseline = resolve_delivery_baseline(repo_key, token=token,
                                             worktree_dir=repo_base_dir(repo_key))
        base_branch = str(baseline.get("baseline") or "")
        if not base_branch:
            return {"error": f"交付基线不可解析: {baseline.get('reason') or '-'}"}
        title = f"feat(issue-{issue_num}): repush archived commits"
        body = (f"Repush archived worktree commits for Issue #{issue_num}.\n\n"
                f"- branch: `{branch}`\n- head: `{head_sha}`\n")
        res = create_pr_for_repo(repo_key, token, title, branch, base_branch, body,
                                 origin_task=origin_task)
        if isinstance(res, dict) and res.get("error"):
            return {"error": str(res.get("error"))[:300]}
        return {"number": (res or {}).get("number") or (res or {}).get("iid") or 0,
                "url": (res or {}).get("html_url") or (res or {}).get("web_url") or "",
                "base": base_branch}
    except Exception as e:
        log.warning(f"repush: MR creation failed {repo_key} issue={issue_num} "
                    f"branch={branch}: {e}")
        return {"error": str(e)[:300]}


def _mark_auto_restored(repo_key: str, issue_num, agent_type: str,
                        head: str = "", bundle_path_arg: str = "",
                        source: str = "bundle") -> None:
    try:
        from src.domains.runtime.engine.worktree_guard import mark_worktree_restored
        mark_worktree_restored(repo_key, issue_num, agent_type,
                               head=head, bundle_path=bundle_path_arg,
                               source=source)
    except Exception as e:
        log.warning(f"repogit: mark auto-restored failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")


_RESTORE_ANCHOR = "_grape_runtime_worktree_archive_restore_total"
RESTORE_RESULTS = ("restored", "no_bundle", "bundle_verify_failed",
                   "archive_baseline_rewritten", "archive_base_tip_unknown",
                   "archive_baseline_check_error", "fetch_failed", "reset_failed")


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public

    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter

    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception as _anchor_e:
        log.debug(f"obs counter anchor unavailable: {type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_restore_total = None
try:
    _restore_total = _obs_counter(
        _RESTORE_ANCHOR,
        "grape_runtime_worktree_archive_restore_total",
        "worktree archive restore outcomes (per dispatch that rebuilds an issue worktree)",
        ["result"])
except Exception as _e:
    _restore_total = None
    log.warning(f"worktree archive restore counter unavailable: "
                f"{type(_e).__name__}: {_e}")


def _restore_result_label(res: dict) -> str:
    reason = str(res.get("reason") or "").split(":", 1)[0].strip()
    return reason if reason in RESTORE_RESULTS else "unknown"


def _restore_metrics_inc(result: str) -> None:
    if _restore_total is not None:
        try:
            _restore_total.labels(result=result).inc()
        except Exception as _me:
            log.debug(f"repogit: restore metric inc failed result={result}: {_me}")


def _archive_stale_reason(wt_dir: str, bundle_path: str, base_branch: str,
                          token: str = "") -> str:
    if not bundle_path:
        return ""
    manifest_path = os.path.join(os.path.dirname(bundle_path), "manifest.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception:
        log.warning(f"repogit: archive manifest unreadable, restore unguarded "
                    f"{manifest_path}")
        return ""
    base_tip = str(manifest.get("base_tip") or "").strip()
    if not base_tip:
        log.warning(f"repogit: archive without base_tip, restore unguarded "
                    f"{manifest_path}")
        return ""
    mb = base_branch or str(manifest.get("base_branch") or "").strip()
    stored_ref = str(manifest.get("base_ref") or "").strip()
    cands = ([f"origin/{mb}"] if mb else []) + ([stored_ref] if stored_ref else [])
    ref = ""
    for cand in dict.fromkeys(cands):
        have_ref = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet", cand],
                            token=token)
        if have_ref is not None and have_ref.returncode == 0:
            ref = cand
            break
    if not ref:
        log.warning(f"repogit: archive base guard skipped, no baseline ref for "
                    f"{manifest_path} in {wt_dir}")
        return ""
    have_tip = _run_git(["-C", wt_dir, "cat-file", "-e", f"{base_tip}^{{commit}}"],
                        token=token)
    if have_tip is None or have_tip.returncode != 0:
        return "archive_base_tip_unknown"
    anc = _run_git(["-C", wt_dir, "merge-base", "--is-ancestor", base_tip, ref],
                   token=token)
    if anc is None:
        return "archive_baseline_check_error"
    if anc.returncode == 0:
        return ""
    if anc.returncode == 1:
        return "archive_baseline_rewritten"
    return "archive_baseline_check_error"


def restore_worktree_from_bundle(wt_dir: str, repo_key: str, issue_num,
                                 agent_type: str = "", token: str = "",
                                 base_branch: str = "") -> dict:
    res = _restore_worktree_from_bundle_impl(wt_dir, repo_key, issue_num,
                                             agent_type, token, base_branch)
    _restore_metrics_inc(_restore_result_label(res))
    return res


def _restore_worktree_from_bundle_impl(wt_dir: str, repo_key: str, issue_num,
                                       agent_type: str = "", token: str = "",
                                       base_branch: str = "") -> dict:
    res = {"ok": False, "reason": "no_bundle", "bundle_path": "", "head": "",
           "stale": False}
    bundle_path = latest_archived_bundle(repo_key, issue_num, agent_type)
    if not bundle_path:
        return res
    res["bundle_path"] = bundle_path
    if not bundle_verify(wt_dir, bundle_path, token=token):
        res["reason"] = "bundle_verify_failed"
        return res
    stale = _archive_stale_reason(wt_dir, bundle_path, base_branch, token=token)
    if stale:
        res["reason"] = stale
        res["stale"] = True
        try:
            from src.domains.runtime.engine.worktree_guard import mark_archive_stale
            mark_archive_stale(
                repo_key, issue_num, agent_type, stale,
                manifest_path=os.path.join(os.path.dirname(bundle_path),
                                           "manifest.json"))
        except Exception as e:
            log.warning(f"repogit: mark archive stale failed {bundle_path}: {e}")
        log.warning(f"repogit: archived bundle belongs to a rewritten baseline, "
                    f"keep baseline worktree {repo_key} issue={issue_num} "
                    f"agent={agent_type} reason={stale} bundle={bundle_path}")
        return res
    ok, err = fetch_from_bundle(wt_dir, bundle_path, token=token)
    if not ok:
        res["reason"] = f"fetch_failed: {err}"
        return res
    r = _run_git(["-C", wt_dir, "reset", "--hard", "FETCH_HEAD"], token=token)
    if r is None or r.returncode != 0:
        res["reason"] = f"reset_failed: {(r.stderr if r else 'git exec failed')[:300]}"
        return res
    head = _run_git(["-C", wt_dir, "rev-parse", "HEAD"], token=token)
    res["head"] = ((head.stdout or "").strip()
                   if head is not None and head.returncode == 0 else "")
    res["ok"] = True
    res["reason"] = "restored"
    return res


def latest_archived_platform_snapshot(repo_key: str, issue_num,
                                      agent_type: str = "") -> tuple:
    cands = []
    try:
        from src.domains.runtime.engine.worktree_guard import (
            MANIFEST_NAME, PLATFORM_MATERIALIZED_DIRS, PLATFORM_SNAPSHOT_DIR,
            reset_archive_root)
        if agent_type:
            root = os.path.join(reset_archive_root(repo_key), str(issue_num or "0"))
            if os.path.isdir(root):
                for name in os.listdir(root):
                    archive_dir = os.path.join(root, name)
                    plat_root = os.path.join(archive_dir, PLATFORM_SNAPSHOT_DIR)
                    if not any(os.path.isdir(os.path.join(plat_root, d))
                               for d in PLATFORM_MATERIALIZED_DIRS):
                        continue
                    try:
                        with open(os.path.join(archive_dir, MANIFEST_NAME),
                                  "r", encoding="utf-8") as f:
                            manifest = json.load(f)
                    except Exception:
                        continue
                    if str(manifest.get("agent") or "") != agent_type:
                        continue
                    cands.append((os.path.getmtime(archive_dir), "archive",
                                  archive_dir))
        from src.kernel.repo_key import workspace_repo_dir
        art_dir = os.path.join(workspace_repo_dir(repo_key), "artifacts")
        if os.path.isdir(art_dir):
            for name in os.listdir(art_dir):
                if not (name.startswith("workspace-")
                        and name.endswith(".snapshot")):
                    continue
                snap = os.path.join(art_dir, name)
                manifest_path = os.path.join(snap, "manifest.json")
                try:
                    with open(manifest_path, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                except Exception:
                    continue
                if not manifest.get("dirs"):
                    continue
                source = str(manifest.get("source") or "").replace("\\", "/")
                if f"/issues/{issue_num}/" not in source:
                    continue
                if agent_type and not source.rstrip("/").endswith("/" + agent_type):
                    continue
                cands.append((os.path.getmtime(snap), "sidecar", snap))
    except Exception as e:
        log.warning(f"repogit: latest platform snapshot lookup failed "
                    f"{repo_key} issue={issue_num} agent={agent_type}: {e}")
        return "", ""
    if not cands:
        return "", ""
    _mtime, kind, path = max(cands, key=lambda c: c[0])
    return kind, path


def restore_latest_platform_assets(wt_dir: str, repo_key: str, issue_num,
                                   agent_type: str = "") -> dict:
    out = {"ok": False, "restored": [], "error": "", "source": ""}
    try:
        if not wt_dir or not os.path.isdir(wt_dir):
            out["error"] = "worktree dir missing"
            return out
        if _platform_assets_present(wt_dir):
            out["error"] = "platform assets already present"
            return out
        kind, path = latest_archived_platform_snapshot(repo_key, issue_num, agent_type)
        if not path:
            out["error"] = "no platform snapshot"
            return out
        out["source"] = f"{kind}:{path}"
        if kind == "archive":
            from src.domains.runtime.engine.worktree_guard import restore_platform_assets
            res = restore_platform_assets(path, wt_dir)
        else:
            res = restore_workspace_platform_assets(path, wt_dir)
        out["ok"] = bool(res.get("ok"))
        out["restored"] = list(res.get("restored") or [])
        out["error"] = res.get("error") or ""
        if out["ok"]:
            log.warning(f"repogit: platform assets restored after worktree rebuild "
                        f"{repo_key} issue={issue_num} agent={agent_type} "
                        f"dirs={', '.join(out['restored'])} source={out['source']}")
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    mark_platform_assets_restored)
                mark_platform_assets_restored(repo_key, issue_num, agent_type,
                                              out["restored"], out["source"])
            except Exception as e:
                log.warning(f"repogit: mark platform restore failed "
                            f"{repo_key} issue={issue_num}: {e}")
        return out
    except Exception as e:
        out["error"] = str(e)
        log.warning(f"repogit: platform asset restore failed {wt_dir}: {e}")
        return out


def pr_workdir_dir(repo_key: str, agent_type: str, pr_number="") -> str:
    from src.kernel.pr_scope import normalize_pr_number
    _pr = normalize_pr_number(pr_number)
    if not _pr:
        return ""
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "prs", _pr, agent_type)


def cleanup_pr_worktree(repo_key: str, agent_type: str, pr_number,
                        token: str = "", task_id: str = "",
                        reason: str = "") -> bool:
    issue_dir = pr_workdir_dir(repo_key, agent_type, pr_number)
    try:
        if not issue_dir or not os.path.isdir(issue_dir):
            return False
        from src.domains.runtime.engine.cleanup import workdir_has_active_task
        if workdir_has_active_task(issue_dir, exclude_task_id=task_id):
            log.info(f"workspace.cleanup PR dir deferred (active task reference) "
                     f"pr={pr_number} agent={agent_type} path={issue_dir}")
            return False
        _git_marker = os.path.join(issue_dir, ".git")
        _has_git = os.path.isfile(_git_marker) or os.path.isdir(_git_marker)
        if _has_git and is_git_agent(agent_type):
            try:
                from src.domains.runtime.engine.worktree_guard import archive_worktree_before_reset
                from src.kernel.pr_scope import normalize_pr_number
                _res = archive_worktree_before_reset(
                    issue_dir, repo_key, f"pr-{normalize_pr_number(pr_number)}", agent_type,
                    token=token, reason=reason or "pr_cleanup", task_id=task_id)
                if _res.get("risk") and not _res.get("ok"):
                    log.warning(f"repogit: PR worktree cleanup refused (archive failed) "
                                f"{repo_key} pr={pr_number} agent={agent_type}: "
                                f"{_res.get('error', '')}")
                    return False
            except Exception as _ge:
                log.warning(f"repogit: PR worktree reset guard failed, refuse cleanup "
                            f"{repo_key} pr={pr_number}: {_ge}")
                return False
        base = repo_base_dir(repo_key)
        if os.path.isdir(base):
            with _repo_lock(base):
                try:
                    _run_git(["-C", base, "worktree", "remove", "--force", issue_dir],
                             token=token)
                except Exception:
                    pass
        shutil.rmtree(issue_dir, ignore_errors=True)
        # Relocated gitdirs (workspace-local gitdir, default-on sandbox)
        # leave a prunable worktree entry; prune once the dir is gone.
        _prune_worktrees_after_removal(base, token=token)
        _drop_fidelity_baseline(issue_dir)
        removed = not os.path.isdir(issue_dir)
        if not removed:
            log.warning(f"workspace.cleanup PR dir kept (remove failed): "
                        f"pr={pr_number} agent={agent_type} path={issue_dir}")
        else:
            log.info(f"workspace.cleanup pr={pr_number} agent={agent_type} "
                     f"path={issue_dir} reason={reason or 'unspecified'}")
        return removed
    finally:
        # 「worktree 未清空」/「归档已落」的取证对所有出口统一回填（Issue #7091）。
        try:
            from src.kernel.pr_scope import normalize_pr_number
            _archive_num = f"pr-{normalize_pr_number(pr_number)}"
        except Exception:  # noqa: BLE001 - 规范化失败按原值兜底，取证不阻断回收
            _archive_num = f"pr-{pr_number}"
        _persist_worktree_archive_evidence(
            repo_key, agent_type, _archive_num, task_id=task_id,
            pr_number=pr_number, worktree=issue_dir)


def workspace_disposal_snapshot(repo_key: str, agent_type: str, issue_num,
                                pr_number="") -> dict:
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    marker = _read_workspace_marker(issue_dir)
    dirty, branch, head = _worktree_state(issue_dir, token="")
    _iid = f"#{issue_num}" if issue_num else ""
    return {
        "workdir": issue_dir,
        "baseline": str(marker.get("baseline") or ""),
        "branch": branch,
        "head": head,
        "dirty": dirty,
        "exists": os.path.isdir(issue_dir),
        "failed_event_seq": _latest_failed_event_seq(repo_key, _iid),
    }


def _persist_worktree_archive_evidence(repo_key: str, agent_type: str, issue_num,
                                       task_id: str = "", pr_number="",
                                       worktree: str = "") -> None:
    """把「交付物在哪」写回触发回收的任务事件 failure_info（Issue #7091）。

    取证必须在归档/推迟/删除**落实之后**取值：仅依据当时磁盘现场无法预知随后是否
    被删除，先取证会把待删现场误记为 ``worktree_preserved=True``。这里在回收结论
    确定后按 durable 记录（归档目录/推迟记录）重新取证，并只回填失败/取消终态任务，
    避免污染正常完成事件。取证失败只留痕，不改回收结论。
    """
    if not task_id:
        return
    try:
        from src.kernel.owner_db import owner_db
        _row = owner_db("runtime").cursor().execute(
            "SELECT event_seq, status FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
        if not _row:
            return
        _seq = int(_row[0] or 0)
        _status = str(_row[1] or "")
        if _seq <= 0 or _status not in ("failed", "cancelled", "timeout_failed"):
            return
        from src.domains.runtime.engine.worktree_guard import (
            latest_worktree_archive_evidence)
        _ev = latest_worktree_archive_evidence(
            repo_key, issue_num, agent_type, pr_number=pr_number,
            worktree=worktree)
        if not _ev:
            return
        from src.domains.runtime.event_store import merge_event_failure_info
        merge_event_failure_info(_seq, {"worktree_archive": _ev})
    except Exception as e:  # noqa: BLE001 - 取证失败不阻断回收
        log.debug(f"worktree archive evidence persist skipped "
                  f"{repo_key} issue={issue_num} task={task_id}: {e}")


def cleanup_issue_worktree(repo_key: str, agent_type: str, issue_num,
                           token: str = "", base_branch: str = "",
                           reason: str = "", task_id: str = "",
                           pr_number="", force: bool = False,
                           active_workdirs=_ACTIVE_UNSET) -> bool:
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    try:
        if (not force and not task_id and active_workdirs is not _ACTIVE_UNSET
                and _dir_under(issue_dir, active_workdirs)):
            return False
        # Issue #6472：任务派生的后台子进程未退出 → 即便任务已终态（租约已释放）也保留
        # 工作区，避免长门禁在目录被删后 `cd` 失败、无法重跑失败用例。force=True 仅用于
        # 操作者显式重置/重建（人工处置优先于存活引用）。
        if not force and workspace_children_live(issue_dir):
            log.info(f"workspace.cleanup deferred (surviving child processes) "
                     f"issue={issue_num} agent={agent_type} path={issue_dir} "
                     f"reason={reason or 'unspecified'}")
            return False
        # Issue #6508：带 task_id 的清理（终态/交付恢复）同样以同工位在飞 successor
        # 会话为前置，覆盖「守卫检查 → 删除」之间新派发任务的竞态。巡检/人工路径无
        # task_id（活跃判定在上游 issue 级集合），force=人工显式重置，二者不在此拦截。
        if not force and task_id and defer_workspace_reset_if_in_flight(
                repo_key, agent_type, issue_num, task_id=task_id,
                pr_number=pr_number, reason=reason or "cleanup"):
            return False
        # Issue #6875：无 task_id 的清理出口（巡检/终态批量回收）拿不到单任务租约，
        # 由调用方传入「当前活跃任务 cwd 集合」显式兜底。此前该形参一路透传到这里却
        # 从未被读取——传了 active_workdirs 也照样删目录，正在跑的活任务 cwd 被抹掉。
        # 带 task_id 时不用它：那种调用方的活跃集合本就含自身，判定交给
        # defer_workspace_reset_if_in_flight 的自排除口径，否则当前任务会把自己锁死
        # 在「别人在写」。
        if not force and not task_id and active_workdirs is not _ACTIVE_UNSET \
                and _dir_under(issue_dir,
                               {os.path.realpath(d) for d in (active_workdirs or set())}):
            log.info(f"workspace.cleanup deferred (active task cwd) "
                     f"issue={issue_num} agent={agent_type} path={issue_dir} "
                     f"reason={reason or 'unspecified'}")
            return False
        _git_marker = os.path.join(issue_dir, ".git")
        _has_git = os.path.isfile(_git_marker) or os.path.isdir(_git_marker)
        if os.path.isdir(issue_dir) and not _has_git and is_git_agent(agent_type):
            # N1（QA 第2轮）：非 git 残留（无 .git，worktree add 失败/中断的残片）——
            # 没有提交可丢，跳过归档守卫直接回收（口径与 guard_issue_workdir_removal
            # 一致）。单条 info 日志保留删除可观测性（QA 第5/6轮 I-i）。
            log.info(f"repogit: non-git leftover, remove directly "
                     f"{repo_key} issue={issue_num} agent={agent_type} reason={reason or 'cleanup'}")
        elif _has_git and is_git_agent(agent_type):
            try:
                from src.domains.runtime.engine.worktree_guard import archive_worktree_before_reset
                _res = archive_worktree_before_reset(
                    issue_dir, repo_key, issue_num, agent_type,
                    token=token, base_branch=base_branch,
                    reason=reason or "cleanup", task_id=task_id)
                if _res.get("risk") and not _res.get("ok"):
                    log.warning(f"repogit: worktree cleanup refused (archive failed) "
                                f"{repo_key} issue={issue_num} agent={agent_type}: "
                                f"{_res.get('error', '')}")
                    return False
            except Exception as _ge:
                log.warning(f"repogit: reset guard failed, refuse cleanup "
                            f"{repo_key} issue={issue_num}: {_ge}")
                return False
        # Issue #5044（Low）：守卫通过后才释放租约——守卫拒绝保留现场时，租约仍在，
        # 后续巡检/僵尸不会在无快照情况下再次删除该目录。
        release_workspace_lease(issue_dir, task_id=task_id)
        clear_workspace_children(issue_dir)
        base = repo_base_dir(repo_key)
        log.info(f"workspace.cleanup issue={issue_num} agent={agent_type} path={issue_dir} "
                 f"reason={reason or 'unspecified'} task_id={task_id or '-'}")
        if os.path.isdir(base):
            with _repo_lock(base):
                try:
                    _run_git(["-C", base, "worktree", "remove", "--force", issue_dir],
                             token=token)
                except Exception:
                    pass
        shutil.rmtree(issue_dir, ignore_errors=True)
        # Relocated gitdirs (workspace-local gitdir, default-on sandbox)
        # leave a prunable worktree entry; prune once the dir is gone.
        _prune_worktrees_after_removal(base, token=token)
        _drop_fidelity_baseline(issue_dir)
        removed = not os.path.isdir(issue_dir)
        if not removed:
            log.warning(f"workspace.cleanup dir kept (remove failed, #1891 read-only gitdir?): "
                        f"issue={issue_num} agent={agent_type} path={issue_dir}")
        else:
            # Issue #6508：重置已真正执行，清掉此前因活跃会话留下的推迟记录。
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    clear_deferred_reset_record)
                clear_deferred_reset_record(repo_key, issue_num, agent_type,
                                            pr_number=pr_number)
            except Exception as _ce:  # noqa: BLE001 - 记录清理失败不影响重置结论
                log.debug(f"workspace deferred reset record clear skipped: {_ce}")
        return removed
    finally:
        _persist_worktree_archive_evidence(
            repo_key, agent_type, issue_num, task_id=task_id,
            pr_number=pr_number)


def rebuild_issue_workspace(repo_key: str, agent_type: str, issue_num,
                            pr_number="", task_id: str = "",
                            work_branch: str = "", token: str = "") -> dict:
    out = {"ok": False, "workdir": "", "created": False, "restored": [],
           "git_session": False, "error": ""}
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    existed = os.path.isdir(issue_dir)
    if not token:
        try:
            from src.kernel.repo import Repo
            token = Repo(repo_key).bot_token or ""
        except Exception as e:
            log.warning(f"workspace rebuild token resolve failed {repo_key}: {e}")
    _work_branch = (work_branch or os.environ.get("GRAPE_WORK_BRANCH") or "").strip()
    if not _work_branch:
        try:
            _work_branch = _read_scene_work_branch(repo_key, issue_id=f"#{issue_num}") or ""
        except Exception as e:
            log.debug(f"workspace rebuild work branch probe skipped: {e}")
    try:
        wt = ensure_issue_worktree(
            repo_key, agent_type, issue_num, token=token,
            work_branch=_work_branch, task_id=task_id, pr_number=pr_number)
    except WorkspaceBaselineError as e:
        out["error"] = str(e)
        out["workdir"] = issue_dir
        log.warning(f"workspace.rebuild failed (baseline) issue={issue_num} "
                    f"agent={agent_type} pr={pr_number or '-'}: {e}")
        return out
    except Exception as e:
        out["error"] = f"ensure_issue_worktree failed: {e}"
        out["workdir"] = issue_dir
        log.warning(f"workspace.rebuild failed issue={issue_num} agent={agent_type}: {e}")
        return out
    if not wt:
        out["error"] = "ensure_issue_worktree returned empty (baseline unavailable)"
        out["workdir"] = issue_dir
        return out
    out["workdir"] = wt
    out["created"] = not existed
    try:
        assets = restore_latest_platform_assets(wt, repo_key, issue_num, agent_type)
        out["restored"] = list(assets.get("restored") or [])
    except Exception as e:
        log.debug(f"workspace rebuild platform asset restore skipped {wt}: {e}")
    out["git_session"] = (os.path.isdir(os.path.join(wt, _SESSION_GITDIR_NAME))
                          or os.path.isfile(os.path.join(wt, ".git")))
    if task_id:
        try:
            begin_workspace_lease(wt, task_id=task_id, owner=agent_type)
        except Exception as e:
            log.warning(f"workspace rebuild lease re-arm failed {wt}: {e}")
    out["ok"] = os.path.isdir(wt) and out["git_session"]
    if not out["ok"] and not out["error"]:
        out["error"] = ("workspace gitdir credential not restored"
                        if os.path.isdir(wt) else "worktree missing after ensure")
    log.info(f"workspace.rebuild issue={issue_num} agent={agent_type} "
             f"path={wt} created={out['created']} git_session={out['git_session']} "
             f"task_id={task_id or '-'}")
    return out


def _unpushed_archive_start(issue_dir: str, token: str = "") -> str:
    marker = _read_workspace_marker(issue_dir)
    refs = []
    baseline = str(marker.get("baseline") or "").strip()
    if baseline:
        refs.append(f"origin/{baseline}")
    refs += ["origin/main", "origin/master", "origin/HEAD"]
    seen = set()
    for ref in refs:
        if ref in seen:
            continue
        seen.add(ref)
        r = _run_git(["-C", issue_dir, "merge-base", "HEAD", ref], token=token)
        if r is not None and r.returncode == 0 and (r.stdout or "").strip():
            return (r.stdout or "").strip()
    return ""


def _deferred_reset_trigger(state: dict) -> str:
    from src.domains.runtime.engine.worktree_guard import (
        TRIGGER_CHILD_PROCESS_EXIT,
        TRIGGER_LEASE_EXPIRY,
        TRIGGER_PATROL_TTL,
        TRIGGER_SUCCESSOR_SESSION_TERMINAL,
    )
    if state.get("successor_tasks"):
        return TRIGGER_SUCCESSOR_SESSION_TERMINAL
    reasons = state.get("reasons") or []
    if "db_unknown" in reasons or "probe_error" in reasons:
        return TRIGGER_PATROL_TTL
    if "child_process" in reasons:
        return TRIGGER_CHILD_PROCESS_EXIT
    if "lease" in reasons:
        return TRIGGER_LEASE_EXPIRY
    return TRIGGER_PATROL_TTL


def defer_workspace_reset_if_in_flight(repo_key: str, agent_type: str, issue_num,
                                       task_id: str = "", pr_number="",
                                       reason: str = "", token: str = "",
                                       base_branch: str = "") -> bool:
    """终态重置前置守卫：同工位仍有活跃 successor 会话 → 登记推迟并拒绝删除。

    Issue #6508：task_terminal 重置若直接删除 worktree，同 Issue 同 PR 工位上运行中
    的 successor 会话（dispatched/running）正在此目录编辑/跑测试，目录整体删除会让
    未提交改动只剩 dirty.patch 手工恢复一条路。复用统一在飞谓词（排除当前任务
    自身），命中即保留现场，并把推迟事实写入归档记录。

    返回 True=已推迟（调用方不得删除该 worktree）；False=无在飞会话，可继续原重置
    语义。DB 探测失败同样推迟（宁可残留，不可误删）。
    """
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    if not os.path.isdir(issue_dir):
        return False
    state = _workspace_in_flight_state(
        issue_dir, repo_key, issue_num, agent_type, exclude_task_id=task_id,
        pr_number=pr_number, collect_successors=True)
    if not state["in_flight"]:
        return False
    sessions = state["successor_tasks"]
    trigger = _deferred_reset_trigger(state)
    archive_result = None
    try:
        from src.domains.runtime.engine.worktree_guard import (
            archive_worktree_before_reset_idempotent,
        )
        archive_result = archive_worktree_before_reset_idempotent(
            issue_dir, repo_key, issue_num, agent_type,
            token=token, base_branch=base_branch,
            reason=reason or "task_terminal", task_id=task_id)
    except Exception as e:  # noqa: BLE001 - 归档失败仍登记推迟并保留现场
        archive_result = {"ok": False, "error": str(e)}
        log.warning(f"workspace reset defer archive failed issue={issue_num}: {e}")
    try:
        from src.domains.runtime.engine.worktree_guard import record_deferred_reset
        rec = record_deferred_reset(
            issue_dir, repo_key, issue_num, agent_type,
            reason=reason or "task_terminal", active_sessions=sessions,
            pr_number=pr_number, task_id=task_id, trigger=trigger,
            archive=archive_result)
    except Exception as e:  # noqa: BLE001 - 登记失败不得放行删除
        rec = {"ok": False, "error": str(e)}
        log.warning(f"workspace reset defer record failed issue={issue_num}: {e}")
    _sessions_display = ",".join(sessions) if sessions else "-"
    log.warning(
        f"workspace.reset deferred (in-flight workspace) "
        f"issue={issue_num} agent={agent_type} pr=#{pr_number or '-'} "
        f"path={issue_dir} reason={reason or 'unspecified'} "
        f"reasons={','.join(state['reasons'])} "
        f"active_sessions={_sessions_display} trigger={trigger} "
        f"deferred_until={rec.get('deferred_until') or '-'} "
        f"archive_ok={(archive_result or {}).get('ok')} "
        f"bundle={(archive_result or {}).get('bundle_path') or '-'} "
        f"record={rec.get('record_path') or '-'}")
    return True


def remove_issue_worktree_if_pushed(repo_key: str, agent_type: str, issue_num, token: str = "",
                                    task_id: str = "", pr_number="",
                                    base_branch: str = "") -> bool:
    if not is_git_agent(agent_type):
        return False
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    try:
        if not os.path.isdir(issue_dir):
            return False
        if defer_workspace_reset_if_in_flight(
                repo_key, agent_type, issue_num, task_id=task_id,
                pr_number=pr_number, reason="task_terminal",
                token=token, base_branch=base_branch):
            return False
        archive_done = False
        if task_id and os.path.isdir(issue_dir):
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    archive_worktree_before_reset_idempotent,
                )
                _pre_arch = archive_worktree_before_reset_idempotent(
                    issue_dir, repo_key, issue_num, agent_type, token=token,
                    base_branch=base_branch, reason="task_terminal",
                    task_id=task_id)
                archive_done = bool(_pre_arch.get("ok"))
            except Exception as _pe:  # noqa: BLE001 - 后续清理守卫仍会把关
                log.warning(f"workspace terminal pre-archive failed "
                            f"{repo_key} issue={issue_num} path={issue_dir}: {_pe}")

        def _ensure_archive_before_keep(_reason="task_terminal_keep"):
            nonlocal archive_done
            if archive_done:
                return
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    archive_worktree_before_reset_idempotent,
                )
                archive_worktree_before_reset_idempotent(
                    issue_dir, repo_key, issue_num, agent_type, token=token,
                    base_branch=base_branch, reason=_reason, task_id=task_id)
                archive_done = True
            except Exception as _ae:  # noqa: BLE001 - 保留现场路径尽力保全
                log.warning(f"workspace terminal keep archive failed "
                            f"{repo_key} issue={issue_num} path={issue_dir}: {_ae}")

        archive_label = _archive_workspace_label(issue_num, agent_type, task_id)
        dirty, _cur_branch, _cur_head = _worktree_state(issue_dir, token=token)
        # Issue #6873：PR 优化工位的本地分支名等于 PR head ref（不再是派生名），
        # 推送判定必须按工位真实分支核对，否则会把已推送提交误判为未推送。
        # detached HEAD 时 marker 记录的 pr_head_ref 才是实际交付分支，优先于派生名。
        branch = (_cur_branch or "").strip()
        if not branch or branch == "HEAD":
            _marker_head_ref = str(
                _read_workspace_marker(issue_dir).get("pr_head_ref") or "").strip()
            if _marker_head_ref.startswith("refs/heads/"):
                _marker_head_ref = _marker_head_ref[len("refs/heads/"):].strip()
            branch = _marker_head_ref or _issue_branch(issue_num, pr_number)
        if dirty > 0:
            if not _archive_workspace_patch(issue_dir, repo_key, task_id=archive_label,
                                            token=token, issue_num=issue_num,
                                            agent_type=agent_type):
                log.warning(f"workspace terminal cleanup deferred (archive failed) "
                            f"{repo_key} issue={issue_num} path={issue_dir}")
                _ensure_archive_before_keep()
                return False
        head = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
        if head is None or not (head.stdout or "").strip():
            _ensure_archive_before_keep()
            return False
        local_head = head.stdout.strip()
        remote = _run_git_retry(["ls-remote", clone_url_for(repo_key), f"refs/heads/{branch}"],
                                token=token, repo_key=repo_key)
        if remote is None or remote.returncode != 0:
            log.warning(f"workspace terminal cleanup deferred (remote unreachable) "
                        f"{repo_key} issue={issue_num} path={issue_dir} "
                        f"err={(remote.stderr or '')[:200] if remote is not None else 'git exec failed'}")
            _ensure_archive_before_keep("task_terminal_remote_unreachable")
            return False  # 网络不可核对：保留（bundle/补丁已落），待派发前巡检/下轮回收
        remote_out = (remote.stdout or "").strip()
        if remote_out:
            start_head = remote_out.split()[0]
        else:
            start_head = _unpushed_archive_start(issue_dir, token=token)
            if not start_head:
                log.warning(f"workspace terminal cleanup unpushed archive start unresolved "
                            f"{repo_key} issue={issue_num} path={issue_dir} (skip commit archive)")
        if start_head and local_head != start_head:
            if not _archive_workspace_patch(
                    issue_dir, repo_key, task_id=archive_label, token=token,
                    suffix="-unpushed", log_range=(start_head, local_head),
                    issue_num=issue_num, agent_type=agent_type):
                log.warning(f"workspace terminal cleanup deferred (unpushed archive "
                            f"failed) {repo_key} issue={issue_num} path={issue_dir}")
                _ensure_archive_before_keep()
                return False
        return cleanup_issue_worktree(repo_key, agent_type, issue_num, token=token,
                                      base_branch=base_branch,
                                      reason="task_terminal", task_id=task_id,
                                      pr_number=pr_number)
    except Exception as e:
        log.warning(f"repogit remove_issue_worktree_if_pushed failed {repo_key}: {e}")
        return False
    finally:
        # 所有保留出口（脏树存档失败/远端不可核对/未推送存档失败/异常）与删除出口
        # 统一回填取证，避免「worktree 未清空」在 failure_info 中无标注（Issue #7091）。
        _persist_worktree_archive_evidence(
            repo_key, agent_type, issue_num, task_id=task_id,
            pr_number=pr_number, worktree=issue_dir)


def _clear_deferred_reset_for_removed_workdir(path: str) -> None:
    try:
        from src.domains.runtime.engine.worktree_guard import (
            clear_deferred_reset_for_workdir,
        )
        clear_deferred_reset_for_workdir(path)
    except Exception as e:
        log.debug(f"workspace patrol deferred reset record clear skipped {path}: {e}")


def _clear_deferred_reset_for_removed_issue(repo_key: str, issue_num) -> None:
    try:
        from src.domains.runtime.engine.worktree_guard import (
            clear_deferred_reset_records_for_issue,
        )
        clear_deferred_reset_records_for_issue(repo_key, issue_num)
    except Exception as e:
        log.debug(f"workspace patrol deferred reset issue clear skipped "
                  f"{repo_key} issue={issue_num}: {e}")


def patrol_workspaces(active_dirs=None, ttl_hours=None, now=None) -> dict:
    from src.kernel.config import WORKSPACE_DIR
    active = set(active_dirs or [])
    _active_real = {os.path.realpath(a) for a in active if a}
    ttl = float(ttl_hours if ttl_hours is not None else _workspace_ttl_hours()) * 3600.0
    now = time.time() if now is None else float(now)
    stats = {"removed": 0, "kept": 0, "orphan": 0}
    ws = os.path.abspath(WORKSPACE_DIR or "")
    if not ws or not os.path.isdir(ws):
        return stats

    _inflight_cache: dict = {"loaded": False, "set": None, "dirs": set()}

    def _inflight():
        if not _inflight_cache["loaded"]:
            _inflight_cache["set"] = _active_workspace_sessions()
            _inflight_cache["dirs"] = _active_task_workdirs()
            _inflight_cache["loaded"] = True
        return _inflight_cache["set"]

    def _inflight_dirs():
        _inflight()
        return _inflight_cache["dirs"]

    _token_cache: dict = {}

    def _repo_token(key: str) -> str:
        if key not in _token_cache:
            try:
                from src.domains.runtime.engine.cleanup import _resolve_repo_git_token
                _token_cache[key] = _resolve_repo_git_token(key)
            except Exception as e:
                log.debug(f"workspace patrol token resolve skipped {key}: {e}")
                _token_cache[key] = ""
        return _token_cache[key]

    def _scan_repo(repo_dir: str, base: str | None, repo_key: str = "") -> None:
        issues_root = os.path.join(repo_dir, "issues")
        _lock_base = base or repo_dir
        if base and os.path.isdir(base):
            with _repo_lock(_lock_base):
                _run_git(["-C", base, "worktree", "prune"])
        if not os.path.isdir(issues_root):
            return
        def _has_commits_since_marker(agent_dir: str, marker: dict) -> bool:
            identity = marker.get("workspace_identity")
            expected = ""
            if isinstance(identity, dict):
                expected = str(identity.get("head_sha") or "").strip()
            if not expected:
                expected = str(marker.get("head_sha") or "").strip()
            if expected:
                r = _run_git(["-C", agent_dir, "rev-parse", "HEAD"])
                if r is None or r.returncode != 0 or not (r.stdout or "").strip():
                    return True
                return (r.stdout or "").strip() != expected
            from src.domains.runtime.engine.worktree_guard import collect_reset_risk
            _risk = collect_reset_risk(
                agent_dir, base_branch=str(marker.get("baseline") or ""),
                repo_key=repo_key)
            return bool(_risk.get("scan_failed") or _risk.get("head_missing")
                        or _risk.get("unpushed_count") != 0)

        def _decide_workspace(agent_dir: str, num: str, agent: str,
                            pr_number: str = "") -> dict:
            if os.path.realpath(agent_dir) in _active_real:
                return {"action": "keep"}
            if workspace_in_flight(agent_dir, repo_key, num, agent,
                                   active=_inflight(), now=now,
                                   pr_number=pr_number,
                                   active_workdirs=_inflight_dirs()):
                return {"action": "keep"}
            try:
                age = now - os.path.getmtime(agent_dir)
            except Exception:
                age = 0
            if age <= ttl:
                return {"action": "keep"}
            marker = _read_workspace_marker(agent_dir)
            has_git = os.path.exists(os.path.join(agent_dir, ".git"))
            if not marker:
                if not has_git and not os.listdir(agent_dir):
                    return {"action": "orphan_remove"}
                return {"action": "orphan_keep"}
            _owner_issue = str(marker.get("issue_number") or "").lstrip("#")
            if (_owner_issue != str(num)
                    or str(marker.get("agent") or "") != agent):
                return {"action": "keep"}
            _owner_pr = str(marker.get("pr_number") or "").strip()
            if _owner_pr != str(pr_number or "").strip():
                return {"action": "keep"}
            from src.domains.runtime.engine.worktree_guard import (
                reclaim_issue_workdir, workspace_reclaim_guard)
            _token = _repo_token(repo_key)
            _decision = workspace_reclaim_guard(
                agent_dir, token=_token, now=now)
            if not _decision["allow"]:
                return {"action": "keep"}
            if pr_number and _has_commits_since_marker(agent_dir, marker):
                return {"action": "keep"}
            return {"action": "reclaim", "marker": marker,
                    "has_git": has_git, "token": _token}

        def _preserve_before_reclaim(agent_dir: str, num: str, agent: str,
                                     pr_number: str, marker: dict,
                                     token: str) -> dict | None:
            from src.domains.runtime.engine.worktree_guard import reclaim_issue_workdir
            label = _archive_workspace_label(
                num, agent, marker.get("task_id"), pr_number=pr_number)
            _snap = archive_workspace_platform_assets(
                agent_dir, repo_key, task_id=label, suffix="-patrol")
            if _snap is None:
                return None
            _reclaim = reclaim_issue_workdir(
                agent_dir, reason="patrol_ttl",
                token=token, skip_if_dirty=True, now=now)
            if not _reclaim["allow"]:
                return None
            if _reclaim["bundle_path"]:
                log.warning(f"workspace patrol archived before reclaim "
                            f"issue={num} agent={agent} "
                            f"bundle={_reclaim['bundle_path']} "
                            f"archived_at={_reclaim['archived_at'] or '-'}")
            return _reclaim

        def _remove_reclaimed_workspace(agent_dir: str, num: str, agent: str,
                                        pr_number: str, marker: dict,
                                        has_git: bool) -> None:
            if base and has_git:
                with _repo_lock(_lock_base):
                    _run_git(["-C", base, "worktree", "remove", "--force", agent_dir])
            shutil.rmtree(agent_dir, ignore_errors=True)
            _drop_fidelity_baseline(agent_dir)
            if os.path.isdir(agent_dir):
                stats["kept"] += 1
                return
            stats["removed"] += 1
            _clear_deferred_reset_for_removed_workdir(agent_dir)
            _record_workspace_disposal(
                repo_key, num, agent, action_type="workspace_reclaim",
                trigger="auto", actor="system", reason="patrol_ttl",
                task_id=str(marker.get("task_id") or ""),
                pr_number=pr_number)

        def _scan_workspace(agent_dir: str, num: str, agent: str,
                            pr_number: str = "") -> None:
            if not os.path.isdir(agent_dir):
                return
            _d = _decide_workspace(agent_dir, num, agent, pr_number)
            if _d["action"] == "keep":
                stats["kept"] += 1
                return
            if _d["action"] == "orphan_remove":
                shutil.rmtree(agent_dir, ignore_errors=True)
                stats["orphan"] += 1
                if not os.path.isdir(agent_dir):
                    _clear_deferred_reset_for_removed_workdir(agent_dir)
                return
            if _d["action"] == "orphan_keep":
                stats["orphan"] += 1
                return
            _reclaim = _preserve_before_reclaim(
                agent_dir, num, agent, pr_number, _d["marker"], _d["token"])
            if _reclaim is None:
                stats["kept"] += 1
                return
            _remove_reclaimed_workspace(
                agent_dir, num, agent, pr_number, _d["marker"], _d["has_git"])

        for num in os.listdir(issues_root):
            issue_dir = os.path.join(issues_root, num)
            if not os.path.isdir(issue_dir):
                continue
            for agent in _GIT_AGENTS:
                _scan_workspace(os.path.join(issue_dir, agent), num, agent)
            for sub in os.listdir(issue_dir):
                if not sub.startswith("pr-") or _pr_dir_key(sub[3:]) != sub:
                    continue
                pr_dir = os.path.join(issue_dir, sub)
                if not os.path.isdir(pr_dir):
                    continue
                pr_number = sub[3:]
                for agent in _GIT_AGENTS:
                    _scan_workspace(os.path.join(pr_dir, agent), num, agent,
                                     pr_number=pr_number)
                if os.path.isdir(pr_dir) and not os.listdir(pr_dir):
                    shutil.rmtree(pr_dir, ignore_errors=True)
        try:
            for num in os.listdir(issues_root):
                issue_dir = os.path.join(issues_root, num)
                if os.path.isdir(issue_dir) and not os.listdir(issue_dir):
                    shutil.rmtree(issue_dir, ignore_errors=True)
                    if not os.path.isdir(issue_dir):
                        _clear_deferred_reset_for_removed_issue(repo_key, num)
        except Exception as e:
            log.warning(f"workspace patrol issue-dir sweep failed {issues_root}: {e}")

    try:
        providers = ("gitcode", "github")
        for d1 in os.listdir(ws):
            p1 = os.path.join(ws, d1)
            if not os.path.isdir(p1):
                continue
            for d2 in os.listdir(p1):
                p2 = os.path.join(p1, d2)
                if not os.path.isdir(p2):
                    continue
                if os.path.isdir(os.path.join(p2, "issues")):
                    _scan_repo(p2, os.path.join(p2, "codebase"), f"gitcode:{d1}/{d2}")
                elif d1 in providers:
                    for d3 in os.listdir(p2):
                        p3 = os.path.join(p2, d3)
                        if os.path.isdir(p3) and os.path.isdir(os.path.join(p3, "issues")):
                            _scan_repo(p3, os.path.join(p3, "codebase"), f"{d1}:{d2}/{d3}")
    except Exception as e:
        log.warning(f"workspace patrol scan failed: {e}")
    log.info(f"workspace.patrol removed={stats['removed']} kept={stats['kept']} "
             f"orphan={stats['orphan']}")
    return stats

from src import config

def _host_for_provider(provider: str) -> str:
    from src.domains.runtime.vcs.clone_endpoint import CloneEndpointError, clone_host
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError

    try:
        return clone_host(provider)
    except CloneEndpointError as e:
        host = _HOSTS.get(provider)
        if host:
            return host
        raise PlatformCardMissingError(provider, detail=str(e)) from e

def _clone_auth_scheme_for(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key
    provider, _, _ = parse_repo_key(repo_key)
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            return card.clone_auth
    except Exception as e:
        log.debug(f"platform card clone_auth lookup failed for {provider}: {e}")
    return "x_access_token"

_AUTH_USER_BY_SCHEME = {
    "x_access_token": "x-access-token",
    "oauth2": "oauth2",
    "basic_password": "",
}


_INSPECTOR_AGENTS = ("qa",)

def is_inspector_agent(agent_type: str) -> bool:
    return agent_type in _INSPECTOR_AGENTS


def worktree_head_sha(wt_dir: str, token: str = "") -> str:
    if not wt_dir:
        return ""
    r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet", "HEAD"], token=token)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def worktree_head_ref(wt_dir: str, token: str = "") -> str:
    if not wt_dir:
        return ""
    r = _run_git(["-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"], token=token)
    if r is None or r.returncode != 0:
        return ""
    ref = (r.stdout or "").strip()
    return "" if ref in ("", "HEAD") else ref


def resolve_delivery_sha(base: str, branch: str, token: str = "",
                         delivery_ref: str = "", delivery_sha: str = "",
                         allow_origin_branch: bool = True) -> tuple[str, str]:
    candidates = []
    if branch and allow_origin_branch:
        candidates.append((f"origin/{branch}", f"origin/{branch}"))
    if delivery_sha:
        candidates.append((delivery_sha, "delivery_sha"))
    if delivery_ref:
        candidates.append((delivery_ref, "delivery_ref"))
    for rev, label in candidates:
        r = _run_git(["-C", base, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
                     token=token)
        if r is not None and r.returncode == 0:
            sha = (r.stdout or "").strip()
            if sha:
                return sha, label
    return "", ""


def normalize_pr_state(pr: dict, fallback_number: int = 0) -> dict:
    raw_state = str(pr.get("state") or pr.get("status") or "").strip().lower()
    merged = bool(pr.get("merged") or pr.get("merged_at")) or raw_state == "merged"
    if merged:
        state = "merged"
    elif raw_state in ("closed", "close"):
        state = "closed"
    elif raw_state in ("open", "opened"):
        state = "open"
    else:
        state = raw_state
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    try:
        number = int(pr.get("number") or pr.get("iid") or fallback_number or 0)
    except (TypeError, ValueError):
        number = fallback_number or 0
    _state = pr.get("mergeable_state") if isinstance(pr.get("mergeable_state"), dict) else {}
    return {
        "state": state,
        "number": number,
        "sha": str(head.get("sha") or pr.get("sha") or "").strip(),
        "head_ref": str(head.get("ref") or pr.get("source_branch") or "").strip(),
        "base_sha": str(base.get("sha") or pr.get("base_sha") or "").strip(),
        "base_ref": str(base.get("ref") or pr.get("target_branch")
                        or pr.get("base_branch") or "").strip(),
        "mergeable": pr.get("mergeable"),
        "conflict_passed": pr.get("conflict_passed", _state.get("conflict_passed")),
    }


def _pr_query_error_info(payload: dict) -> dict | None:
    err = payload.get("error") if payload.get("error") else payload.get("_error")
    if not err:
        return None
    status = 0
    ecode = str(payload.get("error_code") or "")
    msg = ""
    if isinstance(err, dict):
        for _key in ("status_code", "http_status", "code"):
            try:
                _code = int(err.get(_key) or 0)
            except (TypeError, ValueError):
                _code = 0
            if _code:
                status = _code
                break
        ecode = ecode or str(err.get("error_code") or "")
        msg = str(err.get("message") or err.get("error_message")
                  or err.get("error") or "")
    else:
        msg = str(err)
    for _key in ("status_code", "http_status"):
        try:
            _code = int(payload.get(_key) or 0)
        except (TypeError, ValueError):
            _code = 0
        if _code:
            status = _code
    if not msg:
        msg = str(err)
    return {
        "status": status,
        "error_code": ecode,
        "message": msg[:200],
        "transient": bool(payload.get("_cli_failed"))
        or ecode in ("network_error", "upstream_error") or status >= 500,
    }


def _pr_cli_error_payload(text: str) -> dict:
    _raw = (text or "").strip()
    if not _raw:
        return {}
    from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
    from src.domains.runtime.vcs.api_client import _status_to_error_code
    _status = extract_http_status_from_exc(RuntimeError(_raw)) or 0
    if not _status:
        return {}
    return {"error": _raw[:200], "http_status": _status,
            "error_code": _status_to_error_code(_status)}


# Timeout basis (#5380 QA F1 / numeric-source rule B2):
# - Local measurement 2026-12-30 20:55 CST on a local dev host (aarch64,
#   8 vCPU): `grape git-repo pulls get --owner
#   grape-dev --repo grape --number 5380 --json-out` took 2.718s / 3.769s /
#   1.766s / 1.766s / 1.767s over 5 runs (worst 3.769s), matching the earlier
#   2.62s-2.87s runs; the per-attempt 8.0s default leaves >= 2x headroom.
# - Total budget algorithm: two full attempts (2 x 8.0s) + two retry backoff
#   sleeps (2 x 0.1s) + one worst measured CLI latency (3.769s) = 19.969s,
#   rounded up to 20.0s. This caps pre-push hook blocking (was 3 x 30s =
#   90s) to two full attempts plus backoff and one partial/final attempt.
# - Floor basis: 30 cold starts of `python3 -c pass` on the same host:
#   min 0.0242s, median 0.0250s, p95 0.0268s, max 0.0284s. Floor = 10 x
#   p95 = 0.268s rounded up to 0.3s.
# - CLI timeout, total budget and floor are all env-overridable at call
#   time; both timeout knobs clamp to the configured floor, which is the
#   single lower bound. Invalid env values warn and fall back to defaults.
PR_QUERY_CLI_TIMEOUT_SECONDS = 8.0
PR_STATE_QUERY_TOTAL_BUDGET_SECONDS = 20.0
PR_QUERY_TIMEOUT_FLOOR_SECONDS = 0.3
PR_QUERY_CLI_TIMEOUT_ENV = "GRAPE_PR_QUERY_CLI_TIMEOUT_SECONDS"
PR_STATE_QUERY_TOTAL_BUDGET_ENV = "GRAPE_PR_STATE_QUERY_TOTAL_BUDGET_SECONDS"
PR_QUERY_TIMEOUT_FLOOR_ENV = "GRAPE_PR_QUERY_TIMEOUT_FLOOR_SECONDS"


def _read_positive_float_env(env_name: str, default: float) -> float:
    import math
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        log.warning(f"repogit: invalid {env_name}={raw!r}, falling back to "
                    f"default {default}s")
        return float(default)
    if not math.isfinite(value) or value <= 0:
        log.warning(f"repogit: non-positive/non-finite {env_name}={raw!r}, "
                    f"falling back to default {default}s")
        return float(default)
    return value


def _pr_query_timeout_floor_seconds() -> float:
    return _read_positive_float_env(
        PR_QUERY_TIMEOUT_FLOOR_ENV, PR_QUERY_TIMEOUT_FLOOR_SECONDS)


def _pr_query_timeout_setting(env_name: str, default: float) -> float:
    value = _read_positive_float_env(env_name, default)
    return max(_pr_query_timeout_floor_seconds(), value)


def _pr_query_cli_timeout_seconds() -> float:
    return _pr_query_timeout_setting(
        PR_QUERY_CLI_TIMEOUT_ENV, PR_QUERY_CLI_TIMEOUT_SECONDS)


def _pr_state_query_total_budget_seconds() -> float:
    return _pr_query_timeout_setting(
        PR_STATE_QUERY_TOTAL_BUDGET_ENV, PR_STATE_QUERY_TOTAL_BUDGET_SECONDS)


def _query_pr_payload_via_cli(repo_key: str, pr_number: int,
                              timeout: float | None = None) -> dict:
    from src.kernel.repo_key import parse_repo_key
    _provider, owner, repo = parse_repo_key(repo_key)
    _timeout = (_pr_query_cli_timeout_seconds() if timeout is None
                else max(_pr_query_timeout_floor_seconds(), float(timeout)))
    r = subprocess.run(
        ["grape", "git-repo", "pulls", "get", "--owner", owner,
         "--repo", repo, "--number", str(pr_number), "--json-out"],
        capture_output=True, text=True, timeout=_timeout)
    if r.returncode != 0:
        try:
            payload = json.loads(r.stdout or "{}")
        except Exception:
            payload = {}
        if isinstance(payload, dict) and (payload.get("error") or payload.get("_error")):
            return payload
        structured = _pr_cli_error_payload(r.stderr) or _pr_cli_error_payload(r.stdout)
        if structured:
            return structured
        return {"error": (r.stderr or r.stdout or "grape pulls get failed").strip()[:200],
                "_cli_failed": True}
    try:
        payload = json.loads(r.stdout or "{}")
    except Exception as e:
        return {"error": f"unexpected response: {e}", "_cli_failed": True}
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload if isinstance(payload, dict) else {
        "error": "unexpected response", "_cli_failed": True}


def _empty_pr_state() -> dict:
    return {"found": False, "error_class": "", "state": "", "number": 0,
            "sha": "", "head_ref": "", "base_sha": "", "base_ref": "",
            "mergeable": None, "conflict_passed": None, "reason": ""}


def _parse_pr_number(pr_number) -> tuple[int, str]:
    try:
        n = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return 0, "invalid_pr_number"
    if n <= 0:
        return 0, "invalid_pr_number"
    return n, ""


def _pr_state_query_transport(repo_key: str, n: int, token: str = "",
                              use_cli: bool = False,
                              timeout: float | None = None) -> dict:
    if use_cli:
        return _query_pr_payload_via_cli(repo_key, n, timeout=timeout)
    from src.domains.runtime.vcs.api_client import create_client
    return create_client(repo_key, token).get_pr(n)


def _classify_pr_query_result(out: dict, payload) -> tuple[str, str]:
    """Classify one PR query payload into ok/rejected/transient."""
    if not isinstance(payload, dict):
        return "transient", "pr_query_failed: unexpected response"
    err = _pr_query_error_info(payload)
    if not err:
        out.update(found=True, **normalize_pr_state(payload,
                                                   fallback_number=out["number"]))
        return "ok", ""
    detail = (f"{err['message']} (error_code={err['error_code'] or '-'}, "
              f"status={err['status'] or '-'})")
    if err["transient"]:
        return "transient", f"pr_query_failed: {detail}"
    out["error_class"] = ("missing" if (err["status"] == 404
                                        or err["error_code"] == "not_found")
                          else "rejected")
    out["reason"] = f"pr_query_rejected: {detail}"
    return "rejected", ""


def _fetch_pr_state_with_retries(out: dict, repo_key: str, n: int,
                                 token: str, attempts, use_cli: bool,
                                 budget_seconds: float | None = None) -> dict:
    _attempts = max(1, int(attempts or 1))
    _budget = (_pr_state_query_total_budget_seconds() if budget_seconds is None
               else float(budget_seconds))
    _deadline = time.monotonic() + max(_pr_query_timeout_floor_seconds(), _budget)
    _last_transient = ""
    for _i in range(_attempts):
        _remaining = _deadline - time.monotonic()
        if _remaining <= 0:
            break
        _timeout = min(_pr_query_cli_timeout_seconds(), _remaining)
        try:
            payload = _pr_state_query_transport(
                repo_key, n, token=token, use_cli=use_cli,
                timeout=_timeout if use_cli else None)
        except Exception as e:
            _last_transient = f"pr_query_failed: {e}"
            if _i + 1 < _attempts:
                time.sleep(max(0.0, min(0.1, _deadline - time.monotonic())))
                continue
            break
        _outcome, _transient_reason = _classify_pr_query_result(out, payload)
        if _outcome in ("ok", "rejected"):
            return out
        _last_transient = _transient_reason
        if _i + 1 < _attempts:
            time.sleep(max(0.0, min(0.1, _deadline - time.monotonic())))
            continue
        break
    out["error_class"] = "transient"
    out["reason"] = _last_transient or "pr_query_failed: unknown"
    return out


def resolve_pr_state_from_api(repo_key: str, pr_number, token: str = "",
                              attempts: int = 3, use_cli: bool = False) -> dict:
    out = _empty_pr_state()
    n, _parse_err = _parse_pr_number(pr_number)
    if _parse_err:
        out["error_class"] = "invalid"
        out["reason"] = _parse_err
        return out
    out["number"] = n
    return _fetch_pr_state_with_retries(
        out, repo_key, n, token, attempts, use_cli)


def resolve_pr_head_from_api(repo_key: str, pr_number, token: str = "",
                             attempts: int = 3, with_base: bool = False) -> dict:
    state = resolve_pr_state_from_api(repo_key, pr_number, token=token,
                                      attempts=attempts)
    out = {"sha": state["sha"], "ref": state["head_ref"],
           "reason": state["reason"]}
    if with_base:
        out.update(base_sha=state["base_sha"], base_ref=state["base_ref"],
                   mergeable=state["mergeable"],
                   conflict_passed=state["conflict_passed"])
    if state["state"]:
        out["state"] = state["state"]
        out["number"] = state["number"]
    if state["error_class"]:
        out["error_class"] = state["error_class"]
    if state["found"] and not state["sha"]:
        out["reason"] = "no_head_sha"
    return out


def _delivery_commit_present(base: str, sha: str, token: str = "") -> bool:
    if not base or not sha:
        return False
    r = _run_git(["-C", base, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
                 token=token)
    return r is not None and r.returncode == 0


def ensure_delivery_commit(base: str, sha: str, ref: str = "", pr_number="",
                           token: str = "", target_dir: str = "",
                           repo_key: str = "") -> dict:
    out = {"ok": False, "readonly": False, "reason": "", "fetched": "",
           "attempts": []}
    sha = (sha or "").strip()
    if not sha:
        out["reason"] = "no_delivery_sha"
        return out
    if _delivery_commit_present(base, sha, token=token):
        out.update(ok=True, reason="already_present")
        return out
    targets: list = [sha]
    _ref = (ref or "").strip()
    if _ref:
        targets.extend([_ref, f"refs/heads/{_ref}"])
    try:
        _n = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        _n = 0
    if _n > 0:
        targets.extend([
            f"refs/pull/{_n}/head",
            f"refs/merge-requests/{_n}/head",
            f"refs/pull/{_n}/merge",
        ])
    last_err = ""
    for target in targets:
        r = _run_git_retry(["-C", base, "fetch", "--no-tags", "origin", target],
                           token=token, timeout=120, retries=2, base_delay=0.5,
                           repo_key=repo_key, retry_non_network=True)
        out["attempts"].append(target)
        if r is not None and r.returncode == 0:
            if _delivery_commit_present(base, sha, token=token):
                out.update(ok=True, reason="fetched", fetched=target)
                log.info(f"repogit delivery head sha fetched {base}: "
                         f"sha={sha[:12]} via={target}")
                return out
            last_err = f"fetch {target} succeeded but sha {sha[:12]} still unreachable"
            continue
        last_err = ((r.stderr if r is not None else "git exec failed") or "")[:300]
        log.warning(f"repogit delivery head fetch failed {base}: "
                    f"sha={sha[:12]} via={target} err={last_err}")
    out["reason"] = last_err or "delivery_sha_unreachable"
    _probe = target_dir or base
    _ro = readonly_errno_reason(_probe, base)
    if _ro:
        out["readonly"] = True
        out["reason"] = f"readonly_gitdir: {_ro}; {out['reason']}"
    return out


def read_file_at_sha(wt_dir: str, sha: str, rel_path: str, token: str = "") -> str | None:
    if not wt_dir or not sha or not rel_path:
        return None
    r = _run_git(["-C", wt_dir, "show", f"{sha}:{rel_path}"], token=token)
    if r is None or r.returncode != 0:
        return None
    return r.stdout


AGENTS_MD_RELPATH = "AGENTS.md"


def read_agents_md(repo_dir: str, token: str = "") -> str | None:
    if not repo_dir:
        return None
    p = os.path.join(repo_dir, AGENTS_MD_RELPATH)
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except Exception:
            return None
    return read_file_at_sha(repo_dir, "HEAD", AGENTS_MD_RELPATH, token=token)


def ensure_agents_md_present(ws: str, source_dirs=(), token: str = "") -> dict:
    out = {"present": False, "restored": False, "source": "", "base_has": False,
           "detail": ""}
    if not ws:
        out["detail"] = "workspace path empty"
        return out
    target = os.path.join(ws, AGENTS_MD_RELPATH)
    if os.path.isfile(target):
        out.update(present=True, base_has=True)
        return out
    content = None
    src = ""
    for d in (ws, *tuple(source_dirs or ())):
        if not d:
            continue
        c = read_agents_md(d, token=token)
        if c is not None:
            content, src = c, d
            break
    if content is None:
        out["detail"] = "AGENTS.md absent at HEAD (repo has no such file)"
        return out
    out["base_has"] = True
    tmp = target + ".requeue.tmp"
    try:
        os.makedirs(ws, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(tmp, target)
        out.update(present=True, restored=True, source=src)
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        out["detail"] = f"AGENTS.md restore failed: {e}"
    return out


def read_file_at_ref_via_api(repo_key: str, sha: str, rel_path: str,
                             token: str = "") -> str | None:
    if not repo_key or not sha or not rel_path:
        return None
    try:
        from src.domains.runtime.vcs.api_client import create_client
        client = create_client(repo_key, token)
        data = client.get_file(rel_path, ref=sha)
        if not isinstance(data, dict) or data.get("error"):
            return None
        content = data.get("content")
        return content if isinstance(content, str) and content != "" else None
    except Exception as e:
        log.warning(f"repogit delivery api ref read failed {repo_key}: "
                    f"sha={str(sha)[:12]} path={rel_path} err={e}")
        return None


def _delivery_info(sha: str = "", aligned: bool = False, old_sha: str = "",
                   new_sha: str = "", reason: str = "", ref: str = "") -> dict:
    return {"sha": sha, "aligned": aligned, "old_sha": old_sha,
            "new_sha": new_sha, "reason": reason, "ref": ref}


def _record_delivery_info(target: dict | None, info: dict) -> None:
    if isinstance(target, dict):
        target.update(info)


def _delivery_object_present(wt_dir: str, sha: str, token: str = "") -> bool:
    if not wt_dir or not sha:
        return False
    r = _run_git(["-C", wt_dir, "cat-file", "-e", f"{sha}^{{commit}}"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    return r is not None and r.returncode == 0


def _bring_delivery_object_to_worktree(wt_dir: str, sha: str, base: str = "",
                                       token: str = "", repo_key: str = "") -> tuple:
    if not wt_dir or not sha:
        return False, "no base to fetch delivery object from"
    if not base and repo_key:
        base = repo_base_dir(repo_key)
    if not base:
        return False, "no base to fetch delivery object from"
    if not os.path.isdir(base):
        return False, f"base path missing: {base}"
    if os.path.abspath(base) == os.path.abspath(wt_dir):
        return _delivery_object_present(wt_dir, sha, token=token), "same worktree"
    tmp_ref = f"refs/grape-delivery-tmp/{sha[:16]}-{os.getpid()}"
    r = _run_git(["-C", base, "update-ref", tmp_ref, sha],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return False, ((r.stderr if r is not None else "git exec failed") or "")[:300]
    detail = ""
    try:
        fr = _run_git(["-C", wt_dir, "fetch", "--no-tags", base,
                       f"{tmp_ref}:{tmp_ref}"], token=token,
                      timeout=_git_delivery_align_timeout())
        if fr is None or fr.returncode != 0:
            detail = ((fr.stderr if fr is not None else "git exec failed") or "")[:300]
    finally:
        _run_git(["-C", base, "update-ref", "-d", tmp_ref],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        _run_git(["-C", wt_dir, "update-ref", "-d", tmp_ref],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if not detail and _delivery_object_present(wt_dir, sha, token=token):
        return True, ""
    return False, detail or "delivery object still missing after fetch"


def align_worktree_to_delivery(wt_dir: str, delivery_sha: str, token: str = "",
                               base: str = "", repo_key: str = "") -> dict:
    out = {"aligned": False, "old_sha": "", "new_sha": "", "reason": "",
           "stderr": "", "align": ""}
    if not wt_dir or not delivery_sha:
        out["reason"] = "no_delivery_sha"
        return out
    old_sha = worktree_head_sha(wt_dir, token=token)
    out["old_sha"] = old_sha
    if old_sha == delivery_sha:
        out["aligned"] = True
        out["new_sha"] = old_sha
        out["reason"] = "already_aligned"
        out["align"] = DELIVERY_ALIGN_ALIGNED
        return out
    entries = _porcelain_entries(wt_dir, token=token)
    if entries is None:
        out["reason"] = "status_failed"
        out["align"] = DELIVERY_ALIGN_UNVERIFIED
        log.warning(
            f"repogit: worktree {wt_dir} git status unreadable, skip delivery alignment "
            f"old={(old_sha or '?')[:12]} target={delivery_sha[:12]}")
        return out
    dirty_paths = [path for _flag, path in entries if not _is_ignored_dirt(path)]
    if dirty_paths:
        out["reason"] = "dirty_skip"
        out["align"] = DELIVERY_ALIGN_DIRTY_SKIP
        log.warning(
            f"repogit: worktree {wt_dir} dirty (tracked/untracked), skip delivery alignment "
            f"old={old_sha[:12] if old_sha else '?'} target={delivery_sha[:12]} "
            f"files={dirty_paths[:5]}")
        return out
    if not _delivery_object_present(wt_dir, delivery_sha, token=token):
        _ok, _detail = _bring_delivery_object_to_worktree(
            wt_dir, delivery_sha, base=base, token=token, repo_key=repo_key)
        if not _ok:
            out["stderr"] = _detail
            log.warning(
                f"repogit: delivery object {delivery_sha[:12]} missing in worktree "
                f"{wt_dir}; fetch from base failed: {_detail}")
        else:
            log.info(f"repogit: delivery object {delivery_sha[:12]} fetched into "
                     f"worktree {wt_dir} before checkout")
    r = _run_git(["-C", wt_dir, "checkout", "--detach", delivery_sha],
                 token=token, timeout=_git_delivery_align_timeout())
    if r is None or r.returncode != 0:
        out["reason"] = "checkout_failed"
        out["align"] = DELIVERY_ALIGN_UNVERIFIED
        out["stderr"] = out["stderr"] or (
            ((r.stderr if r is not None else "git exec failed") or "")[:300])
        log.warning(
            f"repogit: delivery alignment checkout failed {wt_dir} "
            f"old={(old_sha or '?')[:12]} target={delivery_sha[:12]} "
            f"stderr={(out['stderr'] or '-')[:300]}")
        return out
    out["aligned"] = True
    out["new_sha"] = worktree_head_sha(wt_dir, token=token)
    out["reason"] = "aligned"
    out["align"] = DELIVERY_ALIGN_ALIGNED
    log.info(
        f"repogit: worktree {wt_dir} aligned to delivery "
        f"old={(old_sha or '?')[:12]} new={(out['new_sha'] or '?')[:12]}")
    return out


QA_DELIVERY_ENV_KEYS = ("GRAPE_CASE_DIR", "GRAPE_DELIVERY_REF",
                        "GRAPE_DELIVERY_SHA", "GRAPE_DELIVERY_WORKSPACE")

BRANCH_DELIVERED_ENV = "GRAPE_BRANCH_DELIVERED"
BRANCH_DELIVERED_HINT_ENV = "GRAPE_BRANCH_DELIVERED_HINT"


def branch_not_delivered_hint(issue_num, base_branch: str = "", branch: str = "") -> str:
    _branch = (branch or "").strip() or qa_delivery_ref(issue_num) or f"feat/issue-{issue_num}"
    _base = base_branch or "基线分支"
    return (f"远端目标分支 {_branch} 不存在（远端 404 / 分支列表确认缺失）：coding "
            f"尚未推送交付分支；工作区已改检出基线分支 {_base}，"
            f"请勿把本地占位分支误判为已交付。")

QA_DELIVERY_ENV_BUILD_FAILED_METRIC = "grape_qa_delivery_env_build_failed_total"

DELIVERY_DEGRADED_NO_SHA = "no_delivery_sha"
DELIVERY_DEGRADED_UNALIGNED = "delivery_unaligned"

_DELIVERY_DEGRADED_MESSAGES = {
    DELIVERY_DEGRADED_NO_SHA: (
        "本任务无被检交付 sha（no_delivery_sha）：QA 交付环境已注入但 GRAPE_DELIVERY_SHA "
        "为空，交付基线门禁按 degraded 放行（Issue #4423）"),
    DELIVERY_DEGRADED_UNALIGNED: (
        "被检交付 sha 已解析但工作区未对齐到它（delivery_unaligned）：GRAPE_DELIVERY_SHA "
        "已置空，避免 env 声称的 sha 与工作区实际检出不一致（Issue #4423）"),
}

_DELIVERY_PRODUCER_AGENT = "coding"


def qa_delivery_ref(issue_num) -> str:
    try:
        n = int(str(issue_num).strip().lstrip("#"))
    except Exception:
        return ""
    return f"feat/issue-{n}" if n else ""


def qa_delivery_producer_workspace(wt_dir: str) -> str:
    d = (wt_dir or "").rstrip("/")
    if not d:
        return ""
    parent, leaf = os.path.split(d)
    if parent and leaf in _INSPECTOR_AGENTS:
        return os.path.join(parent, _DELIVERY_PRODUCER_AGENT)
    return d


def _persist_delivery_degraded_diag(task_id: str, entry: dict) -> None:
    if not task_id:
        return
    try:
        from src.domains.runtime.engine.env_extra_security import runtime_agent_tasks_write
        with runtime_agent_tasks_write() as _db:
            cur = _db.cursor()
            cur.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = cur.fetchone()
            if not row:
                return
            existing: list = []
            if row[0]:
                try:
                    parsed = json.loads(row[0])
                    existing = parsed if isinstance(parsed, list) else [row[0]]
                except Exception:
                    existing = [row[0]]
            existing = [e for e in existing
                        if not (isinstance(e, dict)
                                and e.get("error_code") == (entry or {}).get("error_code"))]
            existing = (existing + [entry])[-5:]
            cur.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                        (json.dumps(existing, ensure_ascii=False), task_id))
            _db.commit()
    except Exception as e:
        log.warning(f"repogit delivery degraded diagnostic write failed "
                    f"task={task_id}: {e}")


def record_qa_delivery_degraded(task_id: str, *, repo_key: str = "",
                                issue_num: int | str = 0,
                                reason: str = DELIVERY_DEGRADED_NO_SHA,
                                wt_dir: str = "",
                                code: str = DELIVERY_DEGRADED_NO_SHA) -> dict:
    _code = code if code in _DELIVERY_DEGRADED_MESSAGES else DELIVERY_DEGRADED_NO_SHA
    _reason = (reason or "").strip()[:200] or _code
    entry = {
        "error_code": _code,
        "delivery_reason": _reason,
        "repo_key": repo_key or "",
        "issue_number": str(issue_num or ""),
        "case_dir": wt_dir or "",
        "message": _DELIVERY_DEGRADED_MESSAGES[_code],
        "diagnostic": True,
    }
    try:
        from datetime import datetime, timezone
        entry["ts"] = datetime.now(timezone.utc).isoformat()
    except Exception:
        entry["ts"] = ""
    log.warning(f"repogit delivery env degraded: {_code} "
                f"task={task_id or '-'} repo={repo_key or '-'} "
                f"issue={issue_num or '-'} case_dir={wt_dir or '-'} reason={_reason}")
    if not task_id:
        return entry
    try:
        from src.domains.runtime.engine.env_extra_security import (
            _nested_under_process_db_lock,
        )
        if _nested_under_process_db_lock():
            return entry
    except Exception as e:
        log.debug(f"repogit delivery degraded nested-lock probe failed: {e}")
    _persist_delivery_degraded_diag(task_id, entry)
    return entry


def record_qa_delivery_env_build_failed(agent_type: str = "") -> None:
    try:
        from src.domains.insight.observability import (
            record_qa_delivery_env_build_failed as _record_failure,
        )
        _record_failure(agent_type)
    except Exception as e:
        log.debug(f"repogit: qa delivery env metric forward failed: {e}")


def _build_qa_delivery_env(env_extra=None, repo_key: str = "",
                           issue_num: int | str = 0,
                           wt_dir: str = "", token: str = "", delivery_info=None,
                           task_id: str = "") -> dict:
    base = env_extra if isinstance(env_extra, dict) else {}
    info = delivery_info if isinstance(delivery_info, dict) else {}

    _resolved_sha = ((info.get("sha") or "").strip()
                     or (info.get("new_sha") or "").strip())
    _aligned = bool(info.get("aligned"))
    _tree = (info.get("tree") or "").strip()
    _tree_ok = bool(info.get("tree_verified"))
    _align = (info.get("align") or "").strip()
    _sha = _resolved_sha if ((_aligned or _tree_ok) and _resolved_sha) else ""
    out = {
        "GRAPE_CASE_DIR": ((base.get("GRAPE_CASE_DIR") or "").strip() or (wt_dir or "")),
        "GRAPE_DELIVERY_REF": ((info.get("ref") or "").strip()
                               or (base.get("GRAPE_DELIVERY_REF") or "").strip()
                               or qa_delivery_ref(issue_num)),
        "GRAPE_DELIVERY_SHA": _sha,
        "GRAPE_DELIVERY_WORKSPACE": ((base.get("GRAPE_DELIVERY_WORKSPACE") or "").strip()
                                     or qa_delivery_producer_workspace(wt_dir)),
    }
    if info.get("branch_delivered") is False and not _sha:
        out[BRANCH_DELIVERED_ENV] = "false"
        _bd_hint = (info.get("branch_delivered_hint") or "").strip()
        if _bd_hint:
            out[BRANCH_DELIVERED_HINT_ENV] = _bd_hint
    _alt_kind = (info.get("alternative_kind") or "").strip()
    if _alt_kind:
        out[DELIVERY_ALTERNATIVE_KIND_ENV] = _alt_kind
    _head_check = (info.get("head_check") or "").strip()
    if _head_check and _head_check != DELIVERY_HEAD_CHECK_VERIFIED:
        out[DELIVERY_HEAD_CHECK_ENV] = _head_check
        _deg_reason = (info.get("reason") or "").strip()
        if _deg_reason:
            out[DELIVERY_DEGRADED_REASON_ENV] = _deg_reason
        elif (base.get(DELIVERY_DEGRADED_REASON_ENV) or "").strip():
            out[DELIVERY_DEGRADED_REASON_ENV] = ""
    elif (base.get(DELIVERY_HEAD_CHECK_ENV) or "").strip():
        out[DELIVERY_HEAD_CHECK_ENV] = ""
        out[DELIVERY_DEGRADED_REASON_ENV] = ""
    _tree_out = _tree if (_tree and _tree_ok) else ""
    if _tree_out:
        out[DELIVERY_TREE_ENV] = _tree_out
        if _align and _align != DELIVERY_ALIGN_ALIGNED:
            out[DELIVERY_ALIGN_ENV] = _align
    else:
        if (base.get(DELIVERY_TREE_ENV) or "").strip():
            out[DELIVERY_TREE_ENV] = ""
        if (base.get(DELIVERY_ALIGN_ENV) or "").strip():
            out[DELIVERY_ALIGN_ENV] = ""
    if not _aligned:
        _code = DELIVERY_DEGRADED_UNALIGNED if _resolved_sha else DELIVERY_DEGRADED_NO_SHA
        record_qa_delivery_degraded(
            task_id, repo_key=repo_key, issue_num=issue_num,
            reason=(info.get("reason") or _code), wt_dir=wt_dir, code=_code)
    return out


