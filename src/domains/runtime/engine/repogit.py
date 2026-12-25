"""git 基建：共享 bare mirror 基线 + Issue 级 git worktree（多 Issue 并行）。

见 multi-issue-isolation-design.md §3.4.1。X 工作模型（用户拍板）：coding/qa/sre 使用本地 git 命令，
跨平台复用（GitHub 只需在 _HOSTS 加映射）。

- 基线：{WORKSPACE_DIR}/{owner}/{repo}/codebase/ 的 bare mirror（每机懒建立，fetch --prune 刷新）
- worktree：{WORKSPACE_DIR}/{owner}/{repo}/issues/{issue_num}/{agent_type}/（任务 cwd，按 Issue 统一隔离）
- 鉴权安全：clone 用 `-c http.extraheader` 内联注入（不写 config、不入日志）；push 用 GIT_ASKPASS
  辅助脚本读已注入的 `$BOT_GITCODE_TOKEN`（不落盘、随目录清理）。
"""

import base64, contextlib, errno, glob, hashlib, inspect, json, os, re, shutil, subprocess, sys, tempfile, threading, time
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
from src.kernel.baseline_naming import (
    expected_baseline_source,
    is_local_baseline_sentinel,
)

from src.kernel.config import log
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed

_HOSTS = {"gitcode": "gitcode.com", "github": "github.com"}

_GIT_AGENTS = tuple(role_to_legacy(r) for r in (ROLE_GENERATOR, ROLE_VALIDATOR, ROLE_RELEASER))

_REUSE_CLEAN_AGENTS = ("qa", "sre")


WORKSPACE_MARKER = ".grape-workspace.json"
WORKSPACE_LEASE = ".grape-workspace-lease.json"
WORKSPACE_CHILDREN = ".grape-workspace-children.json"

_DIRT_IGNORE_NAMES = (WORKSPACE_MARKER, WORKSPACE_LEASE, WORKSPACE_CHILDREN,
                      ".git-askpass.sh", ".git-askpass-wrapper.sh")
def _platform_dirt_prefixes() -> tuple:
    """脏检测白名单前缀由平台物化目录唯一常量派生，避免两处口径漂移。"""
    from src.domains.runtime.engine.worktree_guard import (
        PLATFORM_MATERIALIZED_DIRS)
    return tuple(f"{d.rstrip('/')}/" for d in PLATFORM_MATERIALIZED_DIRS)


_DIRT_IGNORE_PREFIXES = (_platform_dirt_prefixes()
                         + (".tmp/", WORKSPACE_LEASE + ".",
                            WORKSPACE_CHILDREN + "."))

_PLATFORM_ASSET_NAMES = (WORKSPACE_MARKER, ".skills", ".project-info", ".knowledge",
                         "_grape_stage2.py", ".git-askpass.sh", ".git-askpass-wrapper.sh")
_PLATFORM_ASSET_PREFIXES = (".git-askpass", ".grape-")


_NON_WORKSPACE_DIRS = ("codebase", "artifacts")


def _workspace_ttl_hours() -> float:
    """巡检回收阈值（小时）：GRAPE_WORKSPACE_TTL_HOURS，缺省/非法 → 24。"""
    try:
        return float(os.environ.get("GRAPE_WORKSPACE_TTL_HOURS", "") or 24)
    except Exception:
        return 24.0


def _workspace_strict(override=None) -> bool:
    """STRICT 开关：任务 env 显式值 > worker 级 os.environ > 默认开。"""
    raw = override if override is not None else os.environ.get("GRAPE_WORKSPACE_STRICT", "")
    raw = str(raw).strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "off", "no")


_STRICT_TRUE = ("1", "true", "on", "yes")
_STRICT_FALSE = ("0", "false", "off", "no")


def normalize_workspace_strict(raw) -> str | None:
    """把请求侧 workspace_strict 归一为 "0"/"1"；非法/缺省 → None（保持默认）。"""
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
    """从事件 payload / evt 提取 workspace_strict（含嵌套 payload），非法值 → None。"""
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
    """Issue #2514：HEAD 与基线分叉/不可达——预置阶段显式失败，阻断任务进入 Agent 执行。

    错误文本六要素可照抄定位：issue / path / expected_baseline / actual_head / ahead / behind
    （#1841 回退教训 3e71b256：绝不静默回退到别的基线，失败必须可见）。

    `expected_baseline` 恒为**已核实在远端存在**的解析后基线；`requested_baseline` 保留
    场景注入名，二者不等即说明本轮发生过基线回退（#2449 同源问题的可溯源位）。
    """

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
        """结构化字段（供事件/任务错误上报，字段名与 Spec 验收一致）。"""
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
        """Issue #4023：日志单行字段（与 to_dict() 同源，ahead/behind 归一 unknown）。

        日志与结构化落库共用同一份字段值，避免两处格式漂移；None 的分叉计数在
        日志侧显示 unknown（与错误文本历史口径一致）。
        """
        d = self.to_dict()
        d["ahead"] = "unknown" if d.get("ahead") is None else d["ahead"]
        d["behind"] = "unknown" if d.get("behind") is None else d["behind"]
        return d

    def format_one_line(self) -> str:
        """Issue #4023：失败日志专用单行（固定顺序七要素，**不做截断**）。

        字段顺序与 to_dict() 同源：issue / path / expected_baseline / actual_head /
        ahead / behind / reason；requested_baseline 与 expected_baseline 不同
        （发生过基线回退）时追加，保证 #2514「错误文本六要素可照抄定位」在唯一的
        运行失败日志出口不被 `[:120]` 切掉。
        """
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


class WorkspaceBaselineUnavailableError(Exception):
    """无可校验的默认基线：origin/main、origin/master 的 show-ref 均未通过。"""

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
    """从失败上报文本还原 WorkspaceBaselineError 结构化字段；非基线文本 → {}。

    仅含 `workspace baseline mismatch:` 前缀但解析不出 issue 与 reason 的文本
    （半截截断 / 仿写）不视为基线错误，返回 {}，避免落入
    WORKSPACE_BASELINE_MISMATCH 且打点 key 归 '-'。
    """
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
    """路径是否命中脏检测白名单（平台轻文件 / askpass / 归属标记）。"""
    p = (rel_path or "").strip().strip('"')
    if not p:
        return True
    if p in _DIRT_IGNORE_NAMES:
        return True
    return any(p.startswith(prefix) for prefix in _DIRT_IGNORE_PREFIXES)


def _porcelain_entries(issue_dir: str, token: str = "", untracked_all: bool = False):
    """解析 `git status --porcelain=v1 -z` → [(状态字符, 路径)]；git 不可用 → None。

    -z 下 rename/copy 的「原路径」为紧随的独立字段，需跳过；untracked_all=True 时
    未跟踪目录展开为具体文件（证据存档需要逐文件内容）。
    """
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
    """(脏文件数, HEAD 分支, HEAD 完整 sha)；git 不可用 → (-1, '', '')。

    Issue #5474：HEAD 统一取完整 SHA，供 runtime_disposal payload.head.before
    与自动自愈路径（_preserve_sha/worktree_head_sha）同粒度比对。
    """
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


def _read_workspace_marker(issue_dir: str) -> dict:
    """读归属标记；缺失/损坏 → {}（视为非本 Issue 工作区）。"""
    try:
        with open(_marker_path(issue_dir), "r", encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def read_workspace_pr_head(issue_dir: str) -> dict:
    """读取工作区标记中的 PR head 元数据（Issue #5241）。

    返回 ``{"available": bool|None, "ref": str, "sha": str,
    "head_check": str, "hint": str}``；非 PR 工作区/标记缺失时 available=None。
    供执行侧把 ``pr_head_*`` 注入任务 env，让 Agent 在 Step 0 校验本地 HEAD。
    """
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
    """Issue #2136：读取工作区身份快照（HEAD + submodule 状态）。

    优先读标记内嵌的 ``workspace_identity``；老标记无该块时按顶层
    ``head_sha`` / ``submodule_status`` 字段重建，缺失即空串（消费侧据空值判定
    「未记录」而不是伪造基线一致）。
    """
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
    """解析 submodule 策略（env 显式值优先，缺省/非法 → 显式 empty）。"""
    raw = (os.environ.get(WORKSPACE_SUBMODULE_STRATEGY_ENV) or "").strip().lower()
    if raw in (SUBMODULE_STRATEGY_INIT, SUBMODULE_STRATEGY_EMPTY):
        return raw
    return SUBMODULE_STRATEGY_EMPTY


def _has_submodules(work_dir: str) -> bool:
    return bool(work_dir) and os.path.isfile(os.path.join(work_dir, ".gitmodules"))


def workspace_submodule_status(work_dir: str, token: str = "") -> dict:
    """读取 `git submodule status --recursive`（无 submodule → present=False）。"""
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
    """解析 ``git submodule status`` 单行 → (状态位, 真实路径)。

    原始行形如 ``" <sha> <path> (<describe>)"``：首字符为状态位
    （`` ``/``+``/``-``/``U``），随后是 sha、路径与可选 describe。旧实现把
    ``line[1:]`` 整段当路径，``initialized``/``uninitialized`` 落的是
    ``sha + path + describe`` 串，路径语义失真。此处剥离 sha 与尾部 describe，
    只保留仓库内相对路径。
    """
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
    """按显式策略处理 submodule 状态，返回策略与处理结果（供事件/标记留痕）。

    - 无 `.gitmodules` → 直接 no-op（``reason=no_submodules``）；
    - ``init``：``git submodule update --init --recursive``，失败即 ``ok=False``；
    - ``empty``：``git submodule deinit -f --all`` 清空内容；未初始化时 git 的
      「no submodule / not initialized」提示视为成功（幂等）。
    - ``skip=True``（inspector / 作者 PR / PR head 模式）→ 不动被审工作区内容，
      只记录当前状态，避免 deinit 清空评审所需 submodule。
    """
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
        r = _run_git(["-C", work_dir, "submodule", "update", "--init", "--recursive"],
                     token=token, repo_key=repo_key, timeout=600)
        out["ok"] = r is not None and r.returncode == 0
        if not out["ok"]:
            out["reason"] = (((r.stderr if r is not None else "") or "")
                             or "git exec failed")[:300]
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
    """Issue #2136：量化工作区 HEAD 相对 `origin/<base_branch>` 的一致性。

    ``contains_baseline=True`` 表示基线全部提交已在 HEAD 可达范围内（HEAD 等于
    基线或仅 ahead）；False 表示工作区落后于基线（陈旧快照）。``matches`` 为
    严格 sha 相等。无法解析基线时 ``reason=baseline_unresolved``。
    """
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
        except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
            pass
    anc = _run_git(["-C", work_dir, "merge-base", "--is-ancestor",
                    f"origin/{base_branch}", "HEAD"], token=token)
    if anc is not None:
        out["contains_baseline"] = anc.returncode == 0
    return out


def workspace_identity(work_dir: str, base_branch: str = "", token: str = "",
                       submodule: dict | None = None) -> dict:
    """Issue #2136：工作区身份快照（写入任务开始事件/标记，供实验事后核验）。

    字段固定：head_sha / baseline_branch / baseline_sha / head_matches_baseline /
    head_contains_baseline / ahead / behind / submodule_status / submodule_strategy /
    submodule_initialized / submodule_applied / submodule_ok。
    """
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
    """抛结构化基线错误（六要素 + 期望基线 tip）。"""
    raise WorkspaceBaselineError(
        issue_num, work_dir, base_branch or "", st.get("head_sha", ""),
        st.get("ahead"), st.get("behind"), reason=reason,
        expected_baseline_tip=expected_tip)


def _decide_baseline_action(st: dict, work_dir: str, base_branch: str,
                            repo_key: str, token: str, *, skip: bool):
    """Issue #2136：判定基线动作（只读探测，不写工作区）。

    返回 ``(action, reason, extra)``：action ∈
    ``skip`` / ``keep`` / ``raise`` / ``readonly`` / ``rebase`` / ``reset`` /
    ``reset_after_archive``；
    ``raise`` 时 reason 为基线错误 reason、extra["tip"] 为期望基线 tip；
    ``rebase`` 时 extra["expected_branch"] 为保留本地提交所需分支名；
    ``reset_after_archive`` 表示脏树但无本地提交（ahead==0），先幂等归档再 reset。
    """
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
    """删除归档已保全的未跟踪产物，使 ``reset --hard`` 后工作区回到基线。

    ``reset --hard`` 不会移除未跟踪文件；归档回放产生的未跟踪产物若留在新工作区，
    会继续污染后续任务。仅删除 record 记录的已归档路径，越界路径/删除失败跳过。
    """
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
        except Exception as e:  # noqa: BLE001 - 单个清理失败不影响基线重置结论
            log.warning(f"workspace.untracked_discard_failed path={path}: {e}")
    return removed


def _apply_baseline_rebase(st: dict, work_dir: str, base_branch: str,
                           repo_key: str, token: str, *, issue_num,
                           agent_type: str, expected_branch: str) -> bool:
    """作者类分叉自愈（preserve+rebase）；失败时在 st 上记录并返回 False。

    自愈失败（无分支归属 / rebase 冲突）交由下游 #2514 基线闸门抛结构化错误，
    保留 requested_baseline 等六要素，不在预置层抢占闸门语义。
    """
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
    """Issue #2136：确保工作区快照含基线（陈旧则重物化，失败显式报错）。

    - baseline 未解析 / 陈旧但无法修复（脏树、rebase/reset 失败）→
      baseline 未解析抛 ``WorkspaceBaselineError``（reason 前缀 stale_）；
      作者类分叉自愈失败记 ``reason=diverged_*`` 并返回，由下游 #2514 基线闸门
      抛结构化错误（保留 requested_baseline 六要素），**不静默复用**；
    - HEAD 已包含基线（相等或仅 ahead）→ 原样返回；
    - 纯落后（ahead==0）→ ``reset --hard origin/<base>`` 重物化；
    - 脏树但无本地提交（ahead==0，多为终态归档回放所致）→ 先幂等再归档
      （bundle + dirty patch + untracked 快照）再 reset，失败仍抛结构化错误；
    - 有本地提交且落后（ahead>0）→ preserve + rebase（保留未推送工作）；
    - gitdir 只读（#2245/#1891 支持的部署形态）→ 不执行写操作，标注
      ``readonly_degraded=True`` 交由既有只读语义处理。
    """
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
    """写入/刷新归属标记（issue_number/agent/baseline/task_id/created_at）。

    Issue #5139：``branch_delivered`` 非 None 时落 ``branch_delivered`` 元数据；
    为 False 时同时落 ``branch_delivered_hint``（远端目标分支缺失、已改检出基线），
    供 qa 等下游机读交付状态。None（无法核实）不覆盖既有元数据。

    Issue #5139 R2：``branch_delivered=true`` 仅表示「远端交付分支存在」，**不**等于
    「已按被审 PR head sha 对齐」。``branch_delivered_aligned`` /
    ``branch_delivered_head_check`` 单独记录对齐核验结论，供消费侧区分
    「分支存在但 head 未核验（degraded_unverified）」与「已对齐」。

    Issue #5241：``pr_head_available`` 非 None 时落 PR head 元数据（ref/sha/可用性
    与 HEAD 核验结论 ``pr_head_head_check``），供 Agent 在 Step 0 校验预置 worktree
    是否已检出 PR head，未命中时按 ``pr_head_hint`` 切换/同步。
    """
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
        # Issue #7475：落本次实际检出分支名，供推送闸位与排障对账本地分支 vs PR head.ref。
        if branch:
            marker["branch"] = branch
        else:
            marker.pop("branch", None)
        # 归属标记带 PR 维度（与目录键 pr-<n> 同口径）：巡检归属核对按
        # issue+agent+pr 三元判归属；老标记缺该字段时巡检侧保守保留不误删。
        if pr_number or "pr_number" not in marker:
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
    """当前设备标识（设备一致性观测用）；取不到返回空串，不阻断。"""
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
    """Issue #5325：命中 local-* 哨兵时只校验工作区归属与设备一致性，**不比对 SHA**。

    哨兵语义天然不等于任何共享 head；若仍做 ahead/behind 比对，必然判分叉并
    `WORKSPACE_BASELINE_MISMATCH`（#4373 恒失败根因）。此处留
    `workspace.baseline_sentinel` 事件，不抛 WorkspaceBaselineError。
    """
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
    """把平台自产物写进 per-worktree info/exclude——防 agent `add -A` 误提交、防 status 误报脏。

    Issue #6063：由 `_exclude_marker_in_git` 泛化而来，names 可变（归属标记 / 租约 /
    `.git-askpass*` 等），一次登记去重。
    """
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
    """兼容旧调用：登记归属标记 + 租约（Issue #6063 起实现收敛到 `_exclude_in_git`）。

    Issue #6036：同时并入会话 token、`.grape/` 运行时目录、会话 gitdir 与
    marker/lease/askpass 排除模式，保证任何 `add -A` 都不会把凭据写入分支。
    """
    from src.domains.runtime.engine.worktree_guard import WORKSPACE_EXCLUDE_PATTERNS
    _exclude_in_git(issue_dir, WORKSPACE_MARKER, WORKSPACE_LEASE,
                    *WORKSPACE_EXCLUDE_PATTERNS, token=token)


def _workspace_lease_hours() -> float:
    """执行态租约 TTL（小时）：GRAPE_WORKSPACE_LEASE_HOURS，缺省/非法 → 24。"""
    try:
        return float(os.environ.get("GRAPE_WORKSPACE_LEASE_HOURS", "") or 24)
    except (TypeError, ValueError):
        return 24.0


def _workspace_lease_path(issue_dir: str) -> str:
    return os.path.join(issue_dir, WORKSPACE_LEASE)


def _read_workspace_lease(issue_dir: str) -> dict:
    """读执行态租约；缺失/损坏 → {}（视为无租约）。"""
    try:
        with open(_workspace_lease_path(issue_dir), "r", encoding="utf-8") as f:
            lease = json.load(f)
        return lease if isinstance(lease, dict) else {}
    except Exception:
        return {}


_LEASE_HEARTBEATS: dict = {}
_LEASE_HEARTBEAT_LOCK = threading.Lock()


def _write_workspace_lease(issue_dir: str, task_id: str, owner: str,
                           ttl: float) -> bool:
    """写租约文件；心跳与首次写入共用同一实现。"""
    from datetime import datetime, timezone
    now = time.time()
    prior = _read_workspace_lease(issue_dir)
    lease = {
        "task_id": str(task_id or prior.get("task_id") or ""),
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
        except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
            pass
        raise
    return True


def _workspace_lease_heartbeat_seconds(ttl_hours: float) -> float:
    """心跳周期：env 覆盖优先，否则 TTL/3（下限 30s，避免无意义高频写）。"""
    try:
        raw = os.environ.get("GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS", "")
        if raw:
            val = float(raw)
            if val > 0:
                return val
    except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
        pass
    return max(30.0, ttl_hours * 3600.0 / 3.0)


def _stop_workspace_lease_heartbeat(issue_dir: str) -> None:
    key = os.path.abspath(issue_dir or "")
    with _LEASE_HEARTBEAT_LOCK:
        entry = _LEASE_HEARTBEATS.pop(key, None)
    if entry:
        entry["stop"].set()


def begin_workspace_lease(issue_dir: str, task_id: str = "", owner: str = "",
                          ttl_hours: float | None = None) -> bool:
    """Issue #5044：任务执行态写/刷新工作区租约，并启动周期心跳续期。

    `expires_at` = 现在 + TTL（默认 GRAPE_WORKSPACE_LEASE_HOURS=24h）；巡检与僵尸
    回收读取该值，未过期即拒绝删除。长任务（>TTL）由后台心跳按 TTL/3 续期
    （GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS 可覆盖周期）；release 时停止心跳。
    返回 True=已写入。
    """
    try:
        if not os.path.isdir(issue_dir):
            return False
        ttl = _workspace_lease_hours() if ttl_hours is None else float(ttl_hours)
        if not _write_workspace_lease(issue_dir, task_id, owner, ttl):
            return False
        if ttl <= 0:
            return True

        key = os.path.abspath(issue_dir)
        with _LEASE_HEARTBEAT_LOCK:
            existing = _LEASE_HEARTBEATS.get(key)
            if existing and existing["thread"].is_alive():
                if existing["task_id"] == str(task_id or "") and existing["ttl"] == ttl:
                    return True
                existing["stop"].set()
            stop = threading.Event()
            def _loop(stop_ev=stop, _dir=issue_dir, _tid=str(task_id or ""),
                      _owner=str(owner or ""), _ttl=ttl):
                interval = _workspace_lease_heartbeat_seconds(_ttl)
                while not stop_ev.wait(interval):
                    if not os.path.isdir(_dir):
                        return
                    lease = _read_workspace_lease(_dir)
                    if not lease:
                        return
                    if _tid and lease.get("task_id") and lease.get("task_id") != _tid:
                        return
                    try:
                        _write_workspace_lease(_dir, _tid, _owner, _ttl)
                    except Exception as e:
                        log.warning(f"workspace lease heartbeat failed {_dir}: {e}")
                        return
                    if stop_ev.is_set():
                        try:
                            os.remove(_workspace_lease_path(_dir))
                        except Exception as _swallow_e:
                            log.warning(f"_loop: swallowed exception: {_swallow_e}")
                            _record_swallowed("repogit._loop")
                        return
            th = threading.Thread(target=_loop, name=f"workspace-lease-{key}",
                                  daemon=True)
            _LEASE_HEARTBEATS[key] = {"thread": th, "stop": stop,
                                      "task_id": str(task_id or ""), "ttl": ttl}
            th.start()
        return True
    except Exception as e:
        log.warning(f"workspace lease write failed {issue_dir}: {e}")
        return False


def _lease_live_holder(issue_dir: str,
                       now: float | None = None) -> tuple[bool, str]:
    """执行态租约状态 → (是否有效, 持租约 task_id)。

    Issue #6118 QA 复审：租约过期解析只在 ``workspace_lease_live`` 与
    ``workspace_in_flight`` 两处共享同一实现，避免口径分叉。无租约/损坏 → (False, "")。
    """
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
    """执行态租约是否仍有效（expires_at > now）。无租约/损坏 → False。"""
    return _lease_live_holder(issue_dir, now=now)[0]


def release_workspace_lease(issue_dir: str, task_id: str = "") -> bool:
    """任务终态释放租约；task_id 非空时只释放同一任务的租约（防误放他人）。"""
    try:
        lease = _read_workspace_lease(issue_dir)
        if task_id and lease.get("task_id") and lease.get("task_id") != str(task_id):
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
    """子进程引用 TTL（秒）：GRAPE_WORKSPACE_CHILD_TTL_SECONDS，缺省/非法 → 6h。

    worker 单任务超时 1h，门禁实测约 5min；6h 远大于任何正常后台门禁。超过 TTL 的
    引用即便 pgid 看似存活也强制放弃（防 pgid 复用把工作区钉死），由终态兜底回收。
    """
    try:
        return float(os.environ.get(
            "GRAPE_WORKSPACE_CHILD_TTL_SECONDS", "") or 6 * 3600.0)
    except (TypeError, ValueError):
        return 6 * 3600.0


def _read_workspace_children(issue_dir: str) -> dict:
    """读子进程引用：{pgid(str): registered_at(epoch float)}；缺失/损坏 → {}。

    单条时间戳不可解析时跳过该条并告警（读层容错），不因一条坏数据丢弃全部。
    pgids 字段非 dict 时告警并返回 {}（整体类型损坏，非单条问题）。
    """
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
    """原子写子进程引用文件（与租约同一 replace 语义）。"""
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
    """进程组是否仍有存活成员（POSIX killpg(pgid,0)）；无该能力/无法判定 → False。

    不把 EPERM 当死亡：进程组存在但当前进程无权发信号时仍是活的。
    """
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
    """登记任务派生的进程组 pgid 为工作区存活引用。

    仅对 Issue 工作区（含 WORKSPACE_MARKER）生效，聊天/临时目录无副作用。同一进程组
    重复登记幂等；读取时清掉已退出/超 TTL 的引用，避免无限增长。
    """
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
    """丢弃已退出或超 TTL 的子进程引用（读取/写入共用，口径单一）。

    读层 ``_read_workspace_children`` 已保证条目时间戳可解析；此处不再
    保留不可解析条目（原 try/except + kept 路径有 ``_ts`` 未绑定崩溃风险）。
    """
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
    """工作区是否仍有未退出的后台子进程（存活引用非空）。

    回收前的最后一道闸门：任务已终态、租约已释放时，只要任务派生的进程组还有成员，
    就不允许删除工作区。返回 True 时顺手把已退出/超 TTL 的引用剪掉。
    """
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
    """任务收尾丢失引用 / 人工重置时清空存活引用（幂等）。"""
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
    """活跃工位集合：3 元组保持既有接口，``pr_keys`` 承载精确到 PR 的键。"""

    def __init__(self, rows=()):
        rows = list(rows)
        super().__init__((rk, ag, issue) for rk, ag, issue, _pr in rows)
        self.pr_keys = set(rows)


def _active_workspace_sessions():
    """有 dispatched/running 任务的活跃工位集合。

    Issue #5044：巡检回收闸门的第二道判据（第一道=执行态租约）。repogit 侧惰性
    复用 cleanup 的活跃会话查询，避免模块级循环依赖。DB 不可用 → None
    （未知，调用方 fail-closed 保留工作区），不再以空集放行删除。
    """
    try:
        from src.domains.runtime.engine.cleanup import _active_issue_sessions_full
        return _ActiveWorkspaceSessions(_active_issue_sessions_full())
    except Exception as e:
        log.debug(f"workspace patrol active-session probe skipped: {e}")
        return None


def _active_task_workdirs(exclude_task_id: str = "") -> set:
    """未终态任务的工作目录全集（真实路径）；探测失败 → 空集。

    Issue #6875：会话集合按 (repo/agent/issue) 保护，看不见免会话任务与租约已被
    清理改写的现场；任务行自己的 ``cwd`` 是第三条判据。失败只丢这条附加判据——
    同一次扫描里会话探测同源失败时先一步 fail-closed。

    ``exclude_task_id`` 非空 = 复用/重置面：排除当前任务自身并只认 dispatched/running
    （口径见 ``cleanup._active_task_workdirs``）。扫描面不传，保留全量非终态任务。
    """
    try:
        from src.domains.runtime.engine.cleanup import _active_task_workdirs as _probe
        return _probe(exclude_task_id=exclude_task_id)
    except Exception as e:
        log.debug(f"workspace patrol active task cwd probe skipped: {e}")
        return set()


def _dir_under(path: str, roots) -> bool:
    """``path`` 是否落在 ``roots`` 任一目录内（含自身）；按真实路径比较。

    **单向包含**：判的是「``path`` 在某个 root 之内」，不判「某个 root 在 ``path``
    之内」——调用方的 ``path`` 是待删除的 Issue 级 agent 目录，``roots`` 是在飞任务的
    ``agent_tasks.cwd``。两者同名（cwd 就是该工位）取等号命中，cwd 是工位内的更深
    子目录同样命中；cwd 更浅（工作区根、仓库共用父目录）不命中，否则一次命中会让
    整个仓库的回收失效。

    真实路径用于消掉 symlink 与 ``..`` 变形，避免同一工作区换个写法绕过保护。
    """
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
                               active_workdirs=_ACTIVE_UNSET) -> dict:
    """``workspace_in_flight`` 的单次探测详情：在飞原因与同工位 successor 任务。

    Issue #6508：保留现场时需要同时记录「为何推迟、由谁终态后重置」，布尔谓词无法
    承载。返回 ``reasons``（命中的判据）、``successor_tasks``（带 ``exclude_task_id``
    时的同工位兄弟任务）、``db_unknown``（DB 探测失败，fail-closed）。

    ``collect_successors=False`` 命中任一在飞判据即返回；守卫需要完整原因时才置
    True，避免同一工位重复 DB 探测。

    ``active_workdirs``：未终态任务 cwd 全集（Issue #6875）。扫描型调用方一轮只探测
    一次并显式传入，逐目录调用留空由本函数惰性探测。传了 ``exclude_task_id`` 时该
    实参不适用——那份是含当前任务自身的回收面全集，复用面按自身排除重新探测。
    """
    state = {"in_flight": False, "reasons": [], "successor_tasks": [],
             "db_unknown": False}
    tid = str(exclude_task_id or "")
    if workspace_children_live(agent_dir, now=now):
        state["reasons"].append("child_process")
    # 未终态任务占用的 cwd（含免会话任务）：任务行未终态即证明目录仍被写。
    # 复用/重置面必须排除当前任务自身并收窄到 dispatched/running——当前任务在
    # ensure 阶段已是 running 且 cwd 就是待处理的工位，不排除即把自己判成「别人在写」。
    if tid:
        active_workdirs = _active_task_workdirs(exclude_task_id=tid)
    elif active_workdirs is _ACTIVE_UNSET:
        active_workdirs = _active_task_workdirs()
    if _dir_under(agent_dir, active_workdirs):
        state["reasons"].append("active_task_cwd")
    try:
        if tid:
            live, holder = _lease_live_holder(agent_dir, now=now)
            if live and (not holder or holder != tid):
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
                        active_workdirs=_ACTIVE_UNSET) -> bool:
    """统一 in-flight 谓词（cleanup/patrol 共用）：存活子进程 / 任务 cwd / 租约 / DB 活跃任务。

    fail-closed 口径：租约探测异常 / DB 探测失败（active=None）→ 返回 True，
    保留工作区；只有「租约明确过期 + 活跃集合明确为空」才允许回收。

    Issue #6118：建树复用路径需要判断「**别的**任务是否正在写此工位」，而当前
    任务在 ensure 阶段已是 running。传 ``exclude_task_id`` 时排除自身：
    - 任务 cwd 判据按 ``exclude_task_id`` 排除自身行，且只认 dispatched/running
      （queued 未落盘、pending_self_report 已结束执行，不阻塞复用）；
    - 租约 task_id 等于自身 → 不据此判忙（继续查 DB）；
    - DB 改用 `_active_issue_sibling_tasks` 返回**其他**活跃任务 id 集合，并按
      当前工位的 ``pr_number`` 过滤（同 Issue 不同 PR 是不同工位，不能互相判忙）；
    - 未传 exclude_task_id 时保持原语义（patrol/cleanup 用，不排除任何任务）。
    """
    return _workspace_in_flight_state(
        agent_dir, repo_key, issue_num, agent_type, active=active, now=now,
        exclude_task_id=exclude_task_id, pr_number=pr_number,
        active_workdirs=active_workdirs)["in_flight"]


def _untracked_files(issue_dir: str, token: str = "", expand_dirs: bool = False) -> list:
    """白名单外的未跟踪文件清单（证据存档用）。

    expand_dirs=True 时未跟踪目录展开为具体文件（-uall），供逐文件存档内容。
    """
    entries = _porcelain_entries(issue_dir, token=token, untracked_all=expand_dirs) or []
    return [path for flag, path in entries
            if flag == "?" and not _is_ignored_dirt(path)]


def _archive_workspace_label(issue_num, agent_type, task_id: str = "",
                             pr_number: str = "") -> str:
    """证据存档文件名标签：优先 task_id，缺省用 issue+PR+agent 保证跨目录唯一。

    同一仓库多份超期脏工作区在同一轮巡检/清理时若都落到 `workspace-unknown*.patch`，
    会互相覆盖、仅最后一份留存；这里以 issue/PR/agent 兜底，杜绝同名覆盖。
    """
    tid = str(task_id or "").strip()
    if tid:
        return tid
    pr = str(pr_number or "").strip()
    suffix = f"-pr{pr}" if pr else ""
    return f"issue{issue_num}{suffix}-{agent_type}"


def _record_workspace_archive_notice(repo_key: str, issue_num, agent_type: str,
                                     task_id: str, archive_path: str,
                                     dirty_count: int, untracked_count: int) -> None:
    """Issue #6778：把归档 dirty/untracked 计数写成可查询事件（WARN 之外的证据）。

    清理发生在事件终态之后，所以不写进原 failure_info，而是追加一条独立的
    ``workspace_archive`` 事件；Issue 事件详情可按 event_type 直接看到计数与路径。
    无 dirty/untracked 或缺少 Issue/仓库时不产生事件（证据只记必要场景）。
    """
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
    except Exception as e:  # noqa: BLE001 - 事件记录失败不阻断归档
        log.warning(f"workspace archive notice failed {archive_path}: {e}")


def _archive_workspace_patch(issue_dir: str, repo_key: str, task_id: str = "",
                             token: str = "", suffix: str = "",
                             log_range: tuple | None = None,
                             issue_num=None, agent_type: str = "") -> str:
    """工作区证据存档：脏树 diff + 未跟踪文件内容（+可选未推提交区间）→ artifacts/*.patch。

    移除/重建前保留证据（绝不丢改动）：`git diff HEAD --binary`（工作树+暂存 vs HEAD）
    + 白名单外 untracked 的**完整内容**（逐文件 `git diff --no-index --binary`，可
    `git apply` 还原）；log_range=(from, to) 时追加 `git log -p --binary` 区间
    （未 push 提交的完整补丁，含提交信息）。

    返回存档路径；**任一证据无法落盘 → 返回 ""**，调用方必须保留 worktree（不得在
    证据链不完整时删除工作区）。
    """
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
        if (r.stdout or "").strip():
            parts.append("# --- git diff HEAD (tracked/staged) ---\n" + r.stdout + "\n")
        if log_range:
            rl = _run_git(["-C", issue_dir, "log", "-p", "--binary",
                           f"{log_range[0]}..{log_range[1]}"], token=token)
            if rl is None or rl.returncode != 0:
                raise RuntimeError("git log -p failed")
            if (rl.stdout or "").strip():
                parts.append(f"# --- unpushed commits {log_range[0]}..{log_range[1]} ---\n"
                             + rl.stdout + "\n")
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


def _platform_assets_present(issue_dir: str) -> list:
    """工作区内存在的平台物化目录（.skills/.project-info/.knowledge/.org-context）。

    目录集合的唯一来源是 worktree_guard.PLATFORM_MATERIALIZED_DIRS（惰性 import，
    避免模块级循环依赖与两份常量漂移）。
    """
    from src.domains.runtime.engine.worktree_guard import PLATFORM_MATERIALIZED_DIRS
    return [d for d in PLATFORM_MATERIALIZED_DIRS
            if os.path.isdir(os.path.join(issue_dir, d))]


def archive_workspace_platform_assets(issue_dir: str, repo_key: str,
                                      task_id: str = "", suffix: str = "") -> str | None:
    """Issue #5044：快照平台物化目录（含 `.skills`）到 artifacts 侧车目录。

    `.skills/` 等被 .gitignore 忽略，`git status`/diff 证据链天然看不到它们——正是
    #5044 中「目录被删 + .skills 同时消失」的丢失对象。这里做文件系统级复制：
    - 无可物化目录 → 返回 ""（无需快照，不阻断删除）；
    - 任一目录复制失败 → 清理本次临时目录并返回 None，上一轮已落好的快照保持不变
      （调用方必须拒绝删除，归档不完整不可删）；
    - 成功 → 先把新快照写到同父目录下的 ``<snap>.tmp-<pid>-<ns>`` 临时目录，全部
      内容写完后再原子替换旧快照目录（旧目录已存在时先改名备份、替换成功再删备份）；
      返回快照目录（含 manifest.json，供 restore_workspace_platform_assets 恢复）。
    """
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
        # 全部成功后再替换旧快照：旧目录改名备份 → 临时目录 rename 成目标 →
        # 删除备份；rename 失败时把备份恢复回目标目录，绝不中途清空上一轮档案。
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
    """Issue #5044：从 archive_workspace_platform_assets 快照恢复 .skills 等物化目录。

    返回 {"ok": bool, "restored": [...], "error": str}；源快照缺失/复制失败 → ok=False。
    """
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
    """删除 worktree 外的兄弟保真基线（#752 `<dir>.fidelity.json`）；失败只记 warning。"""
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
    """存档证据（脏树 patch + 平台物化目录快照）→ remove --force → prune → rmtree。

    Issue #6118：`_refuse_reuse` 与 checkout 冲突重建共用同一条「绝不丢改动」链路，
    避免两份实现分叉。调用方须已持有 `_repo_lock(base)`。
    返回 ``{"ok": bool, "reason": str}``；存档/快照不完整或目录移除失败 → ok=False，
    调用方必须保留现场并显式失败。
    """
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
    """拒绝复用处置：存档（脏树 patch + 平台物化目录快照）→ remove --force → prune。

    Issue #6118：与 checkout 冲突重建共用 `_archive_and_remove_worktree` 同一条
    「绝不丢改动」链路；任一证据（patch/快照）落盘失败即拒绝删除现场。

    返回 True=已清除可重建；False=存档/移除失败（#1891 gitdir 只读卷等），
    调用方降级为「保留原目录复用 + 显式 warn」。不做重试（只读卷重试无效）。
    调用方须已持有 `_repo_lock(base)`（threading.Lock 不可重入）。
    """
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
    """Issue #6118：复用 worktree 基线 checkout 撞本地改动 → 脏树存档 + 重建。

    调用方须已持有 `_repo_lock(base)`。处置顺序与 `_refuse_reuse` 同源：
    证据存档（脏树 diff + untracked 内容）→ `worktree remove --force` → prune →
    按首次建树的同一口径重放一次 add（`--detach origin/<base>`）。任一证据无法
    落盘或移除失败 → 返回 ``ok=False``，调用方必须保留现场、显式失败。

    Returns:
        ``{"ok": bool, "reason": str}``
    """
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
    """解析并**锁定**本次工作区基线：#2514 / #2449 的核心口径。

    返回 (resolved, requested, fallback_reason)：
    - requested = 场景注入值（env `GRAPE_WORK_BRANCH` → 场景 DB），可能为空；
    - resolved = **已核实在 bare mirror 中存在 `refs/remotes/origin/<resolved>`** 的基线，
      requested 不可用（不存在/未配置）时回退默认分支（main → master），
      回退为显式可见事件 `workspace.baseline_fallback`；
    - main/master 均不可校验时抛 `WorkspaceBaselineUnavailableError`（#5056），
      不再回退未校验的 `main`；
    - fallback_reason 非空即说明发生过回退，闸门与错误文本据此可溯源。

    ``issue_id`` / ``scene_id`` 仅在 env 未注入基线时用于回退读场景配置：前者按仓库
    Issue 编号解析其绑定场景，后者用于跨流水线承接的显式目标场景，避免无上下文时
    误读仓库默认场景基线。

    PR #1176 的 Critical（expected 被注入值直接覆盖、回退结果不参与判定）由此消除：
    调用方一律用 resolved 建树、写标记、做基线校验。
    """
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
    """Issue #5275：把基线 ref 解析成确定的 commit SHA 后再交给 ``--detach``。

    ``git checkout --detach <arg>`` 的语义是「能解析为 commit 就检出，否则当路径
    处理」：基线 ref 在裸镜不可解析时报 ``--detach does not take a path argument``。
    因此这里先 ``rev-parse --verify --quiet <ref>^{commit}``；不可解析时按
    ``_resolve_base_branch`` 口径 ``fetch`` 该分支一次后重试；仍不可解析返回
    ``("", "baseline ref not resolvable: <ref>")``，让调用方显式走
    ``WORKTREE_STAGE_BUILD_EXCEPTION``，不再把 git 的 pathspec 歧义报错当作最终错误。

    Returns ``(sha, error)``；成功时 ``error`` 为空串。
    """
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
    """#4410：采集 expected 基线的 tip sha（12 位）与生成（提交）时间。

    失败日志此前只有分支名（`expected_baseline=arch-weekly-11-ljt`），无法回答「期望的
    到底是哪个提交」——behind 单调增长的现场定位全靠猜。此处返回 (sha12, iso_time)，
    取不到返回空串（不阻断闸门判定）。
    """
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
    """STRICT=on → 抛 WorkspaceBaselineError 阻断；off → 降级 warning 继续复用（错误仍可见）。

    #4410：错误文本补 expected 基线 tip sha 与生成时间；阻断前记 `workspace.gate_blocked`
    （与预检的 `workspace.precheck_aligned` 分列，便于日志侧区分「预检已对齐仍被闸门拦」）。
    """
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
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _baseline_self_heal_total = _PC(
        "grape_runtime_baseline_self_heal_total",
        "baseline self-heal attempts by stage and strategy",
        ["stage", "strategy"], registry=_obs_public.prometheus_registry())
except Exception as _e:  # noqa: BLE001
    _baseline_self_heal_total = None
    log.warning(f"baseline self-heal counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_self_heal_inc(stage: str, strategy: str) -> None:
    if _baseline_self_heal_total is not None:
        try:
            _baseline_self_heal_total.labels(stage=stage, strategy=strategy).inc()
        except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
            pass


def _latest_failed_event_seq(repo_key: str, issue_id: str):
    """该 Issue 最近一条 failed 事件的 seq（处置动作据此关联被处置的失败 attempt）。"""
    try:
        from src.domains.runtime.event_store import get_events
        rows = get_events(repo_key, issue_id=issue_id or "", status="failed", limit=1)
        return rows[0]["seq"] if rows else None
    except Exception as e:  # noqa: BLE001 - 关联失败不阻断处置留痕
        log.debug(f"disposal: latest failed event lookup failed repo={repo_key}: {e}")
        return None


def _record_workspace_disposal(repo_key: str, issue_num, agent_type: str, *,
                               action_type: str, trigger: str = "auto",
                               actor: str = "system", baseline_before: str = "",
                               baseline_after: str = "", head_before: str = "",
                               head_after: str = "", reason: str = "",
                               source: str = "", task_id: str = "",
                               pr_number: str = "", event_seq=None) -> None:
    """写处置动作轨迹（best-effort：异常只告警，绝不阻断处置/派发主链路）。

    采集处置前后 baseline 与 HEAD，并与失败 attempt（最近 failed 事件）和本次
    派发 attempt（task_id/event_seq）关联，供复盘侧仅凭 events 解释状态变化。
    """
    if not repo_key:
        return
    try:
        from src.domains.runtime.engine.stall_observe import record_disposal_timeline
        _iid = f"#{issue_num}" if issue_num else ""
        _failed = _latest_failed_event_seq(repo_key, _iid)
        # PR 维度：payload 记 pr_number，幂等键插 pr-<n> 段（与归档标签口径一致），
        # 空 PR（issue 级工位）键形态保持不变。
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
    except Exception as e:  # noqa: BLE001 - 留痕增强不得改写处置结果
        log.warning(f"disposal: record workspace disposal failed repo={repo_key} "
                    f"issue={issue_num} action={action_type}: {e}")


def _preserve_sha(issue_dir: str, ref: str, token: str = "") -> str:
    """解析 preserved ref 指向的 commit sha（处置前 HEAD 口径，非 ref 名）。"""
    if not ref:
        return ""
    r = _run_git(["-C", issue_dir, "rev-parse", ref], token=token)
    return (r.stdout or "").strip() if r is not None and r.returncode == 0 else ""


def _self_heal_diverged_branch(issue_dir, issue_num, agent_type, expected, branch_name,
                               head, ahead, behind, token: str = "",
                               task_id: str = "", event_seq=None,
                               repo_key: str = "") -> bool:
    """Issue #4429：本流水线分支（feat/issue-*）真分叉时的自愈。

    只处理「工作区干净 + 属本流水线分支」：先 rebase origin/<baseline>（保留提交历史），
    冲突则把旧 tip 存 refs/grape-preserved/ 后 reset --hard 基线并重放自有提交
    （format-patch → am --3way）。重放仍失败 → 恢复原 tip（提交不丢）并返回 False，
    由调用方按 STRICT 语义显式失败。

    返回 True = 已对齐基线（behind=0），False = 未自愈（调用方按原闸门语义处理）。
    """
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
    """Issue #5286：刷新基线 ref（`origin/<expected>` 与本地 `<expected>`）。

    只刷新 ref，**不移动 HEAD、不做 ff/checkout**：inspector（qa/sre）工作区 HEAD 对齐
    交付 sha 时，过期本地基线会让 `git diff <base>...HEAD` 把已合入产物误计入本次 PR。
    fetch 失败（只读 gitdir/离线，#2245/#1891）仅告警并返回，沿用 mirror 已有 refs。

    Returns:
        (origin_sha, local_updated)：origin tip sha（取不到为空串）与本地 ref 是否更新。
    """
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
    """issue_dir 与 base 是否共用 refs 库。

    linked worktree（common dir 相同）可见 base 侧预刷新的 ``origin/<base>``；
    ``clone --shared`` 降级建树各自持有 ``origin/*`` refs，base fetch 不会刷新它。
    探测失败按不共享处理，让消费方回退锁内 fetch，避免用陈旧基线判定。
    """
    try:
        _base_common = git_common_dir(resolve_gitdir(base) or base)
        _dir_common = git_common_dir(resolve_gitdir(issue_dir))
        return bool(_base_common) and bool(_dir_common) and (
            os.path.realpath(_base_common) == os.path.realpath(_dir_common))
    except Exception as _e:
        log.debug(f"repogit: shared refs probe failed base={base} dir={issue_dir}: {_e}")
        return False


def _validate_issue_baseline(issue_dir, issue_num, agent_type, expected,
                             token: str = "", requested: str = "", repo_key: str = "",
                             strict_override=None, expected_branch: str = "",
                             pre_align_failed: str = "",
                             skip_for_author_pr: bool = False,
                             baseline_refreshed: bool = False,
                             task_id: str = "",
                             event_seq=None,
                             baseline_source: str = "") -> None:
    """#2514 闸门三：HEAD 与 origin/<expected> 的一致性显式校验（#4410 改「先自愈」）。

    `expected` 必须是 `_resolve_base_branch` 返回的 resolved 基线（已在远端核实）。
    - ahead=0, behind=0 → 直通；
    - ahead=0, behind>0 → fast-forward 并记 `workspace.baseline_fast_forward`；
- ahead>0 且 behind>0（真分叉）→ **先尝试自愈对齐**（#4410，preserve 旧 tip + rebase；
      #4429 补 rebase 冲突后的 reset + 重放自有提交兜底），
      成功记 `workspace.diverged_aligned` 并继续启动 agent；冲突/脏树/校验不达标才
      `workspace.gate_blocked` + 结构化失败（STRICT=0 降级 warn 继续复用）；
    - rev-list 失败（HEAD 不可达基线）→ 结构化失败（不对齐，无法判断分叉形态）。
    inspector（qa）工作区 HEAD 会被对齐到交付 sha，不走基线闸门。
    Issue #6038：PR 触发的 author（coding）工作区同样对齐到被审 PR head sha，
    也不走基线闸门（其 HEAD 本就不等于基线 tip，再按基线 rebase 会抹掉 PR 提交）。
    """
    if skip_for_author_pr:
        log.info(f"workspace baseline gate skipped for author PR agent={agent_type} "
                 f"issue={issue_num} (head aligned to PR head sha)")
        return
    if not expected:
        return
    if not baseline_source:
        baseline_source = expected_baseline_source(expected, requested)
    if is_local_baseline_sentinel(expected):
        _validate_baseline_sentinel_workspace(
            issue_dir, issue_num, agent_type, expected,
            requested=requested, repo_key=repo_key)
        return
    if is_inspector_agent(agent_type):
        if baseline_refreshed:
            log.info(f"workspace baseline gate skipped for inspector agent={agent_type} "
                     f"issue={issue_num} baseline={expected} "
                     f"(baseline ref already refreshed after delivery checkout)")
            return
        _origin_sha, _local_updated = _refresh_baseline_ref(
            issue_dir, expected, token=token, repo_key=repo_key)
        log.info(f"workspace baseline gate skipped for inspector agent={agent_type} "
                 f"issue={issue_num} baseline={expected} "
                 f"origin_sha={(_origin_sha or '-')[:12]} "
                 f"local_updated={_local_updated} (head aligned to delivery)")
        return
    if not baseline_refreshed:
        _run_git_retry(["-C", issue_dir, "fetch", "origin", expected], token=token, timeout=120,
                       repo_key=repo_key)
    tip_info = _baseline_tip_info(issue_dir, expected, token)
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
        return
    try:
        counts = (r.stdout or "").split()
        ahead, behind = int(counts[0]), int(counts[1])
    except Exception:
        _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                               None, None, "count_parse_failed", strict_override, requested,
                               token=token, tip_info=tip_info,
                               baseline_source=baseline_source)
        return
    if ahead == 0 and behind == 0:
        return
    if ahead == 0 and behind > 0:
        ff = _run_git(["-C", issue_dir, "merge", "--ff-only", f"origin/{expected}"],
                      token=token)
        if ff is None or ff.returncode != 0:
            _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                                   ahead, behind, "ff_failed", strict_override, requested,
                                   token=token, tip_info=tip_info,
                                   baseline_source=baseline_source)
            return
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
        return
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
            return
        _align = align_diverged_worktree(issue_dir, issue_num, agent_type, expected,
                                         token=token, repo_key=repo_key, source="gate",
                                         expected_branch=expected_branch,
                                         task_id=task_id, event_seq=event_seq)
        if _align.get("ok"):
            try:
                from src.domains.runtime.engine.worktree_guard import save_baseline
                save_baseline(issue_dir, token=token)
            except Exception as _fg_e:  # noqa: BLE001 - 快照失败不阻断已对齐的工作区
                log.warning(f"repogit fidelity baseline refresh failed {repo_key}: {_fg_e}")
            log.warning(
                f"workspace.diverged_aligned issue={issue_num} agent={agent_type} "
                f"path={issue_dir} baseline={expected} "
                f"expected_baseline_tip={tip_info[0] or '-'} "
                f"preserved={_align.get('preserved') or '-'} "
                f"old_head={head} ahead_after={_align.get('ahead')} behind_after=0 "
                f"(self-healed before start)")
            return
        _reason = "diverged_unaligned" if _align.get("reason") in (
            "rebase_conflict", "dirty", "head_not_aligned", "preserve_failed",
            "no_branch") else "diverged"
        _baseline_fail_or_warn(issue_dir, issue_num, agent_type, expected, head,
                               ahead, behind, _reason, strict_override, requested,
                               token=token, tip_info=tip_info,
                               baseline_source=baseline_source)

_lock_guard = threading.Lock()

_repo_locks = {}

def _lock_for(repo_key: str) -> threading.Lock:
    with _lock_guard:
        if repo_key not in _repo_locks:
            _repo_locks[repo_key] = threading.Lock()
        return _repo_locks[repo_key]


def _repo_lock(base: str) -> threading.Lock:
    """仓库级互斥锁：统一以 bare mirror 物理路径为键。

    Issue #2514：建树/重建/终态清理/巡检必须互斥，键若一半用 repo_key 一半用目录
    路径就会各锁各的。这里一律用 `realpath(repo_base_dir)`，调用方（ensure/cleanup/
    patrol）取同一把锁。
    """
    return _lock_for(os.path.realpath(base))

class _RepoLockStateChanged(RuntimeError):
    """Raised when state changes while the repo lock was released."""


@contextlib.contextmanager
def _repo_lock_released(base: str):
    """Release the repo lock held by the caller around a slow operation."""
    lock = _repo_lock(base)
    lock.release()
    try:
        yield
    finally:
        lock.acquire()


def _repo_lock_released_retry(base: str, operation, revalidate):
    """Run a slow operation outside the repo lock and revalidate its result."""
    for _attempt in range(1, _REPO_LOCK_RELEASE_MAX_ATTEMPTS + 1):
        with _repo_lock_released(base):
            result = operation()
        if revalidate(result):
            return result
    raise _RepoLockStateChanged("repo lock state changed while released")


def _reset_pr_head_lock_released(base: str, issue_dir: str, branch: str,
                                 expected_head: str, token: str = "") -> bool:
    for _attempt in range(1, _REPO_LOCK_RELEASE_MAX_ATTEMPTS + 1):
        with _repo_lock_released(base):
            _run_git(["-C", issue_dir, "reset", "--hard", expected_head], token=token)
        if not _worktree_present(issue_dir, token=token):
            continue
        if worktree_head_sha(issue_dir, token=token) == expected_head:
            return True
    if not _worktree_present(issue_dir, token=token):
        raise _RepoLockStateChanged("repo lock state changed during PR head reset")
    return False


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
                               check_baseline: bool = True) -> bool:
    if not _worktree_present(issue_dir, token=token):
        return False
    if check_baseline and base and branch and base_branch:
        st = _branch_vs_baseline(base, branch, base_branch, token=token, fetch=False)
        if (st.get("exists") and st.get("ahead", -1) <= 0
                and st.get("behind", 0) > 0):
            return False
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
                task_id=task_id, event_seq=event_seq),
        partial(_baseline_validation_valid, issue_dir=issue_dir, base=base,
                branch=expected_branch, base_branch=base_branch, token=token,
                check_baseline=check_baseline))

def issue_num_from(issue_id: str) -> str:
    """"#5" / "5" → "5"；#0/空 → ''。"""
    s = (issue_id or "").strip().lstrip("#")
    return s if s and s != "0" else ""

def is_git_agent(agent_type: str) -> bool:
    """仅 coding/qa/sre 需要本地 git 工作树。"""
    return agent_type in _GIT_AGENTS

def repo_base_dir(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "codebase")

def _pr_dir_key(pr_number) -> str:
    """PR 维度目录键：`pr-<n>`；非数字/0/空返回空串（Issue #3375）。"""
    from src.kernel.pr_scope import pr_dir_key
    return pr_dir_key(pr_number)


def _issue_branch(issue_num, pr_number="", pr_head_ref="") -> str:
    """Issue/PR 维度开发分支名（唯一来源，建树/复用/对齐/推送提示共用）。

    PR 维度优先取 PR ``head.ref``，使本地分支与远端 PR head 同名，推送、分支守卫
    lease、PR 关联共用同一判重口径。取不到 ``head.ref`` 时回退 `feat/issue-<n>-pr-<p>`
    （Issue #3375 为同 Issue 多 PR 避免 checkout 冲突引入）；无 PR 时保持 `feat/issue-<n>`。
    同 Issue 多 PR 的并存隔离由 worktree 目录（issues/<n>/pr-<p>/）承担，不再依赖分支后缀。
    """
    _pr_key = _pr_dir_key(pr_number)
    if not _pr_key:
        return f"feat/issue-{issue_num}"
    _ref = (pr_head_ref or "").strip()
    if _ref:
        return _ref
    return f"feat/issue-{issue_num}-{_pr_key}"


def issue_dir_for(repo_key: str, agent_type: str, issue_num, pr_number="") -> str:
    """Issue 级 worktree 目录；带 pr_number 时增加 PR 子键（同 Issue 多 PR 隔离）。

    - 无 PR：{repo}/issues/{n}/{agent_type}
    - 有 PR：{repo}/issues/{n}/pr-{pr}/{agent_type}
    """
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
    """`owner/repo` / `github:owner/repo` → `provider:owner/repo`（provider 小写）。

    无法归一时返回 ""（调用方据此判「无证据」）。
    """
    from src.kernel.repo_key import parse_repo_key
    raw = (value or "").strip()
    if not raw:
        return ""
    provider, owner, repo = parse_repo_key(raw)
    if not owner or not repo:
        return ""
    return f"{(provider or 'gitcode').lower()}:{owner}/{repo}"


def workspace_path_identity(path: str) -> str:
    """按工作区布局反推目录归属仓：`{WORKSPACE_DIR}/{provider}/{owner}/{repo}[/...]`。

    不在本机工作区内 / 段数不足 → ""。
    """
    try:
        ws = os.path.realpath(os.path.abspath(str(config.WORKSPACE_DIR or "")))
        real = os.path.realpath(os.path.abspath(path or ""))
        if not ws or not real or real == ws or not real.startswith(ws + os.sep):
            return ""
        rel = os.path.relpath(real, ws).split(os.sep)
        if len(rel) < 3 or not all(rel[:3]):
            return ""
        return normalize_repo_identity(f"{rel[0]}:{rel[1]}/{rel[2]}")
    except Exception as e:  # noqa: BLE001 - 取证失败按「无证据」处理，不阻断调用方
        log.warning(f"repogit: workspace_path_identity failed {path}: {e}")
        return ""


def identity_from_clone_url(url: str) -> str:
    """clone URL → `owner/repo`（不带 provider；provider 由调用方按需比对）。

    支持 `https://host/owner/repo(.git)`、`ssh://git@host:port/owner/repo.git`、
    `git@host:owner/repo.git`（scp 形态）。无法解析 → ""。

    本地路径形态 remote（`file://`、POSIX 绝对/相对路径、Windows 盘符/UNC）→ ""：
    路径段是文件系统组件而非 host/owner/repo，按旧逻辑会切出垃圾 `owner/repo`
    直接喂给 #3752 fail-closed 归属守卫（repo_binding_status），误判即整任务
    failed（QA M2，2026-11-26）。返回 "" 走守卫既定的「无证据 → 仅告警不阻断」
    降级路径，不制造假阻断。
    """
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
    """读 path（或其最近含 `.git` 的祖先目录）的 origin URL，反推 `owner/repo`。"""
    cur = os.path.realpath(os.path.abspath(path or ""))
    for _ in range(_ANCESTOR_SCAN_MAX_DEPTH):
        if not cur or cur == os.path.dirname(cur):
            break
        if not os.path.exists(os.path.join(cur, ".git")):
            cur = os.path.dirname(cur)
            continue
        try:
            r = _run_git(["-C", cur, "config", "--get", "remote.origin.url"], timeout=_ORIGIN_PROBE_TIMEOUT)
        except Exception as e:  # noqa: BLE001 - 取证失败按无证据处理
            log.warning(f"repogit: origin url probe failed {cur}: {e}")
            return ""
        if r is None or r.returncode != 0:
            return ""
        return identity_from_clone_url((r.stdout or "").strip())
    return ""


def repo_binding_status(repo_key: str, workdir: str) -> dict:
    """Issue #3752：会话 CWD 是否绑定在任务目标仓上。

    Returns:
        {ok, expected, actual, workdir, reason, source}
        - expected: `provider:owner/repo`（任务目标仓归一值）
        - actual: 取证到的归属（`provider:owner/repo`，provider 取不到时退化为 `owner/repo`）
        - source: path（目标根 / 工作区布局）| origin（origin URL）| none
        - reason: "" | cwd_missing | cwd_outside_target_repo
    """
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
    except Exception as e:  # noqa: BLE001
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
    """Issue #3752：CWD ↔ 目标仓不一致时的可诊断阻断文案。"""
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
    """Issue #5221：统一的「场景绑定 origin」取证口径（注入侧 / 工位侧同源）。

    优先取证工作区实际 origin URL 反推的 owner/repo；取证不到（无 workdir /
    origin 不可定位）时回退任务目标仓 `from_repo_key(repo_key)`。两处降级一致，
    避免注入侧与工位侧得出相反结论。全程取证失败返回空串（调用方按 report-only
    处理，不制造假 mismatch）。
    """
    origin = ""
    if workdir:
        try:
            origin = git_origin_identity(workdir)
        except Exception as e:  # noqa: BLE001
            log.debug(f"repogit: scene binding origin probe failed {workdir}: {e}")
            origin = ""
    if not origin:
        try:
            from src.kernel.repo_key import from_repo_key
            origin = from_repo_key(repo_key or "")
        except Exception as e:  # noqa: BLE001
            log.debug(f"repogit: scene binding origin fallback failed {repo_key}: {e}")
            origin = ""
    return origin


def scene_repo_binding_status(repo_key: str, workdir: str, issue_id: str = "") -> dict:
    """Issue #5221：工位准备阶段校验「场景绑定仓库 vs origin」一致性。

    场景 custom_fields 的 bind_repo 声明的仓库可能与被审仓 origin 不同（如 qa 工位
    origin 指向被审仓，注入变量却绑定判据仓）。返回结构化状态，调用方可编程消费：
        {ok, origin, bound: [{name, repo}], mismatches: [{name, repo}]}
    - origin：工作区实际 origin 反推的 owner/repo（取证失败为空串）
    - bound：场景中声明了 bind_repo 的字段
    - mismatches：bind_repo 与 origin 不一致的字段（大小写不敏感）
    不阻断任务（report-only）：仅输出显式信号，交由技能侧降级处理。
    """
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
    except Exception as e:  # noqa: BLE001 - 读取失败按「无绑定」处理，不制造假阻断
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
    """Issue #3752：开工前 CWD ↔ 目标仓一致性守卫。

    仅对 git agent（coding/qa/sre）生效；一致 / 非 git agent → None。
    不一致（含 cwd 不存在）返回 `{_error, _started: False}`（fail-closed，延续 #3482 C 语义），
    并按建树失败现场口径留档，供 `worktree_block_result` 归因。

    Args:
        record: 是否把本次不一致记为建树失败现场（单元测试可关）。
    """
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
        except Exception as e:  # noqa: BLE001 - 留档失败不得阻断阻断本身
            log.warning(f"repogit: record repo mismatch failure failed {repo_key}: {e}")
    return {"_error": msg, "_started": False}


def resolve_task_cwd(repo_key: str, agent_type: str = "", issue_id: str = "",
                     raw_cwd: str = "", remap=None) -> tuple:
    """Issue #3752：任务会话 cwd 派生（**禁止**回退到 worker 自身进程 cwd）。

    优先级：任务行 cwd → 目标仓 Issue 工作区 → 目标仓根 → 进程 cwd。

    Returns:
        (cwd, source)；source ∈ task | issue_worktree | repo_root | process
    """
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
        except Exception as e:  # noqa: BLE001 - 派生失败退回进程 cwd，由归属守卫兜底
            log.warning(f"repogit: resolve_task_cwd derive failed {repo_key}: {e}")
    return _apply(os.getcwd()), "process"


def ensure_feature_branch(wt_dir: str, target_branch: str, base_branch: str,
                          logger=None) -> bool:
    """分支护栏：确保 worktree 在 target_branch 上，禁止直推基线分支（Issue #15）。

    先检查当前分支；若不在 target_branch 上，先尝试 `git checkout target_branch`
    （分支已存在场景），失败再 `git checkout -b target_branch origin/{base_branch}`
    （新建分支）。记 warning 但不阻断后续流程（避免误杀）。

    Args:
        wt_dir: worktree 目录路径
        target_branch: 目标分支名（如 feat/issue-{N}）
        base_branch: 基线分支名（如 main），用于新建分支时追踪
        logger: 可选 logger（默认用 src.kernel.config.log）

    Returns:
        True 表示已在目标分支上（或成功切换），False 表示切换失败。
    """
    _log = logger or log
    try:
        _r_br = subprocess.run(
            ["git", "-C", wt_dir, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=10)
        _current = (_r_br.stdout or "").strip()
        if _current and _current == target_branch:
            return True
        if _current:
            _log.warning(f"branch guard: on '{_current}', switching to {target_branch}")
        _r_co = subprocess.run(
            ["git", "-C", wt_dir, "checkout", target_branch],
            capture_output=True, text=True, timeout=30)
        if _r_co.returncode == 0:
            return True
        _r_co2 = subprocess.run(
            ["git", "-C", wt_dir, "checkout", "-b", target_branch, f"origin/{base_branch}"],
            capture_output=True, text=True, timeout=30)
        if _r_co2.returncode != 0:
            _r_co3 = subprocess.run(
                ["git", "-C", wt_dir, "checkout", "-b", target_branch],
                capture_output=True, text=True, timeout=30)
            if _r_co3.returncode != 0:
                _log.warning(f"branch guard checkout failed {target_branch}: {(_r_co3.stderr or '')[:200]}")
                return False
        return True
    except Exception as _e:
        _log.warning(f"branch guard check failed {target_branch}: {_e}")
        return False

def clone_url_for(repo_key: str) -> str:
    """按仓库平台卡解析 host 构造 clone URL（D4/G1 修复）。

    实现已收口到 `vcs.clone_endpoint.clone_url`（单一派生点，四处 clone 入口共用）：
    沙箱 executor / sandbox_context / takeover 原先各自硬编码 `https://gitcode.com/...`，
    gitee/github/gitlab 仓在那些链路上会被当成 gitcode 仓去 clone。本函数保留原名与
    异常语义（`PlatformCardMissingError`，带 code=platform_not_registered），因为
    agent 侧按该类型显式阻断任务——异常类型一变，又会落回"一条 WARNING 就放行"的旧链。

    未知 provider（带前缀但无平台卡）fail-fast——替代旧版静默回退 gitcode.com 的错误
    地址（S7 验收）。无前缀 repo_key 由 parse_repo_key 默认 gitcode，行为不变。
    """
    from src.domains.runtime.vcs.clone_endpoint import CloneEndpointError, clone_url
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError

    try:
        return clone_url(repo_key)
    except CloneEndpointError as e:
        raise PlatformCardMissingError(e.provider, detail=str(e),
                                       code=getattr(e, "code", "") or None) from e

def _basic_auth(token: str, scheme: str = "x_access_token", provider: str = "",
                repo_key: str = "", username: str = "") -> str:
    """Basic 凭据（用户名按平台卡 clone_auth 派生，Issue #3632 后继）。

    改前用户名查本模块常量表且 `basic_password` → 空串。真机实测（gitee 私有仓）：
    `x-access-token:<token>` 与 `:<token>` 均返回 `The token username invalid`，
    只有"令牌所属账号名:<token>"能过——所以用户名必须按卡派生，且派生要有 repo_key
    （`basic_password` 的兜底是仓库 owner，缺 repo_key 会退化成空用户名而必然被拒）。

    Args:
        username: 已派生好的用户名（调用方一次算好、多处复用，避免每处再解析）；
        repo_key: 未给 username 时的派生输入（basic_password 由令牌派生，Issue #6100）。
    """
    user = username or _AUTH_USER_BY_SCHEME.get(scheme, "x-access-token")
    if provider and not username:
        from src.domains.runtime.vcs.clone_endpoint import clone_username

        user = clone_username(provider, repo_key, token)
    return base64.b64encode(f"{user}:{token}".encode()).decode()

def _transport_config_for(repo_key: str) -> "tuple[str, str]":
    """repo_key → (clone_auth scheme, ca_bundle)。无卡/未知 provider → 现状默认。

    Issue #3580/R4/R9：自建实例的 TLS CA 由平台卡 `ca_bundle` 提供，只在 git
    传输层注入，改卡即生效，不依赖环境变量。
    """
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


def _run_git(args: list, token: str = "", timeout: int = 900, scheme: str = "",
             provider: str = "", username: str = "", repo_key: str = "",
             ca_bundle: str = "", binary: bool = False):
    """执行 git；凭据/TLS 经环境（GIT_CONFIG_COUNT）注入，不进 argv、不进日志。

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
    cmd = ["git"] + list(args)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    _pairs: list[tuple[str, str]] = []
    if token:
        try:
            _auth_header = _basic_auth(token, scheme, provider, repo_key=repo_key, username=username)
        except _CloneEndpointError as e:
            log.error(f"repogit git cred derive failed, git call skipped "
                      f"repo_key={repo_key} provider={provider} "
                      f"code={getattr(e, 'code', '') or '-'}: {e}")
            return None
        _pairs.append(("http.extraHeader",
                       f"Authorization: Basic {_auth_header}"))
    if ca_bundle:
        _pairs.append(("http.sslCAInfo", str(ca_bundle)))
    # 传输安全：禁止 HTTP 重定向携带鉴权头到其他主机（默认 true 会跨主机转发）
    _pairs.append(("http.followRedirects", "false"))
    _offset = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    for _i, (_k, _v) in enumerate(_pairs, _offset):
        env[f"GIT_CONFIG_KEY_{_i}"] = _k
        env[f"GIT_CONFIG_VALUE_{_i}"] = _v
    env["GIT_CONFIG_COUNT"] = str(_offset + len(_pairs))
    try:
        return subprocess.run(cmd, env=env, capture_output=True, text=not binary,
                              timeout=timeout)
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
    """基线 clone/fetch 的超时配置与总预算（Issue #6506）。

    ``configured`` = env `GRAPE_GIT_CLONE_TIMEOUT` / 默认 600s；``budget`` = 任务
    **生效** no_progress 阈值 - 看门狗余量（即超时重试可用的总预算 T_total）；
    ``effective`` = min(configured, budget)，作为单次尝试窗口上限。``clamped``
    表示配置值被看门狗下调，失败提示需显式说明。配置读取失败时 budget 回落到
    configured，只允许首次尝试，保证仍先于看门狗失败。
    """
    configured = resolve_clone_timeout()
    budget = float(configured)
    try:
        from src.domains.runtime.engine import task_timeout as _tt
        threshold, _src = _tt.no_progress_timeout_sec(
            task or {}, _tt.load_timeout_config())
        budget = max(1.0, float(threshold) - resolve_watchdog_margin())
    except Exception as e:  # noqa: BLE001 - 配置读取失败回落独立默认值
        log.warning(f"repogit clone timeout resolve from watchdog failed: {e}")
    effective = min(configured, budget)
    return {"configured": float(configured), "effective": float(effective),
            "budget": float(budget), "clamped": effective < configured}


def _git_delivery_align_timeout(task=None) -> int:
    """交付对象 fetch/reset/checkout 的窗口（秒）。

    与引擎建树同一收敛：clone/fetch 上限按「任务生效阈值 − 余量」夹短，避免交付
    步骤比建树多跑一截、被看门狗先杀。解析失败时回落独立默认值。
    """
    try:
        return max(1, int(git_clone_timeout_info(task)["effective"]))
    except Exception as e:  # noqa: BLE001 - 解析失败回落
        log.warning(f"repogit delivery align timeout fallback: {e}")
        return max(1, int(resolve_clone_timeout()))


def git_clone_timeout(task: dict | None = None) -> float:
    """基线 clone/fetch 的生效超时（秒）。

    优先级：env `GRAPE_GIT_CLONE_TIMEOUT` > 默认 600s；再按任务的**生效**
    no_progress 阈值（per-env/per-skill/per-repo/全局）收敛，保证前置步骤
    总短于看门狗，避免「clone 卡住 → 看门狗重派 → 再卡」的连环。
    """
    return git_clone_timeout_info(task)["effective"]


def git_large_repo_threshold() -> int:
    """大仓慢判定阈值（字节）。env `GRAPE_GIT_LARGE_REPO_BYTES` 优先，默认 256 MiB。"""
    raw = (os.environ.get(GRAPE_GIT_LARGE_REPO_BYTES_ENV) or "").strip()
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_GIT_LARGE_REPO_BYTES
    return v if v > 0 else DEFAULT_GIT_LARGE_REPO_BYTES


def _dir_size_bytes(path: str) -> "int | None":
    """目录体积（best-effort）。路径不存在返回 0；遍历失败返回 None（不判大仓）。"""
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
    """基线仓库规模（Issue #6224）。失败只降级为 None，不阻断基线准备。"""
    try:
        return {"repo_bytes": _dir_size_bytes(base)}
    except Exception as e:  # noqa: BLE001 - 规模仅用于诊断
        log.debug(f"repogit repo_base scale failed base={base}: {e}")
        return {"repo_bytes": None}


_FETCH_PROGRESS_RE = re.compile(
    r"Receiving objects:\s+\d+%\s+\([^)]*\)\s*,\s*([\d.]+)\s*(bytes|KiB|MiB|GiB)",
    re.IGNORECASE)
_PROGRESS_UNIT_BYTES = {"bytes": 1, "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3}


def _parse_fetch_progress_bytes(text: str) -> "int | None":
    """从 fetch 进度文本解析已接收字节数（取最大值）。无进度行返回 None。"""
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
    """基线 fetch/clone 超时 → 「大仓慢 / 网络慢 / 未知」归因与可操作提示。

    Issue #6224：错误码仍保持 `GIT_FETCH_TIMEOUT`，在事件日志上补
    ``timeout_attribution`` / ``hint`` / ``fetch_bytes``，供用户直接处置：
    - 拉取量（落盘体积或进度行已接收字节）≥ 阈值 → ``large_repo``（大仓慢）；
    - 低于阈值（含 0 字节）→ ``network``（网络/连通性慢）；
    - 体积无法探测 → ``unknown``，提示结合 stderr 排查。

    Issue #6506：超时可能长期掩盖凭据/代理问题，hint 固定追加排查路径；
    配置值被看门狗下调时显式说明 ``timeout_configured`` → ``timeout_effective``。
    """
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
    """git 结果是否为本进程超时（合成 rc=124 / 专属 stderr）。"""
    if result is None:
        return False
    try:
        if int(getattr(result, "returncode", -1)) == _GIT_TIMEOUT_RETURN_CODE:
            return True
    except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
        pass
    err = ((getattr(result, "stderr", "") or "") + "\n"
           + (getattr(result, "stdout", "") or "")).lower()
    return "git subprocess timed out after" in err


def classify_repo_base_error(result) -> str:
    """基线阶段失败 → 稳定错误码（Issue #5006 / #6100）。

    归因优先级：
    1. 本进程超时 → `GIT_FETCH_TIMEOUT`；
    2. stderr/stdout 命中磁盘/容量 errno（ENOSPC / EDQUOT / EIO）→ `GIT_DISK_FULL`；
    3. stderr/stdout 命中用户名与令牌不匹配 → `CREDENTIAL_USERNAME_MISMATCH`；
    4. 401 → `CREDENTIAL_TOKEN_REJECTED_UPSTREAM`；
    5. 403（非用户名字段）→ `CREDENTIAL_PERMISSION_DENIED`；
    6. 其余 → `GIT_FETCH_NETWORK`（传输层/进程异常）。

    磁盘判据放在超时之后、凭据之前：磁盘 stderr 无 401/403 语义，提前判定不会被
    误抢，且必须先于网络兜底，否则 `No space left on device` 会继续冒充网络类。
    认证失败不再被归成网络类，也不会与 `WORKSPACE_WORKTREE_CONFLICT` 混报。
    """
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
    """git 结果是否命中网络类错误（可重试）；4xx/无错误返回 False。"""
    if result is None:
        return True
    err = ((result.stderr or "") + "\n" + (result.stdout or ""))
    if _AUTH_STATUS_RE.search(err):
        return False
    return bool(_NETWORK_ERR_RE.search(err))


def _is_git_retryable_result(result, retry_non_network: bool = False) -> bool:
    """git 结果是否值得重试（Issue #6096：可选把非网络类失败纳入有界重试）。

    默认仅网络类（保持既有调用方语义）；``retry_non_network=True`` 时，对象/伪 ref
    不可达、鉴权 4xx、服务端瞬时错误等非网络失败也重试（仍由 ``retries`` 有界）。
    只读文件系统（EROFS/EACCES/EPERM）重试无意义，直接放行最后一次结果。
    """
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
    """执行 git；网络类错误有限次退避重试（默认 3 次：1s/2s/4s）。

    - 成功（returncode==0）立即返回；
    - 默认仅网络类错误重试；4xx（401/403/404）与非网络类立即返回；
    - ``retry_non_network=True``（Issue #6096）：非网络类失败（伪 ref/对象不可达/
      鉴权 4xx 等）也纳入**有界**退避重试，只读文件系统除外；用于交付 head 多 ref
      形态 fetch，避免一次性远端抖动/mirror 落后直接判死；
    - `abort_on_timeout=True` 时，子进程超时不再重试（Issue #5006：避免把
      单次超时放大成 3× 单次窗口，抢在看门狗之前失败）；
    - ``retry_on_timeout=True``（Issue #6506）：超时也纳入重试，但受
      ``timeout_budget``（总预算，秒）约束——每次尝试窗口逐次乘 ``timeout_factor``
      上调，且不超过剩余预算；预算不足 ``GIT_CLONE_MIN_ATTEMPT_BUDGET`` 即返回，
      保证整段耗时先于看门狗失败。凭据/非网络类失败仍立即返回。
    - 全部重试失败返回最后一次结果（调用方按原有 None/非 0 逻辑降级）。
    Issue #3580：repo_key 透传，保证每次重试都用同一实例的 CA/鉴权方式。
    """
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
    """把 repo_base 起止/失败写入事件 agent_logs（Issue #5006 可见性）。

    写失败只降级为 debug，不阻断基线准备——可见性不得反过来成为新的失败点。
    """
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
    except Exception as e:  # noqa: BLE001
        log.debug(f"repogit repo_base event log failed seq={event_seq}: {e}")


def _cleanup_repo_base_dir(base: str, repo_key: str, reason: str = "") -> bool:
    """删除损坏/半成品的 repo_base 目录（只允许在 workspace 仓根之下）。"""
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
    except Exception as e:  # noqa: BLE001
        log.warning(f"repogit repo_base cleanup failed repo={repo_key} base={base}: {e}")
        return False


def repo_base_integrity(repo_key: str) -> dict:
    """只读检查本地 bare 基线是否完整可用（Issue #5006）。

    返回 ``{repo_key, base, exists, healthy, reason}``：
      - ``healthy=None`` 表示基线不存在（无缓存可清理）；
      - ``healthy=False`` 表示存在但不可用（非目录 / 非 git / 非 bare / 无 remote），
        调用方可安全清理重建；
      - 只做廉价结构检查，不 fetch、不扫对象库全量。
    """
    out = {"repo_key": repo_key, "base": "", "exists": False,
           "healthy": None, "reason": ""}
    try:
        base = repo_base_dir(repo_key)
    except Exception as e:  # noqa: BLE001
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
    except Exception as e:  # noqa: BLE001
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
    """`git version 2.34.1` → ``(2, 34, 1)``；无法解析返回 ``(0, 0, 0)``。"""
    match = _GIT_VERSION_RE.search(str(text or ""))
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def git_version_tuple() -> tuple:
    """本机 git 版本（失败返回 ``(0, 0, 0)``，调用方按不支持处理）。"""
    r = _run_git(["--version"], timeout=30)
    if r is None or r.returncode != 0:
        return (0, 0, 0)
    return parse_git_version(r.stdout or "")


def object_format_supported(fmt: str = OBJECT_FORMAT_SHA256,
                            version: tuple | None = None) -> bool:
    """目标 object format 是否被本机 git 支持。

    SHA-1 恒支持；SHA-256 需 git>=2.29（``--object-format`` 起始版本）。
    ``version`` 可显式传入便于测试/复用一次探测结果。
    """
    normalized = str(fmt or "").strip().lower()
    if normalized in ("", OBJECT_FORMAT_SHA1):
        return True
    if normalized != OBJECT_FORMAT_SHA256:
        return False
    ver = version if version is not None else git_version_tuple()
    return tuple(ver) >= MIN_SHA256_GIT_VERSION


def oid_object_format(oid: str) -> str:
    """按 oid 长度判定 object format（40→sha1，64→sha256，其它→空串）。"""
    return _OID_LEN_TO_OBJECT_FORMAT.get(len(str(oid or "").strip()), "")


def object_format_from_mismatch_stderr(stderr: str) -> str:
    """从 fetch 的 ``mismatched algorithms`` 报错推断远端格式（兜底信号）。"""
    match = _MISMATCH_SERVER_FORMAT_RE.search(str(stderr or ""))
    return match.group(1).lower() if match else ""


def repo_object_format(base: str) -> str:
    """读取本地 bare 仓的 object format（``sha1``/``sha256``，失败返回空串）。"""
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
    """best-effort 检出远端 object format。

    通过 ``git ls-remote --heads`` 的 ref oid 长度判定（SHA-1=40，SHA-256=64）。
    空仓/网络/鉴权失败返回空串（未知，调用方回落 SHA-1 并由 fetch 报错兜底）。
    """
    try:
        target = url or clone_url_for(repo_key)
    except Exception as e:  # noqa: BLE001 - URL 派生出错 → 未知格式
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
    """重排前对 repo_base 做完整性检查，**仅在损坏时**清理重建用目录（Issue #5006）。

    - 有效缓存（healthy=True）原样保留，避免误删；
    - 不存在时返回 absent，不预建（由下一轮 ensure_repo_base 建）；
    - 清理在仓级锁内完成，防止与并发建树互相踩。
    """
    info = repo_base_integrity(repo_key)
    if not info.get("exists"):
        return {"action": "absent", "info": info}
    if info.get("healthy"):
        return {"action": "kept", "info": info}
    with _repo_lock(info.get("base") or repo_base_dir(repo_key)):
        # 锁内复核：并发任务可能已重建出有效基线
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
    """确保本机 bare 基线存在并刷新（每机懒建立）。

    用 `git init --bare` + refspec 拉取到 `refs/remotes/origin/*`，而非 `--mirror`：
    mirror 会把 per-Issue 本地分支 refs/heads/feat/issue-* 误当远程跟踪引用，被 `fetch --prune` 误删。

    Issue #3923：``issue_num``/``agent_type`` 下传后，init/remote add/fetch/异常各失败
    路径直接把现场写到 (repo, issue, agent) 三元组键——并发任务各自持有自己的 git
    原文，互不覆盖；不传时回落仓级键（历史行为）。

    Issue #5056：``work_branch`` 下传后，裸仓 HEAD 用的基线与 ``ensure_issue_worktree``
    的 ``_resolve_base_branch`` 共用同一解析入口（resolved/requested/reason），
    禁止此处再自行传未校验的 ``main``。

    ``_resolution_out``：建树入口传入 list 时回填本次解析结果（resolved/requested/
    reason），调用方（``ensure_issue_worktree``）直接复用，避免同一次建树对
    ``_resolve_base_branch`` 重复解析两次（重复落盘/告警，Issue #5056 复审）。

    Issue #5006：clone/fetch 使用独立短超时（默认 600s，env `GRAPE_GIT_CLONE_TIMEOUT`
    可覆盖，并按任务生效的 no_progress 阈值收敛）；超时/网络失败分别落
    `GIT_FETCH_TIMEOUT` / `GIT_FETCH_NETWORK`，不再写 `WORKSPACE_WORKTREE_CONFLICT`；
    起止与失败写入事件 agent_logs（repo_key/耗时/git 退出码）。

    Issue #5440：建裸库前先检出远端 object format（SHA-1/SHA-256），按实际格式
    ``git init --bare --object-format=<fmt>``；已有 base 与远端格式不一致时复用
    corrupt 清理路径幂等重建，fetch ``mismatched algorithms`` 作为兜底信号。
    """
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
    except Exception as e:  # noqa: BLE001 - 任何派生失败都必须 fail-closed（不回退猜值）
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
                except Exception as _e:  # noqa: BLE001 - 结算异常不得掩盖在飞异常
                    log.warning(f"repo_base fail settle raised: {_e}")

    def _init_bare_and_remote(fmt: str) -> bool:
        """按 object format 建 bare 仓并挂 origin；失败已落现场，返回 False。"""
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
        """格式不匹配：复用 corrupt 自愈路径幂等清理 bare 镜像（可重建缓存）。"""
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
            # 锁外 fetch：同一 base 的并发 fetch 允许（git 自身按 ref 加锁）
            r = _fetch_origin()
            with _repo_lock_with_flush():
                # 复核：锁外 fetch 期间 base 可能被并发清理/重建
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
                        # 清理重建后锁外重试 fetch（不在锁内做网络）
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
                # 耗时在锁内定格；规模统计是整目录磁盘遍历，放到锁外，避免持锁扫描。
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
    """批量初始化多个关联仓库的 bare mirror（Issue #242）。

    R20.26.1/R20.26.2: 每个关联仓库用各自的 Repo.bot_token 独立获取 token，
    不复用主仓库 token。跨平台关联仓库（主 gitcode + 关联 github）自动分流。

    Issue #466 断点二: token 解析改为 env（GRAPE_LINKED_REPO_TOKENS，服务端派发时
    随 env 分发）优先，本地 Repo.bot_token 回退——worker 端本地 sqlite 无
    managed_repos 数据，纯本地解析必然为空导致全部 skip。

    Args:
        linked_repos: [{repo_key, branch}] 列表
        token: 主仓库 token（向后兼容，关联仓库独立获取时忽略此参数）
        env: 任务 env（含 GRAPE_LINKED_REPO_TOKENS）；缺省读 os.environ
    Returns:
        {repo_key: base_dir_or_None} 映射
    """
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
    """从 env 的 GRAPE_LINKED_REPO_TOKENS（JSON {repo_key: token}）解析关联仓 token。

    Issue #466: 服务端派发任务时把各关联仓 bot token 随 env_extra 下发（与
    GRAPE_SESSION_TOKEN 同链路），worker 端本地无库也能完成 worktree 初始化。
    env 缺省读 os.environ；JSON 缺失/损坏/键不存在均返回空串（由调用方回退）。
    """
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
    """关联仓 token 解析：服务端 env 分发优先 → 本地 Repo.bot_token 回退。

    Issue #466 断点二：worker 本地 sqlite 的 managed_repos 为空表（无 MySQL），
    纯本地解析跨平台/同平台关联仓都拿不到 token；服务端托管的有效 token 随
    env 分发后以此为准。env 缺省（本地/直连模式）仍走本地解析。
    """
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
    """解析 Issue #4996 显式标记的实现仓库集合。"""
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
    """Issue #4996：开工前探测实现仓库并返回 fail-closed 阻断结果。

    返回 ``(block, worktrees)``：任一实现仓库不可写时 block 为
    ``{"_error", "_started": False, "target_repo_key"}``；全部可写时为 ``(None, [...])``。
    实现仓库由派发 env 中 ``target=true`` 显式标记；普通 linked repo 不参与强前置。
    """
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
    """序列化 GRAPE_LINKED_WORKTREES：目标实现仓 + 去重后的普通关联仓。

    ``target_worktrees`` 由前置预检产出，目标仓 worktree 供 prompt 的「目标实现仓」
    段引用，必须出现在 env 中；``worktrees`` 排除已在预检目录中的项，目标仓不重复。
    两个入口（worker / direct）共用本函数。
    """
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
    """为关联仓库列表创建 Issue 级 worktree（Issue #242）。

    遍历 linked_repos，为每个 repo_key 调用 ensure_issue_worktree。
    每个仓库使用各自的 branch 配置（linked_repos 中的 branch 字段）。

    R20.26.1: 每个关联仓库独立获取 token。
    Issue #466 断点二: token 解析 env（GRAPE_LINKED_REPO_TOKENS）优先，
    本地 Repo.bot_token 回退（env 由调用方传任务 env，缺省读 os.environ）。
    Issue #2514: 关联仓基线分叉按仓隔离降级——单仓 WorkspaceBaselineError 记
    `workspace.baseline_blocked_linked` 并跳过该仓，不连坐其它关联仓与主仓任务。

    Returns:
        [{repo_key, branch, worktree_dir}] 成功创建的 worktree 列表
    """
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
    """读场景高级选项的 work_branch。

    scene_id 显式给出时直接读该场景（PR 订阅任务的 override 订阅场景等），否则按
    issue_id 解析 Issue 绑定场景；空则回退 managed_repos.dev_scene →
    devops_pipeline_scene.advanced_options。这样流水线跑到一半时仓库场景切换不影响已在跑的 Issue。
    公共读取逻辑见 session_store.get_scene_work_branch（统一三处查询口径 + 哨兵过滤）。
    """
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
    """本地 mirror 是否超过刷新 TTL（未知按 stale 处理，避免长期信任陈旧 refs）。"""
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
    """`fetch --prune` 刷新本地 bare mirror（含平台外新建/删除的分支）。

    timeout 默认短超时（20-30s）：本函数会被 A2A 交办链路调用，长超时 + 多次重试会
    长时间占用线程（#3758 R2），不再沿用 git 写操作默认的 900s。
    """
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
    """读分支列表缓存；失败结果短 TTL，避免交办链路反复穿透外部 API。"""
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
    """取出并清除「下次必须走远端」标记（建分支后 mirror 可能尚未刷新）。"""
    with _branch_list_lock:
        if repo_key not in _branch_list_force_remote:
            return False
        _branch_list_force_remote.discard(repo_key)
        return True


def invalidate_branch_list_cache(repo_key: str = "", force_remote: bool = True) -> None:
    """失效分支列表缓存（建分支等写操作后调用；空 repo_key = 全清）。"""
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
    """本地 bare mirror 的 remote-tracking 分支列表（不依赖外部 API；不存在返回 None）。"""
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
    """分支查询 token：统一 TokenResolver → 本地 Repo.bot_token 兜底。"""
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
    """经 VCS 公开分支列表 API 拉取分支记录。

    返回 (records: list[dict]|None, truncated: bool)。None 表示请求失败/无 token。
    只消费 ``VcsApiClient.list_branches`` 公开方法，私有路径/分页实现漂移由 API
    客户端自身兜底，不在此复制（#3758 R1）；异常收窄为预期运行期失败。
    """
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
    """经 VCS 方言正确的公开默认分支方法读取；失败返回空串。"""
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
    """经 VCS 分支列表 API 拉取真实分支集合 + 默认分支；失败返回 (None, "")。

    分页上限 50 页（5000 分支）。超过上限仍满页时视为不可核实，避免把
    「列表被截断」误判为「分支确实不存在」。
    """
    records, truncated = fetch_repo_branch_records(repo_key, token=token)
    if records is None:
        return None, ""
    if truncated:
        log.warning(f"work_branch: branch list truncated at {_MAX_BRANCH_PAGES} pages "
                    f"for repo={repo_key}; treat as unverifiable")
        return None, ""
    branches = {r["name"] for r in records if r.get("name")}
    default = _fetch_remote_default_branch(repo_key, token=token)
    return (branches or None), default


def list_repo_branches(repo_key: str, token: str = "", refresh: bool = False,
                       remote_only: bool = False):
    """返回 (branches: set|None, default_branch)。

    - 先读本地 bare mirror（无网络开销）；mirror 超 TTL 时先 `fetch --prune`
      刷新，确保平台外新建/删除的分支可见，避免陈旧 refs 双向误判。
    - 无镜像或 remote_only=True 时穿透 VCS 分支列表 API。
    - 结果按 repo 缓存（成功 90s / 失败 30s）。branches=None 表示无法核实。
    """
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
    """选仓库默认分支：优先 API/mirror 报告的默认分支，其次 main/master。

    取不到可信默认分支时返回空串——**不回退到 `sorted(branches)[0]` 任意分支**
    （#3758 R3：gitlab 方言默认分支读取曾为空，任意分支会被当作权威基线）。
    """
    if default_branch and (not branches or default_branch in branches):
        return default_branch
    for cand in ("main", "master"):
        if branches and cand in branches:
            return cand
    return ""


def _classify_work_branch(repo_key: str, branch: str, token: str = "",
                          authoritative: bool = False):
    """统一分支判定：返回 (exists: bool|None, default_branch, branches)。

    - authoritative=True（保存校验）：直接以 VCS 远端分支列表为准。
    - authoritative=False（注入/交办）：mirror 未命中目标分支时强制远端复核，
      避免平台外新建分支（如 weekly 发布流水线）被误判失效。
    exists=None 表示分支列表不可核实（无 token/网络失败/分页截断）。
    """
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
    """交办/注入前校验 work_branch 是否存在，失效则回退仓库默认分支并留痕。

    Returns (effective_branch, fallback_note)。fallback_note 为空表示未回退。
    - 仅用「分支列表显式比对」，不依赖 GitCode ref/tree 查询（ref 不存在会静默回退）。
    - 无法拉取分支列表（无 token/网络失败/分页截断）时保持原配置，不误判回退。
    """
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
    """分支是否满足交付约定 ``feat/issue-<n>`` + 边界（Issue #6211）。

    任务书约定交付分支可为 ``feat/issue-<n>-<slug>``。仅比较 ``feat/issue-<n>``
    前缀，边界取「完全相等」或「紧跟 ``-``」，避免 ``feat/issue-1`` 误配
    ``feat/issue-10``。
    """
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
    """关联 PR head 分支是否满足交付约定（Issue #6211 口径二）。

    Returns:
        True  = 存在关联 PR 且其 head 分支满足 ``feat/issue-<n>`` 约定；
        False = 关联 PR 均不满足约定（或确认无关联 PR）；
        None  = 无法核实（号码非法 / 无客户端 / 查询失败），调用方回退口径一。
    """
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
    except Exception as e:  # noqa: BLE001 - 依赖不可用按不可核实处理
        log.warning(f"issue6211: pr head probe imports failed repo={repo_key}: {e}")
        return None
    try:
        # 批量巡检按 Issue 串行探测：失败即按「不可核实」回退口径一，不做重试——
        # 交付核实的重试是为单次收尾争取恢复机会，在这里只会成倍放大巡检耗时。
        prs, error = find_delivery_prs(repo_key, n, max_attempts=1)
    except Exception as e:  # noqa: BLE001 - 查询失败不据此判未交付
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
    """探测目标交付分支在远端是否存在（Issue #5139 / #6211）。

    Returns:
        True  = 权威远端分支列表确认存在（含同 Issue 的 ``feat/issue-<n>-<slug>``
                交付分支，或关联 PR head 满足交付约定）；
        False = 两种口径均确认不存在（等价 `grape git-repo commits --sha`
                返回 404，即 coding 未推送交付分支）；
        None  = 无法核实（无 token / 网络失败 / 分页截断），调用方按原流程继续，
                不得据此判定「未交付」。

    只消费 ``_classify_work_branch`` 的 authoritative 分支列表判定；网络抖动与
    「分支确实不存在」的区分由该函数保证（失败返回 None 而非空集）。
    ``issue_num`` 非空时启用 Issue #6211 双口径：精确分支未命中后，再按
    ``feat/issue-<n>-<slug>`` 前缀与关联 PR head 兜底，任一命中即算已交付。
    """
    if not repo_key or not branch:
        return None
    try:
        exists, _default, branches = _classify_work_branch(
            repo_key, branch, token=token, authoritative=True)
    except Exception as e:  # noqa: BLE001 - 探测失败按不可核实处理，不误判未交付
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
    """qa 建树前的远端交付分支探测 + 检出决策（Issue #5139）。

    交付口径固定为 coding 的交付分支 ``delivery_branch``（缺省
    ``qa_delivery_ref(issue_num)`` = ``feat/issue-N``），**不是** PR 维度本地工位
    分支 ``_issue_branch(issue_num, pr_number, pr_head_ref)``（PR 场景即 PR head.ref）——
    后者是本地检出分支、远端通常不存在，用它探测会把每个 PR 维度 qa 工位误标未交付。

    Returns:
        (delivery_branch, branch_delivered, baseline_checkout)
        - branch_delivered: True/False/None（None = 非 inspector 或不可核实）
        - baseline_checkout: True 仅当权威确认交付分支缺失，需 detached 检出基线
    """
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
    """bare 基线 origin 远端分支探测：True/False；None = 目录缺失或探测失败。

    唯一定义处（#5056 收敛）：`_has_any_origin_ref` 与 `repo_base_has_refs` 共用同一
    `for-each-ref --count=1 refs/remotes/origin` 判据，避免两处重复实现各自漂移。
    """
    if not base or not os.path.isdir(base):
        return None
    r = _run_git(["-C", base, "for-each-ref", "--count=1", "--format=%(refname)",
                  "refs/remotes/origin"], token=token)
    if r is None or r.returncode != 0:
        return None
    return bool((r.stdout or "").strip())


def _has_any_origin_ref(base: str, token: str = "") -> bool:
    """bare 基线是否已有任意 `refs/remotes/origin/*`（#5056 区分空仓与无可校验基线）。

    真实空仓（远端 0 分支）沿用既有 empty_repo 归因：凭据再好也建不出树。只有
    「仓库有分支、但 main/master 都不存在」才按无可校验基线显式失败。
    探测失败按「无 refs」处理（与旧实现一致）。
    """
    return bool(_probe_origin_refs(base, token=token))


_EMPTY_SEED_AUTHOR = "grape-bot"
_EMPTY_SEED_EMAIL = "bot@grape.local"
_EMPTY_SEED_BRANCH = "main"
_EMPTY_SEED_MESSAGE = "chore: initialize empty repository"
_EMPTY_SEED_DATE = "2000-01-01T00:00:00 +0000"


def _seed_git(base: str, args: list, env: dict):
    """空仓播种的本地 git 执行入口（CS5-14）：统一超时与异常归一，不走网络/鉴权。"""
    try:
        return subprocess.run(
            ["git", "-C", base] + args,
            input="" if args and args[0] == "mktree" else None,
            capture_output=True, text=True, env=env,
            timeout=_BRANCH_MIRROR_FETCH_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - 播种失败不得反噬建树主流程
        log.warning(f"repogit empty-repo seed git call failed {args[:1]}: {e}")
        return None


def _make_empty_root_commit(base: str, env: dict):
    """造一个空树的 root 提交并返回其 sha；任一步失败返回 None（CS1-01 拆分）。"""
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
    """空仓（远端 0 分支）自动播种一个空根提交，使 worktree 可建。

    为什么需要：全新仓库（远端 0 分支）是**合法初始态**，coding 任务本应能把第一笔
    提交/分支建出来。但 `git worktree add ... origin/<baseline>` 在远端无任何分支时
    必然 `fatal: invalid reference: origin/<baseline>`，任务被 empty_repo 阻断——等于
    「因为仓库还没有代码，所以不许它第一次产出代码」。这里只在**确认**空仓（本地
    mirror 0 个 origin ref，探测失败不算）时，用空的 root commit 在本地 mirror 造出
    `refs/remotes/origin/<baseline>` 与 `origin/HEAD`：纯本地、不写远端；agent 完成后的
    正常交付 push 会把首笔提交带上远端，成为该仓的初始提交。

    返回播种的分支名；非空仓 / 探测失败 / ref 已存在 / 播种失败 → None
    （保持既有 empty_repo 归因，不静默吞掉失败）。
    """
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
    """读取 bare mirror 的 `refs/remotes/origin/HEAD` symbolic-ref 目标分支。

    镜像未必有该 symbolic-ref（直接 init+fetch 的裸仓不会自动建），缺失返回空串。
    """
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
    """按优先级收集「仓库默认分支」候选（#5180）。

    数据源顺序：`refs/remotes/origin/HEAD` symbolic-ref → 本地 mirror 报告的
    default（同一 symbolic-ref 的兜底读取）→ VCS `get_default_branch()`。
    仅收集候选，是否采用由调用方以 `origin/<branch>` 的 show-ref 结果决定。
    返回 (candidates, sources)。
    """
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
        except Exception:  # noqa: BLE001 - 默认分支候选失败不阻断基线解析
            _mirror_default = ""
        _add(_mirror_default, "mirror_default")
        try:
            _vcs_default = _fetch_remote_default_branch(repo_key, token=token)
        except Exception as e:  # noqa: BLE001 - VCS 不可用属预期降级
            log.warning(f"repogit: read repo default branch failed repo={repo_key}: {e}")
            _vcs_default = ""
        _add(_vcs_default, "vcs_default")
    return candidates, sources


def _available_origin_branch_names(base: str, repo_key: str = "",
                                   token: str = "", limit: int = 20):
    """失败面展示用的远端分支清单（限数量，只读本地 mirror，不触发网络）。"""
    branches = None
    if repo_key:
        try:
            branches, _default = _local_repo_branch_names(repo_key)
        except Exception:  # noqa: BLE001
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
    """推断默认分支：场景 work_branch → 仓库默认分支 → main/master 兜底。

    env_work_branch 由 API 服务器从 MySQL 读取后通过 env_extra 注入（worker 端无 MySQL，
    本地 sqlite 的 managed_repos 为空表，_read_scene_work_branch 读不到）。

    Issue #5180：main/master 之前插入仓库默认分支候选——优先 `origin/HEAD`
    symbolic-ref，其次 VCS `default_branch`；仅当 bare mirror 中确实存在
    `origin/<branch>` 时才采用，避免镜像尚未 fetch 到该分支时再次建树失败。

    Issue #5056：全部候选（含仓库默认分支）的 `show-ref --verify` 均未通过（且仓库
    并非空仓）时抛 `WorkspaceBaselineUnavailableError`，不再返回未校验的 'main'，
    失败面同时携带候选分支与镜像可见分支清单。
    """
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
    """基线补推幂等缓存 TTL（秒）：GRAPE_BASELINE_PUSH_PROBE_TTL，缺省/非法/非正 → 300。

    300 为经验值（#6189 交付基线补推族）。
    <undecided: 需要远端基线被清空→探测确认的时间间隔分布（p50/p99）实测来收敛 TTL>。
    """
    raw = os.environ.get("GRAPE_BASELINE_PUSH_PROBE_TTL", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 300.0
    if val <= 0:
        return 300.0
    return val


def clear_baseline_push_cache() -> None:
    """清空交付侧基线补推幂等缓存（测试/同进程多交付隔离用）。"""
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
    """解析本次交付应补推的基线分支与其 sha。

    复用 `_resolve_base_branch` 的候选顺序（requested → 仓库默认分支 → main →
    master），不新造第二套命名。仓库 bare 目录不存在（如只读/未初始化）或基线
    不可校验时返回 ok=False；调用方在「确需补推」时须显式失败，不得静默只推
    特性分支（Issue #6189 Spec §5：不得吞异常后继续）。
    """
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
    except Exception as e:  # noqa: BLE001 - 基线解析失败退化为只推特性分支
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


def resolve_branch_tip_sha(repo_key: str, branch: str, token: str = "") -> dict:
    """解析远端目标分支 tip sha（Issue #6609，复用于派发 base 快照）。

    `pr_number=0` 的建 PR 类派发卡片没有 PR 可作为 base 来源，只能按目标分支 tip
    解析。只读 ``git ls-remote``，返回 ``{sha, ref, source, error}``：
    - 分支名为空 → ``target_branch_unresolved``；
    - 平台卡缺失/URL 派生失败 → ``repo_not_found``；
    - 网络/鉴权/进程失败 → ``vcs_unreachable``；
    - 远端无该分支 → ``target_branch_not_found``。
    失败不抛异常、不回落仓库默认分支，由调用方显式落错误码。
    """
    from src.kernel.sha_snapshot import (
        ERROR_REPO_NOT_FOUND, ERROR_TARGET_BRANCH_NOT_FOUND,
        ERROR_TARGET_BRANCH_UNRESOLVED, ERROR_VCS_UNREACHABLE, SOURCE_BRANCH_TIP,
    )

    ref = str(branch or "").strip()
    out = {"sha": "", "ref": ref, "source": SOURCE_BRANCH_TIP, "error": ""}
    if not ref:
        out["error"] = ERROR_TARGET_BRANCH_UNRESOLVED
        return out
    try:
        url = clone_url_for(repo_key)
    except Exception as _e:  # noqa: BLE001 - 平台卡缺失按仓库不可解析返回
        log.warning(f"repogit: branch tip url derive failed repo={repo_key} "
                    f"branch={ref}: {_e}")
        out["error"] = ERROR_REPO_NOT_FOUND
        return out
    tok = token or _branch_lookup_token(repo_key)
    try:
        r = _run_git(["ls-remote", url, f"refs/heads/{ref}"], token=tok,
                     timeout=30, repo_key=repo_key)
    except Exception as _e:  # noqa: BLE001 - 调用失败归为不可达，不抛给派发链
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
    out["error"] = ERROR_TARGET_BRANCH_NOT_FOUND
    return out


_OPEN_PR_BASE_SCAN_MAX_PAGES = 4


def resolve_issue_open_pr_base(repo_key: str, issue_number, token: str = "") -> dict:
    """扫描同 Issue 的 open PR 并取其 ``base.sha`` / ``base.ref``（Issue #6874）。

    建 PR 类派发卡（``pr_number=0``）没有 PR 锚点，场景又可能未配置 work branch；
    此时同 Issue 的在途 open PR 就是最确定的 base 来源。命中返回
    ``{pr_number, base_sha, base_ref, source, error}``；PR 列表查询失败/无 token
    只回显 ``error``，不抛异常、不回落默认分支，由调用方继续走分支 tip / 既有快照。
    """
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
    except Exception as e:  # noqa: BLE001 - 查询失败按无候选返回，不阻断派发链
        log.warning(f"repogit: open PR scan failed repo={repo_key} "
                    f"issue=#{num}: {e}")
        out["error"] = f"pr_query_failed: {e}"
        return out
    if isinstance(prs, dict):
        out["error"] = f"pr_query_failed: {prs.get('error') or prs}"
        return out
    try:
        from src.domains.runtime.vcs.issue_ref_filter import extract_pr_issue_nums
    except Exception:  # noqa: BLE001 - 无匹配实现时按无候选返回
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
    """取仓库默认分支名（Issue #6874：unresolved 失败态的候选 ``target_base_ref``）。

    仅作候选提示：解析器不据此回落实时 tip，卡片仍以显式错误码标记 unresolved。
    """
    try:
        return str(_fetch_remote_default_branch(
            repo_key, token=token or _branch_lookup_token(repo_key)) or "").strip()
    except Exception as e:  # noqa: BLE001 - 候选分支取不到时保持空串
        log.warning(f"repogit: default branch lookup failed repo={repo_key}: {e}")
        return ""


def _remote_head_names(repo_key: str, token: str = "", run_git=None,
                       worktree_dir: str = ""):
    """`ls-remote --heads` 取远端分支名；探测失败返回 None（不据此误判）。

    优先在交付工作树内探测其真实 ``origin``（与本次 push 目标同源），避免依赖
    ``clone_url_for`` 的平台卡派生；无工作树时退化为按 repo_key 构造 URL。
    """
    _g = run_git or _run_git
    try:
        if worktree_dir:
            r = _g(["-C", worktree_dir, "ls-remote", "--heads", "origin"],
                   token=token, timeout=30, repo_key=repo_key)
        else:
            r = _g(["ls-remote", "--heads", clone_url_for(repo_key)],
                   token=token, timeout=30, repo_key=repo_key)
    except Exception as e:  # noqa: BLE001 - 探测失败不据此误判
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
    """本次交付可视为「基线已在线」的分支名候选（只读本地 mirror，不出网）。"""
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
    except Exception:  # noqa: BLE001 - 候选收集失败不阻断交付
        pass
    try:
        _branches, _mirror_default = _local_repo_branch_names(repo_key)
        if _mirror_default:
            cands.add(_mirror_default)
    except Exception:  # noqa: BLE001 - 候选收集失败不阻断交付
        pass
    cands.update(("main", "master"))
    return cands


def _has_baseline_candidate(heads, repo_key: str, requested_branch: str = "") -> bool:
    """远端 heads 中已存在任一基线候选 → 无需补推。

    Issue #6189 QA 复审：判据从「全部都还是 feat/*」改为「基线候选缺失」，
    远端只剩 ``fix/*`` 等非基线分支时同样需要补推基线（与 Spec 步骤 2 口径一致）。
    """
    if not heads:
        return False
    cands = _baseline_candidates(repo_key, requested_branch)
    return any(name in cands for name in heads)


def _delivery_baseline_plan(repo_key: str, token: str = "",
                            requested_branch: str = "",
                            worktree_dir: str = "", head_branch: str = "",
                            run_git=None) -> dict:
    """判定本次交付是否需要补推基线，并在需要时解析基线名与 sha。

    返回带 ``needed`` / ``ok`` / ``baseline`` / ``sha`` / ``reason`` / ``heads``。
    ``needed=True`` 且 ``ok=False`` 表示「确需补推但基线解析失败」——调用方必须
    显式失败，不得静默退化为只推特性分支。
    """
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
    """真实交付入口（pre-push 钩子）用：仅补推缺失基线，不推送特性分支。

    返回 ``{"ok", "needed", "reason", "message", "baseline", "sha"}``。
    需要补推但解析失败 / 补推失败时 ``ok=False`` 显式失败，调用方据此阻断本次
    交付，避免静默留下「有 feat/* 无基线」的不可建树仓库。
    """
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
    """Issue #6677：把真实上游 401/403 回流到凭据健康（best-effort）。

    只认 401/403；429/5xx/超时/网络异常一律不写（避免抖动误判）。
    """
    if not repo_key:
        return
    if str(http_status) in ("401", "403"):
        from src.kernel.vcs_token_metrics import record_auth_failure_safe
        record_auth_failure_safe("legacy_env", http_status)
    try:
        from src.domains.mgmt.public import record_repo_credential_failure_any
        record_repo_credential_failure_any(repo_key, http_status)
    except Exception as _e:  # noqa: BLE001 - 状态回流失败不改变本次 git 结果
        log.warning(f"credential reflow failed repo={repo_key} status={http_status}: {_e}")


def _reflow_credential_success(repo_key: str) -> None:
    if not repo_key:
        return
    try:
        from src.domains.mgmt.public import record_repo_credential_success_any
        record_repo_credential_success_any(repo_key)
    except Exception as _e:  # noqa: BLE001 - 自愈失败不改变本次 git 结果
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
    """推送特性分支；若远端缺基线候选则同次补推基线。

    返回 ``{"ok", "stage", "reason", "message", "sha", "baseline"}``。
    - 基线在线且已缓存/已存在 → 只推特性分支；
    - 远端为空或只剩非基线分支且基线可解析 → 先 `<baseline-sha>:refs/heads/<baseline>`
      再 `HEAD:refs/heads/<head_branch>`（支持时 `--atomic`，不支持则顺序推送）；
    - 确需补推但基线解析失败 / 补推失败 → ``ok=False`` 显式失败（不静默只推 feat）。
    """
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
    """askpass 脚本内容：按 repo_key 选择 token 环境变量 fallback 链，仅从 env 读。

    R20.24.3: fallback 链加入 USER_*_TOKEN（路径 B 仓库用户 token）。
    D4/G3：新平台（gitee 等）按平台卡 token_env 派生；存量 github/gitcode
    二分硬编码保持原样（S8 回归锁）。
    """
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
    """写 askpass 脚本到 directory，返回实际可执行路径（原脚本或 sh wrapper）。

    chmod 后确认 ``os.access(X_OK)``：noexec 挂载/权限受限时脚本不可执行，改用
    ``sh <script>`` wrapper 兜底（wrapper 依赖 ``sh`` 读取脚本，不依赖 +x）。
    wrapper 自身也不可执行时返回空串，显式告警，不留到 push 才失败。
    """
    script = os.path.join(directory, ".git-askpass.sh")
    try:
        with open(script, "w", encoding="utf-8") as f:
            f.write(_askpass_script_text(repo_key))
        try:
            os.chmod(script, 0o700)
        except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
            pass
        if os.access(script, os.X_OK):
            return script
        wrapper = os.path.join(directory, ".git-askpass-wrapper.sh")
        with open(wrapper, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\nsh "{script}"\n')
        try:
            os.chmod(wrapper, 0o700)
        except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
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
    """写 GIT_ASKPASS 辅助脚本：从环境变量读 token，token 不落盘。

    根据 repo_key 前缀选择正确的 token 环境变量 fallback 链（见
    ``_askpass_script_text``）。

    R20.24.4: agent 同时收到 bot_token + user_token 两参数，分别注入 BOT_*_TOKEN / USER_*_TOKEN。

    返回实际可执行的脚本路径（原脚本或 wrapper，见 ``_write_askpass_script``）。
    """
    _exclude_in_git(issue_dir, ".git-askpass.sh", ".git-askpass-wrapper.sh")
    return _write_askpass_script(issue_dir, repo_key)


def askpass_path(issue_dir: str) -> str:
    """返回实际可执行的 askpass 脚本路径（wrapper 优先，否则原脚本）。"""
    wrapper = os.path.join(issue_dir, ".git-askpass-wrapper.sh")
    if os.path.isfile(wrapper):
        return wrapper
    return os.path.join(issue_dir, ".git-askpass.sh")


def _configured_core_askpass(issue_dir: str) -> str:
    """读取 worktree 里 git push 实际消费的 ``core.askpass`` 配置值（缺失返回空串）。"""
    _cfg = _run_git(["-C", issue_dir, "config", "--get", "core.askpass"], timeout=_GIT_CONFIG_TIMEOUT)
    if _cfg is None or _cfg.returncode != 0:
        return ""
    return (_cfg.stdout or "").strip()


def workspace_credential_channel(issue_dir: str, askpass_script=None) -> dict:
    """Issue #6778：git 凭据通道可用性自检（判据 = push 实际消费的 core.askpass）。

    Issue #6778 复现的故障形态是「工作区里有 `.git-askpass.sh` 旁证，但 push 消费的
    ``core.askpass`` 未指向它/不可执行」——只查旁证文件会把 #6549 的
    ``could not read Username`` 放行。因此判据取 git 配置的 ``core.askpass``：
    ``askpass_script`` 为 ``_configure_worktree_askpass`` 的 readback 返回值时，与
    配置值一并比对；为 ``None`` 时只读配置值；为空串表示写侧 readback 失败。

    token 由 askpass 运行时从 env 读取，这里不落盘、不读取值。

    Returns:
        ``{"ok", "askpass", "gitdir", "reason", "detail"}``；``ok=False`` 时
        ``reason`` ∈ ``issue_dir_missing`` / ``gitdir_missing`` / ``gitdir_unreadable``
        / ``askpass_unset`` / ``askpass_mismatch`` / ``askpass_missing`` /
        ``askpass_not_executable``。
    """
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
    """把凭据通道自检失败渲染成建树失败现场文本；可用时返回空串。

    ``askpass_script`` 透传 ``_configure_worktree_askpass`` 的 readback 返回值——判据
    必须与被 push 消费的通道同源，不能另建旁证式自检。
    """
    chk = workspace_credential_channel(issue_dir, askpass_script=askpass_script)
    if chk.get("ok"):
        return ""
    return (f"error_code={CREDENTIAL_UNAVAILABLE} "
            f"reason={chk.get('reason') or 'credential_unavailable'}: "
            f"{chk.get('detail') or ''}").strip()


def _configure_worktree_askpass(issue_dir: str, repo_key: str = "") -> str:
    """让 worktree 的 git 使用 askpass 脚本：写共享 git 目录脚本并写 core.askpass。

    Issue #6549：脚本落盘不等于 git 会调用它——缺 `core.askpass` 时 linked
    worktree 内仅凭注入的 `BOT_GITCODE_TOKEN` 执行 `git push` 会报
    `could not read Username`。

    脚本写到 worktree 的 common git dir（linked worktree 即 bare 基线；会话
    gitdir 迁移场景即会话目录），`git -C <worktree> config` 写入同一 common
    config。两份都是仓库级、非宿主全局；脚本只从 env 读 token，一份即可服务该仓
    所有工位。

    不用 per-worktree 配置（`extensions.worktreeConfig`）：它会让 common 的
    `core.bare=true` 重新作用到 bare 基线的 linked worktree，报
    `must be run in a work tree`。

    回读缺失/不匹配时显式告警（初始化健康检查），不留到 push 时才失败。
    返回最终可执行路径（原脚本或 wrapper），失败返回空串。
    """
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
    """Issue #993：安装 worktree 级 pre-push 钩子（失败仅告警，不阻断建树）。"""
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
    """路径是否为可用的 git 目录（bare 或 linked worktree admin dir）。"""
    if not path or not os.path.isdir(path):
        return False
    return (os.path.isfile(os.path.join(path, "HEAD"))
            and os.path.isdir(os.path.join(path, "objects")))


def resolve_gitdir(wt_dir: str) -> str:
    """把 worktree 的 `.git`（目录或 gitdir 指针文件）解析为真实 git 目录。"""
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
    """Issue #6014：预置/复用 worktree 的 gitdir 是否优先迁出共享 codebase。

    共享基线卷（`.../codebase`）在预置会话里可能被只读挂载，而运行时进程的写
    探测（同 uid/挂载命名空间）仍可能看见可写——仅靠 errno 探测会漏判，导致
    `FETCH_HEAD`/`index.lock` 在会话内报 Read-only file system。默认把复用
    worktree 的 gitdir 迁到工作区内的会话 gitdir，彻底脱离共享卷。可用
    `GRAPE_PRESET_GITDIR_SESSION=0` 回滚。
    """
    return (os.environ.get(_SESSION_GITDIR_PREF_ENV, "1") or "1").strip() != "0"


def gitdir_in_shared_base(repo_key: str, gitdir: str, common_dir: str = "") -> bool:
    """gitdir 是否落在共享基线（bare mirror `codebase`）目录内。

    Issue #6014：bare 仓库的 linked worktree admin dir（`codebase/worktrees/<agent>`）
    默认位于共享基线卷内。预置 worktree 复用时该卷可能对会话只读，而进程内写探测
    看不见这一差异；调用方据此把 gitdir 主动迁到会话可写工作区。
    """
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
    """解析 linked worktree 的共享 git 目录（commondir）；独立仓库返回 gitdir 自身。"""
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
    """`git rev-parse --git-path <name>`：取该工作区实际使用的元数据路径。"""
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
    """Issue #5027：工作区 Git 上下文的**单一出口**（push/list/show/pop 同源）。

    同一份解析结果同时派生 gitdir、共享 common dir、worktree 与 `refs/stash`
    实际落点，避免不同 git 子命令各自探测目录而落到不同的元数据路径。

    Returns:
        ``{work_tree, gitdir, common_dir, mode(session|linked|native|missing),
        stash_ref, stash_log, stash_shared, stash_writable, stash_reason,
        other_worktrees}``。``stash_shared`` = `refs/stash` 位于本工作区之外的
        共享 common dir（多 worktree 会互相看见、可被并发 pop 覆盖）。
    """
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
    except Exception:  # noqa: BLE001 - 只用于隔离判定，失败按单工作区处理
        paths = set()
    excluded = {real_common, real_wt}
    if os.path.basename(real_common.rstrip(os.sep)) == ".git":
        excluded.add(os.path.realpath(os.path.dirname(real_common)))
    others = [p for p in paths if os.path.realpath(p) not in excluded]
    out["other_worktrees"] = sorted(others)
    return out


def _stash_context_stale_reason(ctx: dict) -> str:
    """把 `resolve_git_context` 的 stash 视图翻成可读原因（空 = 可安全 stash）。"""
    ctx = ctx or {}
    if not ctx.get("stash_writable"):
        return ctx.get("stash_reason") or "stash ref is not writable"
    return ""


_READONLY_ERRNOS = (errno.EROFS, errno.EACCES, errno.EPERM)


def _write_probe(probe: str, *, classify_errno: bool = False,
                 readonly_only: bool = False,
                 unlink_failure_fatal: bool = False) -> tuple:
    """在给定路径实写探测一次，返回 `(ok, reason)`（Issue #5198 三探针共用）。

    - ``classify_errno``：原因用 errno 码归类（`EROFS: Read-only file system`），
      与 `readonly_errno_reason()` 同一判据源；否则保留原始 strerror。
    - ``readonly_only``：仅当 errno 命中 EROFS/EACCES/EPERM 时返回原因，其它 IO
      错误返回空串（调用方按「无法判定只读」处理，不据此降级）。
    - ``unlink_failure_fatal``：建文件成功但 unlink 残留探针失败时是否判不可写。
      默认 False（git 元数据探针只在日志告警，避免把「可建不可删」误判只读）；
      `probe_path_writable` 传 True，保持既有「残留即不可写」语义不放松。
    """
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
    """实写探测目录可写（root/只读挂载语义与 git 一致，不依赖 os.access）。"""
    if not path or not os.path.isdir(path):
        return False, f"not a directory: {path or '-'}"
    probe = os.path.join(path, f".grape-write-probe-{os.getpid()}-{threading.get_ident()}")
    return _write_probe(probe, unlink_failure_fatal=True)


def _probe_git_write_errno(probe: str) -> tuple:
    """在单个 git 元数据路径上实写探测一次，返回 `(ok, reason)`（Issue #5198）。

    只读原因用 errno 码归类（`EROFS: Read-only file system`），与
    `readonly_errno_reason()` 同一判据源；非只读 IO 错误也返回失败，但保留原始
    strerror，便于日志区分「只读挂载」与「磁盘满/其它 IO 故障」。
    """
    return _write_probe(probe, classify_errno=True)


def _errno_surface_name(e: OSError) -> str:
    """OSError 的 errno 码名（如 `EROFS`）；无 errno 时返回空串。"""
    return errno.errorcode.get(getattr(e, "errno", None) or 0, "")


def _probe_existing_file_write(path: str, label: str) -> tuple:
    """实写探测既有 git 元数据文件（`O_APPEND` 打开，不截断内容）。

    Issue #6293（reland #2701）：显式覆盖反馈里 `cannot open FETCH_HEAD: Read-only
    file system` 的写入面。文件尚未生成时跳过——同目录可写即可创建（只读挂载按目录
    生效），避免探针在干净 worktree 里凭空造出 `FETCH_HEAD`。

    返回 `(ok, reason, errno_name)`。
    """
    if not os.path.exists(path):
        return True, "", ""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    except OSError as e:
        return False, f"{label} not writable: {e.strerror or e}", _errno_surface_name(e)
    os.close(fd)
    return True, "", ""


def _aggregate_probe_surfaces(surfaces: list) -> str:
    """聚合多个写入面失败理由（Issue #6293：日志可按 `surfaces=` 逐条对账）。

    surfaces: [(name, reason, errno_name), ...]；单一失败面直接返回该面理由，
    多失败面聚合成 `surfaces=... errno=...`（errno 一致时才带），首面理由随附。
    """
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
    """`probe_git_write` 的既有元数据写入面清单：(path, name, message label)。"""
    return (
        (os.path.join(gitdir, "FETCH_HEAD"), "FETCH_HEAD", "FETCH_HEAD"),
        (os.path.join(gitdir, "config.lock"), "config.lock", "config lock"),
    )


def probe_git_write(gitdir: str) -> tuple:
    """探测 git 元数据目录写权限（Issue #5198：覆盖 index/refs/FETCH_HEAD 实写路径）。

    只探测 `index.lock` 会在「admin gitdir 可写、refs/ 或 FETCH_HEAD 位于只读子挂载」
    时漏判——正是 #5198「声明可写、实际 EROFS」的失真来源。这里同时探测：

    1. `index.lock`（add/commit 的索引锁，与 git 写路径一致）；
    2. `refs/heads/` 目录（`git branch`/commit 更新 ref 的落点，已存在时探测；
       探针不落 refs/ 根，失败遗留文件不会被 git 当作 broken ref）；
    3. `FETCH_HEAD` 同目录临时文件（fetch 的写落点）；
    4. 既有 `FETCH_HEAD` / `config.lock`（`O_APPEND` 试打开，Issue #6293：反馈
       `could not lock config file` / `cannot open FETCH_HEAD` 的写入面命名）。

    已有 index.lock（其它 git 进程持锁）时不删除他人锁，改为目录级临时文件探测。
    任一探针失败即判不可写；整卷只读时聚合各写入面（`surfaces=... errno=...`），
    单一面只读时仍回单一面名称，reason 带 errno 码。
    """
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
    """探测 linked worktree 共享 git 目录的写权限（config/objects/refs 实际写入路径）。

    先探 `<common>` 目录（`git config` 的 `config.lock` 落点，Issue #6293 反馈
    `could not lock config file` 现场）；再探 objects/refs（commit/fetch 写对象与
    引用）。worktree 的 admin gitdir 可能可写，但 commit/fetch 仍需写入共享目录，
    只探测 admin gitdir 会在 common 只读时漏判。
    """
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
    """stderr 文案是否含只读线索（**仅日志线索**，不再作为降级判据）。

    Issue #3482（D）：降级判据改为 `readonly_errno_reason()`——依次 stat 目标目录与
    共享基线再按 errno(EROFS/EACCES/EPERM) 判定。文案白名单是漏判来源（`already
    exists` 就漏在这里），继续在文案上加词等于在同一脆弱点上叠加。
    """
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
    """在单个目录上实写探测一次，命中只读 errno 返回原因，否则空串。"""
    if not probe_dir or not os.path.isdir(probe_dir):
        return ""
    probe = os.path.join(probe_dir, f".grape-ro-probe-{os.getpid()}-{threading.get_ident()}")
    _ok, reason = _write_probe(probe, classify_errno=True, readonly_only=True)
    return reason


def readonly_errno_reason(target_dir: str, base_dir: str = "") -> str:
    """按 stat + errno 判定只读/无权限卷（Issue #3482 D；复审 Required 扩探测面）。

    判据源不是 git 的 stderr 文案：
    1. 依次 stat **目标目录**与**共享基线目录**——目标不存在则探测其父目录
       （建树失败时目录常已被 git 清理）；
    2. 在探测目录上实写一次（与 git 写路径同一语义），捕获 errno；
    3. **仅** EROFS / EACCES / EPERM 判只读；ENOSPC/EIO/EEXIST 等一律不算，
       不许据此降级建树（降级会掩盖真实错误、制造同分支双工作树）。

    #2245 明确支持的部署形态是「共享基线在只读卷、目标目录可写」——只探测目标
    会漏判，`git worktree add` 因基线只读失败时被判 non-readonly → refuse degrade
    → `ensure_issue_worktree` 返回 None → 任务 `workspace_unavailable`，而该场景
    本应降级到会话级 gitdir 建树成功。因此基线目录（repo base / common dir）也是
    探测面，任一命中即判只读，返回值以 `target:` / `base:` 前缀区分命中位置（日志
    可观测）。

    Returns:
        非空字符串 = 只读原因（`target: EROFS: Read-only file system` 形式，写日志/事件用）；
        空字符串 = 非只读（或无法判定）。
    """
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
    """Issue #3482：识别 `git worktree add` 的目标目录被占用错误。

    典型来源：direct 路径技能物化（`.skills/` 等）先于 worktree 创建落进目标目录
    （目录存在但无 `.git`），`git worktree add` 报 fatal: '<path>' already exists。
    Issue #5173：目录已缺失但登记仍 locked 时，`git worktree add` 报
    `fatal: '<path>' is a missing but locked worktree`，同样进重放链（先 unlock→prune）。
    """
    text = (stderr or "").lower()
    return ("already exists" in text) or ("missing but locked worktree" in text)


def _is_checkout_would_overwrite(stderr: str) -> bool:
    """Issue #6118：识别 `git checkout` 撞本地未提交改动的错误原文。

    复用 worktree 且远端交付分支缺失时，基线检出会撞上同工位并发任务写入的
    未提交改动，git 报 ``Your local changes ... would be overwritten by checkout``
    / ``... would be overwritten by checkout``。此形态必须走脏树存档 + 重建，
    而不是直接 return None。
    """
    text = (stderr or "").lower()
    return "would be overwritten by checkout" in text


def _is_missing_registered_worktree(stderr: str) -> bool:
    """Issue #5359：目录已缺失但登记仍存在（未 locked）时的 add 失败原文。

    `git worktree add` 报 ``fatal: '<path>' is a missing but already registered
    worktree; use 'add -f' to override, or 'prune'``。该错误与 `already exists`
    / ``missing but locked`` 都不同：前者的恢复链走迁移+会话 gitdir 兜底，本形态
    只需在仓库锁内 unlock（登记 locked 时）→ prune → 重放一次 add。
    """
    return "missing but already registered worktree" in (stderr or "").lower()


def _session_git_config_args(repo_key: str, session: str, worktree: str) -> list:
    """会话 gitdir 的必要配置（工作区指向 + origin 凭据无关 URL）。"""
    return [
        ["-C", session, "config", "core.bare", "false"],
        ["-C", session, "config", "core.worktree", worktree],
        ["-C", session, "config", "remote.origin.url", clone_url_for(repo_key)],
        ["-C", session, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"],
    ]


def _prepare_session_gitdir(repo_key: str, session: str, worktree: str,
                            token: str = "", hooks_dir: str = "") -> str:
    """配置会话 gitdir（core.worktree/origin）并写入 exclude；失败返回错误信息。

    ``hooks_dir``（Issue #5027）：迁移到会话 gitdir 时把 hooks 指回共享 common 的
    hooks，保留 branch guard 等预置钩子，避免「隔离 stash 顺带丢了推送守卫」。
    """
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
    """显式写会话 gitdir 的 `objects/info/alternates` 指向 base 对象库。

    Issue #5284：`git clone --shared` 在**浅克隆** base 上不写 alternates，退化成
    整包对象拷贝；此后 fetch 进 base 的交付 commit 在会话 gitdir 不可见。这里
    不依赖 clone 行为，迁移/降级建树后一律显式落 base objects 路径。返回错误文案，
    成功返回空串。允许调用方在对象库必须可见时 fail-closed。
    """
    if not session or not source_common:
        return "session alternates: empty source"
    target = os.path.join(source_common, "objects")
    if not os.path.isdir(target):
        return f"session alternates: source objects missing: {target}"
    alt_path = os.path.join(session, "objects", "info", "alternates")
    try:
        os.makedirs(os.path.dirname(alt_path), exist_ok=True)
        tmp = alt_path + ".grape-tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(target + "\n")
        os.replace(tmp, alt_path)
    except OSError as e:
        return f"write session alternates failed: {e}"
    return ""


def _copy_base_tracking_refs(session: str, source_common: str,
                             token: str = "") -> None:
    """把 base 的 remote-tracking / tag refs 同步进会话 gitdir。

    `git clone --shared --bare` 只复制本地分支 refs，`refs/remotes/origin/*` 会丢失；
    会话内按 `origin/<branch>` 解析交付/基线的路径（inspector 取证、lease 对齐）
    依赖这些 refs。失败只告警，不阻断迁移（对象可见性由 alternates 保证）。
    """
    r = _run_git(["-C", source_common, "for-each-ref",
                  "--format=%(objectname) %(refname)",
                  "refs/remotes", "refs/tags", "refs/grape-preserved"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        log.warning(f"repogit relocate: list base tracking refs failed "
                    f"{source_common}: "
                    f"{((r.stderr if r is not None else 'git exec failed') or '')[:200]}")
        return
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha, ref = parts
        if not ref.startswith(("refs/remotes/", "refs/tags/", "refs/grape-preserved/")):
            continue
        upd = _run_git(["-C", session, "update-ref", ref, sha],
                       token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
        if upd is None or upd.returncode != 0:
            _err = ((upd.stderr if upd is not None else "git exec failed") or "").strip()
            log.warning(f"repogit relocate: copy base tracking ref failed {ref} "
                        f"session={session}: {_err[:200]}")


def _alternates_missing_targets(gitdir: str, common_dir: str = "") -> list:
    """返回会话 gitdir alternates 中不存在的目标路径（Issue #5284 复用闸门）。

    alternates 目标被清理/重建后指针悬空会让对象库静默脱钩；复用闸门据此判定
    「需要修复或按只读降级」，而不是等 checkout/head 校验才暴露。
    """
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
            with open(alt_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            line = (line or "").strip()
            if not line or line.startswith("#"):
                continue
            target = line if os.path.isabs(line) else os.path.join(objects_dir, line)
            if not os.path.isdir(target):
                missing.append(target)
    return missing


def _repair_session_alternates(repo_key: str, gitdir: str, common_dir: str = "") -> str:
    """alternates 悬空时把会话 gitdir 重新指回本仓共享基线的 objects。

    返回空串表示修复成功（或无需修复）；返回文案表示无法修复（供只读降级）。
    """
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
    """迁移失败结构化结果（Issue #6293 reland #2701：原因可按字段检索，不只落一句 warning）。"""
    return {"ok": False, "error": error, "reason_code": code}


def _relocate_gitdir_to_session(repo_key: str, wt_dir: str, gitdir: str,
                                common_dir: str, token: str = "") -> dict:
    """把只读 worktree git 元数据迁移到会话可写卷（`<wt>/.git-session`）。

    对象库通过 `git clone --shared` 的 alternates 共享只读基线，不复制对象；
    迁移只切换 gitdir 指针并 `reset --mixed` 重建索引，不触碰工作区文件。

    Issue #5284：clone 完成后**显式**写 alternates（浅克隆 base 下 clone --shared
    不写 alternates），保证 base 后续 fetch 的交付 commit 在会话 gitdir 可见。

    Issue #4972：除 linked worktree 的 `.git` 指针文件外，还覆盖 **`.git` 是目录**
    （独立克隆 / admin gitdir 落在工作区内）的预置形态：clone 前先把只读 `.git`
    目录整体改名留存（不删除），再用指针文件替换；任一步失败回滚改名与指针，工作区
    文件始终不动。`.git` 目录位于不可改名的只读挂载时返回明确降级原因（不静默）。
    """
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
            # alternates 必须指向改名后仍存在的对象库，否则 clone 后指针即失效
            source_common = backup

    restore_error = {"msg": ""}

    def _restore_dot() -> bool:
        """回滚 `.git` 指针/目录；返回是否真正恢复。

        Issue #4972 复审（O1）：二次失败不能只 warning——工作区若已无 `.git`，上游
        必须按 AGENTS §3 标 `missing` fail-closed，而不是继续报 `readonly`。
        """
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
        """失败收口：回滚 `.git` 并清掉残留会话 gitdir（避免悬空 alternates）。"""
        restored = _restore_dot()
        try:
            if os.path.isdir(session):
                shutil.rmtree(session, ignore_errors=True)
        except Exception as e:  # noqa: BLE001 - 清理失败不掩盖原始错误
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
    """Issue #5027：stash 不可用时面向会话的降级提示（fail-closed，不清空工作区）。"""
    return (
        f"git stash is DISABLED for this worktree (refs/stash not safely writable: "
        f"{reason or 'unknown'}). Do NOT run `grape git stash push`: git may clear the "
        "worktree before the record becomes durable, losing local changes. Actionable: "
        "save changes with `grape git diff > /tmp/wip.patch` (plus `grape git diff --cached "
        "> /tmp/wip-staged.patch` for staged content), or move the session to a writable "
        "git dir (Issue #5027).")


def _gitdir_workspace_local_enabled() -> bool:
    """Issue #5176：是否把 worktree gitdir 主动迁入会话工作区（workspace-write 范围）。

    背景（用户反馈 20980）：沙箱 ``workspace-write`` 只放行会话 cwd 可写；worktree 的
    真实 gitdir 落在 ``codebase/worktrees/{agent}``（工作区之外），git fetch/commit/push
    会被「file access denied」，每次都要 danger-full-access 提权。

    开启后，gitdir 即便 OS 层可写、但位于工作区之外时也迁到 ``<wt>/.git-session``，
    让 git 元数据与工作区同处可写范围。对象库仍通过 alternates 共享，不复制对象。

    开关：``GRAPE_GITDIR_IN_WORKSPACE`` 显式优先（1/0），未设时跟随沙箱开关
    ``GRAPE_AGENT_SANDBOX``（沙箱开 = 需要 workspace-write 友好布局）。默认关闭时
    行为与 #2245 完全一致（仅在只读时迁移）。
    """
    raw = (os.environ.get("GRAPE_GITDIR_IN_WORKSPACE") or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    try:
        from src.domains.runtime.agents.sandbox import sandbox_enabled
        return bool(sandbox_enabled())
    except Exception:  # noqa: BLE001 - 沙箱模块不可用按关闭处理
        return False


def _gitdir_outside_worktree(wt_dir: str, gitdir: str) -> bool:
    """gitdir 是否位于会话工作区之外（判定是否需迁入 workspace）。"""
    if not wt_dir or not gitdir:
        return False
    try:
        _wt = os.path.realpath(wt_dir)
        _gd = os.path.realpath(gitdir)
    except OSError:
        return False
    return _gd != _wt and not _gd.startswith(_wt + os.sep)


def _stash_isolation_enabled() -> bool:
    """Issue #5027：共享 refs/stash 串台时是否迁移到会话 gitdir 隔离（默认开启）。"""
    return (os.environ.get("GRAPE_STASH_ISOLATION", "1") or "1").strip() != "0"


def _stash_status_fields(out: dict, ctx: dict) -> dict:
    """把 stash 上下文写入 status（仅在需要标注时加字段，保持 native 快照不变）。"""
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
    """把多段降级提示按非空顺序拼接（Issue #6014 迁移失败与 stash 提示可共存）。"""
    return "\n\n".join((p or "").strip() for p in parts if (p or "").strip())


def _preset_relocation_failure_hint(gitdir: str, reason: str) -> str:
    """Issue #6014：预置 gitdir 迁出共享 codebase 失败的可操作提示。

    进程内探测可能报可写（本缺陷的误判场景），但会话沙箱仍可能把共享卷只读挂载，
    因此即使 mode=native 也必须把失败原因透出，提示会话 `fetch/commit/push` 仍可能
    报 Read-only。
    """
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
    """迁移成功收口：写 writable/mode/gitdir/reason 并刷新 stash 上下文（Issue #6014）。"""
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
    """Issue #6293：返回该 worktree 最近一次 gitdir 可写性判定（无记录返回空 dict）。"""
    if not wt_dir:
        return {}
    return dict(_gitdir_status_cache.get(os.path.abspath(wt_dir)) or {})


def _record_gitdir_status(wt_dir: str, status: dict) -> None:
    """缓存最近一次判定（Issue #6293）。"""
    if wt_dir:
        _gitdir_status_cache[os.path.abspath(wt_dir)] = dict(status)


def _log_gitdir_status(repo_key: str, wt_dir: str, status: dict, event: str) -> None:
    """Issue #6293：gitdir 可写性事件按 `key=value` 落一条日志，可按字段检索。

    重建决策可检索——日志带 `head_source` / `head_sha` / `base_branch`（回退 base 分支
    会把 HEAD 重置到 base tip，属影响工作区语义的决策，须可事后判定）。
    """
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
    """Issue #6293：swap 失败时回写原 `.git`（指针文件或改名的目录），不留悬空 gitdir。"""
    try:
        if dot_is_dir:
            if backup and os.path.isdir(backup):
                if os.path.isfile(dot):
                    os.remove(dot)
                os.rename(backup, dot)
        elif original_pointer is not None:
            with open(dot, "w", encoding="utf-8") as f:
                f.write(original_pointer)
    except OSError:  # best-effort: best-effort temp/worktree cleanup
        pass


def _object_reachable(session: str, sha: str, token: str = "") -> bool:
    """session 对象库中 `sha` 的 commit 对象是否可达（`cat-file -e sha^{commit}`）。"""
    r = _run_git(["-C", session, "cat-file", "-e", f"{sha}^{{commit}}"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    return r is not None and r.returncode == 0


def _ensure_object_reachable(session: str, wt_dir: str, sha: str, token: str = "") -> bool:
    """Issue #6293：确认 HEAD commit 对象在 session 对象库可达。

    只读基线跳过 fetch 后，未推送提交可能只存在于旧共享库、不在 `base`；此时把旧
    common 的 objects 目录追加进 `<session>/objects/info/alternates` 以保留未推送对象
    （追加只读源无副作用），避免 swap 后 HEAD 指向不可解析对象、`reset --mixed`
    必然失败。仍不可达 → False（调用方在 swap 前放弃）。
    """
    if _object_reachable(session, sha, token=token):
        return True
    old_gitdir = resolve_gitdir(wt_dir)
    old_common = git_common_dir(old_gitdir) if old_gitdir else ""
    if old_common and os.path.isdir(os.path.join(old_common, "objects")):
        try:
            info = os.path.join(session, "objects", "info")
            os.makedirs(info, exist_ok=True)
            with open(os.path.join(info, "alternates"), "a", encoding="utf-8") as f:
                f.write(os.path.join(old_common, "objects") + "\n")
        except OSError:
            return False
        return _object_reachable(session, sha, token=token)
    return False


def _rebuild_worktree_gitdir_in_place(repo_key: str, wt_dir: str, base: str,
                                      branch: str, base_branch: str,
                                      token: str = "") -> dict:
    """Issue #6293（reland #2701）：复用 worktree 的 gitdir 迁移失败时就地重建。

    与 `_relocate_gitdir_to_session` 的差异：不依赖原 gitdir 的 HEAD / common dir 可用，
    改从共享基线 `base`（只读也可）取分支基线；`reset --mixed` 只重建索引，不覆盖
    工作区改动。

    swap 前校验 `update-ref` / `symbolic-ref` 返回值与 HEAD 对象可达性（对象不在 base
    时先追加旧 common objects 进 alternates 保留未推送提交），任何失败都不碰 `.git`；
    swap 后所有失败分支回写原 `.git`（指针文件或改名的目录），worktree 不会留下指向
    半成品 session gitdir 的悬空 `.git`；成功 `reason_code` 细分
    `rebuilt_head_preserved` / `rebuilt_head_from_base`，结果带
    `head_source` / `head_sha` / `base_branch` 供降级日志检索。
    """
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
        except Exception:  # noqa: BLE001 - 清理失败不掩盖原始错误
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
    except Exception as e:  # noqa: BLE001 - 已回滚，按失败收口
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
    """Issue #2245（M1/M2）：确保 worktree git 元数据可写；不可写时迁移或降级标注。

    Issue #6293（reland #2701）：失败原因结构化（`reason_code` / `gitdir_mode` /
    `degraded`），迁移失败且原因可重建时**就地重建** gitdir（仅在传入 `base` 时尝试，
    保留工作区文件）；状态可按 worktree 读取（`gitdir_status_for`）。

    Issue #5027：同时收敛 stash 的 Git 上下文——
    - 多 worktree 共享 `refs/stash` 时，把本工作区迁移到会话独立 gitdir（对象仍共享），
      使 push/list/show/pop 同源且不与他工作区串台；
    - stash 元数据不可写/迁移失败时 fail-closed：保持工作区原样、标注 `stash_disabled`
      并给出 `git diff` 存补丁的降级路径，绝不「先清空再失败」。

    Issue #6014：``prefer_session=True`` 时，若 gitdir 落在共享基线（`codebase`）内
    （bare 仓库的 linked worktree admin dir 形态），**无论进程内写探测结果**都先迁到
    工作区内的会话 gitdir。预置会话可能把共享基线卷只读挂载，而进程内 errno 探测
    看不见该差异；只靠探测会让 `FETCH_HEAD`/`index.lock` 在会话内仍报
    `Read-only file system`。迁移失败不阻断，回落到既有探测/降级语义。

    Returns:
        {writable, mode(native|relocated|rebuilt|readonly|missing), gitdir_mode, gitdir,
         common_dir, reason, reason_code, degraded, hint, head_source, head_sha, base_branch}
        （按需追加 stash_isolated/stash_ref/stash_scope 或 stash_disabled/stash_reason）
    """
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
    """只读基线无法 `git worktree add` 时的降级建树：会话可写 gitdir + 共享对象。

    `clone --shared --bare` 只写 refs 与 alternates，不复制对象库；随后 checkout
    写入会话工作区（可写），避免整仓重新 clone。
    """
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
    """任务私有交付 clone 的落点：worktree 的同父级兄弟目录（工作区可写范围内）。

    与 worktree 同级而不是嵌套：嵌套会在 `grape git status` 里表现为未跟踪目录，
    下一轮复用会被 dirty 闸门拒绝。
    """
    return (wt_dir or "").rstrip(os.sep) + _DELIVERY_CLONE_SUFFIX


def _ensure_delivery_origin(dest: str, repo_key: str, token: str = "") -> tuple:
    """把交付 clone 的 `origin` 指回真实远端，返回 `(ok, reason)`（Issue #5198）。

    本地 `clone --shared` 的 origin 是只读基线路径，不能用于 push；复用既有 clone
    时也可能残留旧 origin。set-url 非零退出或 URL 不可解析都算失败——调用方必须
    fail-closed，禁止交付一个 push 必失败的 clone。
    """
    try:
        url = clone_url_for(repo_key)
    except Exception as e:  # noqa: BLE001 - 平台卡缺失等直接判失败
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
    """在交付 clone 中检出/重建目标分支，返回 `(ok, reason)`（Issue #5198）。"""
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
    """Issue #5198：只读 gitdir 场景的任务私有可写 clone 兜底（受支持交付通道）。

    当 worktree 的 gitdir 无法就地迁移成可写（`.git` 位于不可改名的只读子挂载等），
    在 worktree 同父级（工作区可写根内）建立一个任务私有 clone：

    - 优先 `git clone --shared <本地 bare 基线>`（无网络、对象共享、凭据零暴露）；
      本地基线不可用时回落到远端 `clone_url_for()` + 凭据注入；
    - 克隆后把 `origin` 指回真实远端 URL，后续 `grape git push` 走既有凭据注入；
    - 检出/重建目标分支（优先远端同名分支，其次 base 分支）；
    - 落点与 `.git` 均做实写探测，不可写即 fail-closed 返回原因。

    Returns:
        ``{"ok": bool, "dir": str, "gitdir": str, "branch": str, "reason": str, "hint": str}``
    """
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
        except Exception:  # noqa: BLE001 - 基线不可用时回落远端 clone
            base = ""
        if base:
            r = _run_git(["clone", "--shared", base, dest],
                         timeout=git_clone_timeout())
        else:
            try:
                url = clone_url_for(repo_key)
            except Exception as e:  # noqa: BLE001 - 平台卡缺失等直接判失败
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
    """UTC 时间戳（`YYYYmmddTHHMMSSZ`）：隔离目录命名的统一口径。"""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _merge_collided_assets(backup_dir: str, target_dir: str) -> bool:
    """Issue #3482：把迁移备份中的占用物（.skills 等物化产物）合并回重建后的目录。

    逐条目迁移：目标不存在则移入；同名目录递归合并；同名文件以重建后的基线为准
    （追踪文件优先，物化产物不覆盖代码基线）。

    QA 复审修订：「迁移不删除」是红线——只要有条目未能合并（rename 失败 / 同名文件
    冲突未迁走），就**保留备份目录**留证，不再无条件 `rmtree`，避免把没合并的
    物化产物删掉。

    Returns:
        True = 全部合并完成，备份已清理；False = 有条目残留，备份保留（日志给路径）。
    """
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
    """Issue #3482（B）：条目是否为平台可重建产物（清空后可再生）。"""
    if name in _PLATFORM_ASSET_NAMES:
        return True
    return name.startswith(_PLATFORM_ASSET_PREFIXES)


def _is_platform_asset_path(path: str) -> bool:
    """Issue #6063：staged 相对路径整体是否落在平台产物白名单（按路径首段判据）。"""
    p = (path or "").strip()
    if not p:
        return False
    head = p.replace("\\", "/").split("/", 1)[0]
    return _is_platform_asset_name(head)


def stage_linked_worktree_changes(wt_dir: str, session_token: str = "") -> dict:
    """Stage 关联 worktree 改动并剔除平台自产物与敏感/运行时路径。

    Issue #6063：`git add -A` 带 `:(exclude)` 只挡新增暂存，**不会移除已在 index
    的条目**——agent 预先裸 `git add -A` 暂存的 `.git-askpass*` / `.grape-*` 会随真实
    改动混入 commit。故 add 后按平台产物判据显式 `git reset -q` 剔除。

    Issue #6036：合并后本 helper 是 worker/direct 两条 linked-repo 自动提交通道的
    唯一暂存入口，因此同时剔除 GIT_DIR（会话 `.git-session`）、`.grape/` 运行时目录与
    `.grape-sess-*.tok` 等敏感路径，并对剩余暂存 blob 做凭据扫描；命中或扫描失败即
    fail-closed（``ok=False``），调用方必须中止 commit/push。

    Returns:
        ``{"ok": bool, "has_staged": bool, "staged": [真实改动],
           "assets": [平台产物], "reason": str, "hits": [...], "error": str}``
    """
    from src.domains.runtime.engine import worktree_guard as _wtg

    _specs = [f":(exclude){p}*" for p in _PLATFORM_ASSET_PREFIXES]
    _wtg.ensure_workspace_git_excludes(wt_dir)
    _r_add = subprocess.run(
        ["git", "-C", wt_dir, "add", "-A", *_specs],
        capture_output=True, text=True, timeout=60)
    if _r_add.returncode != 0:
        log.warning(f"stage_linked_worktree_changes: git add failed rc="
                    f"{_r_add.returncode} wt_dir={wt_dir}: "
                    f"{(_r_add.stderr or '').strip()[:300]}")
        return {"ok": False, "has_staged": False, "staged": [], "assets": [],
                "reason": "git_add_failed",
                "error": (_r_add.stderr or "").strip()[:300], "hits": []}
    _r = subprocess.run(
        ["git", "-C", wt_dir, "diff", "--cached", "--name-only"],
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
            ["git", "-C", wt_dir, "reset", "-q", "--", *_remove],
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
        ["git", "-C", wt_dir, "diff", "--cached", "--name-only"],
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
    """Issue #3482（B）：`git worktree add` 前处置「目标目录已存在且无 `.git`」。

    判据走 stat（存在/非空/无 `.git`），**不依赖 git 的 stderr 文案**——文案是漏判来源
    （上次残留目录、旧顺序下的物化产物都不在文案白名单里）。分流：

    - 目录不存在 / 为空 → ``action=none``（git 可直接建树，零副作用）；
    - 条目全部命中平台物化产物白名单（``.skills`` / ``.project-info`` / ``.knowledge`` /
      ``_grape_stage2.py`` / ``.git-askpass*`` / ``.grape-*``）→ 清空后重建（``cleared``），
      这些产物由本轮落盘重新生成；
    - 含未知条目（用户文件 / 上一轮受限改动）→ 整体 ``os.rename`` 为
      ``<dir>.stale-<ts>`` 隔离留证（``quarantined``），**不删除**；
    - 处置本身失败（权限/跨设备）→ ``action=failed``，调用方按 workspace 不可用显式失败。

    Returns:
        ``{"action": none|cleared|quarantined|failed, "stale_path": str,
        "unknown": [...], "reason": str}``
    """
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
    """Issue #4353：`git worktree list --porcelain` 的已登记路径集合（realpath）。

    判定「已是本仓合法 worktree」不能只看磁盘上有没有 `.git`：`.git` 指针可以指向
    已被删除的 gitdir（假的可用），而真正的冲突/残留要同时看 base 的登记表。
    """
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
    """Issue #5173：`git worktree list --porcelain` 中 **locked** 登记的 {realpath: reason}。

    porcelain 里 locked 以整行出现（`locked` 或 `locked <reason>`）紧跟在对应
    `worktree <path>` 段之后；按前缀匹配，兼容带/不带 reason 两种输出。
    """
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
    """Issue #5173：仅解锁**当前目标路径**的 worktree 登记（绝不批量解锁）。

    返回 ``{"locked": bool, "unlocked": bool, "reason": str}``。幂等：目标未
    locked 时 unlocked=False 不报错；git 回显 already-unlocked 也视为成功。
    """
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
    """gitdir 是否属于「本仓 + 本工作区」：共享 common dir = base，或会话级 gitdir。

    linked worktree 的 admin dir 里**没有** `objects/`（对象库在 common dir），所以
    这里不能用 `_is_git_dir`（它要求 HEAD + objects）；判据走 `commondir` 解析。
    `_create_worktree_with_session_gitdir` 建的 `.git-session` 是 base 的共享 clone，
    其 commondir 指向自身而不是 base，但仍是本工作区的合法版本库（复用不得清掉）。
    """
    if not gitdir or not os.path.isdir(gitdir):
        return False
    _real = os.path.realpath(gitdir)
    if _real.startswith(os.path.realpath(issue_dir) + os.sep):
        return os.path.isfile(os.path.join(_real, "HEAD"))
    common = git_common_dir(gitdir)
    return bool(common) and os.path.realpath(common) == os.path.realpath(base)


def classify_worktree_target(repo_key: str, base: str, issue_dir: str,
                             token: str = "") -> dict:
    """Issue #4353：`git worktree add` 前判定目标路径，输出可区分、可观测的决策。

    返回 ``{"decision": absent|legal|residual|conflict, "reason", "registered",
    "gitdir"}``：

    - ``absent``：路径不存在 → 直接建树；
    - ``legal``：**本仓的合法 worktree**（`.git` 指向存在且归属本仓的 gitdir，
      含会话级 `.git-session`）→ 复用，不重复 add；
    - ``residual``：路径被上一轮派发的产物占住（无 `.git`，或 `.git` 指向已失效的
      gitdir）→ prune + 安全移走后建树；
    - ``locked_missing``（Issue #5173）：目录已缺失但登记仍存在且 locked → 留证后
      unlock → prune → 重放 add（prune 不回收 locked 登记）；
    - ``conflict``：真冲突（非目录 / `.git` 属于其它仓库 / 无法安全处置）→ 判 failed。
    """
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
        # `.git` 指向**存在但不属于本仓**的 gitdir → 别人的工作树，禁止处置
        out.update(decision="conflict", reason=f"foreign git dir: {gitdir}")
        return out
    out.update(decision="residual",
               reason="stale gitdir pointer" if gitdir else "no .git")
    return out


def _prune_worktree_registrations(base: str, token: str = "") -> int:
    """Issue #4353：`git worktree prune`（失效登记回收），返回移除条数（尽力而为）。

    prune 只清「路径已不存在」的登记：残留目录必须先被移走再来一次，否则登记还在、
    `git worktree add` 仍报 `already exists`（本地实测）。
    """
    r = _run_git(["-C", base, "worktree", "prune", "-v"], token=token,
                 timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        log.warning(f"repogit: worktree prune failed {base}: "
                    f"{(((r.stderr if r is not None else '') or 'git exec failed'))[:200]}")
        return 0
    return sum(1 for line in (r.stdout or "").splitlines()
               if line.strip().lower().startswith("removing "))


def _quarantine_worktree_dir(issue_dir: str, suffix: str = "") -> str:
    """把目标目录整体移走（保留其中 `.skills`/`.project-info` 等会话资产），返回新路径。

    移走而非删除：#3482 的「迁移不删除」红线——残留里可能有上一轮的物化产物与
    未追踪文件，留证优先。移走成功才允许后续 prune 回收登记。
    """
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
    """Issue #4353：`git worktree add` 前的目标路径处置（三条路径各一条结构化日志）。

    Returns:
        ``{"ok": bool, "action": absent|legal|locked_cleaned|residual_cleaned|conflict,
        "stale_path": str, "reason": str, "decision": str, "error_code": str}``
    """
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
    """按首次 add 的同一口径重放一次（detach / --force 复用 / -b 新建）。"""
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
    """Issue #5359：`missing but already registered` 的建树自愈。

    **调用方必须已持有 `_repo_lock(base)`**（与建树/清理同一临界区，prune 不得与
    并发建树/清理竞争）。处置顺序：仅解锁**当前目标路径**的 locked 登记 → prune
    回收失效登记 → **仅重放一次** add。重放仍失败则返回 ``ok=False``，由调用方按
    原始 add 错误报错——真实冲突不进入循环，也不走会话 gitdir 兜底掩盖。

    Returns:
        ``{"ok": bool, "unlocked": bool, "pruned": int, "stderr": str}``
    """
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
    """Issue #5284 续：复用会话工位检出基线前，确保 ``origin/<base>`` 可解析。

    #5284 在**建树/迁移时**把 base 的 remote-tracking refs 拷进会话 gitdir；
    但此前已经存在的 ``.git-session`` 工位没有这些 refs，``git checkout --detach
    origin/<base>`` 会把分支名当路径拒绝（``--detach does not take a path``）。
    这里在检出前补引用，只复制真实存在的 ref，不猜 SHA：

    1. 工位已能解析 → 无需处理；
    2. 用 base 的 ``refs/remotes/origin/<base>`` 写入工位；
    3. 用 base 的 ``refs/heads/<base>`` 写入工位（同时补 remote-tracking 形态）；
    4. 都取不到 → 返回原因，调用方保持原有 failed 口径（不改写错误、不降级）。

    补引用成功返回空串。gitdir 只读时 update-ref 会失败，同样返回原因，随后
    原有 checkout/只读降级路径照旧处理。
    """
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
    """Issue #3482：`git worktree add` 报 already exists 的恢复分支（direct/worker 共用）。

    目标目录被 `.skills` 技能物化产物占用（已存在且无 `.git`）时，worktree add 报
    fatal: '<path>' already exists；此前该错误不匹配只读特征 → 被判 non-readonly
    failure refuse degrade → coding 会话误降级只读。恢复动作（对齐 #711 worker
    修复语义，见 docs/new-version1/coding-worktree-skill-collision.md）：
    1. 把占用目录原子迁移到同父级备份路径（保留物化产物，不删除）；
    2. 重放 worktree add（分支 ref 存在 --force 复用，否则 -b 基于 origin/<base>）；
    3. 成功后把备份中的物化产物合并回新 worktree；
    4. 任一步失败 → 回滚迁移并改走会话级 gitdir（clone --shared）兜底——目标目录
       原样保留产物，`.git` 指针落位后 `inject_git_write_context()` 可正常解析
       gitdir，不再误置 GRAPE_GIT_READONLY。
    """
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
    """Issue #7064：清空检出根与自检标记，避免错挂/冲突/缺失分支残留上一轮值。"""
    for _k in _WORKTREE_ENV_KEYS:
        env.pop(_k, None)
    env["GRAPE_GIT_DIR"] = ""
    env[WORKTREE_DIR_ENV] = ""


def _inject_worktree_env(env: dict, wt: str) -> None:
    """Issue #7064：装配出口单点注入——两变量同指 worktree 根。"""
    root = os.path.abspath(wt) if wt else ""
    env["GRAPE_GIT_DIR"] = root
    env[WORKTREE_DIR_ENV] = root


def worktree_checkout_selfcheck(worktree_dir: str, injected_dir: str = "",
                                token: str = "") -> dict:
    """Issue #7064：装配后断言会话检出根可用（`rev-parse --is-inside-work-tree`）。

    Returns ``{"ok", "state", "inside", "worktree", "injected", "gitdir", "reason"}``：
    - ``state=ok``：注入根上探针返回 true；
    - ``state=recovered``：注入根上探针为 false，但 case 目录自身解析出有效
      worktree（HEAD 存在）——不得判 absent，下游应改用 ``GRAPE_WORKTREE_DIR``；
    - ``state=missing``：case 目录不存在或不是有效 worktree，才是真的缺失。
    """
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
    """Issue #7064：自检结论落成机读 env（ok/recovered/failed）+ 原因。"""
    state = (check or {}).get("state") or "missing"
    env[WORKTREE_CHECK_ENV] = state if state in ("ok", "recovered") else "failed"
    env[WORKTREE_CHECK_REASON_ENV] = (check or {}).get("reason") or ""


def _preset_prompt_block(reason: str, gitdir: str) -> str:
    """Issue #6014：迁移失败但探测报可写时的会话提示（仍可能会话侧只读）。"""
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
    """Issue #5027：stash 被 fail-closed 禁用时的可操作提示块。"""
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
    """Issue #5027：注入 stash 上下文（ref 落点/作用域/禁用标记），保证可观测。"""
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
    """Issue #2245（M2）：会话启动自检 git 写权限，注入只读标记与降级提示。

    - env 注入 `GRAPE_GIT_WRITABLE`（true/false）与检出根 `GRAPE_GIT_DIR` /
      `GRAPE_WORKTREE_DIR`（均指 worktree 根，Issue #7064）；只读时追加
      `GRAPE_GIT_READONLY=true` / `GRAPE_GIT_READONLY_REASON`，为下游 runbook 提供分支判据。
    - Issue #7064：装配后以 `git -C <工作区> rev-parse --is-inside-work-tree` 自检，
      结论落 `GRAPE_GIT_WORKTREE_CHECK`（ok/recovered/failed）；探针 false 但 case
      目录仍是有效 worktree 时标 recovered（不判 absent），真正不可用才降级为缺失。
    - 只读时向 prompt 追加可操作提示块（不重试 git 写、输出只读结论等）。
    - 非 git agent / worktree 不存在 → 原样返回（零副作用）。

    Issue #3752：**先判 CWD 归属再判写权限**——工作目录挂在其它仓库时，写权限探测没有
    意义（外仓可能完全可写），且这里若不拦住，agent 会在 foreign repo 上跑 git，凭据注入
    返回 403 repo scope mismatch，被误读成「仓库没配凭据」。此时只注入
    `GRAPE_GIT_REPO_MISMATCH*`，不置 `GRAPE_GIT_READONLY*`。
    """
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
            except Exception as _lease_e:  # noqa: BLE001 - 对齐失败不阻断会话
                log.warning(f"repogit: align push lease baseline failed {wt}: {_lease_e}")
            return prompt + _stash_prompt_block(status) + _preset_block, status
        if status.get("mode") == "missing":
            env.pop("GRAPE_GIT_READONLY", None)
            env.pop("GRAPE_GIT_READONLY_REASON", None)
            env.pop("GRAPE_GIT_READONLY_REASON_CODE", None)
            env["GRAPE_GIT_WORKSPACE_MISSING"] = "true"
            env["GRAPE_GIT_WORKSPACE_MISSING_REASON"] = status.get("reason") or ""
            # 缺失时不得把无效路径当作检出根交给下游（check 标记保留 failed 供观测）。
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
        except Exception as _fb_e:  # noqa: BLE001 - 兜底失败不得掩盖只读结论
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
    """Issue #4353：把 git 写权限自检结果翻成**一条口径统一**的日志（direct/worker 共用）。

    返回 ``(level, message)``。硬约束：``refuse degrade``（mode=conflict）与
    ``read-only mode marked`` 互斥——冲突/工作区缺失只说事实 + error_code，只有真正
    「gitdir 存在但不可写」才标 read-only，杜绝「拒绝降级后又标只读继续跑」。
    """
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
# Issue #7496：实时分支 tip 与 pulls get head.sha 受控复核后仍分叉且实际检出 head
# 不在权威 tip 上——这是真实分叉，拦截并输出证据链，区别于快照滞后。
DELIVERY_REASON_HEAD_DIVERGED = "delivery_head_diverged"

DELIVERY_ALTERNATIVE_KIND_ENV = "GRAPE_DELIVERY_ALTERNATIVE_KIND"
DELIVERY_HEAD_CHECK_ENV = "GRAPE_DELIVERY_HEAD_CHECK"
DELIVERY_DEGRADED_REASON_ENV = "GRAPE_DELIVERY_DEGRADED_REASON"

# Issue #6807：对齐不可行时的整树物化兜底。物化目录与实测 sha 进任务 context，
# 消费侧在该树上直接复算，不把「按文件 API 读」当作终点。
DELIVERY_TREE_ENV = "GRAPE_DELIVERY_TREE"
DELIVERY_ALIGN_ENV = "GRAPE_DELIVERY_ALIGN"
DELIVERY_ALIGN_ALIGNED = "aligned"
DELIVERY_ALIGN_READONLY = "readonly"
DELIVERY_ALIGN_DIRTY_SKIP = "dirty_skip"
DELIVERY_ALIGN_NO_WORKTREE = "no_worktree"
DELIVERY_ALIGN_UNVERIFIED = "unverified"
# dirty 工作区无法 checkout，但物化树已按被审 head sha 产出——结论比只读/未核验强，
# 用独立 head_check 值区分「树可信但工位有本地改动」。
DELIVERY_HEAD_CHECK_DEGRADED_DIRTY = "degraded_dirty"
DELIVERY_TREE_MANIFEST = ".grape-delivery-tree.json"


def _delivery_tree_dir(wt_dir: str, sha: str) -> str:
    """物化目录：与工位同级的 `delivery-tree/<sha12>`（工位只读时其父目录仍可写）。"""
    parent = os.path.dirname((wt_dir or "").rstrip("/"))
    if not parent:
        parent = tempfile.gettempdir()
    return os.path.join(parent, "delivery-tree", (sha or "")[:12])


def _tree_rel_path(base: str, raw) -> str:
    """tree 条目 → 相对仓库根路径（兼容单层返回 name 与全路径两种形态）。"""
    path = str(raw or "").replace("\\", "/").strip("/")
    if not path:
        return ""
    if base and (path == base or path.startswith(base + "/")):
        return path
    return (f"{base}/{path}" if base else path).strip("/")


def _safe_tree_target(root: str, rel: str) -> str | None:
    """把相对路径拼到物化根内；绝对路径/`..` 逃逸一律拒绝（树内容不可信）。"""
    norm = os.path.normpath(rel or "")
    if not norm or norm == "." or os.path.isabs(norm) or norm.split(os.sep)[0] == "..":
        return None
    target = os.path.normpath(os.path.join(root, norm))
    if not (target == root or target.startswith(root + os.sep)):
        return None
    return target


def _git_blob_sha(data: bytes) -> str:
    """git blob 对象 id：sha1("blob <len>\\0" + bytes)，用于校验落盘内容与树条目一致。"""
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _write_delivery_git_head(root: str, sha: str) -> str:
    """写 detached HEAD 元数据，使消费侧 `git rev-parse HEAD` 读出被审提交 sha。

    HEAD 由本函数写入，rev-parse 必然回显该值——它是消费侧读 ref 的便利元数据，
    不是完整性证据；完整性由 :func:`_walk_materialize_tree` 的内容度量给出。
    """
    git_dir = os.path.join(root, ".git")
    os.makedirs(git_dir, exist_ok=True)
    # git 以 objects/refs 判定「这是仓库」；缺任一目录时 rev-parse 报
    # `not a git repository`。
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
    """把 PR head 整树物化到可写目录（Issue #6807 单命令物化核心）。

    取树路径 = VCS tree/blob API 递归（GitCode/GitHub 方言）；不要求目标目录、
    也不要求任何既有工位 gitdir 可写。每个落盘文件的内容按 git blob 对象 id
    校验（必须等于树条目 sha），可信度来自内容度量而非自写的 HEAD。

    Returns:
        {"ok", "sha", "dir", "files", "bytes", "content_digest", "skipped",
         "content_verified", "measured_sha", "reason", "live_head_sha",
         "head_drift"}
    """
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
        # 无凭据无法走 VCS API：显式诊断，不在调用侧伪装成物化成功。
        out["reason"] = "no_token"
        return out
    # 当前 PR head 复核（不改变本次物化目标，只把漂移显式带出）。幂等早退也要带出。
    if str(pr_number or "").strip():
        try:
            live = resolve_pr_head_from_api(repo_key, pr_number, token=token)
        except Exception:  # noqa: BLE001 - 复核失败不阻断物化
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
    except Exception as e:  # noqa: BLE001 - 客户端装配失败按物化不可用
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
    except Exception as e:  # noqa: BLE001 - 任何物化失败都清理临时目录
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
    """对齐不可行时产出整树物化并把路径/诊断交给 delivery_info（Issue #6807）。

    只有内容度量通过（``content_verified``）才导出树；未通过时 ``tree`` 为空且
    ``align=unverified``，消费侧据此显式取证，不会在未校验的树上出结论。
    """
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
    """递归 VCS tree（单层 + 子树 sha），blob 经 blob API 按字节落盘并校验内容。

    失败一律抛错：上游 ``error`` / ``truncated`` / 非 list、路径逃逸、blob 内容
    与条目 sha 不符都不得静默跳过——跳过会把残缺树交给消费侧。
    """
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
                # 测试替身/旧客户端只接受 sha：退化为单次全量读取。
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
                    stats["skipped"] += 1  # submodule/commit 条目不是树文件内容
                    continue
                if not rel or not entry_sha:
                    raise RuntimeError(f"tree entry missing path/sha: {e!r}"[:300])
                target = _safe_tree_target(root, rel)
                if target is None:
                    raise RuntimeError(f"unsafe tree path rejected: {rel!r}")
                blob_items.append((rel, entry_sha, e.get("size"),
                                   str(e.get("mode") or ""), target))
            if blob_items:
                # B2: 并发命名常量——max_workers=8 与项目内众数对齐（仓内同类先例 5 处，五源：
                #   local_probe.py:170, repos.py:461, repogit.py:8846（本处），
                #   test_1770:215, test_1667:305）；
                #   Python concurrent.futures 官方默认 min(32, os.cpu_count()+4)
                #   (https://docs.python.org/3/library/concurrent.futures.html#ThreadPoolExecutor)，
                #   env GRAPE_LEDGER_MAX_WORKERS 可覆盖。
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
    """只读 gitdir 无法刷新检出时的显式降级记录（Issue #4842 R2/J1）。

    区分两种形态（QA R2）：

    - 目标对象**不在本地**（fetch 被只读阻断）：``git show <sha>:<path>`` 必然
      取不到内容，替代读取必须走 VCS API ``ref=<sha>``
      （``read_file_at_ref_via_api``）；
    - 目标对象**已在本地**、仅 checkout 被只读阻断：``git show`` /
      ``read_file_at_sha`` 可用。
    """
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
    """检测方（qa）工作区按被审 PR head sha 对齐 + 一致性校验（Issue #4842）。

    检出锚点从「分支名」改为「PR head sha」：
    1. 优先用派发侧注入的 ``delivery_sha``；缺失且带 PR 号时从 `pulls get` 取
       head.sha / head.ref（A2A payload 可能只有 pr_number）。
    2. 目标 sha 不在本地时先 fetch（sha → head ref → `refs/pull/<n>/head`），
       再 checkout --detach 对齐。
    3. `worktree_guard.verify_inspector_head` 校验 HEAD == head.sha；不一致即显式
       失败（``WorkspaceBaselineError``），禁止在旧树上静默产出 finding。
    4. 只读 gitdir（#4307/#4800）无法 fetch/checkout 时显式降级告知，并给出按 head
       sha 取文件/取树的替代方式（``read_file_at_sha``），保留只读语义。
    5. `pulls get` 抖动（有界重试后仍失败）显式标记 ``degraded_unverified`` 并写回
       ``pr_query_failed``，不以分支 tip 自洽冒充 verified（Issue #4842 J7）。

    Issue #5981（入队→执行竞态）：**执行前以 pulls get 的 head 为准**重新核对锚点。
    带 PR 号时即使有派发侧注入的 ``delivery_sha`` 也重取当前 head，作为唯一执行锚点；
    注入锚点与当前 head 不一致 = head 漂移，记录漂移事件并把工作区/交付 env 同步到
    当前 head 后继续。无法对齐到执行时 head（非只读）时抛出带 ``anchor`` 的
    ``WorkspaceBaselineError``（``anchor_fallback=True``），由调用方重派一次 / 兜底回帖。

    非 PR 的检测方工位（无 delivery_sha / pr_number）保持既有分支解析行为，仅在
    能解析出 sha 时对齐，不引入新的阻断。

    Issue #5139 S6 ``branch_missing=True``：调用方已用实时远端分支列表确认交付
    分支不存在（工作区改检出基线）时，禁止再用 ``origin/{branch}``（bare mirror
    未 prune 的陈旧远端 ref）解析交付 sha，否则会把缺失分支 align 成「已交付」。
    此时只认可显式 ``delivery_sha`` / ``delivery_ref``（如有），无则不平齐。
    """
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
        # 执行前重取 pulls head（辅助证据）与实时分支 tip（权威基准，Issue #7496）。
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
                except Exception as _te:  # noqa: BLE001 - tip 取数失败显式留痕
                    log.warning(
                        f"repogit delivery branch tip unresolved issue={issue_num} "
                        f"pr=#{pr_number}: {_te}")
                    return {}

            def _recheck_sources():
                _tip2 = _read_live_tip()
                try:
                    _pulls2 = resolve_pr_head_from_api(
                        repo_key, pr_number, token=token, attempts=1) or {}
                except Exception as _pe:  # noqa: BLE001 - 复核失败保留原辅助证据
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
                # 权威 tip 取不到：显式留痕并退回辅助证据，不把未核验锚点当作 via tip。
                log.warning(
                    f"repogit delivery head reconcile tip unresolved issue={issue_num} "
                    f"pr=#{pr_number} pulls_head={_live_sha[:12] or '-'} "
                    f"(fallback to pulls head, not cross-checked)")
            elif _reconcile["pass"]:
                _authority_sha = (_reconcile["authoritative_sha"] or _live_sha).strip()
                if _reconcile["status"] == _ra.HEAD_RECONCILE_PULLS_LAG:
                    # 实际 head 已在权威 tip 上，pulls 只是滞后快照：不能伪标 API 权威。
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
        """构造带锚点兜底字段的基线错误。

        期望锚点 = 入队/派发时锚点（injected，缺失时用 expected）；
        实际 = 执行时 pulls head（live，已解析时）否则工作区 HEAD。
        ``actual_head`` 参数仍作为基线错误对象的 actual_head（工作区 HEAD）保留。
        """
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

    # Issue #6807：无工作树（云沙箱/未物化仓）不静默停在基线——按被审 head sha
    # 整树物化并把路径/诊断交给交付 env。`worktree_head_sha` 同时作为判定口，
    # 避免把「测试替身给了 HEAD、但目录无 .git」的既有对齐用例误判成无工作树。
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
                # Issue #6807：只读工位按被审 sha 整树物化兜底。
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
            # Issue #6807：未核验也不把「按文件 API 读」当终点——按已知 sha 物化
            # 整树并显式标注 unverified（树内容可用，head 核验状态不冒充 verified）。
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
    except Exception as e:  # noqa: BLE001 - 校验自身异常按不一致处理
        head_check = {"ok": False, "reason": "head_check_error", "message": str(e),
                      "head_sha": new_sha}
    # Issue #6807：脏工作区无法 checkout，物化树由 VCS API 产出，dirty_skip 带出
    # 显式 tree/align 诊断而不是抛基线错误。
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
            # Issue #6807：只读状态下仍按被审 sha 物化整树，与其他只读分支同口径。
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
    # Issue #5981：把执行时锚点/漂移结论写回 delivery_info（下游 env 装配与事件留痕消费）。
    _info["anchor_expected_sha"] = injected
    _info["anchor_actual_sha"] = sha
    _info["anchor_drift"] = bool(anchor.get("anchor_drift"))
    _info["anchor_redispatch_count"] = int(anchor_attempt or 0)
    # Issue #7496：把 head 对账结论与证据链（两 sha/来源/时间）写回交付信息，供审计。
    if anchor.get("head_reconcile"):
        _info["head_reconcile"] = anchor.get("head_reconcile")
    if anchor.get("head_evidence"):
        _info["head_evidence"] = dict(anchor.get("head_evidence") or {})
    # Issue #6513：把 head 的真实来源交给下游 env 同步，避免未核验锚点/分支 tip
    # 被标注成执行时 pulls.get 权威值。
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
            except Exception as _ae:  # noqa: BLE001 - 归档守卫异常一律拒绝重置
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
    """PR 触发的 coding 工位按被审 PR head sha 同步并就绪校验（Issue #6038）。

    - head sha 来源：派发注入的 ``delivery_sha``（GRAPE_REVIEW_HEAD_SHA）优先，
      缺失时用 ``pr_number`` 调 ``pulls get`` 补取 head.sha/head.ref；
    - 先确保 head 提交在本地可用（sha → head ref → ``refs/pull/<n>/head``）；
    - 干净工位 ``reset --hard`` 到 head.sha（保留 PR 维度本地分支，供继续提交）；
    - 校验 HEAD == head.sha：非只读不一致/不可刷新显式抛 WorkspaceBaselineError，
      禁止在无 PR 提交的分支上静默开工；只读 gitdir 显式降级（#2245）。
    """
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
    except Exception as e:  # noqa: BLE001 - 校验自身异常按不一致处理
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
    """本地分支相对 origin/<base> 的分叉状态（复用判据用）。

    sre/qa 这类「检测-发布」环节不应继承 coding 未合并的本地提交：一旦本地
    `feat/issue-N` 既 ahead 又 behind，闸门必判 diverged，任务在 2 秒内失败且
    agent 从未启动（见 #92017 同类现场）。复用前先量化，再决定是否对齐基线。

    Returns:
        {exists, ahead, behind, pushed}；判不出时 ahead/behind 为 -1。
        - pushed: 本地 tip 已包含在 origin/<branch>（提交推过，重置不丢东西）。
    先 fetch origin <base> 刷新判据；fetch 失败（只读 gitdir/离线）沿用已有 refs。
    """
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
        except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
            pass
    remote = _run_git(["-C", base, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}"], token=token)
    if remote is not None and remote.returncode == 0 and (remote.stdout or "").strip():
        anc = _run_git(["-C", base, "merge-base", "--is-ancestor",
                        f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"], token=token)
        st["pushed"] = anc is not None and anc.returncode == 0
    return st


def _preserve_diverged_branch(base: str, branch: str, issue_num, token: str = "") -> str:
    """把分叉本地分支的 tip 存进 `refs/grape-preserved/issue-N-<sha12>`。

    重置分支前必须先落这个 ref，保证「不复用」不会变成「删工作」。
    """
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
    """返回检出 `refs/heads/<branch>` 的 worktree 路径；无人检出 → ""。

    探测失败（git 异常）→ ``None``，与「无人检出」区分，调用方可据此 fail-closed。
    """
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
    """把本地分支重置到 origin/<base>（调用前须已 _preserve_diverged_branch）。

    分支可能仍被其它 agent 的 worktree 检出（`git branch -f` 报
    「cannot force update the branch ... checked out at <path>」）：此时旧 tip 已落
    preserved ref，先把该 worktree detach 到它自己的 HEAD（不动其工作树内容、不改写
    分支），再重试一次重置——否则检测/发布类建树会复用带作者类未合并提交的分叉分支。
    """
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

# 分叉自愈计数（进程内累计；观测/单测用只读视图，跨进程聚合交给日志采集侧）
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
    """#4410：分叉自愈/空仓播种相关计数的只读快照（测试与观测用，不参与判定）。"""
    with _WORKSPACE_METRICS_LOCK:
        return dict(_WORKSPACE_METRICS)


def _reset_workspace_metrics_for_tests() -> None:
    with _WORKSPACE_METRICS_LOCK:
        for _k in _WORKSPACE_METRICS:
            _WORKSPACE_METRICS[_k] = 0


def note_baseline_escalated() -> None:
    """#4410：升级人工计数（service 层升级成功后调用；与 workspace_metrics() 同源）。"""
    _metric_bump("baseline_escalated")


def _precheck_behind_threshold(override=None) -> int:
    """派发前预检的 behind 阈值（`GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD`，默认 50）。"""
    if override is not None:
        try:
            return max(1, int(override))
        except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
            pass
    try:
        return max(1, int(os.environ.get("GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD", "")
                          or _PRECHECK_BEHIND_DEFAULT))
    except (TypeError, ValueError):
        return _PRECHECK_BEHIND_DEFAULT


def _preserve_tip_ref(work_dir: str, issue_num, token: str = "") -> dict:
    """把 work_dir 当前 HEAD 的 tip 存进 `refs/grape-preserved/issue-N-<sha12>`。

    rebase 会改写本地历史（未推送提交的 sha 全变），因此**必须先落这个 ref**：任何
    后续失败都能按 ref 取回旧树，自愈不会变成「删工作」。同 sha 幂等（同 ref 同值）。
    """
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
    """#4410：作者类分叉工作区自愈对齐（preserve 旧 tip → rebase → 校验 behind==0）。

    只在工作区**干净**时动手（脏树 rebase 会带着改动冲突或丢失，直接保留旧树交给上层）；
    rebase 冲突 → `rebase --abort` 回退到 preserve 的旧 tip（保留旧树）；成功后必须校验
    `HEAD...origin/<base>` 的 behind 归零，不达标按失败处理（不允许「对齐了但仍在基线后」）。

    ``expected_branch`` 非空时先校验当前 HEAD 所在分支 == 期望分支：残留/借用/分支不符的
    工位不得按「期望分支的分叉计数」被 rebase（那会改写另一条分支）。detached HEAD 同样按
    ``no_branch`` 失败，由上层复用闸门拒绝并重建。

    Returns:
        {ok, reason, preserved, old_sha, head_sha, ahead, behind, source}
        reason ∈ {"", "no_workdir", "no_branch", "dirty", "preserve_failed",
                  "rebase_conflict", "head_not_aligned", "rebase_failed"}
    """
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
    # 3) 校验：behind 必须归零（对齐成功的唯一客观判据）
    rel = _run_git(["-C", work_dir, "rev-list", "--left-right", "--count",
                    f"HEAD...origin/{base_branch}"], token=token)
    if rel is not None and rel.returncode == 0:
        try:
            _a, _b = (rel.stdout or "").split()[:2]
            out["ahead"], out["behind"] = int(_a), int(_b)
        except (ValueError, IndexError):  # best-effort: fallback parse/default value, main path continues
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


def precheck_baseline_alignment(repo_key: str, agent_type: str, issue_num, base_branch: str,
                                base: str = "", work_branch: str = "", token: str = "",
                                threshold=None, work_dir: str = "", pr_number="",
                                task_id: str = "", event_seq=None) -> dict:
    """#4410：派发前预检——比较 `origin/<baseline>` tip，behind 超阈值先对齐再派。

    - inspector（qa）工作区 HEAD 按交付 sha 对齐、**不走基线闸门**（另两处接入点同口径），
      预检同样直接 not_needed，绝不 rebase/ff qa 工位分支；
    - fetch 由 `_branch_vs_baseline` 负责（只读 gitdir 时沿用已有 refs）；
    - 分支按 `_issue_branch(issue_num, pr_number)` 解析：PR 维度工位用 pr 分支判定，
      与建树/闸门口径一致；
    - behind 未超阈值 / 分支不存在 → 不动手，返回 not_needed；
    - ahead==0 → 直接重置到基线（无本地提交可丢），日志 `workspace.precheck_aligned mode=ff`；
    - ahead>0 且给定 work_dir → preserve + rebase，日志 `workspace.precheck_aligned mode=rebase`；
    - ahead>0 但没有工作区（分支 ref 尚无 worktree）→ 记 skipped，交给建树路径对齐。

    Returns:
        {ok, action, reason, ahead, behind, threshold, aligned}
        action ∈ {"not_needed", "aligned", "skipped", "failed"}
    """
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
    """读取裸仓 HEAD 的符号引用目标（如 `refs/heads/main`）；读不到返回空串。"""
    r = _run_git(["-C", base, "symbolic-ref", "-q", "HEAD"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def _repair_branch_candidates(base: str, preferred: str, token: str = "") -> list:
    """候选修复分支名：优先基线，其次任一远端分支，再任一本地分支（去重保序）。"""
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
    """确保 `refs/heads/<branch>` 存在（缺则从 origin 建）；返回错误串，成功空串。"""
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
    """校验裸仓 HEAD 位于 `refs/heads/*`，非法则修到可用分支（Issue #3923）。

    Returns:
        {"ok", "previous", "current", "repaired", "branch", "detail"}
        ok=False 只表示「修不了」（如仓库无任何分支），调用方据此决定是否继续建树。

    为什么要自愈而不是只报错：HEAD 指到 `refs/remotes/*` 是**本机裸仓的陈旧状态**，
    仓库本身完好（远端分支齐全），修一行即可恢复；不自愈就会让该机所有新建树任务
    持续失败，且失败被误归因成凭据问题（Issue #3923 的现场形态）。
    """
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
    """失败现场的键：有 Issue/Agent 时按三元组隔离，避免并发任务互相覆盖。"""
    if issue_num or agent_type:
        return f"{repo_key}|{issue_num or ''}|{agent_type or ''}"
    return repo_key


def worktree_last_failure(repo_key: str, issue_num=None, agent_type: str = "") -> dict:
    """取最近一次建树失败现场（按 (repo, issue, agent) 优先，回落 repo；无记录空 dict）。

    Issue #3923 审查：仓级兜底记录不 pop，同仓并发任务都要能读到同一份现场；
    这里用 TTL 收敛，避免很久以前的仓级失败被后来的任务当成当前原因。
    """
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
    """记录一次「拒绝降级」（非只读失败 → 任务必须 failed，不标只读）。

    ``code`` 缺省时落显式未分类码（Issue #6785）：调用方漏传具体码时不得借用
    冲突码，否则「基线失败后的拒绝降级」会被误记成真工作区冲突。
    """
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
    """取本轮的「拒绝降级」状态（过期/不存在 → 空 dict）。"""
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
    """记录「无可校验基线」失败（#5056）：稳定 error_code + 失败现场 + 日志。"""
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
    """清除建树失败现场（建树入口/成功后调用）。

    传 issue_num/agent_type 时只清该三元组（并发任务互不影响）；
    只传 repo_key 时清该仓全部记录；都不传则全清。
    """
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
    """本地 bare 基线是否已有远端分支：True/False 可用，None = 基线不存在或探测失败。

    为什么需要：`worktree add origin/main` 失败有两类完全不同原因 ——
      · 空仓（远端 0 分支）：凭据再好也建不出树；
      · 凭据缺失：取不到 token，mirror refs=0。
    只看 token 是否为空会把前者也归因成凭据问题（Issue #21 第一层就是空仓）。
    """
    try:
        base = repo_base_dir(repo_key)
    except Exception:  # noqa: BLE001
        return None
    return _probe_origin_refs(base, token="")


def worktree_credential_error(repo_key: str, token_result=None,
                              failure_scene=None) -> str:
    """建树失败后的凭据归因（Issue #3713）：返回 `<code>: <message>`，否则空串。

    为什么需要：token 取空 → mirror refs=0 → `git worktree add` 失败 → 平台只看得到
    「git dir not found」→ `GRAPE_GIT_WRITABLE=false` → agent 自述「git 元数据只读」、
    零交付仍 completed（与 #3711 同一条收口通道）。凭据才是真因时，必须把
    **分类（stage）** 带进任务错误，而不是渲染成 git 只读。

    判据（只做归因，不改既有语义）：
      · 凭据可用（token 非空）→ 返回空串：建树失败原因在 git 侧，走原告警路径；
      · 凭据不可用           → 返回 `credential_<stage>`，stage ∈ 选择器的分类枚举，
                              无 rc 行且全链为空时用 not_configured。

    Issue #3923 收敛：只有「归因**跑完了**且结论是没凭据」（attribution=no_credential）
    才允许落 `credential_not_configured`。worker 进程没有装配层（`vcs_provider`
    端口未绑），归因本身不成立（unavailable/unattributed）→ 返回空串，由
    `worktree_failure_error()` 如实透传 git 原文与失败阶段。这样「归因不可用」与
    「确实无凭据」在任务错误与日志中可区分。

    `token_result`：调用方已跑过一次 `resolve_exec_token` 时传入，避免单次阻断
    把同一条凭据链重复解析（Issue #3923 审查 Optional）。

    `failure_scene`：本任务已记录的失败现场（`worktree_last_failure` 的结果）。
    空仓断言只在「**没有** repo_base 阶段现场」时成立——fetch/init 失败本身就会
    让本地 `refs/remotes/origin` 为 0，此时空仓是失败的**结果**而非原因，再报
    `empty_repo` 会把 401/网络原文抹掉（Issue #3923 复审 Required）。
    """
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
    except Exception as e:  # noqa: BLE001 - 归因失败不得反过来打断任务
        log.warning(f"repogit: credential attribution failed {repo_key}: {e}")
        return ""
    if getattr(sel, "token", ""):
        return ""
    stage = getattr(sel, "stage", "") or ""
    attribution = getattr(sel, "attribution", "") or ""
    if not stage and attribution in (CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                                     CREDENTIAL_ATTRIBUTION_UNATTRIBUTED):
        # 归因不可用/未归因：这是「查不了」，不是「没有」。不得落 not_configured。
        log.warning(f"repogit: credential attribution {attribution} for {repo_key}: "
                    f"{getattr(sel, 'attribution_detail', '') or '-'}")
        return ""
    stage = stage or "not_configured"
    hint = _CREDENTIAL_STAGE_HINTS.get(stage, "凭据不可用")
    return (f"credential_{stage}: {hint}；建树取 token 为空，本轮无法 clone/fetch")


def _worktree_error_code(fail: dict, refused: dict) -> str:
    """建树失败 error_code 的单一取舍：阶段码（根因）优先，缺失时回落到拒绝降级码。"""
    stage_code = str((fail or {}).get("error_code") or "").strip()
    if stage_code:
        return stage_code
    return str((refused or {}).get("code") or "").strip()


def worktree_failure_error(repo_key: str, issue_num=None, agent_type: str = "",
                           token_result=None, failure_scene=None) -> str:
    """建树失败的错误面（Issue #3923）：凭据归因成立才报凭据，否则透传 git 原文。

    worker 侧不做 repo token 归因（无装配层），因此这里的主路径是「如实上报」：

      `<stage>: <阶段事实措辞>: <git stderr 原文>`（含 HEAD 修复结果）

    只有 `worktree_credential_error()` 明确归因为凭据问题（或空仓）时才返回
    `credential_<stage>` / `empty_repo`。无失败现场返回空串（保持既有告警路径）。

    `token_result`：调用方已解析过凭据链时传入，凭据归因与归因备注复用同一结果，
    单次阻断只解析一次（Issue #3923 审查 Optional）。

    `failure_scene`：调用方已读过的失败现场，传入即不再重复读（也便于先读现场
    再问凭据的次序在单一入口处可见，Issue #3923 复审 Required）。
    """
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
    except Exception as e:  # noqa: BLE001 - 注释性信息失败不得打断错误上报
        log.warning(f"repogit: worktree failure attribution note failed {repo_key}: {e}")
    _refused = degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type)
    _code = _worktree_error_code(fail, _refused)
    if _code:
        parts.append(f"error_code={_code}")
    return "；".join(parts)


def worktree_add_error_code(stderr: str) -> str:
    """`git worktree add` 失败原文 → 稳定错误码（Issue #6132）。

    磁盘/容量类（ENOSPC / EDQUOT / EIO）→ `WORKSPACE_NO_SPACE`；其余仍按真冲突
    口径归 `WORKSPACE_WORKTREE_CONFLICT`。二者可区分，便于大盘按阶段/容量聚合。
    """
    if capacity_errno_reason(stderr):
        return WORKSPACE_NO_SPACE
    return WORKSPACE_WORKTREE_CONFLICT


def worktree_failure_code(repo_key: str, issue_num=None, agent_type: str = "") -> str:
    """建树失败的结构化 error_code（Issue #5006 / #6785 统一入口）。

    与错误面同源（`_worktree_error_code`）：失败现场的阶段码（repo_base 的
    GIT_FETCH_TIMEOUT/NETWORK/DISK/凭据码）是根因，优先于本轮「拒绝降级」的
    code（真冲突或未分类）；阶段码缺失时才回落到拒绝降级码，都没有则空串
    （沿用既有告警路径）。
    """
    fail = worktree_last_failure(repo_key, issue_num=issue_num, agent_type=agent_type)
    refused = degrade_refused(repo_key, issue_num=issue_num, agent_type=agent_type)
    return _worktree_error_code(fail, refused)


def _ensure_repo_base_with_context(repo_key: str, token: str, issue_num, agent_type: str,
                                   no_progress_task: dict | None = None,
                                   event_seq=None, work_branch: str = "",
                                   resolution_out: list | None = None) -> str | None:
    """调用 ensure_repo_base 并传递 #5006/#5056 上下文；兼容仅接受旧签名的注入/测试替身。"""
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
    except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
        pass
    return ensure_repo_base(repo_key, token, issue_num=issue_num,
                            agent_type=agent_type, **kwargs)


def _auto_reset_delivery_workspace(repo_key: str, agent_type: str, issue_num,
                                   token: str = "", pr_number="", task_id: str = "",
                                   event_seq=None, detail: str = "") -> dict:
    """Issue #6096：交付 head 不可刷新时，在进程内消费 workspace reset 恢复动作。

    与 ``POST /api/issues/{issue_id}/workspace/reset`` **同源动作**
    （``cleanup_issue_worktree``：先归档未推送改动，再移除工位），但必须在进程内执行：
    任务会话 token（tk_）没有 ``user_scope``，直接回调该管理端点会 403；进程内调用
    才能在无提权的前提下自动恢复。返回 ``{"ok", "removed", "reason"}``——失败
    （归档守卫拒绝/移除失败）时调用方保持 fail-closed，不伪造恢复成功。
    """
    out = {"ok": False, "removed": False, "reason": ""}
    try:
        removed = cleanup_issue_worktree(
            repo_key, agent_type, issue_num, token=token,
            reason=DELIVERY_REASON_UNREFRESHABLE, task_id=task_id,
            pr_number=pr_number)
    except Exception as e:  # noqa: BLE001 - 恢复失败由调用方保持终态，不新增失败点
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
        except Exception as e:  # noqa: BLE001 - 审计标注失败不得反过来成为新失败点
            log.debug(f"repogit delivery recovery event log failed seq={event_seq}: {e}")
    return out


def _handle_reuse_baseline_checkout_failure(
        repo_key: str, agent_type: str, issue_num, issue_dir: str, base: str,
        branch: str, base_branch: str, delivery_branch: str, delivery_info,
        task_id: str, token: str, pr_number="", co_err: str = "") -> dict:
    """复用基线 checkout 失败的三种处置：在飞竞态 / 真脏重建 / 只读降级。

    Issue #6118：命中 ``would be overwritten by checkout`` 时先判断是否同工位
    另有在飞任务（租约或同 Issue 同 PR 的 DB 兄弟任务）——是则竞态 fail-closed
    保留现场；否则按真脏树损坏存档 + 重建。非 checkout 冲突按只读/普通失败处置。
    """
    if _is_checkout_would_overwrite(co_err):
        if workspace_in_flight(issue_dir, repo_key, issue_num, agent_type,
                               exclude_task_id=task_id, pr_number=pr_number):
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
                                   pr_number="") -> dict:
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
                           exclude_task_id=task_id, pr_number=pr_number):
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
            pr_number=pr_number, co_err=_co_err)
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
                          _baseline_recovery_attempted: bool = False) -> str | None:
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
            no_progress_task=no_progress_task, event_seq=event_seq)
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
                _baseline_recovery_attempted=_baseline_recovery_attempted)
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
    """Issue #6500：对可自愈的基线失败尝试一次就地重建，成功返回工作区目录。

    决定（只读）→ 执行（存档/重置/重放/校验）分离；只在决定为 ``reset_replay`` 且执行
    ``ok`` 时返回目录，否则返回 None 由调用方原样上抛（fail-closed）。恢复期间持有
    仓库锁，与建树/清理串行，避免与后台回收竞争。
    """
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
    except Exception as e:  # noqa: BLE001 - 决定失败按不可自愈处理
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
    except Exception as e:  # noqa: BLE001 - 执行异常按失败上抛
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


def _ensure_issue_worktree_impl(repo_key: str, agent_type: str, issue_num, token: str = "",
                          work_branch: str = "", task_id: str = "",
                          strict_override=None, delivery_branch: str = "",
                          delivery_info=None, pr_number="",
                          delivery_sha: str = "", delivery_ref: str = "",
                          strict_delivery: bool = True,
                          author_pr_head: bool = False,
                          no_progress_task: dict | None = None,
                          event_seq=None) -> str | None:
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
    except Exception as e:  # noqa: BLE001 - 失败已记录，按不可建树处理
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
    _pr_head_ref = (delivery_ref or "").strip()
    _pr_head_sha = (delivery_sha or "").strip()
    _pr_head_reason = ""
    _pr_head_mode = False
    _pr_head_available = None
    _pr_head_unresolved_hint = ""
    if _pr_dir_key(pr_number) and strict_delivery and not is_inspector_agent(agent_type):
        _pr_head_available = True
        if not _pr_head_sha:
            _prh = resolve_pr_head_from_api(repo_key, pr_number, token=token)
            _pr_head_sha = (_prh.get("sha") or "").strip()
            _pr_head_ref = _pr_head_ref or (_prh.get("ref") or "").strip()
            _pr_head_reason = _prh.get("reason") or ""
        if not _pr_head_sha:
            _pr_head_available = False
            _pr_head_reason = _pr_head_reason or "pr_head_unresolved"
    _pr_head_ref = _pr_head_ref.strip()
    if _pr_head_ref.startswith("refs/heads/"):
        _pr_head_ref = _pr_head_ref[len("refs/heads/"):].strip()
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
    except Exception as _pfe:  # noqa: BLE001 - 预刷新失败沿用已有 refs
        log.warning(f"repogit baseline prefetch failed {repo_key} base={base_branch}: {_pfe}")
    with _repo_lock(base):
        try:
            if _pr_head_mode and not _object_reachable(base, _pr_head_sha, token=token):
                _pr_head_mode = False
                _pr_head_available = False
                _pr_head_reason = _pr_head_reason or "pr_head_unreachable_after_lock"
            # Issue #7475：PR 维度工位本地分支名直接取 PR head.ref（与远端 PR 分支同名），
            # 不再派生 `-pr-{N}` 后缀；取不到 head.ref 时保留建树入口解析出的旧命名回退。
            # 放在锁内复核之后，确保「head 对象仍可用」的最终结论与分支名同源。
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
                if (_pr_head_ref not in ("HEAD", "detached")
                        and _pr_head_ref != base_branch
                        and _pr_head_ref != branch):
                    log.info(f"issue6873: pr worktree branch aligned to head ref "
                             f"issue={issue_num} pr=#{pr_number} "
                             f"branch={_pr_head_ref} previous={branch}")
                    branch = _pr_head_ref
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
                    except Exception as _pc_e:  # noqa: BLE001 - 预检失败不阻断建树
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
                        except Exception as _pre_e:  # noqa: BLE001 - 预检失败不阻断建树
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
                except Exception as _pre_e:  # noqa: BLE001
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
                        _reset_pr_head_lock_released(base, issue_dir, branch, _pr_head_sha, token=token)

                        # Issue #2041/#6038：对齐 PR head 的 reset --hard 可能丢弃本地未推送
                        # 提交，统一走带归档守卫的对齐入口（归档失败 fail-closed，不 reset）。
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
                    task_id, token, pr_number=pr_number)
                if not _guard.get("ok"):
                    return None
                if _guard.get("branch_delivered_hint"):
                    _branch_delivered_hint = _guard["branch_delivered_hint"]
                # （合并裁决保留）：闸门通过后走 tracking ref 建
                # 立 + SHA 解析式检出；只读 gitdir 兜底（见内联）与
                # WORKTREE_STAGE_BUILD_EXCEPTION 留痕见下方内联分支。
                _ref_err = _ensure_baseline_tracking_ref(
                    issue_dir, base, base_branch, token=token)
                if _ref_err:
                    log.warning(f"issue5139: baseline tracking ref unavailable "
                                f"issue={issue_num} agent={agent_type} "
                                f"path={issue_dir}: {_ref_err[:200]}")
                # 先解析为确定 SHA 再传 --detach；ref 不可解析时显式
                # 失败（原因写明基线 ref 不可解析），不把 git 的 pathspec 报错当结论。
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
                    # 只读 gitdir 无法改写 HEAD：不谎报「已检出基线」，提示与真实 HEAD 一致。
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
                        issue_dir, repo_key, issue_num, agent_type, token=token)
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
                except Exception as _rr_e:  # noqa: BLE001 - 对账失败不阻断建树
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
                except Exception as _al_e:  # noqa: BLE001 - 对齐失败交给闸门判定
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
                    except Exception as _sh_e:  # noqa: BLE001 - 兜底失败按原语义阻断
                        _align_failed = _fail_reason
                        log.warning(f"workspace.diverged_self_heal_failed issue={issue_num} "
                                    f"agent={agent_type} reason=exception: {_sh_e}")
            # foreign_kept：保留的是拒绝复用的外来脏树，不得在其分支上落保真基线/装守卫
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
                _align_res = _align_author_pr_delivery_locked(base, issue_dir, base, issue_num, delivery_info=delivery_info, token=token, delivery_sha=delivery_sha, delivery_ref=delivery_ref, pr_number=pr_number, repo_key=repo_key, agent_type=agent_type, base_branch=base_branch, task_id=task_id)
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
            except Exception as _srb_e:  # noqa: BLE001 - 信号失败不得阻断建树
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


# 增量 bundle 的 base ref 候选链——`@{upstream}` 优先（worktree
# 分支建树时即指向基线），缺失回落 origin 默认分支口径（origin/HEAD 解析出的
# origin/<default>，再兜底 origin/main / origin/master）。全部不可解析 → ""，
# 调用方回落全量 HEAD（full-fallback，保全语义不退化）。
_BUNDLE_BASE_REF_CANDIDATES = ("@{upstream}", "refs/remotes/origin/HEAD",
                               "refs/remotes/origin/main", "refs/remotes/origin/master")


def bundle_base_ref(wt_dir: str, token: str = "") -> str:
    """Issue #5517：增量 bundle 的对比基线 ref（未推送区间的 base）。

    候选链见 ``_BUNDLE_BASE_REF_CANDIDATES``；``refs/remotes/origin/HEAD`` 命中时
    解析 symbolic ref 返回其指向（如 ``origin/main``），保证 ``bundle create
    <base>..HEAD`` 的 prerequisite 在恢复仓库可达。全部不可解析返回 ""。
    """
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
                    return pointed[len("refs/remotes/"):]  # 如 origin/main
        return ref
    return ""


def bundle_create(wt_dir: str, bundle_path: str, token: str = "") -> tuple:
    """Issue #2041/#5517：提交链归档 bundle（增量口径）。

    Issue #5517 前只打整条 HEAD 链（大仓实测 108MB/次，无未推送提交同样产全量
    bundle → worker 盘 0.6G/h 线性涨满）。现改为：
    - base ref 可解析（``bundle_base_ref``）且 `rev-list --count <base>..HEAD` 为 0
      → **不落 bundle 文件**，返回 skipped（常规已推送任务归档增量≈0）；
    - count > 0 → `git bundle create <path> <base>..HEAD`（prerequisite=base，
      恢复路径 `git fetch <bundle>` + `git reset --hard FETCH_HEAD` 不变）；
    - base 不可解析 / 计数失败 → 回落全量 `HEAD` 并记 mode=full-fallback
      （宁可大、不可丢，保全语义不退化）。

    返回 (ok, err, info)；info = {"status": "created|skipped", "mode":
    "incremental|full-fallback", "bytes": int, "unpushed": int, "base_ref": str}。
    token 经 `-c http.extraheader` 内联注入（不落盘、不进日志）。
    """
    info = {"status": "created", "mode": "incremental", "bytes": 0,
            "unpushed": 0, "base_ref": ""}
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


def bundle_verify(wt_dir: str, bundle_path: str, token: str = "") -> bool:
    """Issue #2041：`git bundle verify` 封装——在 worktree 上下文校验 bundle
    可用（含 prerequisites 满足），归档成功与否以此为准。"""
    r = _run_git(["-C", wt_dir, "bundle", "verify", bundle_path], token=token)
    return r is not None and r.returncode == 0


def fetch_from_bundle(wt_dir: str, bundle_path: str, token: str = "") -> tuple:
    """Issue #2041：从 bundle 恢复——`git fetch <bundle>`（FETCH_HEAD 指向 bundle
    的 HEAD，随后可 `git reset --hard FETCH_HEAD` 还原提交内容）。"""
    r = _run_git(["-C", wt_dir, "fetch", bundle_path], token=token,
                 timeout=_BUNDLE_FETCH_TIMEOUT)
    if r is None:
        return False, "git exec failed"
    if r.returncode != 0:
        return False, (r.stderr or "")[:300]
    return True, ""


def latest_archived_bundle(repo_key: str, issue_num, agent_type: str = "") -> str:
    """该 (repo, issue, agent) 最近一次归档的 bundle 路径；无归档返回 ""。

    优先且以机器可读重置记录（worktree_guard.reset_record_path）为准：记录存在时
    只认其 ``bundle_path``（``bundle.status=skipped`` 或路径为空直接返回 ""，不再回退
    历史归档，防旧 bundle 回放）；仅记录缺失/损坏时才回退扫描
    archive/{issue}/*/worktree.bundle 取 mtime 最新者。读取失败一律返回 ""。
    """
    try:
        from src.domains.runtime.engine.worktree_guard import (
            BUNDLE_NAME, load_reset_record, reset_archive_root)
        cands = []
        rec = load_reset_record(repo_key, issue_num, agent_type) if agent_type else None
        if rec is not None:
            # 当前记录存在时以记录为准：skipped/空 bundle_path 表示本次无增量可恢复，
            # 不得回退扫描历史归档目录（否则会把旧 worktree.bundle 回放进新工作树）。
            _binfo = rec.get("bundle") or {}
            if str(_binfo.get("status") or "") == "skipped" or not rec.get("bundle_path"):
                return ""
            p = rec["bundle_path"]
            return p if os.path.isfile(p) else ""
        # 仅在 reset record 缺失/损坏时才允许按归档目录扫描兜底。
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
    """目标分支白名单：既是 ``feat/*`` 又是归档/Issue 分支，且不是受保护基线。"""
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
    """Validate bundle and fetch its HEAD into a temp ref inside the bare base.

    Returns ``(head_sha, temp_ref, error)`` — on success ``error`` is ``None``;
    on failure ``head_sha`` is ``""`` and ``error`` is a ``(code, reason)`` tuple.
    """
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
    """Query remote tip, check idempotency and fast-forward feasibility.

    Returns ``(remote_tip, idempotent_reason, error)`` where ``idempotent_reason``
    is a string when the push is already done (``None`` otherwise), and ``error``
    is a ``(code, reason)`` tuple on failure.
    """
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
        # 幂等判定先于 push 守卫：远端已包含该 head（相等或已是其后代）时无需推送。
        if remote_tip == head_sha:
            try:
                branch_guard.record_remote_sha(repo_key, target_branch, head_sha)
            except Exception as e:  # noqa: BLE001
                log.debug(f"repush: refresh lease expected skipped: {e}")
            return remote_tip, "远端分支已包含该提交（幂等）", None
        _contains = _run_git(["-C", base, "merge-base", "--is-ancestor",
                              head_sha, remote_tip], token=token, timeout=30, **_gkw)
        if _contains is not None and _contains.returncode == 0:
            try:
                branch_guard.record_remote_sha(repo_key, target_branch, remote_tip)
            except Exception as e:  # noqa: BLE001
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
    """把 ``(code, reason[, reason_code])`` 落到 repush 结果体，原因码不得丢失。"""
    out.update(code=err[0], reason=err[1])
    if len(err) > 2 and err[2]:
        out["reason_code"] = err[2]
    return out


def _repush_guarded_push(base, url, head_sha, target_branch, remote_tip, token,
                         repo_key, dry_run):
    """Run push guard, optional dry-run, or actual push with post-push lease refresh.

    Returns ``(out_update, error)`` where ``out_update`` is a dict to merge into
    ``out`` on success, and ``error`` is a ``(code, reason[, reason_code])`` tuple
    on failure. 守卫的稳定原因码随失败一并返回，调用方不需要再猜根因。
    """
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
            expected_remote_sha=branch_guard.load_lease_state(
                repo_key, target_branch).get("expected_remote_sha", ""),
            pr_state=_pr_state, local_sha=head_sha, repo_dir=base)
    except Exception as e:  # noqa: BLE001 - 判定通道异常不得静默放行
        return None, ("guard_blocked", f"push guard check failed: {e}"[:300],
                      getattr(e, "reason_code", "") or "")
    if not _verdict.get("allowed"):
        return None, ("guard_blocked",
                      (_verdict.get("message")
                       or f"push guard blocked: {_verdict.get('reason') or ''}")[:300],
                      _verdict.get("reason_code") or "")
    _refresh = _verdict.get("refresh_expected")
    if _refresh:
        try:
            branch_guard.record_remote_sha(repo_key, target_branch, _refresh)
        except Exception as e:  # noqa: BLE001
            log.debug(f"repush: refresh lease expected skipped: {e}")
    if dry_run:
        return {"ok": True, "code": "dry_run", "pushed": False,
                "reason": (f"dry-run：将推送 {target_branch} @ {head_sha[:12]}"
                           + ("（远端为空，新建分支）" if not remote_tip
                              else "（fast-forward）"))}, None
    _push = _run_git(["-C", base, "push", url,
                      f"{head_sha}:refs/heads/{target_branch}"],
                     token=token, timeout=_BUNDLE_FETCH_TIMEOUT, **_gkw)
    if _push is None or _push.returncode != 0:
        _err = ((_push.stderr if _push is not None else "") or "git exec failed")
        _code = ("non_fast_forward" if "non-fast-forward" in _err.lower()
                 else "push_failed")
        return None, (_code, _err[:300])
    try:
        branch_guard.record_remote_sha(repo_key, target_branch, head_sha)
    except Exception as e:  # noqa: BLE001
        log.debug(f"repush: refresh lease expected skipped: {e}")
    return {"ok": True, "code": "ok", "pushed": True,
            "reason": f"已推送 {target_branch} @ {head_sha[:12]}"}, None


def repush_archived_bundle(repo_key: str, issue_num, agent_type: str = "coding",
                           token: str = "", branch: str = "",
                           open_mr: bool = False, dry_run: bool = False,
                           origin_task: str = "") -> dict:
    """Issue #6778：把归档 `worktree.bundle` 的未推送提交幂等推回远端。

    数据源只取最近归档 bundle（与自动找回同一入口）。流程：bundle 校验 → 在
    bare base 内 fetch 到 UUID 临时 ref → 目标分支白名单 + 推送租约/preflight →
    对比远端分支 tip 判定已推送/可 fast-forward/非 fast-forward → 推分支；
    ``open_mr`` 时按仓库交付基线开 MR。

    目标分支只认开发分支命名空间（``feat/*``）或归档记录 / Issue 分支，受保护基线
    直接拒绝；推送全程持 ``branch_guard`` 分支写租约，并以 ``check_push_allowed``
    判定 PR 终态/远端漂移（与 ``guarded_push`` 同一互斥与 preflight 口径），避免与
    持租约的并发推送互踩。

    幂等：远端已包含该 head（相等或已是其祖先）时直接返回 ``already=True``，不重复
    推送；``dry_run`` 时只做判定并回报将执行的推送，不落地。非 fast-forward 不强制
    推送，避免覆盖远端历史。

    Returns:
        ``{"ok", "code", "reason", "branch", "head", "pushed", "already",
        "dry_run", "mr", "error"}``；``code`` ∈ ``ok`` / ``dry_run`` / ``no_bundle`` /
        ``bundle_verify_failed`` / ``fetch_failed`` / ``vcs_unreachable`` /
        ``ref_unresolved`` / ``branch_not_allowed`` / ``guard_blocked`` /
        ``non_fast_forward`` / ``push_failed``。
    """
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
        except Exception as e:  # noqa: BLE001 - 记录读取失败不阻断重推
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
        except Exception as e:  # noqa: BLE001 - 平台卡缺失按不可达返回
            out.update(code="vcs_unreachable", reason=f"仓库地址解析失败: {e}"[:300])
            return out
        from src.domains.runtime.engine import branch_guard
        try:
            _cm = branch_guard.branch_lease(repo_key, target_branch)
            _lease = _cm.__enter__()
            _lease_cm = _cm
        except Exception as e:  # noqa: BLE001
            # Issue #7595：守卫依赖/状态不可用不得 fail-open，显式非成功。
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
        except Exception as e:  # noqa: BLE001 - 临时 ref 清理失败只留痕
            log.warning(f"repush: temp ref cleanup failed {temp_ref}: {e}")


def _existing_repush_mr(repo_key: str, issue_num, branch: str) -> dict:
    """已推送时的 MR 幂等查询：返回同 head 分支的关联 PR（无则空 dict）。"""
    try:
        from src.domains.runtime.issue_closed_autoclose import _pr_source_branch
        from src.domains.runtime.engine.delivery_verify import find_delivery_prs
        prs, _err = find_delivery_prs(repo_key, int(issue_num))
        for pr in prs or []:
            if _pr_source_branch(pr) == branch:
                return {"number": pr.get("number") or pr.get("iid") or 0,
                        "url": pr.get("html_url") or pr.get("web_url") or "",
                        "existing": True}
    except Exception as e:  # noqa: BLE001 - MR 查询失败不影响已推送事实
        log.warning(f"repush: existing MR lookup failed {repo_key} "
                    f"issue={issue_num} branch={branch}: {e}")
    return {}


def _open_repush_mr(repo_key: str, issue_num, branch: str, head_sha: str,
                    token: str, origin_task: str = "") -> dict:
    """按仓库交付基线开 MR；失败返回带 error 的结果，不影响已推送事实。"""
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
    except Exception as e:  # noqa: BLE001 - MR 创建失败不改变分支已推送
        log.warning(f"repush: MR creation failed {repo_key} issue={issue_num} "
                    f"branch={branch}: {e}")
        return {"error": str(e)[:300]}


def _mark_auto_restored(repo_key: str, issue_num, agent_type: str,
                        head: str = "", bundle_path_arg: str = "",
                        source: str = "bundle") -> None:
    """把恢复事实写回重置记录（供下一轮 inject_reset_context 区分「已自动找回」）。

    source="bundle" 表示从归档 bundle fetch+reset 找回；source="branch" 表示
    bare mirror 的 feat/issue-N 分支 ref 仍保留、新 worktree 直接复用。
    失败仅告警（恢复本身已成功，不因记录写失败回滚）。
    """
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
    """取（或首次构造）观测 Counter —— 同一 registry 上始终只有一个实例。"""
    from src.domains.insight import public as _obs_public

    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter

    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception as _anchor_e:  # noqa: BLE001 - 只读 registry 时不设锚点，退化为原行为
        log.debug(f"obs counter anchor unavailable: {type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_restore_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _restore_total = _obs_counter(
        _RESTORE_ANCHOR,
        "grape_runtime_worktree_archive_restore_total",
        "worktree archive restore outcomes (per dispatch that rebuilds an issue worktree)",
        ["result"])
except Exception as _e:  # noqa: BLE001
    _restore_total = None
    log.warning(f"worktree archive restore counter unavailable: "
                f"{type(_e).__name__}: {_e}")


def _restore_result_label(res: dict) -> str:
    """把返回字典的 reason 归约成有界标签（认识以外的原因记 unknown）。"""
    reason = str(res.get("reason") or "").split(":", 1)[0].strip()
    return reason if reason in RESTORE_RESULTS else "unknown"


def _restore_metrics_inc(result: str) -> None:
    """埋点失败不改变找回结论（Metrics 不可用 = 降级观测）。"""
    if _restore_total is not None:
        try:
            _restore_total.labels(result=result).inc()
        except Exception as _me:  # noqa: BLE001 - 埋点失败不影响找回结论
            log.debug(f"repogit: restore metric inc failed result={result}: {_me}")


def _archive_stale_reason(wt_dir: str, bundle_path: str, base_branch: str,
                          token: str = "") -> str:
    """归档是否属于被重写的基线（空串 = 可恢复）。

    归档 manifest 记录的 base_tip 是归档时刻的基线 tip。基线被整批重建后，这份
    归档的提交树整体落在旧线上：`reset --hard` 回工作区只会得到一个永远既 ahead
    又 behind 的分叉，自愈 rebase 必然冲突。判据取 `merge-base --is-ancestor
    <base_tip> origin/<baseline>`；无法判定（旧归档无 base_tip / 基线 ref 不可用）
    返回空串，保持原恢复行为并在日志留痕。
    """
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
    """Issue #2281：从最近归档 bundle 找回上一轮未推送 commit（结果计入 result 计数器）。"""
    res = _restore_worktree_from_bundle_impl(wt_dir, repo_key, issue_num,
                                             agent_type, token, base_branch)
    _restore_metrics_inc(_restore_result_label(res))
    return res


def _restore_worktree_from_bundle_impl(wt_dir: str, repo_key: str, issue_num,
                                       agent_type: str = "", token: str = "",
                                       base_branch: str = "") -> dict:
    """校验归档并把它复位到工作区，返回 {"ok", "reason", "bundle_path", "head", "stale"}。

    调用时机：ensure_issue_worktree 已按基线新建 worktree（分支 ref 不可复用）
    之后。流程 `bundle verify` → 归档基线守卫 → `git fetch <bundle>` →
    `git reset --hard FETCH_HEAD`；只在新建的干净基线 worktree 上执行，不会覆盖
    当轮已有改动。

    归档的 base_tip 已不在当前基线上（基线整批重建）时放弃恢复并返回
    reason=archive_baseline_rewritten：旧线整棵树回到工作区，基线闸门
    （WORKSPACE_BASELINE_MISMATCH）在后续每次派发都会拒。

    返回 {"ok", "reason", "bundle_path", "head", "stale"}。无 bundle/校验失败/
    fetch 失败/reset 失败 → ok=False 且不改变 worktree（保留基线现场），调用方
    仅告警，不阻断建树（找回是增强，不是前置条件）。
    """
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
        except Exception as e:  # noqa: BLE001 - 标记失败不改变「放弃恢复」的结论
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
    """最近一次包含平台物化目录（.skills 等）的快照来源。

    返回 (kind, path)：
    - ("archive", archive_dir)：worktree_guard 重置归档目录，内含 platform/；
    - ("sidecar", snapshot_dir)：巡检 artefacts/workspace-*.snapshot 侧车快照；
    - ("", "")：无快照。按 mtime 取最新，archive 与 sidecar 同池比较。
    """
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
    """Issue #5044 生产接线：工作区重建后从最近快照恢复 .skills 等物化目录。

    仅当目标工作区缺少平台物化目录时执行（已有目录不覆盖当轮物化结果）。
    返回 {"ok", "restored", "error", "source"}；无快照/恢复失败不阻断建树，
    由调用方记录日志并把结果写回重置记录。
    """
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
    """issue-less PR 的工位目录：`{repo}/prs/<pr>/<agent>`（Issue #3375）。"""
    from src.kernel.pr_scope import normalize_pr_number
    _pr = normalize_pr_number(pr_number)
    if not _pr:
        return ""
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "prs", _pr, agent_type)


def cleanup_pr_worktree(repo_key: str, agent_type: str, pr_number,
                        token: str = "", task_id: str = "",
                        reason: str = "") -> bool:
    """清理 issue-less PR 工位（与 get_agent_workdir 的 `prs/<pr>/<agent>` 同构）。

    issue-less PR 无关联 Issue，`remove_issue_worktree_if_pushed` 因 _num 为空跳过；
    该目录不在 issues 树内，sweeper 旧扫描也覆盖不到。删除前仍过保全闸：
    含 .git 的 worktree 先归档未推送/脏内容，归档失败则保留现场。

    返回 True=已删除；False=保留/不存在。
    """
    issue_dir = pr_workdir_dir(repo_key, agent_type, pr_number)
    try:
        if not issue_dir or not os.path.isdir(issue_dir):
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
                except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
                    pass
        shutil.rmtree(issue_dir, ignore_errors=True)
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
    """Issue #5474：人工处置前采集处置前 baseline/HEAD（供 runtime_disposal 留痕）。

    API 层只调用本公开函数，不 import engine 私有符号（架构守护）。
    """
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
    """移除 Issue 级 worktree + 删除目录（sweeper 用）。

    Issue #2041：删除/重置前过保全守卫——存在未推送提交或白名单外的未提交/
    未跟踪改动时先归档（bundle + 补丁 + untracked 快照 + 机器可读记录，
    见 worktree_guard.archive_worktree_before_reset），归档成功才放行删除；
    归档失败或守卫异常拒绝删除（宁可残留，不可丢改动）。

    QA N1：非 git 残留目录（无 .git，如 `git worktree add` 失败/中断留下的普通
    目录）直接跳过归档守卫——其中没有版本库内容可丢，而 `git status` 在非仓库上
    必然失败（exit 128）→ scan_failed/risk → 归档 ok=False → 恒拒绝删除，
    使 done-issue 清扫路径对这类目录永不回收、只能等僵尸 TTL 兜底。
    判据与 worktree_guard.guard_issue_workdir_removal 一致（无 .git 直接放行）。

    Issue #2514：另一条证据链（workspace-<task_id>.patch）由调用方
    （remove_issue_worktree_if_pushed）先行落盘；本函数保留「移除目录」语义并
    顺带清掉 worktree 外的保真基线兄弟文件。`token` 只用于本地 remove，
    `reason`/`task_id` 进结构化日志便于追溯清理来源。

    Issue #6875：未终态任务占用的 cwd 一律保留（``active_workdirs`` 由扫描方一轮
    探测一次传入，逐目录调用留空则本函数惰性探测）。``active_workdirs`` 只服务无
    ``task_id`` 的扫描面：带 ``task_id`` 时恒按自身排除重探，两参并用以 ``task_id``
    为准。force=True 只用于人工显式重置，人工处置优先于在飞判据。

    返回 True=已删除；False=保留（守卫拒绝/未删除）。
    """
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    try:
        if not force and workspace_children_live(issue_dir):
            log.info(f"workspace.cleanup deferred (surviving child processes) "
                     f"issue={issue_num} agent={agent_type} path={issue_dir} "
                     f"reason={reason or 'unspecified'}")
            return False
        # 未终态任务仍以此目录为 cwd 时保留；带 task_id 时排除当前任务自身。
        if not force:
            if task_id:
                _dirs = _active_task_workdirs(exclude_task_id=task_id)
            elif active_workdirs is _ACTIVE_UNSET:
                _dirs = _active_task_workdirs()
            else:
                _dirs = active_workdirs or set()
            if _dir_under(issue_dir, _dirs):
                log.info(f"workspace.cleanup deferred (active task cwd) "
                         f"issue={issue_num} agent={agent_type} path={issue_dir} "
                         f"reason={reason or 'unspecified'}")
                return False
        # 带 task_id 的清理以同工位在飞 successor 会话为前置，覆盖新派发竞态。
        if not force and task_id and defer_workspace_reset_if_in_flight(
                repo_key, agent_type, issue_num, task_id=task_id,
                pr_number=pr_number, reason=reason or "cleanup"):
            return False
        _git_marker = os.path.join(issue_dir, ".git")
        _has_git = os.path.isfile(_git_marker) or os.path.isdir(_git_marker)
        if os.path.isdir(issue_dir) and not _has_git and is_git_agent(agent_type):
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
        release_workspace_lease(issue_dir)
        clear_workspace_children(issue_dir)
        base = repo_base_dir(repo_key)
        log.info(f"workspace.cleanup issue={issue_num} agent={agent_type} path={issue_dir} "
                 f"reason={reason or 'unspecified'} task_id={task_id or '-'}")
        if os.path.isdir(base):
            with _repo_lock(base):
                try:
                    _run_git(["-C", base, "worktree", "remove", "--force", issue_dir],
                             token=token)
                except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
                    pass
        shutil.rmtree(issue_dir, ignore_errors=True)
        _drop_fidelity_baseline(issue_dir)
        removed = not os.path.isdir(issue_dir)
        if not removed:
            log.warning(f"workspace.cleanup dir kept (remove failed, #1891 read-only gitdir?): "
                        f"issue={issue_num} agent={agent_type} path={issue_dir}")
        else:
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
    """Issue #6472：任务内可重入的 workspace 重建入口（误删后恢复目录与凭据）。

    误删恢复必须是**幂等可重入**的：目录已被删时按共享基线重建 worktree（含会话
    `.git-session` gitdir 与 push 凭据辅助脚本），已存在则走 ensure 的复用闸门。
    重建后从最近平台快照恢复 `.skills/.project-info` 等物化资产，并重挂执行态租约，
    使任务可重跑失败用例而不再降级为只读 API 取件。

返回 ``{ok, workdir, created, restored, git_session, error}``：
    - ``ok=True`` 要求目录与凭据 gitdir 均就位；凭据未恢复时 ``ok=False``；
    - ``ok=False`` 时 ``error`` 说明根因（建树失败/基线不可用/凭据未恢复），不伪造成功；
    - ``git_session`` 表示凭据 gitdir 是否就位（.git-session 或 .git）。
    """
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
    """未推送提交存档起点：优先 marker.baseline，兜底 origin/main|master|HEAD 的 merge-base。

    远程分支不存在（从未 push）时，仍应以 **mirror 基线**为起点存档本地新提交，
    否则区间证据链缺失。返回空串表示无法确定起点（调用方跳过区间存档）。
    """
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
    """由在飞原因推导推迟重置的实际触发口径。

    Issue #6508：记录必须说清「谁来执行这次推迟的重置」。存在 successor 任务时由
    其终态清理执行；仅当前任务自身子进程存活或他人租约未过期时没有 successor，
    实际由子进程退出/租约到期后的巡检 TTL 兜底执行；DB 未知同样只能等巡检。
    """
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
                                       reason: str = "") -> bool:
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
    try:
        from src.domains.runtime.engine.worktree_guard import record_deferred_reset
        rec = record_deferred_reset(
            issue_dir, repo_key, issue_num, agent_type,
            reason=reason or "task_terminal", active_sessions=sessions,
            pr_number=pr_number, task_id=task_id, trigger=trigger)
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
        f"record={rec.get('record_path') or '-'}")
    return True


def remove_issue_worktree_if_pushed(repo_key: str, agent_type: str, issue_num, token: str = "",
                                    task_id: str = "", pr_number="",
                                    base_branch: str = "") -> bool:
    """任务终态清理 Issue 级 worktree（Issue #2514 收紧语义）。

    旧语义 = 仅当本地 HEAD 已与远程分支一致（已 push）才删，导致失败任务/未 push 轮次的
    工作区永久残留、跨 Issue 累积。新语义 = 终态必清，但**证据先存档**：

    - 脏树 → 先落 `<repo>/artifacts/workspace-<task_id>.patch`（`git diff HEAD --binary`
      + 白名单外 untracked 文件完整内容；task_id 缺省用 issue+agent 防同名覆盖）；
    - 未推送提交 → 追加 `log -p --binary <remote_head>..<HEAD>` 区间存档（含提交信息）；
      远程分支不存在（从未 push）时以 marker 基线 / `merge-base` 为起点补档；
    - `ls-remote` 失败（网络不可核对）→ 保留现场不删（返回 False），存档已落；
    - 清理失败只记日志，不阻断终态上报（调用方 _cleanup_task_workdir / _cleanup_direct_workdir）。

    返回 True=已删除；False=保留（网络不可核对 / 存档失败 / 清理失败 / 异常）。
    pr_number（Issue #3375）：与入队/执行期同构的 PR 维度目录（pr-<n> 子键）。
    """
    if not is_git_agent(agent_type):
        return False
    issue_dir = issue_dir_for(repo_key, agent_type, issue_num, pr_number=pr_number)
    try:
        if not os.path.isdir(issue_dir):
            return False
        if defer_workspace_reset_if_in_flight(
                repo_key, agent_type, issue_num, task_id=task_id,
                pr_number=pr_number, reason="task_terminal"):
            return False

        archive_label = _archive_workspace_label(issue_num, agent_type, task_id)
        dirty, _cur_branch, _cur_head = _worktree_state(issue_dir, token=token)
        branch = (_cur_branch or "").strip()
        if not branch or branch == "HEAD":
            # Issue #7475：PR 维度工位分支名取自 PR head.ref，清理时以 marker 实际落盘分支
            # 为准（远端核对 refs/heads/<branch>），避免按旧派生名核对一个从未存在的分支。
            _marker_branch = str(
                _read_workspace_marker(issue_dir).get("branch") or "").strip()
            if _marker_branch:
                branch = _marker_branch
            else:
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
                return False
        head = _run_git(["-C", issue_dir, "rev-parse", "HEAD"], token=token)
        if head is None or not (head.stdout or "").strip():
            return False
        local_head = head.stdout.strip()
        remote = _run_git_retry(["ls-remote", clone_url_for(repo_key), f"refs/heads/{branch}"],
                                token=token, repo_key=repo_key)
        if remote is None or remote.returncode != 0:
            log.warning(f"workspace terminal cleanup deferred (remote unreachable) "
                        f"{repo_key} issue={issue_num} path={issue_dir} "
                        f"err={(remote.stderr or '')[:200] if remote is not None else 'git exec failed'}")
            return False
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
                return False
        return cleanup_issue_worktree(repo_key, agent_type, issue_num, token=token,
                                      base_branch=base_branch,
                                      reason="task_terminal", task_id=task_id,
                                      pr_number=pr_number)
    except Exception as e:
        log.warning(f"repogit remove_issue_worktree_if_pushed failed {repo_key}: {e}")
        return False
    finally:
        _persist_worktree_archive_evidence(
            repo_key, agent_type, issue_num, task_id=task_id,
            pr_number=pr_number, worktree=issue_dir)


def _clear_deferred_reset_for_removed_workdir(path: str) -> None:
    """巡检删除工作树后清掉该工位的推迟记录；路径解析不出工位则跳过。"""
    try:
        from src.domains.runtime.engine.worktree_guard import (
            clear_deferred_reset_for_workdir,
        )
        clear_deferred_reset_for_workdir(path)
    except Exception as e:  # noqa: BLE001 - 记录清理失败不影响巡检回收结论
        log.debug(f"workspace patrol deferred reset record clear skipped {path}: {e}")


def _clear_deferred_reset_for_removed_issue(repo_key: str, issue_num) -> None:
    """巡检回收 Issue 目录壳后清掉该 Issue 全部工位的推迟记录。"""
    try:
        from src.domains.runtime.engine.worktree_guard import (
            clear_deferred_reset_records_for_issue,
        )
        clear_deferred_reset_records_for_issue(repo_key, issue_num)
    except Exception as e:  # noqa: BLE001 - 记录清理失败不影响巡检回收结论
        log.debug(f"workspace patrol deferred reset issue clear skipped "
                  f"{repo_key} issue={issue_num}: {e}")


def patrol_workspaces(active_dirs=None, ttl_hours=None, now=None) -> dict:
    """Issue #2514：workspace 巡检——worktree 对账 + prune + 跨 Issue 残留回收。

    worker 启动时与派发前（节流）调用：
    - 逐 repo `git worktree list --porcelain` 对账 + `git worktree prune` 失效条目；
    - 回收「无在飞任务 + 目录超 GRAPE_WORKSPACE_TTL_HOURS（默认 24）」的带标记 Issue 目录
      （只回收带 .grape-workspace.json 标记的目录，防误删人工 worktree）；
    - 回收前过统一保全闸 reclaim_issue_workdir：未推送提交与未提交改动先归档
      （bundle/dirty.patch/manifest），归档不完整即拒绝删除（Issue #6875）；
    - 无 .git 且为空的目录（跨 Issue 空残留形态）归类 orphan 一并回收；
    - 无标记的非空目录只计 orphan、保留（宁可残留，不可误删）；
    - 在跑任务的 cwd 通过 active_dirs 白名单 + 未终态任务 cwd 保护（in-flight 不误删）。
    返回 {"removed": N, "kept": N, "orphan": N}；日志 `workspace.patrol removed= kept= orphan=`。
    """
    from src.kernel.config import WORKSPACE_DIR
    active = set(active_dirs or [])
    _active_real = {os.path.realpath(a) for a in active if a}
    ttl = float(ttl_hours if ttl_hours is not None else _workspace_ttl_hours()) * 3600.0
    now = time.time() if now is None else float(now)
    stats = {"removed": 0, "kept": 0, "orphan": 0}
    ws = os.path.abspath(WORKSPACE_DIR or "")
    if not ws or not os.path.isdir(ws):
        return stats

    # DB 活跃任务集合与未终态任务 cwd 同轮共享一次探测。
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

    # 单轮巡检每仓只解析一次 token：回收前的归档闸要 `ls-remote` 复核未推送提交，
    # 无 token 时远端不可核对 → 每份超期工作区都被判风险并多打一份 bundle。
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
            """判定段（归属/活跃/TTL/风险）：只判不删，返回 action 及上下文。

            action：``keep``（保留）、``orphan_remove``（无标记空目录回收）、
            ``orphan_keep``（无标记非空目录保留）、``reclaim``（进入归档保全段）；
            reclaim 额外带 marker/has_git/token 供后续段复用。
            """
            if os.path.realpath(agent_dir) in _active_real:
                return {"action": "keep"}
            # 执行态保护——租约有效或有 dispatched/running 任务 → 跳过。
            # 执行期工作区绝不能因 mtime 超 TTL 被巡检删除。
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
                    # 跨 Issue 空目录残留（无 .git、无内容、超 TTL）→ orphan 回收
                    return {"action": "orphan_remove"}
                return {"action": "orphan_keep"}
            _owner_issue = str(marker.get("issue_number") or "").lstrip("#")
            if (_owner_issue != str(num)
                    or str(marker.get("agent") or "") != agent):
                return {"action": "keep"}  # 归属不明：不确认属于当前工位，保留
            # PR 维度归属核对：标记里的 pr_number 必须与目录键一致；老标记缺失
            # 该字段时无法确认 PR 归属 → 保守保留，不误删。
            _owner_pr = str(marker.get("pr_number") or "").strip()
            if _owner_pr != str(pr_number or "").strip():
                return {"action": "keep"}
            # 超期但工作区有未提交/未跟踪改动 → 跳过回收并告警，
            # 交由任务正常收尾或人工显式释放，避免在途改动随目录删除丢失。
            from src.domains.runtime.engine.worktree_guard import (
                reclaim_issue_workdir, workspace_reclaim_guard)
            _token = _repo_token(repo_key)
            _decision = workspace_reclaim_guard(
                agent_dir, token=_token, now=now)
            if not _decision["allow"]:
                return {"action": "keep"}
            # 有独有提交（工位创建基线之外的新提交）→ 保留现场，避免回收丢码。
            # 仅对 PR 工位生效：issue 级工位沿用「归档 bundle 后回收」
            # 语义（两层语义各自保留，互不覆盖）。
            if pr_number and _has_commits_since_marker(agent_dir, marker):
                return {"action": "keep"}
            return {"action": "reclaim", "marker": marker,
                    "has_git": has_git, "token": _token}

        def _preserve_before_reclaim(agent_dir: str, num: str, agent: str,
                                     pr_number: str, marker: dict,
                                     token: str) -> dict | None:
            """归档保全段：快照 + 归档 bundle；不可靠则返回 None（保留现场）。"""
            from src.domains.runtime.engine.worktree_guard import reclaim_issue_workdir
            # 带归属标记、超期、无活跃任务且工作区干净 → 回收。
            # 存档标签优先 marker.task_id，缺省用 issue+PR+agent：同一轮巡检多份
            # 超期目录不得都落到 workspace-unknown-patrol.patch 互相覆盖。
            label = _archive_workspace_label(
                num, agent, marker.get("task_id"), pr_number=pr_number)
            # 平台物化目录（.skills 等）被 .gitignore 忽略，git diff 证据链
            # 看不到；删除前做文件系统级快照，归档不完整即拒绝删除。
            _snap = archive_workspace_platform_assets(
                agent_dir, repo_key, task_id=label, suffix="-patrol")
            if _snap is None:
                return None
            # 超期且无在飞任务时过统一保全闸：未提交与未推送改动先归档
            # （bundle + dirty.patch + manifest），归档不完整即拒绝删除；
            # reclaim 内部会再跑一次纯判定，状态变化时按更保守的一次保留现场。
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
            """删除清理段：worktree remove → rmtree → 处置留痕（含 PR 维度）。"""
            if base and has_git:
                with _repo_lock(_lock_base):
                    _run_git(["-C", base, "worktree", "remove", "--force", agent_dir])
            shutil.rmtree(agent_dir, ignore_errors=True)
            _drop_fidelity_baseline(agent_dir)
            if os.path.isdir(agent_dir):
                stats["kept"] += 1  # 移除失败（只读卷）→ 保留计数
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
            """编排：判定 → 归档保全 → 删除清理；任一段拦下即保留。"""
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
                stats["orphan"] += 1  # 无标记非空目录：计 orphan、保留（人工 worktree 防误删）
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
        # 清理空的 issue 目录壳（worktree 回收后的空壳，避免目录树无限增长）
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
    """host 派生：平台卡优先，`_HOSTS` 仅无卡时兜底（D105：卡是唯一真源）。

    改前是 `_HOSTS` 常量优先——卡里配置的内网镜像 / 自建域名会被静默忽略，那个常量
    本身就是第二真源；现在卡在则用卡，卡缺（数据未就绪）才回落存量常量。
    仍然抛 `PlatformCardMissingError`（带 code），保持 agent 侧"平台未注册 → 显式阻断"
    的既有语义，不让它落回通用异常后的一条 WARNING 就放行。
    """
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
    """按平台卡取 git 传输鉴权 scheme（D4/G2）。默认 x-access-token（现状）。"""
    from src.kernel.repo_key import parse_repo_key
    provider, _, _ = parse_repo_key(repo_key)
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            return card.clone_auth
    except Exception as e:  # noqa: BLE001 - 卡片查不到就用默认 header 名
        log.debug(f"platform card clone_auth lookup failed for {provider}: {e}")
    return "x_access_token"

_AUTH_USER_BY_SCHEME = {
    "x_access_token": "x-access-token",
    "oauth2": "oauth2",
    "basic_password": "",
}


_INSPECTOR_AGENTS = ("qa",)

def is_inspector_agent(agent_type: str) -> bool:
    """检测方（inspector）角色：需要按被检交付提交对齐工作区。"""
    return agent_type in _INSPECTOR_AGENTS


def worktree_head_sha(wt_dir: str, token: str = "") -> str:
    """读 worktree 当前 HEAD sha；不可读 → 空串（调用方降级）。"""
    if not wt_dir:
        return ""
    r = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet", "HEAD"], token=token)
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def worktree_head_ref(wt_dir: str, token: str = "") -> str:
    """读 worktree 当前 HEAD 分支名；detached/不可读 → 空串（调用方降级）。"""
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
    """解析被检交付提交 sha（Issue #1954）。

    优先级：`origin/{branch}` 远端最新 → 任务上下文显式 delivery_sha → delivery_ref。
    返回 (sha, source)；无法解析 → ("", "")。只读操作，失败不抛异常。

    Issue #5139 S6：``allow_origin_branch=False`` 用于「实时远端分支列表已确认
    ``branch`` 不存在」的场景（如 qa 缺失交付分支）。bare mirror 在 TTL 内未
    ``fetch --prune`` 时，远端已删分支的陈旧 ``origin/{branch}`` 仍可解析出 sha，
    若继续走该候选会把「缺失分支」align 成「已交付」；此时跳过 origin 分支候选，
    只认可调用方给出的显式 ``delivery_sha`` / ``delivery_ref``（如被审 PR head）。
    """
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


def resolve_pr_head_from_api(repo_key: str, pr_number, token: str = "",
                             attempts: int = 3, with_base: bool = False) -> dict:
    """从 `pulls get` 取被审 PR 的 head sha / head ref（Issue #4842）。

    事件 payload 不一定带 head sha（例如 A2A 只看 pr_number），物化层必须能按 PR
    号补取。抖动类失败（network_error / upstream_error / >=500）在当前函数内做
    **有界重试**（Issue #4842 J7）；仍失败返回
    ``{"sha": "", "ref": "", "reason": "pr_query_failed: ..."}``，由调用方显式标记
    ``degraded_unverified``（不得回落分支自洽后报 verified）。号码非法 / 404 /
    鉴权失败返回 ``pr_query_rejected`` / ``invalid_pr_number``，由调用方 fail-closed。

    Issue #5514：``with_base=True`` 时同一次响应额外返回 ``base_sha`` / ``base_ref``
    （默认 False 保持存量返回结构不变，避免影响既有调用方与用例）。
    """
    out = {"sha": "", "ref": "", "reason": ""}
    if with_base:
        out.update(base_sha="", base_ref="")
    try:
        n = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        out["reason"] = "invalid_pr_number"
        return out
    if n <= 0:
        out["reason"] = "invalid_pr_number"
        return out
    _attempts = max(1, int(attempts or 1))
    _last_transient = ""
    for _i in range(_attempts):
        try:
            from src.domains.runtime.vcs.api_client import create_client
            client = create_client(repo_key, token)
            pr = client.get_pr(n)
            if not isinstance(pr, dict):
                _last_transient = "pr_query_failed: unexpected response"
            elif pr.get("error"):
                err = str(pr.get("error"))[:200]
                _code = str(pr.get("error_code") or "")
                try:
                    _status = int(pr.get("status_code") or 0)
                except (TypeError, ValueError):
                    _status = 0
                if _code in ("network_error", "upstream_error") or _status >= 500:
                    _last_transient = f"pr_query_failed: {err}"
                else:
                    out["reason"] = (
                        f"pr_query_rejected: {err} "
                        f"(error_code={_code or '-'}, status={_status or '-'})")
                    return out
            else:
                head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
                sha = str(head.get("sha") or pr.get("sha") or "").strip()
                ref = str(head.get("ref") or pr.get("source_branch") or "").strip()
                out["sha"], out["ref"] = sha, ref
                if with_base:
                    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
                    out["base_sha"] = str(base.get("sha") or pr.get("base_sha") or "").strip()
                    out["base_ref"] = str(base.get("ref") or pr.get("target_branch")
                                          or pr.get("base_branch") or "").strip()
                if not sha:
                    out["reason"] = "no_head_sha"
                return out
        except Exception as e:  # noqa: BLE001 - 抖动重试，最终由调用方决定降级/失败
            _last_transient = f"pr_query_failed: {e}"
        if _i + 1 < _attempts:
            time.sleep(0.1)
    out["reason"] = _last_transient or "pr_query_failed: unknown"
    return out


def _delivery_commit_present(base: str, sha: str, token: str = "") -> bool:
    """目标提交是否已在本地对象库可达（不假设分支 ref 的存在）。"""
    if not base or not sha:
        return False
    r = _run_git(["-C", base, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
                 token=token)
    return r is not None and r.returncode == 0


def ensure_delivery_commit(base: str, sha: str, ref: str = "", pr_number="",
                           token: str = "", target_dir: str = "",
                           repo_key: str = "") -> dict:
    """确保被审 PR head sha 的提交对象在本地可用（Issue #4842）。

    先查本地可达；不可达时按优先级 fetch：head sha → head 分支 → PR head 伪 ref
    （`refs/pull/<n>/head` / `refs/merge-requests/<n>/head` / `refs/pull/<n>/merge`）。
    只读 gitdir 无法 fetch 时返回 ``readonly=True``，由调用方显式降级告知，而不是
    静默沿用旧树。

    ``repo_key``：必须由调用方下传。``_run_git`` 只有拿到 repo_key 才按平台卡解析
    clone_auth scheme（gitlab=oauth2 / gitee=basic_password）与自建 CA（sslCAInfo）；
    缺失会回落 ``x_access_token`` 且无 CA，导致 gitlab/gitee/自建 CA 实例按 head sha
    fetch 失败，被误判 ``delivery_head_unrefreshable``（QA R1）。
    """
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
    """只读降级的替代读取：不解工作区、直接按 head sha 从对象库取文件内容。

    ``git show <sha>:<path>`` 只读对象库，不写 index/HEAD，适用于只读 gitdir
    （#4307/#4800）无法刷新检出时的取证（Issue #4842）。
    """
    if not wt_dir or not sha or not rel_path:
        return None
    r = _run_git(["-C", wt_dir, "show", f"{sha}:{rel_path}"], token=token)
    if r is None or r.returncode != 0:
        return None
    return r.stdout


AGENTS_MD_RELPATH = "AGENTS.md"


def read_agents_md(repo_dir: str, token: str = "") -> str | None:
    """读取 ``repo_dir`` HEAD 处的 AGENTS.md（Issue #5161 QA R2）。

    生产共享基线是 **bare** 仓（``ensure_repo_base`` 用 ``git init --bare``），
    ``base/AGENTS.md`` 文件永远不存在；因此必须以对象库 ``HEAD:AGENTS.md`` 为准。
    保留工作树文件直读作为非 bare 场景（单测 fixture / 老部署）的兼容路径。

    Returns 文件文本；``HEAD`` 与工作树都不存在该文件时返回 ``None``（= 仓库无此文件，
    不是「就绪失败」）。
    """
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
    """确保 ``ws/AGENTS.md`` 存在；缺失时从 ``ws``/来源仓库 HEAD 原子补回。

    Issue #5161 QA R2：远端 worker 用 ``_remap_cwd`` 落到各自 home，调度宿主上建的
    工位未共享，AGENTS.md 修复必须在 **claim/执行侧** 的工位重做；这里给 worker/direct
    与重排预检提供同一个原子修复实现（复用 ``read_agents_md`` 的对象库读取）。

    Returns ``{"present", "restored", "source", "base_has", "detail"}``。
    ``base_has`` = 仓库 HEAD 存在 AGENTS.md（决定是否要求工位也有该文件）。
    """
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
    except Exception as e:  # noqa: BLE001 - 修复失败交由调用方显式告警
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
            pass
        out["detail"] = f"AGENTS.md restore failed: {e}"
    return out


def read_file_at_ref_via_api(repo_key: str, sha: str, rel_path: str,
                             token: str = "") -> str | None:
    """对象不在本地时的只读替代读取：按 ``ref=<sha>`` 走 VCS contents API。

    Issue #4842 R2：``ensure_delivery_commit`` 只在目标对象**缺失**且 fetch 全失败
    时置 ``readonly``，此时对象不在本地，``git show <sha>:<path>`` 必然取不到；改用
    与 ``git-repo contents --ref`` 同源的 contents API（``get_file(ref=sha)``）取证。
    """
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
    except Exception as e:  # noqa: BLE001 - 替代读取失败按 None 由调用方记录
        log.warning(f"repogit delivery api ref read failed {repo_key}: "
                    f"sha={str(sha)[:12]} path={rel_path} err={e}")
        return None


def _delivery_info(sha: str = "", aligned: bool = False, old_sha: str = "",
                   new_sha: str = "", reason: str = "", ref: str = "") -> dict:
    """单点装配交付对齐结果（保证 delivery_info 写回协议一致）。

    ``ref``（Issue #4842）：被审 PR head 的 ref（分支名/伪 ref），写入
    ``GRAPE_DELIVERY_REF`` 供任务上下文核对；head 一致性校验结论通过
    ``head_check`` 键回传（成功 ``verified`` / 只读降级 ``degraded_readonly`` /
    pulls get 抖动未核验 ``degraded_unverified``）。
    """
    return {"sha": sha, "aligned": aligned, "old_sha": old_sha,
            "new_sha": new_sha, "reason": reason, "ref": ref}


def _record_delivery_info(target: dict | None, info: dict) -> None:
    """把对齐结果写回调用方传入的 delivery_info（可选）。"""
    if isinstance(target, dict):
        target.update(info)


def _delivery_object_present(wt_dir: str, sha: str, token: str = "") -> bool:
    """被检交付 commit 是否已在本工位对象库可达（Issue #5284 对齐前探测）。"""
    if not wt_dir or not sha:
        return False
    r = _run_git(["-C", wt_dir, "cat-file", "-e", f"{sha}^{{commit}}"],
                 token=token, timeout=_GIT_WRITE_PROBE_TIMEOUT)
    return r is not None and r.returncode == 0


def _bring_delivery_object_to_worktree(wt_dir: str, sha: str, base: str = "",
                                       token: str = "", repo_key: str = "") -> tuple:
    """把 base 中已有的交付 commit 补取进工位对象库（Issue #5284 兜底）。

    用临时 ref 让本地 base 侧对象成为可 fetch 的 ref（避免 unadvertised object
    被拒），fetch 后清理两端临时 ref；对象留在工位对象库供 checkout。
    返回 (ok, detail)。
    """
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
    """复用 worktree 时受控对齐 HEAD 到被检交付 sha（Issue #1954）。

    先查 dirty（含未跟踪文件）：有未提交/未跟踪残留仅告警跳过（不覆盖检测方内容）；
    干净则先 `cat-file -e` 探测交付对象，缺失时从 base 补取，最后 `checkout --detach`
    对齐（detach 不动其它 worktree 共享的分支 ref）。
    返回 {"aligned": bool, "old_sha": str, "new_sha": str, "reason": str, "stderr": str}。

    Issue #5284：失败分支必须留 WARNING（含 old/new sha 与 git stderr 摘要），并把
    `checkout_failed` / `status_failed` 原样回传，供基线错误对象 reason/errors 诊断。
    """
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
    """远端交付分支缺失时的提示文案（writer/consumer 同源，Issue #5139）。"""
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
    """被检交付 ref 口径：coding 交付分支 `feat/issue-{N}`（#1954 约定的同一条分支）。"""
    try:
        n = int(str(issue_num).strip().lstrip("#"))
    except Exception:
        return ""
    return f"feat/issue-{n}" if n else ""


def qa_delivery_producer_workspace(wt_dir: str) -> str:
    """产出方（coding）工作区路径：inspector 工位（`...[/pr-{k}]/qa`）的同层兄弟 `coding`。

    取不到（工位布局不是 `{issue}[/pr-{k}]/{agent}`）时回落到被检工区本身——宁可指回
    自己，也不猜一个可能不存在的路径。
    """
    d = (wt_dir or "").rstrip("/")
    if not d:
        return ""
    parent, leaf = os.path.split(d)
    if parent and leaf in _INSPECTOR_AGENTS:
        return os.path.join(parent, _DELIVERY_PRODUCER_AGENT)
    return d


def _persist_delivery_degraded_diag(task_id: str, entry: dict) -> None:
    """把交付降级诊断追加进 `agent_tasks.errors`（同 error_code 幂等覆盖、保留 5 条）。

    写通道复用 ``env_extra_security.runtime_agent_tasks_write()`` —— 仓库既有域感知通道：
    单库/同域拓扑只持 ``session_manager.db_lock``，三库拓扑只持 ``owner_lock("runtime")``，
    按拓扑二选一、不嵌套（QA #3770 锁序口径）。此前走
    ``service._persist_task_diagnostic``：它恒取进程 db_lock，而三库拓扑下 runtime 域
    连接是独立 DSN → 跨进程无互斥、且持进程锁做域连接 IO，与本仓锁序口径相反
    （QA PR #2283 Required）。故 repogit 不再反向 import service。

    best-effort：写失败只降级日志，不拖垮派发。
    """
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
    except Exception as e:  # noqa: BLE001 - 诊断失败只降级日志，不拖垮派发
        log.warning(f"repogit delivery degraded diagnostic write failed "
                    f"task={task_id}: {e}")


def record_qa_delivery_degraded(task_id: str, *, repo_key: str = "",
                                issue_num: int | str = 0,
                                reason: str = DELIVERY_DEGRADED_NO_SHA,
                                wt_dir: str = "",
                                code: str = DELIVERY_DEGRADED_NO_SHA) -> dict:
    """交付降级任务级显式记录（#4423 AC）：写 `agent_tasks.errors` 诊断槽。

    以前该场景只有一条 `delivery baseline guard degraded` 日志告警，任务可带着
    「degraded」跑完且审查结论不可回溯。现在按 error_code 幂等覆盖写进诊断槽
    （`diagnostic=True`，最多保留 5 条——与 env_extra_security 解密失败诊断同口径），
    日志告警保留（Loki 检索词不变）。best-effort：写失败只降级日志，不拖垮派发。

    Args:
        code: ``no_delivery_sha``（sha 未解析）/ ``delivery_unaligned``（解析到但未检出
            到工作区）——两种形态分 code 记录，事后可区分「无交付」与「有交付但没对上」。

    Returns:
        写入的诊断条目（无 task_id 时也返回，便于调用方/测试核对口径）。
    """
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
    except Exception as e:  # noqa: BLE001 - 判定失败按不嵌套处理（写通道自身有锁）
        log.debug(f"repogit delivery degraded nested-lock probe failed: {e}")
    _persist_delivery_degraded_diag(task_id, entry)
    return entry


def record_qa_delivery_env_build_failed(agent_type: str = "") -> None:
    """装配失败计数转发（insight /metrics）；任何失败静默——观测不得拖垮派发链路。"""
    try:
        from src.domains.insight.observability import (
            record_qa_delivery_env_build_failed as _record_failure,
        )
        _record_failure(agent_type)
    except Exception as e:  # noqa: BLE001 - worker 包无 prometheus 时 insight 自带 no-op 桩
        log.debug(f"repogit: qa delivery env metric forward failed: {e}")


def _build_qa_delivery_env(env_extra=None, repo_key: str = "",
                           issue_num: int | str = 0,
                           wt_dir: str = "", token: str = "", delivery_info=None,
                           task_id: str = "") -> dict:
    """装配 QA（检测方）交付环境四键 —— Issue #4423 唯一实现，direct/worker 共用。

    纯装配（不执行任何 git 写操作，`token` 仅为调用口径一致）：

    - ``GRAPE_CASE_DIR``：被检交付物落盘工区（= 已按被检 sha 对齐的 inspector 工区，
      复用 ``wt_dir``；消费侧改造另单）；
    - ``GRAPE_DELIVERY_REF``：被检交付 ref（``delivery_info["ref"]`` > env 显式值 > 默认
      ``feat/issue-{N}``）；
    - ``GRAPE_DELIVERY_SHA``：被检交付提交 sha，当 ``delivery_info["aligned"]`` 为真或
      物化树内容度量通过（``tree_verified``）时写入（``sha`` / ``new_sha``）；两者都不
      成立（``dirty_skip`` / ``status_failed`` / ``checkout_failed``）或 sha 没解析出来
      → 空串，并调用 :func:`record_qa_delivery_degraded` 写任务级记录。env 里的显式
      SHA 不作为兜底：未校验的 sha 会让消费侧拿到「env 声称 X、工作区实际 Y」，而
      worker 路径没有 ``check_delivery_alignment`` 兜底（QA PR #2283 Required）；
    - ``GRAPE_DELIVERY_WORKSPACE``：产出方（coding）工作区路径。

    Issue #4842 R2/J5/J7：降级时**额外**带出
    ``GRAPE_DELIVERY_ALTERNATIVE_KIND``（只读：``object_present_checkout_blocked`` /
    ``object_missing_api_ref``）、``GRAPE_DELIVERY_HEAD_CHECK``
    （``degraded_readonly`` / ``degraded_unverified``）与
    ``GRAPE_DELIVERY_DEGRADED_REASON``（如 ``readonly_unrefreshable`` /
    ``pr_query_failed: ...``），让任务上下文/消费侧能按形态选择替代读取方式或先重取
    `pulls get`。这些键只在降级信息里出现，正常对齐仍严格是四键，不改变既有四键契约。

    Issue #6807：对齐不可行时 delivery_info 带 ``tree``（物化目录）与 ``align``
    （aligned/readonly/dirty_skip/no_worktree/unverified）；这里有树就下发
    ``GRAPE_DELIVERY_TREE``（``tree_verified`` 时连同 ``GRAPE_DELIVERY_SHA``），
    降级形态再下发 ``GRAPE_DELIVERY_ALIGN``；本轮回到 aligned 时显式清空上一轮
    残留树路径（覆盖语义）。

    幂等：以自身产出（同源 ``delivery_info``）再装配一次，键值不变。
    降级留痕按 ``no_delivery_sha``（sha 未解析）/ ``delivery_unaligned``（解析到但未对齐）
    分 code 记录，事后可区分「无交付」与「有交付但没对上」。

    Args:
        env_extra: 现有 env（``GRAPE_CASE_DIR`` / ``GRAPE_DELIVERY_WORKSPACE`` / REF 的
            显式值优先）；None/非 dict 按空处理。
        repo_key: 仓库键，仅用于降级诊断定位。
        issue_num: Issue 编号（决定默认交付 ref）。
        wt_dir: inspector 工作区（已对齐被检交付）。
        token: git 凭据（本函数不执行 git 操作）。
        delivery_info: ``_delivery_info()`` 装配的对齐结果（sha/aligned/reason/...）。
        task_id: 任务 id；有值且 SHA 为空时写 ``agent_tasks.errors`` 诊断槽。

    Returns:
        正常对齐时恰好四键；降级时在四键基础上追加
        ``GRAPE_DELIVERY_ALTERNATIVE_KIND`` / ``GRAPE_DELIVERY_HEAD_CHECK`` /
        ``GRAPE_DELIVERY_DEGRADED_REASON``。

    Raises:
        装配异常不在本函数吞掉：由调用方定级 ERROR 并打
        ``grape_qa_delivery_env_build_failed_total`` 指标（缺符号/缺写入点不再降级成 WARNING）。
    """
    base = env_extra if isinstance(env_extra, dict) else {}
    info = delivery_info if isinstance(delivery_info, dict) else {}

    _resolved_sha = ((info.get("sha") or "").strip()
                     or (info.get("new_sha") or "").strip())
    _aligned = bool(info.get("aligned"))
    # Issue #6807：物化树已按被审 sha 自校验通过时同样可作为交付锚点（工位未对齐
    # 不等于交付内容不可用）；未物化/未校验的 sha 仍不得进 env。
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
    # Issue #6807：只有内容度量通过的物化树才导出；本轮没有可信树时清掉上一轮
    # 残留路径/对齐形态，否则消费侧会读旧 head 的树。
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
    # Issue #5981：漂移/重试观测走事件 payload（_anchor_drift/_anchor_redispatch）与结构化
    # 日志，不新增无消费方的 env（QA Standards：推测性通用字段应去除）。
    if not _aligned:
        _code = DELIVERY_DEGRADED_UNALIGNED if _resolved_sha else DELIVERY_DEGRADED_NO_SHA
        record_qa_delivery_degraded(
            task_id, repo_key=repo_key, issue_num=issue_num,
            reason=(info.get("reason") or _code), wt_dir=wt_dir, code=_code)
    return out


