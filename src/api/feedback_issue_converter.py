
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

class FeedbackIssueContentCorrupted(RuntimeError):
    """建单已落地上游，但回读的 title/body 与提交内容不是逐字符一致。

    携带已落地的单号/链接：调用方据此回写（避免下一轮重复建单）并把该行标成
    可见的完整性失败，而不是当作建单失败释放占位重试。
    """

    def __init__(self, message: str, number=0, url: str = ""):
        super().__init__(message)
        self.number = number
        self.url = url


def _has_non_ascii(text) -> bool:
    return any(ord(ch) > 127 for ch in str(text or ""))


def _content_is_lossless(sent, got) -> bool:
    """提交内容与回读内容是否逐字符一致（忽略首尾空白）。

    上游可能对正文做尾部规范化（换行/空白），但不得替换任何字符。原文含非 ASCII
    而回读多了 0x3F，就是服端/上游发生了字符集降级（#7518 的落库形态）。
    """
    return str(sent or "").strip() == str(got or "").strip()


def _readback_issue(provider: str, owner: str, repo: str, token: str, number) -> dict:
    """回读刚创建的 Issue（不可读/形态不符时返回空 dict，不阻断主流程）。"""
    import urllib.parse
    if not number:
        return {}
    mod = _provider_module(provider)
    url = (f"{mod.API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/"
           f"{urllib.parse.quote(repo, safe='')}/issues/{number}")
    try:
        data = mod.request("GET", url, token, None)
    except Exception as e:  # noqa: BLE001 - 回读是校验，网络/权限失败不否定已建单
        log.warning(f"feedback→issue: readback failed {provider}:{owner}/{repo}#{number}: "
                    f"{redact_text(e)}")
        return {}
    return data if isinstance(data, dict) else {}


def _create_provider_issue(provider: str, owner: str, repo: str, token: str,
                           title: str, body: str) -> dict:
    """调用 git provider 创建 Issue，返回 {number, url}。

    provider 调用方式与 git_repo_api 一致（provider 中性翻译 + 原生 URL + bot token），
    但走服务端身份（bot token），不走 session_only 透传端点。

    Issue #3731：平台标题上限 200 字符（超限直接 400 `out of max length`，
    该反馈随之每轮必败永久卡死），投递前统一按 `_clip_title()` 截断。

    Issue #7518：建单后回读 title/body，逐字符比对。上游/服端若把 CJK 降级成 `?`
    （字符集转码、代理清洗），这里必须可见地失败：抛出携带单号的
    `FeedbackIssueContentCorrupted`，调用方回写单号并标记完整性失败，绝不把损坏的
    内容当成功静默回写。
    """
    import urllib.parse
    from src.domains.runtime.vcs.providers import translate_inbound
    mod = _provider_module(provider)
    url = f"{mod.API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}/issues"
    neutral = {"title": _safe_title(title), "body": body, "assignee": ""}
    payload = translate_inbound(provider, "issues", "create", neutral,
                                {"owner_repo": f"{owner}/{repo}"})
    # 中性载荷 → 原生载荷只换字段名，值必须逐字符不变。翻译层若做了字符集降级
    # （如 encode('ascii','replace')），在出网前就失败，绝不把损坏内容发出去。
    for _k in ("title", "body"):
        if _k in payload and payload[_k] != neutral[_k]:
            raise ValueError(
                f"feedback→issue: payload {_k} changed in provider translation "
                f"({provider}); refusing to send lossy content")
    resp = mod.request("POST", url, token, payload)
    number = resp.get("number") or resp.get("iid") or 0
    issue_url = _issue_url(provider, owner, repo, number)
    sent_title = neutral["title"]
    got = _readback_issue(provider, owner, repo, token, number)
    got_title, got_body = got.get("title"), got.get("body")
    if isinstance(got_title, str) and isinstance(got_body, str):
        if not (_content_is_lossless(sent_title, got_title)
                and _content_is_lossless(body, got_body)):
            _q = str(got_body).count("?")
            raise FeedbackIssueContentCorrupted(
                f"create readback mismatch #{number}: "
                f"title_lossless={_content_is_lossless(sent_title, got_title)} "
                f"body_lossless={_content_is_lossless(body, got_body)} "
                f"returned_question_marks={_q}",
                number=number, url=issue_url)
    return {"number": number, "url": issue_url}

def _issue_url(provider: str, owner: str, repo: str, number) -> str:
    if not number:
        return ""
    from src.kernel.repo_key import issue_web_url
    return issue_web_url(f"{provider}:{owner}/{repo}", number)


def _issue_link_consistent(url: str, number) -> bool:
    """回写的 issue_url 必须与 issue_number 同源：URL 尾号与单号相等。"""
    if not number:
        return False
    from src.api.feedback_status import _issue_number_from_issue_url
    return _issue_number_from_issue_url(url) == str(number)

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


def _safe_title(title) -> str:
    from src.domains.insight.observability.redact_issue_body import redact_issue_text
    return _clip_title(redact_issue_text(title, None))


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
    want = _norm_title(_safe_title(title))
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
        "app_id": r[16] or '', "origin": r[17] or '',
    } for r in rows]

def _feedback_routeable(row, provider: str, owner: str, repo: str) -> bool:
    scope = (row.get("skill_scope") or "").lower()
    kind = (row.get("feedback_kind") or "").lower()
    to_repo = not _mgmt_public.feedback_routes_to_official(
        row.get("source"), scope, kind, row.get("origin"))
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
    try:
        cleanup_expired_voice_data()
    except Exception as e:
        log.debug(f"feedback→issue: voice ttl cleanup failed: {e}")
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
            _number = issue.get("number")
            _url = issue.get("url") or _issue_url(provider, owner, repo, _number)
            if not _issue_link_consistent(_url, _number):
                raise ValueError(
                    f"create returned inconsistent issue link: number={_number!r} url={_url!r}")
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
    if not _mgmt_public.feedback_routes_to_official(
            row.get("source"), scope, kind, row.get("origin")):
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
    is_voice = _mgmt_public.feedback_is_voice(row.get("origin"))
    source = row.get("source") or "agent"
    if is_voice:
        lines = [
            "> 来源：用户声音（voice）",
            f"- 反馈ID：{row['id']}",
            f"- app_id：{row.get('app_id') or '-'}",
            f"- origin：{row.get('origin') or '-'}",
            f"- 标题：{redact_issue_text(row.get('title') or '-', 500)}",
            f"- 提交人：{row.get('username') or '-'}",
            f"- 仓库：{row['repo_key'] or '-'}",
            "",
            "## 声音内容",
        ]
        if source == "agent":
            lines[1:1] = [
                f"- 任务：{row.get('task_id') or '-'}",
                f"- Agent：{row.get('agent_type') or '-'}",
                f"- 技能：{row.get('skill_name') or '-'}（scope={row.get('skill_scope') or '-'}）",
            ]
        desc = (row.get("description") or "").strip()
        if desc:
            lines.append(redact_issue_text(desc, 2000))
        return "\n".join(lines)
    if source == "user":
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
        "> 来源：Agent 自动反馈（source=agent）",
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

VOICE_TTL_DAYS = 30


def cleanup_expired_voice_data(days: int = VOICE_TTL_DAYS) -> dict:
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(int(days), 1))).strftime(
        "%Y-%m-%d %H:%M:%S")
    result = {"user_feedback": 0, "track_voice": 0}
    try:
        result["user_feedback"] = _mgmt_public.feedback_purge_voice_rows(cutoff)
    except Exception as e:
        log.warning(f"feedback→issue: voice user_feedback ttl purge failed: {e}")
    try:
        from src.domains.insight.track import store as _track_store
        result["track_voice"] = _track_store.cleanup_voice(days=days)
    except Exception as e:
        log.warning(f"feedback→issue: track voice ttl purge failed: {e}")
    if result["user_feedback"] or result["track_voice"]:
        log.info(f"voice ttl cleanup: {result}")
    return result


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
