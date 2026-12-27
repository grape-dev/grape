import re

from src.kernel.config import log

FEEDBACK_STATUS_OPEN = "open"
FEEDBACK_STATUS_IN_PROGRESS = "in_progress"
FEEDBACK_STATUS_RESOLVED = "resolved"
FEEDBACK_STATUS_CLOSED = "closed"

FEEDBACK_STATUS_ORDER = {
    FEEDBACK_STATUS_OPEN: 0,
    FEEDBACK_STATUS_IN_PROGRESS: 1,
    FEEDBACK_STATUS_RESOLVED: 2,
    FEEDBACK_STATUS_CLOSED: 3,
}

ISSUE_STAGE_TO_FEEDBACK_STATUS = {
    "vod": FEEDBACK_STATUS_OPEN,
    "issue": FEEDBACK_STATUS_OPEN,
    "coding": FEEDBACK_STATUS_IN_PROGRESS,
    "qa": FEEDBACK_STATUS_IN_PROGRESS,
    "sre": FEEDBACK_STATUS_IN_PROGRESS,
    "done": FEEDBACK_STATUS_RESOLVED,
}

_ISSUE_TASK_STATUS_TO_FEEDBACK_STATUS = {
    "completed": FEEDBACK_STATUS_RESOLVED,
    "closed": FEEDBACK_STATUS_CLOSED,
    "cancelled": FEEDBACK_STATUS_CLOSED,
}

_ISSUE_TERMINAL_TASK_STATUSES = frozenset(
    ("completed", "closed", "cancelled"))
_ISSUE_TERMINAL_STAGES = frozenset(("done",))


def issue_is_terminal(stage: str, task_status: str = "") -> bool:
    ts = (task_status or "").strip().lower()
    if ts in _ISSUE_TERMINAL_TASK_STATUSES:
        return True
    return (stage or "").strip().lower() in _ISSUE_TERMINAL_STAGES


def feedback_needs_verification(status: str, stage: str, task_status: str) -> bool:
    return ((status or "").strip().lower() == FEEDBACK_STATUS_RESOLVED
            and not issue_is_terminal(stage, task_status))


def _is_manual(handler_name: str) -> bool:
    return bool(str(handler_name or "").strip())


def _should_change_status(cur: str, target: str, handler_name: str) -> bool:
    cur = (cur or "").strip().lower() or FEEDBACK_STATUS_OPEN
    target = (target or "").strip().lower()
    if target == cur:
        return False
    manual = _is_manual(handler_name)
    if manual:
        if cur in (FEEDBACK_STATUS_RESOLVED, FEEDBACK_STATUS_CLOSED):
            return False
        return (FEEDBACK_STATUS_ORDER.get(target, 0)
                > FEEDBACK_STATUS_ORDER.get(cur, 0))
    if cur == FEEDBACK_STATUS_CLOSED:
        return False
    return True


def internal_issue_state_by_number(repo_key: str, issue_number) -> tuple | None:
    rk = (repo_key or "").strip()
    if not rk or not issue_number:
        return None
    try:
        from src.domains.runtime import public as _runtime_public
        brief = _runtime_public.issue_brief(rk, issue_number)
    except Exception:
        log.exception(f"feedback issue state: internal by-number lookup failed "
                      f"({rk}#{issue_number})")
        return None
    if not brief:
        return None
    return (str(brief.get("stage") or ""), str(brief.get("status") or ""))


def load_issue_state(issue_id=None, repo_key: str = "", issue_number: str = "",
                     issue_url: str = "") -> tuple:
    if issue_id:
        try:
            from src.domains.runtime import public as _runtime_public
            rows = _runtime_public.issue_stage_status_rows([issue_id])
        except Exception:
            log.exception(f"feedback issue state: internal lookup failed (issue_id={issue_id})")
            return ("", "", False)
        if not rows:
            return ("", "", False)
        return (rows[0][1] or "", rows[0][2] or "", True)
    rk = (repo_key or "").strip() or _repo_key_from_issue_url(issue_url)
    number = issue_number or _issue_number_from_issue_url(issue_url)
    if not rk or not number:
        return ("", "", False)
    state = _fetch_external_issue_state(rk, number, _repo_bot_token(rk))
    if not state:
        return ("", "", False)
    return ("", state, True)


def derive_feedback_status(stage: str, task_status: str = "") -> str:
    ts = (task_status or "").strip().lower()
    if ts in _ISSUE_TASK_STATUS_TO_FEEDBACK_STATUS:
        return _ISSUE_TASK_STATUS_TO_FEEDBACK_STATUS[ts]
    return ISSUE_STAGE_TO_FEEDBACK_STATUS.get((stage or "").strip().lower(),
                                              FEEDBACK_STATUS_OPEN)


_EXTERNAL_ISSUE_URL_RE = re.compile(
    r"^https?://(?:www\.)?([a-z0-9.-]+\.[a-z]{2,})"
    r"/([^/\s]+)/([^/\s]+)/(?:-/)?issues/(\d+)/?$")


def _host_to_provider() -> "dict[str, str]":
    out: dict[str, str] = {}
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card, list_vcs_platforms

        for _p in list_vcs_platforms():
            _card = get_platform_card(_p)
            if _card is not None and _card.host:
                out[str(_card.host).lower()] = _p
    except Exception as e:
        log.debug(f"feedback_status: platform card host map failed: {e}")
    for _p, _h in (("gitcode", "gitcode.com"), ("github", "github.com"), ("gitlab", "gitlab.com")):
        out.setdefault(_h, _p)
    return out


def _repo_key_from_issue_url(issue_url: str) -> str:
    m = _EXTERNAL_ISSUE_URL_RE.match((issue_url or "").strip())
    if not m:
        return ""
    host, owner, repo, _num = m.groups()
    provider = _host_to_provider().get(host.lower(), "")
    if not provider:
        return ""
    return f"{provider}:{owner}/{repo}"


def _issue_number_from_issue_url(issue_url: str) -> str:
    m = _EXTERNAL_ISSUE_URL_RE.match((issue_url or "").strip())
    return m.group(4) if m else ""


def _provider_module(provider: str):
    from src.domains.runtime.vcs.providers import _MODULES
    mod = _MODULES.get(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    return mod


def _repo_target(repo_key: str):
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    return (provider or "gitcode", owner or "", repo or "")


def _repo_bot_token(repo_key: str):
    provider, _, _ = _repo_target(repo_key)
    try:
        return _provider_module(provider).bot_token(repo_key) or ""
    except Exception:
        return ""


def _fetch_external_issue_state(repo_key: str, issue_number, token: str) -> str:
    if not repo_key or not issue_number or not token:
        return ""
    import urllib.parse
    provider, owner, repo = _repo_target(repo_key)
    if not owner or not repo:
        return ""
    try:
        mod = _provider_module(provider)
        url = (f"{mod.API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/"
               f"{urllib.parse.quote(repo, safe='')}/issues/{issue_number}")
        resp = mod.request("GET", url, token, None) or {}
        return (resp.get("state") or "").strip().lower()
    except Exception:
        log.exception(f"feedback status sync: fetch external issue failed "
                      f"({repo_key}#{issue_number})")
        return ""


_external_sync_cursor = 0


def sync_external_feedback_statuses(limit: int = 200) -> int:
    global _external_sync_cursor
    updated = 0
    try:
        from src.domains.mgmt import public as _mgmt_public

        rows = _mgmt_public.feedback_external_sync_page(_external_sync_cursor, limit)
        if not rows:
            _external_sync_cursor = 0
            return 0
        tokens = {}
        for fid, cur, repo_key, number, issue_url, handler_name in rows:
            repo_key = (repo_key or "").strip() or _repo_key_from_issue_url(issue_url)
            number = number or _issue_number_from_issue_url(issue_url)
            if not repo_key or not number:
                continue
            if repo_key not in tokens:
                tokens[repo_key] = _repo_bot_token(repo_key)
            state = _fetch_external_issue_state(repo_key, number, tokens[repo_key])
            if state == "closed":
                target = FEEDBACK_STATUS_CLOSED
            elif state == "open":
                target = FEEDBACK_STATUS_OPEN
            else:
                continue
            if not _should_change_status(cur, target, handler_name):
                continue
            _mgmt_public.feedback_mark_status_if_live(fid, target)
            updated += 1
        if len(rows) < limit:
            _external_sync_cursor = 0
        else:
            _external_sync_cursor = rows[-1][0]
        if updated:
            log.info(f"feedback status sync (external): {updated} rows updated")
    except Exception:
        log.exception("feedback status sync (external) failed")
    return updated


def sync_feedback_statuses(limit: int = 200) -> int:
    updated = 0
    try:
        from src.domains.mgmt import public as _mgmt_public
        from src.domains.runtime import public as _runtime_public

        pairs: list[tuple] = []
        after_id = 0
        joined = 0
        while limit and joined < limit:
            rows = _mgmt_public.feedback_internal_sync_page(after_id, limit - joined)
            if not rows:
                break
            after_id = rows[-1][0]
            issue_map = {str(r[0]): (r[1], r[2]) for r in
                         _runtime_public.issue_stage_status_rows([r[2] for r in rows])}
            for fid, cur, issue_id, handler_name in rows:
                issue = issue_map.get(str(issue_id))
                if issue is None:
                    continue
                joined += 1
                derived = derive_feedback_status(issue[0] or "", issue[1] or "")
                if _should_change_status(cur, derived, handler_name):
                    pairs.append((derived, fid))
                if joined >= limit:
                    break
        if pairs:
            updated = _mgmt_public.feedback_apply_statuses(pairs)
        if updated:
            log.info(f"feedback status sync: {updated} rows updated")
    except Exception:
        log.exception("feedback status sync failed")
    return updated
