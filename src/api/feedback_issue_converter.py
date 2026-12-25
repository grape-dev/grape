
import os

import asyncio
import time
import uuid

from src.domains.mgmt import public as _mgmt_public

from src.kernel.config import log

from src.api.feedback_defect_fp import defect_fingerprint

from src.domains.runtime.vcs.redact import redact_text

_OFFICIAL_SKILLS_REPO = "grape-dev/grape-skills"

GRAPE_FEEDBACK_OFFICIAL_ISSUE = os.environ.get("GRAPE_FEEDBACK_OFFICIAL_ISSUE", "1").strip()

GRAPE_SKILLS_PROVIDER = os.environ.get("GRAPE_SKILLS_PROVIDER", "gitcode").strip() or "gitcode"

FEEDBACK_CATEGORY_OTHER = "other"

def _provider_module(provider: str):
    from src.domains.runtime.vcs.providers import _MODULES
    mod = _MODULES.get(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    return mod

def _official_skills_target():
    repo = _OFFICIAL_SKILLS_REPO
    if not repo or "/" not in repo:
        return None
    owner, rname = repo.split("/", 1)
    if not owner or not rname:
        return None
    mod = _provider_module(GRAPE_SKILLS_PROVIDER)
    try:
        from src.domains.mgmt.user.db import get_global_bot_token_for
        token = get_global_bot_token_for(GRAPE_SKILLS_PROVIDER)
    except Exception:
        token = ""
    return (GRAPE_SKILLS_PROVIDER, owner, rname, token)

def _feedback_official_issue_enabled() -> bool:
    return GRAPE_FEEDBACK_OFFICIAL_ISSUE.lower() not in ("0", "false", "no")

def _repo_target(repo_key: str):
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    return (provider or "gitcode", owner or "", repo or "")

def _repo_bot_token(repo_key: str):
    from src.kernel.repo_key import parse_repo_key
    provider = parse_repo_key(repo_key)[0] or "gitcode"
    try:
        return _provider_module(provider).bot_token(repo_key) or ""
    except Exception:
        return ""

def _create_provider_issue(provider: str, owner: str, repo: str, token: str,
                           title: str, body: str) -> dict:
    import urllib.parse
    from src.domains.runtime.vcs.providers import translate_inbound
    mod = _provider_module(provider)
    url = f"{mod.API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}/issues"
    neutral = {"title": _clip_title(title), "body": body, "assignee": ""}
    payload = translate_inbound(provider, "issues", "create", neutral,
                                {"owner_repo": f"{owner}/{repo}"})
    resp = mod.request("POST", url, token, payload)
    number = resp.get("number") or resp.get("iid") or 0
    issue_url = _issue_url(provider, owner, repo, number)
    return {"number": number, "url": issue_url}

def _issue_url(provider: str, owner: str, repo: str, number) -> str:
    if not number:
        return ""
    from src.kernel.repo_key import issue_web_url
    return issue_web_url(f"{provider}:{owner}/{repo}", number)

_CLAIM_PREFIX = "pending:"
_CLAIM_TTL = 600
_CLAIM_ON = os.environ.get("FEEDBACK_CLAIM", "1") != "0"
_DEDUP_ON = os.environ.get("FEEDBACK_TITLE_DEDUP", "1") != "0"

_FINGERPRINT_DEDUP_DEFAULT = 1
_DEFECT_DAILY_DEFAULT = 1
_TARGET_DAILY_DEFAULT = 300
_QUOTA_KEEP_DAYS_DEFAULT = 30


def _fingerprint_dedup_on() -> bool:
    raw = os.environ.get("FEEDBACK_FINGERPRINT_DEDUP", "")
    if not raw.strip():
        return bool(_FINGERPRINT_DEDUP_DEFAULT)
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _int_env(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, "") or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _defect_daily_limit() -> int:
    return max(_int_env("FEEDBACK_ISSUE_DEFECT_DAILY", _DEFECT_DAILY_DEFAULT), 0)


def _quota_keep_days() -> int:
    return max(_int_env("FEEDBACK_ISSUE_QUOTA_KEEP_DAYS", _QUOTA_KEEP_DAYS_DEFAULT), 1)


def _target_daily_limit() -> int:
    return max(_int_env("FEEDBACK_ISSUE_TARGET_DAILY", _TARGET_DAILY_DEFAULT), 0)


def _quota_window(now=None) -> str:
    from datetime import datetime, timedelta, timezone
    t = now or datetime.now(timezone(timedelta(hours=8)))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone(timedelta(hours=8)))
    return t.astimezone(timezone(timedelta(hours=8))).strftime("%Y%m%d")


_BEST_EFFORT_WARNED: dict = {}
_BEST_EFFORT_WARN_INTERVAL_S = 3600
_SCHEMA_ALERT_INTERVAL_S = 600


def _best_effort(action, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception:
        now = time.time()
        last = _BEST_EFFORT_WARNED.get(action, 0.0)
        if now - last >= _BEST_EFFORT_WARN_INTERVAL_S:
            _BEST_EFFORT_WARNED[action] = now
            log.warning(f"feedback→issue: {action} failed (bookkeeping degraded)")
        else:
            log.debug(f"feedback→issue: {action} failed (ignored)")
        return None


_SCHEMA_ALERT_AT = [0.0]


def _schema_alert(action: str) -> None:
    now = time.time()
    if now - _SCHEMA_ALERT_AT[0] >= _SCHEMA_ALERT_INTERVAL_S:
        _SCHEMA_ALERT_AT[0] = now
        log.error(f"feedback→issue: {action}; conversion paused until migration "
                  f"202611270005 is applied")


def _purge_old_quota_windows() -> None:
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone(timedelta(hours=8)))
              - timedelta(days=_quota_keep_days()))
    _best_effort("quota purge", _mgmt_public.feedback_issue_quota_purge,
                 cutoff.strftime("%Y%m%d"))

_MAX_TITLE_LEN = 200
_TITLE_ELLIPSIS = "…"


def _clip_title(title) -> str:
    t = (title or "").strip()
    if len(t) <= _MAX_TITLE_LEN:
        return t
    return t[: _MAX_TITLE_LEN - len(_TITLE_ELLIPSIS)] + _TITLE_ELLIPSIS


def _norm_title(t):
    return "".join((t or "").split()).replace("（", "(").replace("）", ")").lower()


def _claim_value():
    return f"{_CLAIM_PREFIX}{int(time.time())}:{uuid.uuid4().hex[:8]}"


def _claim(row_id) -> bool:
    if not _CLAIM_ON:
        return True
    return _mgmt_public.feedback_claim_row(_claim_value(), row_id)


def _release(row_id) -> None:
    _mgmt_public.feedback_release_claim(row_id, _CLAIM_PREFIX)


def _reclaim_stale_claims() -> int:
    now = int(time.time())
    stale = []
    for rid, url in _mgmt_public.feedback_list_claims(_CLAIM_PREFIX):
        try:
            ts = int((url or "").split(":")[1])
        except Exception:
            ts = 0
        if ts == 0 or ts < now - _CLAIM_TTL:
            stale.append(rid)
    for rid in stale:
        _mgmt_public.feedback_release_claim(rid, _CLAIM_PREFIX)
    if stale:
        log.warning(f"feedback→issue: reclaimed {len(stale)} stale claim(s)")
    return len(stale)


_FAIL_ESCALATE_DEFAULT = 3

def _fail_escalate_at() -> int:
    try:
        return max(int(os.environ.get("FEEDBACK_CONVERT_FAIL_ESCALATE", "")
                       or _FAIL_ESCALATE_DEFAULT), 1)
    except Exception:
        return _FAIL_ESCALATE_DEFAULT


def _fail_is_escalation(times: int, prev: int) -> bool:
    threshold = _fail_escalate_at()
    if times < threshold:
        return False
    if prev < threshold:
        return True
    return False


def _note_failure(fid, reason: str, provider: str = "", owner: str = "",
                  repo: str = "", prev_count: int = 0) -> None:
    try:
        times = _mgmt_public.feedback_bump_convert_fail(fid)
    except Exception as e:
        times = 0
        log.warning(f"feedback→issue: failure counter bump failed fid={fid}: {e}")
    threshold = _fail_escalate_at()
    route = f"{provider}:{owner}/{repo}" if owner and repo else "-"
    msg = (f"feedback→issue: {reason} "
           f"(fid={fid}, route={route}, consecutive={times}/{threshold})")
    if _fail_is_escalation(times, prev_count):
        log.error(msg)
    else:
        log.warning(msg)


def _find_existing_open_issue(provider, owner, repo, token, title):
    if not _DEDUP_ON:
        return None
    import urllib.parse
    from src.domains.runtime.vcs.providers import translate_query_state
    mod = _provider_module(provider)
    want = _norm_title(_clip_title(title))
    _state = translate_query_state(provider, "open")
    for page in range(1, 11):
        url = (f"{mod.API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/"
               f"{urllib.parse.quote(repo, safe='')}/issues"
               f"?state={_state}&per_page=100&page={page}"
               f"&access_token={urllib.parse.quote(token, safe='')}")
        try:
            items = mod.request("GET", url, "")
        except Exception as e:
            log.warning(f"feedback→issue: title probe failed {provider}:{owner}/{repo}: "
                        f"{redact_text(e)}")
            return None
        if not isinstance(items, list):
            return None
        for it in items:
            if not isinstance(it, dict):
                continue
            if _norm_title(it.get("title")) == want:
                return it.get("number")
        if len(items) < 100:
            break
    return None


def _fetch_pending(limit: int):
    _reclaim_stale_claims()
    rows = _mgmt_public.feedback_pending_conversions(limit)
    return [{
        "id": r[0], "repo_key": r[1] or '', "task_id": r[2] or '',
        "agent_type": r[3] or '', "skill_name": r[4] or '', "skill_scope": r[5] or '',
        "title": r[6] or '', "description": r[7] or '', "fail_summary": r[8] or '',
        "event_seq": r[9], "issue_id": r[10], "issue_number": r[11] or '',
        "feedback_kind": r[12] or '',
        "source": r[13] or 'agent', "username": r[14] or '',
        "convert_fail_count": int(r[15] or 0),
    } for r in rows]

def _feedback_routeable(row, provider: str, owner: str, repo: str) -> bool:
    scope = (row.get("skill_scope") or "").lower()
    kind = (row.get("feedback_kind") or "").lower()
    to_repo = not _mgmt_public.feedback_routes_to_official(
        row.get("source"), scope, kind)
    if to_repo:
        if not (row.get("repo_key") or "").strip():
            log.info(f"feedback→issue: fid={row.get('id')} unroutable "
                     f"(empty repo_key), skip without counting")
            return False
        return bool(owner and repo)
    return bool(owner and repo)


def convert_pending_feedback(limit: int = 20) -> dict:
    result = {"converted": 0, "skipped": 0, "failed": 0, "throttled": 0,
              "deferred": 0}
    if not _mgmt_public.feedback_issue_quota_ready():
        _schema_alert("quota ledger / user_feedback.conversion_state not ready")
        result["schema_not_ready"] = 1
        return result
    _purge_old_quota_windows()
    rows = _fetch_pending(limit)
    if not rows:
        return result
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()

    groups = {}
    for row in rows:
        if (row.get("source") or "agent") == "user":
            key = ("user", row["id"])
        else:
            key = (row["task_id"], row["skill_name"], row["title"])
        groups.setdefault(key, []).append(row)

    for key, group in groups.items():
        first = group[0]
        fid = first["id"]
        prev_count = int(first.get("convert_fail_count") or 0)
        try:
            provider, owner, repo, token = _resolve_target(first)
        except Exception as e:
            _note_failure(fid, f"target resolve failed: {e}", prev_count=prev_count)
            result["skipped"] += 1
            continue
        if not _feedback_routeable(first, provider, owner, repo):
            result["skipped"] += 1
            continue
        if not token:
            _note_failure(fid, "no bot token", provider, owner, repo,
                          prev_count=prev_count)
            result["skipped"] += 1
            continue
        if not _claim(fid):
            log.info(f"feedback→issue: fid={fid} claimed by another worker, skip")
            result["skipped"] += 1
            continue

        existing = _find_existing_open_issue(provider, owner, repo, token, first["title"])
        if existing:
            url = _issue_url(provider, owner, repo, existing)
            _mgmt_public.feedback_mark_converted_from_claim(
                [(url, existing, _now, row["id"]) for row in group], _CLAIM_PREFIX)
            result["converted"] += 1
            log.info(f"feedback→issue: reused existing #{existing} for fid={fid}")
            continue

        target_key = f"{provider}:{owner}/{repo}"
        is_agent = (first.get("source") or "agent") == "agent"
        fp = ""
        if is_agent and _fingerprint_dedup_on():
            fp = defect_fingerprint(target_key, first.get("skill_name") or "",
                                    first.get("description") or "")
        window = _quota_window()
        group_ids = [row["id"] for row in group]
        if fp:
            _best_effort("defect fp write",
                         _mgmt_public.feedback_set_defect_fingerprint, group_ids, fp)
        reserved = []
        if is_agent and fp and _defect_daily_limit() > 0:
            defect_key = f"{target_key}|fp:{fp}"
            _defect_gate = _mgmt_public.feedback_issue_quota_acquire(
                defect_key, window, _defect_daily_limit())
            if _defect_gate == "error":
                for key_ in reserved:
                    _best_effort("quota release",
                                 _mgmt_public.feedback_issue_quota_release, key_, window)
                _release(fid)
                result["deferred"] += 1
                continue
            if _defect_gate == "throttled":
                _mgmt_public.feedback_mark_throttled(
                    group_ids, _CLAIM_PREFIX, "feedback-dedupe",
                    f"同缺陷 24h 内已建单，跳过（指纹 {fp}）")
                result["throttled"] += 1
                log.info(f"feedback→issue: throttled fid={fid} defect={fp} "
                         f"(daily limit {_defect_daily_limit()})")
                continue
            reserved.append(defect_key)
        limit_t = _target_daily_limit() if is_agent else 0
        if limit_t > 0:
            target_quota_key = f"{target_key}|target"
            _target_gate = _mgmt_public.feedback_issue_quota_acquire(
                target_quota_key, window, limit_t)
            if _target_gate in ("throttled", "error"):
                for key_ in reserved:
                    _best_effort("quota release",
                                 _mgmt_public.feedback_issue_quota_release, key_, window)
                _release(fid)
                result["skipped" if _target_gate == "throttled" else "deferred"] += 1
                log.info(f"feedback→issue: target capped fid={fid} target={target_key} "
                         f"(daily cap {limit_t}, gate={_target_gate})")
                continue
            reserved.append(target_quota_key)

        body = _build_issue_body(first)
        try:
            issue = _create_provider_issue(provider, owner, repo, token, first["title"], body)
        except Exception as e:
            for key_ in reserved:
                _best_effort("quota release",
                             _mgmt_public.feedback_issue_quota_release, key_, window)
            _release(fid)
            result["failed"] += 1
            _note_failure(fid, f"create failed: {e}", provider, owner, repo,
                          prev_count=prev_count)
            continue
        number = issue.get("number")
        url = issue.get("url") or _issue_url(provider, owner, repo, number)
        written = _mgmt_public.feedback_mark_converted_from_claim(
            [(url, number, _now, row["id"]) for row in group], _CLAIM_PREFIX)
        if written < len(group):
            log.info(f"feedback→issue: group fid={fid} guarded "
                     f"({written}/{len(group)} rows updated)")
        result["converted"] += 1
        log.info(f"feedback→issue: converted fid={fid} -> {provider}:{owner}/{repo}#{number}")
    return result

def _resolve_target(row):
    scope = (row.get("skill_scope") or "").lower()
    kind = (row.get("feedback_kind") or "").lower()
    if not _mgmt_public.feedback_routes_to_official(row.get("source"), scope, kind):
        provider, owner, repo = _repo_target(row.get("repo_key") or "")
        token = _repo_bot_token(row.get("repo_key") or "")
        return (provider, owner, repo, token)
    if not _feedback_official_issue_enabled():
        log.info(f"feedback→issue: official/CLI/platform feedback skipped "
                 f"(GRAPE_FEEDBACK_OFFICIAL_ISSUE=0) fid={row.get('id')}")
        return ("", "", "", "")
    target = _official_skills_target()
    if target is None:
        return ("", "", "", "")
    return target

def _build_issue_body(row: dict) -> str:
    from src.domains.insight.observability.redact_issue_body import redact_issue_text
    if (row.get("source") or "agent") == "user":
        lines = [
            "> 来源：用户反馈（source=user）",
            f"- 反馈ID：{row['id']}",
            f"- 提交人：{row.get('username') or '-'}",
            f"- 仓库：{row['repo_key'] or '-'}",
            f"- 事件：{row['event_seq'] or '-'} (issue {row['issue_number'] or '-'})",
            "",
            "## 反馈内容",
        ]
        desc = (row.get("description") or "").strip()
        if desc:
            lines.append(redact_issue_text(desc, 2000))
        return "\n".join(lines)
    lines = [
        f"> 来源：Agent 自动反馈（source=agent）",
        f"- 反馈ID：{row['id']}",
        f"- 仓库：{row['repo_key'] or '-'}",
        f"- 任务：{row['task_id'] or '-'}",
        f"- Agent：{row['agent_type'] or '-'}",
        f"- 技能：{row['skill_name'] or '-'}（scope={row['skill_scope'] or '-'}）",
        f"- 事件：{row['event_seq'] or '-'} (issue {row['issue_number'] or '-'})",
        "",
        "## 反馈内容",
    ]
    desc = (row.get("description") or "").strip()
    if desc:
        lines.append(redact_issue_text(desc, 2000))
    summary = (row.get("fail_summary") or "").strip()
    if summary:
        lines += ["", "## 失败摘要", "```", redact_issue_text(summary, 2000), "```"]
    return "\n".join(lines)

def _sync_statuses():
    try:
        from src.api.feedback_status import (
            sync_feedback_statuses,
            sync_external_feedback_statuses,
        )
        sync_feedback_statuses()
        sync_external_feedback_statuses(limit=20)
    except Exception:
        log.exception("feedback status sync in reconcile failed")

async def feedback_reconcile_loop(interval: float = 300.0):
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    _fail = 0
    while True:
        try:
            async with run_with_distributed_lock("feedback_reconcile", ttl=300) as acquired:
                if acquired:
                    await asyncio.to_thread(convert_pending_feedback, 50)
                else:
                    log.debug("feedback reconcile: skipped, another instance holds the lock")
            _fail = 0
        except asyncio.CancelledError:
            raise
        except Exception:
            _fail += 1
            if _fail >= 3:
                log.error(f"feedback reconcile: {_fail} consecutive failed cycles")
                log.exception("feedback reconcile run failed")
            else:
                log.exception("feedback reconcile run failed")
        try:
            async with run_with_distributed_lock("feedback_status_sync", ttl=900) as acquired:
                if acquired:
                    await asyncio.to_thread(_sync_statuses)
                else:
                    log.debug("feedback status sync: skipped, another instance holds the lock")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("feedback status sync run failed")
        await asyncio.sleep(interval)

_bg_tasks = set()

def start_feedback_reconcile_scheduler():
    interval = max(float(os.environ.get("FEEDBACK_RECONCILE_INTERVAL", "300") or 300), 60)
    t = asyncio.create_task(feedback_reconcile_loop(interval), name="feedback-reconcile")
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    log.info(f"feedback reconcile scheduler started (interval={interval}s)")

async def stop_feedback_reconcile_scheduler():
    for t in _bg_tasks:
        t.cancel()
    await asyncio.gather(*_bg_tasks, return_exceptions=True)
    log.info("feedback reconcile scheduler stopped")
