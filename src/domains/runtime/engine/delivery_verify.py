from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time

log = logging.getLogger("devops-bot")

DEFAULT_DELIVERY_VERIFY_SKILLS = ("atomcode-bug-fix",)
ENV_DELIVERY_VERIFY_SKILLS = "GRAPE_DELIVERY_VERIFY_SKILLS"
ENV_DELIVERY_VERIFY_TIMEOUT = "GRAPE_DELIVERY_VERIFY_TIMEOUT_SECONDS"
DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS = 15.0

ENV_DELIVERY_VERIFY_ATTEMPTS = "GRAPE_DELIVERY_VERIFY_ATTEMPTS"
ENV_DELIVERY_VERIFY_BACKOFF = "GRAPE_DELIVERY_VERIFY_BACKOFF_SECONDS"
ENV_DELIVERY_VERIFY_TOTAL_BUDGET = "GRAPE_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS"
ENV_DELIVERY_VERIFY_SLOW_QUERY = "GRAPE_DELIVERY_VERIFY_SLOW_QUERY_SECONDS"
DELIVERY_VERIFY_ATTEMPTS = 3
DEFAULT_DELIVERY_VERIFY_ATTEMPTS = DELIVERY_VERIFY_ATTEMPTS
DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS = 1.0
DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS = 60.0
DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS = 15.0
DELIVERY_QUERY_TIMEOUT_MARKER = "PR 查询超时"
DELIVERY_TIMEOUT_ERROR_CODE = "PR_QUERY_TIMEOUT"
DELIVERY_QUERY_RETRYABLE_MARKER = "PR 查询瞬时失败"
DELIVERY_RETRYABLE_ERROR_CODES = frozenset(("upstream_error", "network_error"))
DELIVERY_RECHECK_RESOLVED_CODE = "CODING_DELIVERY_RECHECK_RESOLVED"
DELIVERY_VERIFY_ISSUE_LOOKUP_MAX_PAGES = 20

DELIVERY_UNVERIFIED_ERROR_CODE = "CODING_DELIVERY_UNVERIFIED"
COMPLETION_GATE_PHASE = "completion_gate"
DELIVERY_UNVERIFIED_ERROR_TYPE = "DeliveryVerificationUnverified"

DISPATCH_ONLY_SKILLS = frozenset({"org-dispatch-cli"})

DELIVERY_NOT_DELIVERED_PREFIX = "Coding 未交付"

DELIVERY_CODE_NO_ISSUE_NUMBER = "no_issue_number"
DELIVERY_CODE_PR_QUERY_FAILED = "pr_query_failed"
DELIVERY_CODE_PR_QUERY_PENDING = "pr_query_pending"
DELIVERY_PENDING_RECHECK_CODE = "CODING_DELIVERY_RECHECK_PENDING"
DELIVERY_CODE_NO_LINKED_PR = "no_linked_pr"
DELIVERY_CODE_ZERO_DELIVERY = "zero_delivery"
DELIVERY_ROOT_CAUSE_ERROR_CODES = frozenset((
    DELIVERY_UNVERIFIED_ERROR_CODE, DELIVERY_TIMEOUT_ERROR_CODE,
    DELIVERY_PENDING_RECHECK_CODE))
A2A_ENTRY_EVENT_TYPE = "a2a_event"
ZERO_DELIVERY_NEXT_STEP = (
    "确认本次改动已提交并推送，且已创建关联 Issue 的 PR；"
    "若工作区无任何提交，重新派发 coding 并核对交付物")
PENDING_RECHECK_NEXT_STEP = (
    "稍后在托管平台复核该 Issue 是否已有开放/已合并 PR；确认存在后结案，"
    "仍超时则记录后择机重试")
NO_LINKED_PR_NEXT_STEP = "补建关联该 Issue 的 PR，或人工复核本次交付是否遗漏推送/建 PR"
QUERY_FAILED_NEXT_STEP = "重试交付核验；仍失败则人工复核托管平台 PR 关联"
DELIVERY_TIMEOUT_SUGGESTED_ACTION = "retry_delivery_verify"

CODEARTS_WRITE_DENIED_CODE = "codearts_write_denied"
CODEARTS_WRITE_DENIED_ERROR_CODE = "CODEARTS_WRITE_DENIED"
CODEARTS_WRITE_DENIED_PREFIX = "codearts 写权限被拒且零产出"
DEFAULT_WRITE_DENIED_MARKERS = (
    "permission requested:",
    "permission.asked",
    "permission denied:",
    "permission denied by policy",
)
ENV_WRITE_DENIED_MARKERS = "GRAPE_CODEARTS_WRITE_DENIED_MARKERS"
CODEARTS_GIT_PROBE_TIMEOUT_SECONDS = 10.0
ENV_GIT_PROBE_TIMEOUT = "GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS"
COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS = 60
ENV_COMMIT_CLOCK_TOLERANCE = "GRAPE_CODEARTS_COMMIT_CLOCK_TOLERANCE_SECONDS"

_delivery_verify_total = None
try:
    from prometheus_client import Counter as _PC
    from src.domains.insight import public as _obs_public
    _delivery_verify_total = _PC(
        "grape_runtime_delivery_verify_total",
        "coding delivery verification outcomes by result code (issue #4440)",
        ["outcome"], registry=_obs_public.prometheus_registry())
except Exception as _e:
    _delivery_verify_total = None
    log.warning(f"delivery verify counter unavailable: {type(_e).__name__}: {_e}")


_codearts_write_denied_total = None
try:
    from prometheus_client import Counter as _PC2
    from src.domains.insight import public as _obs_public2
    _codearts_write_denied_total = _PC2(
        "grape_codearts_write_denied_total",
        "codearts tasks demoted from success because writes were denied and the "
        "worktree had no changes (issue #5370)",
        registry=_obs_public2.prometheus_registry())
except Exception as _e2:
    _codearts_write_denied_total = None
    log.warning(f"codearts write-denied counter unavailable: {type(_e2).__name__}: {_e2}")


_delivery_slow_query_total = None
try:
    from prometheus_client import Counter as _PC3
    from src.domains.insight import public as _obs_public3
    _delivery_slow_query_total = _PC3(
        "grape_runtime_delivery_verify_slow_query_total",
        "single delivery PR query attempts exceeding the slow threshold (issue #6917)",
        ["repo"], registry=_obs_public3.prometheus_registry())
except Exception as _e3:
    _delivery_slow_query_total = None
    log.warning(f"delivery slow-query counter unavailable: {type(_e3).__name__}: {_e3}")


def _bump_slow_query_metric(repo_key: str) -> None:
    if _delivery_slow_query_total is None:
        return
    try:
        _delivery_slow_query_total.labels(repo=repo_key or "").inc()
    except Exception:
        log.warning("delivery slow-query metric bump failed")


def _bump_codearts_write_denied_metric() -> None:
    if _codearts_write_denied_total is None:
        return
    try:
        _codearts_write_denied_total.inc()
    except Exception:
        log.warning("codearts write-denied metric bump failed")


def _bump_delivery_verify_metric(result) -> None:
    r = result or {}
    if not _delivery_verify_total or not r.get("applies"):
        return
    outcome = "delivered" if r.get("delivered") else (r.get("code") or "unknown")
    try:
        _delivery_verify_total.labels(outcome=outcome).inc()
    except Exception:
        log.warning("delivery verify metric bump failed")


def _verify_timeout_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_TIMEOUT) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS
    return val if val > 0 else DEFAULT_DELIVERY_VERIFY_TIMEOUT_SECONDS


def _delivery_attempts() -> int:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_ATTEMPTS) or "").strip()
    try:
        val = int(raw) if raw else DELIVERY_VERIFY_ATTEMPTS
    except ValueError:
        val = DELIVERY_VERIFY_ATTEMPTS
    return val if val >= 1 else 1


def _verify_attempts() -> int:
    return _delivery_attempts()


def _pr_numbers(prs) -> list:
    numbers = []
    for p in prs:
        try:
            n = int(p.get("number") or p.get("iid") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            numbers.append(n)
    return numbers


def _delivery_backoff_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_BACKOFF) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS
    return val if val >= 0 else DEFAULT_DELIVERY_VERIFY_BACKOFF_SECONDS


def _delivery_total_budget_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_TOTAL_BUDGET) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS
    return val if val >= 1 else DEFAULT_DELIVERY_VERIFY_TOTAL_BUDGET_SECONDS


def _delivery_slow_query_seconds() -> float:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_SLOW_QUERY) or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS
    except ValueError:
        val = DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS
    return val if val >= 0 else DEFAULT_DELIVERY_VERIFY_SLOW_QUERY_SECONDS


def is_delivery_unverified(result) -> bool:
    return (bool(result) and result.get("delivered") is False
            and not result.get("pending_recheck"))


def delivery_unverified_error_entry(result, skill: str = "") -> dict:
    r = result or {}
    entry = {"error_code": DELIVERY_UNVERIFIED_ERROR_CODE,
             "phase": COMPLETION_GATE_PHASE,
             "error_type": DELIVERY_UNVERIFIED_ERROR_TYPE,
             "code": r.get("code") or "",
             "message": r.get("reason") or "",
             "next_step": r.get("next_step") or _next_step_for_code(r.get("code")),
             "skill": skill or ""}
    if "retryable" in r:
        entry["retryable"] = bool(r.get("retryable"))
    if r.get("suggested_action"):
        entry["suggested_action"] = r.get("suggested_action")
    return entry


def _next_step_for_code(code) -> str:
    c = str(code or "")
    if c == DELIVERY_CODE_PR_QUERY_PENDING:
        return PENDING_RECHECK_NEXT_STEP
    if c == DELIVERY_CODE_PR_QUERY_FAILED:
        return QUERY_FAILED_NEXT_STEP
    if c in (DELIVERY_CODE_NO_LINKED_PR, DELIVERY_CODE_ZERO_DELIVERY):
        return NO_LINKED_PR_NEXT_STEP
    return ""


def is_delivery_pending(result) -> bool:
    return bool(result) and result.get("delivered") is False \
        and bool(result.get("pending_recheck"))


def pending_recheck_failure_info(result) -> dict:
    r = result or {}
    return {"error_type": "DeliveryVerificationPendingRecheck",
            "error_code": DELIVERY_TIMEOUT_ERROR_CODE,
            "pending_recheck": True,
            "code": r.get("code") or DELIVERY_CODE_PR_QUERY_PENDING,
            "message": r.get("reason") or "",
            "retryable": bool(r.get("retryable", True)),
            "suggested_action": (r.get("suggested_action")
                                 or DELIVERY_TIMEOUT_SUGGESTED_ACTION),
            "next_step": r.get("next_step") or PENDING_RECHECK_NEXT_STEP}


def pending_recheck_entry(result, skill: str = "") -> dict:
    r = result or {}
    return {"error_code": DELIVERY_PENDING_RECHECK_CODE,
            "code": r.get("code") or DELIVERY_CODE_PR_QUERY_PENDING,
            "timeout_error_code": DELIVERY_TIMEOUT_ERROR_CODE,
            "issue": r.get("issue_number") or 0,
            "repo_key": r.get("repo_key") or "",
            "message": r.get("reason") or "",
            "next_step": r.get("next_step") or PENDING_RECHECK_NEXT_STEP,
            "retryable": bool(r.get("retryable", True)),
            "suggested_action": r.get("suggested_action") or DELIVERY_TIMEOUT_SUGGESTED_ACTION,
            "skill": skill or ""}


def recheck_pending_delivery(entry) -> dict:
    r = entry or {}
    repo_key = str(r.get("repo_key") or "")
    num = _issue_number_of(r.get("issue"))
    if not repo_key or not num:
        return {"delivered": False, "code": DELIVERY_CODE_PR_QUERY_FAILED,
                "reason": "待复核记录缺少 repo_key/issue，无法复核", "prs": []}
    try:
        prs, err = find_delivery_prs(repo_key, num)
    except Exception as e:
        return {"delivered": False, "code": DELIVERY_CODE_PR_QUERY_FAILED,
                "reason": f"复核查询异常：{str(e)[:200]}", "prs": []}
    if err:
        code = (DELIVERY_CODE_PR_QUERY_PENDING
                if err.startswith(DELIVERY_QUERY_TIMEOUT_MARKER)
                else DELIVERY_CODE_PR_QUERY_FAILED)
        return {"delivered": False, "code": code, "reason": err, "prs": []}
    if not prs:
        return {"delivered": False, "code": DELIVERY_CODE_NO_LINKED_PR,
                "reason": f"Issue #{num} 复核仍无关联 PR", "prs": []}
    numbers = _pr_numbers(prs)
    return {"delivered": True, "code": "", "reason": "复核通过", "prs": numbers}


@contextlib.contextmanager
def _default_recheck_cursor():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _commit_cursor(cursor, commit=None) -> None:
    try:
        if commit is not None:
            commit()
            return
        _conn = getattr(cursor, "connection", None)
        if _conn is not None:
            _conn.commit()
            return
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.commit()
    except Exception as e:
        log.debug(f"delivery verify: recheck commit failed: {e}")


def _dt_age_minutes(s: str | None, now: float | None = None) -> float | None:
    if not s:
        return None
    from datetime import datetime, timezone
    txt = str(s).strip()
    dt = None
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        pass
    if dt is None:
        for _fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt = datetime.strptime(txt, _fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    _now = now if now is not None else time.time()
    age = (_now - dt.timestamp()) / 60.0
    if age < 0:
        return 0.0
    return age


def recheck_pending_deliveries_once(*, cursor_factory=None, limit: int = 50,
                                   window_hours: int | None = None,
                                   scan_limit: int | None = None,
                                   commit=None) -> int:
    factory = cursor_factory or _default_recheck_cursor
    _scan = int(scan_limit) if scan_limit and scan_limit > 0 else int(limit)
    resolved = 0
    try:
        from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
        with factory() as c:
            rows = c.execute(
                "SELECT id, errors, completed_at FROM agent_tasks WHERE errors LIKE ? "
                "ORDER BY completed_at DESC LIMIT ?",
                (f"%{DELIVERY_PENDING_RECHECK_CODE}%", _scan)).fetchall()
        now = time.time()
        candidates = []
        for tid, raw, _completed_at in (rows or []):
            if window_hours is not None:
                _age = _dt_age_minutes(_completed_at, now)
                if _age is not None and _age > window_hours * 60:
                    continue
            candidates.append((tid, raw))
            if len(candidates) >= limit:
                break
        for tid, raw in candidates:
            try:
                items = parse_task_errors(raw)
                changed = False
                for it in items:
                    if (not isinstance(it, dict)
                            or it.get("error_code") != DELIVERY_PENDING_RECHECK_CODE):
                        continue
                    out = recheck_pending_delivery(it)
                    if not out.get("delivered"):
                        continue
                    it["resolved_error_code"] = DELIVERY_RECHECK_RESOLVED_CODE
                    it["error_code"] = DELIVERY_RECHECK_RESOLVED_CODE
                    it["code"] = ""
                    it["resolved_prs"] = out.get("prs") or []
                    it["message"] = f"复核通过：关联 PR {out.get('prs') or []}"
                    changed = True
                if not changed:
                    continue
                with factory() as c:
                    c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                              (json.dumps(items, ensure_ascii=False), tid))
                    _commit_cursor(c, commit)
                resolved += 1
                log.info(f"delivery verify: pending recheck resolved task={tid}")
            except Exception as e:
                log.warning(f"delivery verify: recheck task={tid} failed: {e}")
    except Exception as e:
        log.warning(f"delivery verify: pending recheck sweep failed: {e}")
    return resolved


def not_delivered_message(result) -> str:
    r = result or {}
    code = str(r.get("code") or "")
    if code == DELIVERY_CODE_PR_QUERY_PENDING:
        head = f"⚠️ 交付未核验（{DELIVERY_TIMEOUT_ERROR_CODE}）：PR 查询超时"
    elif code in (DELIVERY_CODE_NO_LINKED_PR, DELIVERY_CODE_ZERO_DELIVERY):
        head = "⚠️ 已确认无关联 PR，Coding 未交付"
    else:
        head = f"⚠️ {DELIVERY_NOT_DELIVERED_PREFIX}"
    msg = f"{head}：{r.get('reason') or ''}"
    next_step = str(r.get("next_step") or "").strip()
    if next_step:
        msg += f"（下一步：{next_step}）"
    return msg


def delivery_verify_skills() -> tuple:
    raw = (os.environ.get(ENV_DELIVERY_VERIFY_SKILLS) or "").strip()
    if not raw:
        return DEFAULT_DELIVERY_VERIFY_SKILLS
    items = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    return items or DEFAULT_DELIVERY_VERIFY_SKILLS


def is_a2a_entered(event_type) -> bool:
    return str(event_type or "").strip().lower() == A2A_ENTRY_EVENT_TYPE


def delivery_verify_applies(agent_type: str, skill: str,
                            entered_via_a2a: bool = False) -> bool:
    if (agent_type or "").strip().lower() != "coding":
        return False
    s = (skill or "").strip().lower()
    if s in DISPATCH_ONLY_SKILLS:
        return False
    if entered_via_a2a:
        return True
    if not s:
        log.warning("delivery verify: empty skill for coding task; "
                    "skip verification (fail-open)")
        return False
    return s in delivery_verify_skills()


def _issue_text(issue_id) -> str:
    return str(issue_id or "").strip().lstrip("#")


def is_pr_subscription_issue_id(issue_id) -> bool:
    return _issue_text(issue_id).lower().startswith("pr")


def _issue_number_of(issue_id):
    if is_pr_subscription_issue_id(issue_id):
        return 0
    from src.kernel.issue_ident import is_actionable_issue_number, native_issue_number
    num = native_issue_number(_issue_text(issue_id))
    if not is_actionable_issue_number(num):
        return 0
    return num


def _find_delivery_prs_now(repo_key: str, issue_number):
    from src.domains.runtime.issues_center import _pr_related_issue_refs, _pr_vcs_client

    client = _pr_vcs_client(repo_key)
    if client is None:
        return [], "仓库未配置 bot token，无法查询托管平台 PR"
    _lookup = getattr(client, "list_prs_for_issue", None)
    try:
        if callable(_lookup) and isinstance(issue_number, int):
            resp = _lookup(issue_number, head=f"feat/issue-{issue_number}",
                           max_pages=DELIVERY_VERIFY_ISSUE_LOOKUP_MAX_PAGES)
        else:
            resp = client.list_prs(state="all")
    except Exception as e:
        return [], f"PR 查询异常：{str(e)[:200]}"
    if isinstance(resp, dict):
        _code = str(resp.get("error_code") or "")
        _detail = str(resp.get("error") or resp)[:200]
        if _code in DELIVERY_RETRYABLE_ERROR_CODES:
            return [], f"{DELIVERY_QUERY_RETRYABLE_MARKER}（{_code}）：{_detail}"
        return [], f"PR 查询失败：{_detail}"
    matched = []
    for pr in (resp or []):
        if isinstance(pr, dict) and issue_number in _pr_related_issue_refs(pr):
            matched.append(pr)
    return matched, ""


def find_delivery_prs(repo_key: str, issue_number):
    timeout = _verify_timeout_seconds()
    attempts = _delivery_attempts()
    base_backoff = _delivery_backoff_seconds()
    budget = _delivery_total_budget_seconds()
    slow_threshold = _delivery_slow_query_seconds()
    started = time.monotonic()
    err = ""
    for attempt in range(1, attempts + 1):
        remaining = budget - (time.monotonic() - started)
        if attempt > 1:
            delay = min(base_backoff * (2 ** (attempt - 2)), max(remaining, 0.0))
            if delay > 0:
                time.sleep(delay)
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                log.warning(f"delivery verify: retry budget exhausted repo={repo_key} "
                            f"issue=#{issue_number} after attempt={attempt - 1}")
                break
        box = {}

        def _run(_box=box):
            try:
                _box["result"] = _find_delivery_prs_now(repo_key, issue_number)
            except Exception as e:
                _box["error"] = e

        attempt_started = time.monotonic()
        t = threading.Thread(target=_run, name="delivery-verify-prs", daemon=True)
        t.start()
        join_for = min(timeout, max(remaining, 0.0))
        t.join(join_for)
        elapsed = time.monotonic() - attempt_started
        if elapsed >= slow_threshold:
            log.warning(f"delivery verify: slow pr lookup repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt} elapsed={elapsed:.1f}s "
                        f"threshold={slow_threshold:g}s")
            _bump_slow_query_metric(repo_key)
        if t.is_alive():
            err = f"{DELIVERY_QUERY_TIMEOUT_MARKER}（>{join_for:g}s，第 {attempt} 次）"
            log.warning(f"delivery verify: pr lookup timeout repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt}/{attempts}")
            if attempt >= attempts:
                break
            t.join(max(budget - (time.monotonic() - started), 0.0))
            if t.is_alive():
                log.warning(f"delivery verify: abandon retries, prior pr lookup still "
                            f"running repo={repo_key} issue=#{issue_number} "
                            f"attempt={attempt}")
                break
            continue
        if "error" in box:
            return [], f"PR 查询异常：{str(box['error'])[:200]}"
        prs, qerr = box.get("result") or ([], "")
        if not qerr:
            return prs, ""
        err = qerr
        if qerr.startswith(DELIVERY_QUERY_RETRYABLE_MARKER) and attempt < attempts:
            log.warning(f"delivery verify: retryable query failure repo={repo_key} "
                        f"issue=#{issue_number} attempt={attempt}/{attempts}: {qerr}")
            continue
        return [], qerr
    return [], err


def write_denied_markers() -> tuple:
    raw = (os.environ.get(ENV_WRITE_DENIED_MARKERS) or "").strip()
    if not raw:
        return DEFAULT_WRITE_DENIED_MARKERS
    items = tuple(s.strip().lower() for s in raw.split(",") if s.strip())
    return items or DEFAULT_WRITE_DENIED_MARKERS


def _env_float(name: str, default: float, minimum: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if val >= minimum else default


def git_probe_timeout_seconds() -> float:
    return _env_float(ENV_GIT_PROBE_TIMEOUT, CODEARTS_GIT_PROBE_TIMEOUT_SECONDS, 1.0)


def commit_clock_tolerance_seconds() -> int:
    return int(_env_float(ENV_COMMIT_CLOCK_TOLERANCE, COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS, 0.0))


def has_write_denied_evidence(result_text) -> bool:
    text = str(result_text or "").lower()
    if not text:
        return False
    return any(marker in text for marker in write_denied_markers())


def _git_probe(workdir: str, *args) -> tuple:
    import subprocess
    try:
        p = subprocess.run(["git", "-C", workdir, *args], capture_output=True,
                           text=True, timeout=git_probe_timeout_seconds())
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"[:200]
    return p.returncode, (p.stdout or "").strip()


def _iso_to_epoch(value) -> float:
    from datetime import datetime, timezone
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def _delivery_platform_dirt() -> tuple:
    from src.domains.runtime.engine import repogit as _rg
    return tuple(_rg._DIRT_IGNORE_NAMES), tuple(_rg._DIRT_IGNORE_PREFIXES)


def _porcelain_paths(line: str) -> list:
    s = (line or "")[3:] if len(line or "") > 3 else ""
    out = []
    for part in s.split(" -> "):
        part = part.strip()
        if not part:
            continue
        if part.startswith('"') and part.endswith('"') and len(part) >= 2:
            part = part[1:-1]
        out.append(part)
    return out


def _filter_platform_artifacts(porcelain_lines) -> list:
    names, prefixes = _delivery_platform_dirt()
    kept = []
    for line in porcelain_lines or []:
        if not isinstance(line, str) or not line.strip():
            continue
        paths = _porcelain_paths(line)
        if not paths:
            kept.append(line)
            continue
        is_platform = False
        for p in paths:
            if p in names or any(p.startswith(pr) for pr in prefixes):
                is_platform = True
                break
        if not is_platform:
            kept.append(line)
    return kept


def workdir_has_delivery_evidence(workdir: str, since: str = "") -> tuple:
    wd = str(workdir or "").strip()
    if not wd or not os.path.isdir(wd):
        return False, f"workdir 不可用（{wd or '<empty>'}）"
    _probe_failures = []
    rc, out = _git_probe(wd, "rev-parse", "--is-inside-work-tree")
    if rc == -1:
        _probe_failures.append(out)
    if rc != 0 or out != "true":
        if _probe_failures:
            return False, f"git 探测失败（{_probe_failures[0][:120]}），无法确认工作区交付状态"
        return False, f"workdir 非 git 仓库（{(out or '')[:80]}）"
    rc, out = _git_probe(wd, "status", "--porcelain")
    if rc == -1:
        _probe_failures.append(out)
    elif rc == 0 and out:
        _real = _filter_platform_artifacts(out.splitlines())
        if _real:
            return True, f"git status 有 {len(_real)} 条改动（过滤平台物化产物后）"
    since_epoch = _iso_to_epoch(since)
    if since_epoch:
        rc, out = _git_probe(wd, "log", "-1", "--format=%H %ct")
        if rc == -1:
            _probe_failures.append(out)
        else:
            _parts = (out or "").split()
            if rc == 0 and len(_parts) >= 2 and _parts[1].isdigit():
                if int(_parts[1]) >= int(since_epoch) - commit_clock_tolerance_seconds():
                    return True, f"本次执行窗口内有 commit {_parts[0][:12]}"
    rc, out = _git_probe(wd, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if rc == -1:
        _probe_failures.append(out)
    elif rc == 0 and out.isdigit() and int(out) > 0:
        return True, f"有 {out} 个未推送 commit"
    if _probe_failures:
        return False, (f"git 探测失败（{_probe_failures[0][:120]}），"
                       f"无法确认工作区交付状态")
    return False, "工作区干净且无本次执行产生的 commit"


def detect_codearts_write_denied(result_text, workdir: str = "", engine: str = "",
                                 since: str = "") -> dict:
    result = {"applies": False, "denied": False, "code": "", "reason": "", "evidence": ""}
    eng = str(engine or "").strip().lower()
    if "codearts" not in eng:
        return result
    if "acp" in eng:
        return result
    if not has_write_denied_evidence(result_text):
        return result
    result["applies"] = True
    result["evidence"] = "permission-denied marker in agent output"
    has_evidence, why = workdir_has_delivery_evidence(workdir, since)
    if has_evidence:
        result["reason"] = f"拒绝写证据存在但工作区已有交付（{why}），不判零产出"
        log.info(f"codearts write-denied: not demoting, worktree has evidence ({why})")
        return result
    if why.startswith("git 探测失败"):
        result["denied"] = False
        result["reason"] = f"拒绝写证据存在但 {why}，不降级（避免把探测故障误归因为白名单缺陷）"
        log.warning(f"codearts write-denied: probe failed, not demoting ({why})")
        return result
    result.update(denied=True, code=CODEARTS_WRITE_DENIED_CODE,
                  reason=("输出含拒绝写证据且工作区无 git 改动/commit"
                          f"（{why}）：per-task 写权限白名单未生效，任务零产出"))
    log.warning(f"codearts write-denied detected: {result['reason']}")
    _bump_codearts_write_denied_metric()
    return result


def codearts_write_denied_result(reason: str = "") -> dict:
    _bump_codearts_write_denied_metric()
    return {
        "applies": True,
        "denied": True,
        "code": CODEARTS_WRITE_DENIED_CODE,
        "reason": reason or (
            "codearts 写权限被拒（permission requested）且工作区无 git 改动/commit"
            "（worker 侧核实）：per-task 写权限白名单未生效，任务零产出"),
        "evidence": "worker-reported write_denied",
    }


def is_codearts_write_denied(result) -> bool:
    return bool(result) and result.get("denied") is True


def codearts_write_denied_error_entry(result, skill: str = "") -> dict:
    r = result or {}
    return {"error_code": CODEARTS_WRITE_DENIED_ERROR_CODE,
            "code": r.get("code") or CODEARTS_WRITE_DENIED_CODE,
            "message": r.get("reason") or "",
            "skill": skill or ""}


def codearts_write_denied_message(result) -> str:
    r = result or {}
    return f"⚠️ {CODEARTS_WRITE_DENIED_PREFIX}（{r.get('code') or CODEARTS_WRITE_DENIED_CODE}）：{r.get('reason') or ''}"


def verify_coding_delivery(repo_key: str, issue_id, agent_type: str, skill: str,
                           entered_via_a2a: bool = False) -> dict:
    result = {"applies": False, "delivered": True, "code": "", "reason": "",
              "next_step": "", "prs": []}
    if not delivery_verify_applies(agent_type, skill, entered_via_a2a):
        return result
    if is_pr_subscription_issue_id(issue_id):
        log.info(f"delivery verify: skip PR-subscription pseudo issue_id={issue_id!r}")
        return result
    result["applies"] = True
    result["repo_key"] = repo_key
    num = _issue_number_of(issue_id)
    result["issue_number"] = num
    if not num:
        result.update(delivered=False, code=DELIVERY_CODE_NO_ISSUE_NUMBER,
                      reason="无关联需求编号，无法核实关联 PR",
                      next_step=QUERY_FAILED_NEXT_STEP, retryable=False)
        log.info(f"delivery verify: no issue number for skill={skill} issue_id={issue_id!r}")
        return result
    try:
        prs, err = find_delivery_prs(repo_key, num)
    except Exception as e:
        result.update(delivered=False, code=DELIVERY_CODE_PR_QUERY_FAILED,
                      reason=f"交付核实异常：{str(e)[:200]}",
                      next_step=QUERY_FAILED_NEXT_STEP, retryable=True,
                      suggested_action=DELIVERY_TIMEOUT_SUGGESTED_ACTION)
        log.warning(f"delivery verify: query error repo={repo_key} issue=#{num}: {e}")
        return result
    if err:
        if err.startswith(DELIVERY_QUERY_TIMEOUT_MARKER):
            result.update(delivered=False, pending_recheck=True,
                          code=DELIVERY_CODE_PR_QUERY_PENDING,
                          error_code=DELIVERY_TIMEOUT_ERROR_CODE,
                          retryable=True,
                          suggested_action=DELIVERY_TIMEOUT_SUGGESTED_ACTION,
                          next_step=PENDING_RECHECK_NEXT_STEP,
                          reason=f"{err}，已重试并转待复核（不计失败），请复核 Issue #{num} 关联 PR")
            log.error(f"delivery verify: query timeout repo={repo_key} issue=#{num} "
                      f"skill={skill} -> pending recheck: {err}")
            return result
        result.update(delivered=False, code=DELIVERY_CODE_PR_QUERY_FAILED, reason=err,
                      next_step=QUERY_FAILED_NEXT_STEP, retryable=True,
                      suggested_action=DELIVERY_TIMEOUT_SUGGESTED_ACTION)
        log.error(f"delivery verify: query failed repo={repo_key} issue=#{num}: {err}")
        return result
    if not prs:
        if entered_via_a2a:
            result.update(delivered=False, code=DELIVERY_CODE_ZERO_DELIVERY,
                          reason=f"A2A 进入的 coding 任务在 Issue #{num} 无关联 PR（零交付）",
                          next_step=ZERO_DELIVERY_NEXT_STEP, retryable=False)
            log.warning(f"delivery verify: zero delivery (A2A) repo={repo_key} "
                        f"issue=#{num} skill={skill}")
            return result
        result.update(delivered=False, code=DELIVERY_CODE_NO_LINKED_PR,
                      reason=f"Issue #{num} 在托管平台无关联 PR", retryable=False)
        log.warning(f"delivery verify: no linked PR repo={repo_key} issue=#{num} skill={skill}")
        return result
    numbers = _pr_numbers(prs)
    result["prs"] = numbers
    log.info(f"delivery verify: delivered repo={repo_key} issue=#{num} "
             f"prs={numbers} skill={skill}")
    return result


def verify_coding_delivery_safe(repo_key: str, issue_id, agent_type: str, skill: str,
                                entered_via_a2a: bool = False) -> dict:
    if not delivery_verify_applies(agent_type, skill, entered_via_a2a):
        return {"applies": False, "delivered": True, "code": "", "reason": "",
                "next_step": "", "prs": []}
    try:
        result = verify_coding_delivery(repo_key, issue_id, agent_type, skill,
                                        entered_via_a2a)
    except Exception as e:
        log.warning(f"delivery verify: crashed repo={repo_key} issue={issue_id!r} "
                    f"skill={skill} a2a={entered_via_a2a}: {e}")
        result = {"applies": True, "delivered": False,
                  "code": DELIVERY_CODE_PR_QUERY_FAILED,
                  "reason": f"交付核实异常：{str(e)[:200]}",
                  "next_step": QUERY_FAILED_NEXT_STEP, "retryable": True,
                  "suggested_action": DELIVERY_TIMEOUT_SUGGESTED_ACTION, "prs": []}
    _bump_delivery_verify_metric(result)
    return result


def verify_task_delivery(task_id) -> dict | None:
    if not task_id:
        return None
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT repo_key, issue_id, agent_type, skill, event_type "
                "FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
        if not row:
            return None
        repo_key, issue_id, agent_type, skill, event_type = row
        if (agent_type or "").strip().lower() != "coding":
            return None
        return verify_coding_delivery_safe(
            repo_key or "", issue_id or "", agent_type, skill or "",
            is_a2a_entered(event_type))
    except Exception as e:
        log.warning(f"delivery verify: load task {task_id} failed: {e}")
        return None
