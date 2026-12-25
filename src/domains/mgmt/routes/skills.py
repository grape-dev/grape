from src.kernel.audit.decorators import audited

from src.kernel.domain_db import cursor as _domain_cursor
import io as _io

import hashlib, os, re, tempfile, zipfile, json, shutil, stat as _stat
import collections
import logging

from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Form, Response, Query, Body, Path
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE
from typing import Annotated, NamedTuple
from pydantic import BaseModel

from src.domains.mgmt.user import db as user_db

logger = logging.getLogger(__name__)

from src.domains.mgmt.user.validator import validate_skill as validate_custom_skill, parse_skill_frontmatter

from src.api.deps import (get_current_user_or_api_key,
                          get_current_user_or_api_key_or_admin,
                          require_no_session_token,
                          require_no_session_token_or_admin,
                          require_org_member)
from src.kernel.agent_roles import ROLES, role_to_legacy
from src.kernel.tags import (MAX_TAG_LEN, encode_tags, oversized_tags,
                             parse_tags, prepare_tags, suggest_tags)

SKILL_MAX_TAGS = 5
_SYSTEM_AGENT_TAGS = {"vod", "issue", "coding", "qa", "sre", "chat", "auto",
                      "VOD", "Issue", "Coding", "QA", "SRE", "Chat", "Auto"}

from src.domains.runtime import public as _rt_skills
from src.kernel.config import env_int
from src.api.auth_caps import bound_repo_key, is_repo_session, session_can_write_repo
from src.api.session_repo_scope import ERROR_CODE as SESSION_REPO_SCOPE_ERROR
SESSION_SCOPE_NOT_REPO_ERROR = "REPO_SCOPE_NOT_SESSION_WRITABLE"

router = APIRouter(prefix="/api/skills", tags=["skills"])

MAX_EXTRACT_BYTES = env_int("SKILL_MAX_EXTRACT_BYTES", 100 * 1024 * 1024,
                            why="zip 解压后总字节上限（zip 炸弹防护，见 obs-skill-storage-design.md §7）")

_REPO_PARAM_RE = re.compile(r"^(?:([a-z][a-z0-9_-]{0,20}):)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REPO_PARAM_FORMAT_MESSAGE = "repo 参数格式应为 owner/repo"
def _storage_502_detail(exc, *, label: str, log_action: str, log_context: str) -> dict:
    from src.kernel.config import log as _log
    from src.domains.runtime.public import (
        sanitize_storage_error_text as _sanitize,
        storage_error_diagnostics as _diag,
    )

    obs_error = _diag(exc)
    _log.error(f"{log_action} storage failed: {log_context} err={_sanitize(str(exc))}",
               exc_info=True)
    if obs_error:
        message = (f"{label}存储失败: op={obs_error.get('op') or '-'} "
                   f"status={obs_error.get('status')} kind={obs_error.get('kind') or '-'} "
                   f"errorCode={obs_error.get('errorCode') or '-'} "
                   f"requestId={obs_error.get('requestId') or '-'}")
    else:
        message = f"{label}存储失败: " + _sanitize(f"{type(exc).__name__}: {exc}", limit=200)
    detail: dict = {"code": 502, "message": message}
    if obs_error:
        detail["obs_error"] = obs_error
    return detail


def _read_prev_bytes_for_rollback(storage, object_key: str, *, label: str,
                                  log_action: str, log_context: str):
    _read_object = getattr(storage, "read_object", None)
    if callable(_read_object):
        data, kind, detail = _read_object(object_key)
        if kind in ("ok", "missing"):
            return data
        detail = detail or {}
        from src.domains.runtime.storage import StorageError
        err = StorageError(
            f"pre-read failed: kind={kind}",
            op=detail.get("op") or "get",
            key=object_key,
            status=detail.get("status") or 0,
            error_code=detail.get("errorCode") or "",
            error_message=detail.get("message") or "",
            request_id=detail.get("requestId") or "",
            kind=kind,
        )
        raise HTTPException(status_code=502, detail=_storage_502_detail(
            err, label=label, log_action=log_action, log_context=log_context))
    return storage.read_bytes(object_key)


def _resolve_repo_key(repo: str, strict: bool = False) -> str:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo)
    if ":" in repo:
        return rk
    try:
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            c = _db.cursor()
            from src.kernel.repo_key import repo_key_candidates
            _rks = tuple(repo_key_candidates(repo))
            rows = c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({','.join('?' * len(_rks))})",
                             _rks).fetchall()
            if len(rows) >= 2 and strict:
                _hit = [((r[0] or "").split(":", 1)[0] or "裸键") for r in rows]
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"仓库 {repo} 同时存在于 {'、'.join(_hit)}，请指定完整仓库标识（如 gitcode:{repo}）后重试"})
            if rows:
                return rows[0][0]
    except HTTPException:
        raise
    except Exception:
        pass
    return rk

def _skill_category_payload(cat_l1_id: int = 0, cat_l2_id: int = 0) -> dict:
    from src.domains.mgmt.user.db import category_path
    return category_path(int(cat_l1_id or 0), int(cat_l2_id or 0))


def _normalize_skill_category(cat_l1_id: int, cat_l2_id: int) -> tuple[int, int]:
    from src.domains.mgmt.routes._category import normalize_category_pair
    return normalize_category_pair(cat_l1_id, cat_l2_id)


def _skill_tag_suggestions(name: str = "", description: str = "") -> list[str]:
    return suggest_tags(name, description, candidates=(
        "AI", "自动化", "测试", "部署", "代码评审", "文档", "安全", "监控", "数据", "协作"))


def _normalize_skill_zip(skill_dir: str, skill_name: str) -> bytes:
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(skill_dir):
            dirs[:] = [d for d in dirs if d not in ("__MACOSX", ".git", "__pycache__")]
            for name in files:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, skill_dir).replace(os.sep, "/")
                arc = f"{skill_name}/{rel}"
                st = os.stat(full)
                info = zipfile.ZipInfo(arc)
                info.external_attr = (_stat.S_IMODE(st.st_mode)) << 16
                with open(full, "rb") as fh:
                    zf.writestr(info, fh.read())
    return buf.getvalue()


_SUMMARY_MAX = 120
_COMMENT_MAX = 1000
_RELATED_POOL_SIZE = 300
_RELATED_SKILL_COUNT = 6
_COMMENT_PAGE_MAX = 50
_INTRO_KEY_MAX = 32
_INTRO_TEXT_MAX = 400
_CUSTOM_VARS_MAX = 50
_CUSTOM_VAR_NAME_MAX = 64
_CUSTOM_VAR_DESC_MAX = 200
_CUSTOM_VAR_EXAMPLE_MAX = 100
_AI_FILL_CONTENT_MAX_CHARS = int(os.environ.get("GRAPE_AI_FILL_CONTENT_MAX_CHARS", "20000"))
_AI_FILL_DESCRIPTION_MAX = int(os.environ.get("GRAPE_AI_FILL_DESCRIPTION_MAX", "2000"))
AI_INSTRUCTION_MAX_CHARS = int(os.environ.get("GRAPE_AI_INSTRUCTION_MAX_CHARS", "200"))
_VERSION_MAX = 64
_UPLOADER_MAX = 64
_CHANGE_NOTE_MAX = 1000
_FILE_PATH_MAX = 512
_COMMENT_NAME_MAX = 128
_COMMENT_PAGE_DEFAULT = 20
SKILL_DISPLAY_NAME_MAX = 60
DEDUP_SUFFIX_MAX = int(os.environ.get("GRAPE_DEDUP_SUFFIX_MAX", "999"))


def _normalize_skill_display_name(raw) -> str:
    return str(raw if raw is not None else "").strip()


def _skill_display_name_conflict(scope: str, owner_id: str, name: str,
                                 exclude_id: int | None = None) -> bool:
    target = _normalize_skill_display_name(name).casefold()
    if not target:
        return False
    if (scope or "") == "official":
        rows = _rt_skills.read_all_any("skill_display_names_by_official_scope")
    else:
        rows = _rt_skills.read_all_any(
            "skill_display_names_by_scope", (scope or "", owner_id or ""))
    for row in rows or []:
        row_id = int(row[0] or 0)
        if exclude_id and row_id and row_id == int(exclude_id):
            continue
        if _normalize_skill_display_name(row[1]).casefold() == target:
            return True
    return False


def _validate_skill_display_name(raw, *, scope: str, owner_id: str,
                                 exclude_id: int | None = None) -> str:
    name = _normalize_skill_display_name(raw)
    if not name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "名称不能为空"})
    if len(name) > SKILL_DISPLAY_NAME_MAX:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"名称不能超过 {SKILL_DISPLAY_NAME_MAX} 个字符"})
    if _skill_display_name_conflict(scope, owner_id, name, exclude_id=exclude_id):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "名称已存在"})
    return name


def _converted_display_name(scope: str, owner_id: str, source_display,
                            source_name) -> str:
    candidate = (_normalize_skill_display_name(source_display)
                 or _normalize_skill_display_name(source_name))
    if not candidate:
        candidate = "技能"
    if len(candidate) > SKILL_DISPLAY_NAME_MAX:
        candidate = candidate[:SKILL_DISPLAY_NAME_MAX].strip()
    if not candidate:
        candidate = "技能"
    if not _skill_display_name_conflict(scope, owner_id, candidate):
        return candidate
    for seq in range(2, DEDUP_SUFFIX_MAX + 1):
        suffix = f"~{seq}"
        head = candidate[:SKILL_DISPLAY_NAME_MAX - len(suffix)].rstrip()
        trial = f"{head}{suffix}" if head else suffix.lstrip("~")
        if not _skill_display_name_conflict(scope, owner_id, trial):
            return trial
    raise HTTPException(status_code=409, detail={"code": 409, "message": "名称已存在"})


def _is_official_skill_admin(user: dict) -> bool:
    return (isinstance(user, dict)
            and str(user.get("token_type") or "") == "admin")


def _clean_summary(text: str, limit: int = _SUMMARY_MAX) -> str:
    import re as _re
    t = (text or "").replace("\r", " ").replace("\n", " ")
    t = _re.split(r"→|->", t, maxsplit=1)[0]
    t = _re.sub(r"\s+", " ", t).strip(" -—·")
    return t[:limit]


def _parse_version_tuple(version: str) -> tuple:
    import re as _re
    return tuple(int(x) for x in _re.findall(r"\d+", version or "")[:4]) or (0,)


def _version_gt(a: str, b: str) -> bool:
    ta, tb = _parse_version_tuple(a), _parse_version_tuple(b)
    n = max(len(ta), len(tb))
    ta += (0,) * (n - len(ta))
    tb += (0,) * (n - len(tb))
    return ta > tb


def _bump_patch(version: str) -> str:
    parts = list(_parse_version_tuple(version))
    while len(parts) < 3:
        parts.append(0)
    parts[2] += 1
    return ".".join(str(x) for x in parts[:3])


def _next_skill_version(skill_id: int, incoming: str) -> str:
    latest = _rt_skills.read_one_any("skill_version_latest", (int(skill_id),))
    latest_v = (latest[0] if latest else "") or ""
    incoming = (incoming or "").strip()
    if not latest_v:
        return incoming or "1.0.0"
    if incoming:
        if not _version_gt(incoming, latest_v):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"版本号必须递增：当前最新 {latest_v}，本次 {incoming}"})
        return incoming
    return _bump_patch(latest_v)


def _record_skill_version(skill_id: int, version: str, change_note: str, user: dict) -> None:
    from src.kernel.id_gen import uuid7_str
    from datetime import datetime
    _rt_skills.exec_any("skill_version_insert", (
        uuid7_str(), int(skill_id), (version or "1.0.0")[:_VERSION_MAX],
        (change_note or "")[:_CHANGE_NOTE_MAX],
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        str(user.get("username") or user.get("id") or "")[:_UPLOADER_MAX]))
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_version_created",
                           user_id=str(user.get("id") or ""),
                           operator_id=str(user.get("id") or ""),
                           detail={"skill_id": int(skill_id),
                                   "version": (version or "1.0.0")[:_VERSION_MAX]})


def _validate_manual_summary(summary: str) -> str:
    import re as _re
    s = (summary or "").strip()
    if s and _re.search(r"→|->", s):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "摘要请用人话短句，不要包含「→」或「->」流程链符号"})
    return _clean_summary(s)


def _require_skill_summary(summary: str) -> str:
    s = (summary or "").strip()
    if not s:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "摘要不能为空（必填，≤120 字）"})
    return _validate_manual_summary(s)


def _resolve_skill_summary(summary, description: str) -> str:
    if summary is None:
        return _clean_summary(description)
    return _require_skill_summary(summary)


def _system_tag_names() -> set[str]:
    names = {n.lower() for n in _SYSTEM_AGENT_TAGS}
    try:
        from src.domains.mgmt.user.db import list_skill_categories
        for cat in list_skill_categories() or []:
            name = str(cat.get("name") or "").strip()
            if name:
                names.add(name.lower())
    except Exception:
        pass
    return names


def _validate_skill_tags(raw) -> list[dict[str, str]]:
    tag_items, overflow = prepare_tags(raw, limit=SKILL_MAX_TAGS)
    if overflow:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"标签最多 {SKILL_MAX_TAGS} 个，超出：{'、'.join(overflow)}",
            "overflow": overflow})
    too_long = oversized_tags(tag_items, max_len=MAX_TAG_LEN)
    if too_long:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"单个标签最多 {MAX_TAG_LEN} 个字符，超出：{'、'.join(too_long)}",
            "oversized": too_long})
    system_names = _system_tag_names()
    conflicts = [t["name"] for t in tag_items if t["name"].lower() in system_names]
    if conflicts:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"标签不能与系统标签（Agent 类型/分类名）重名：{'、'.join(conflicts)}",
            "conflicts": conflicts})
    return tag_items


def _list_zip_entries(zip_bytes: bytes) -> list[tuple[str, int]]:
    if not zip_bytes:
        return []
    try:
        with zipfile.ZipFile(_io.BytesIO(zip_bytes), "r") as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
    except Exception:
        return []
    names = [i.filename.replace("\\", "/") for i in infos]
    prefix = ""
    if names and all("/" in n for n in names):
        head = names[0].split("/", 1)[0]
        if head and all(n.split("/", 1)[0] == head for n in names):
            prefix = head + "/"
    out = []
    for info, name in zip(infos, names):
        rel = name[len(prefix):] if prefix and name.startswith(prefix) else name
        rel = rel.lstrip("/")
        if not rel:
            continue
        out.append((rel, int(info.file_size or 0)))
    return out


def _replace_skill_files(skill_id: int, entries: list[tuple[str, int]]) -> None:
    from src.kernel.id_gen import uuid7_str
    _rt_skills.exec_any("skill_file_delete_by_skill", (int(skill_id),))
    for path, size in entries:
        _rt_skills.exec_any(
            "skill_file_insert", (uuid7_str(), int(skill_id), path[:_FILE_PATH_MAX], int(size)))


def _official_skill_file_entries(skill_id: int) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    try:
        from src.kernel.config import resolve_official_skill_path
        row = _rt_skills.read_one_any("skill_name_path", (int(skill_id),))
        name = row[0] if row else ""
        skill_md = resolve_official_skill_path(name) if name else None
        if skill_md and os.path.exists(skill_md):
            base = os.path.dirname(skill_md)
            for root, _dirs, files in os.walk(base):
                for fn in files:
                    full = os.path.join(root, fn)
                    rel = os.path.relpath(full, base).replace(os.sep, "/")
                    entries.append((rel, int(os.path.getsize(full))))
            entries.sort(key=lambda x: x[0])
    except Exception:
        entries = []
    return entries


def _ensure_official_skill_files(skill_id: int, scope: str, content: str) -> list[tuple[str, int]]:
    rows = _rt_skills.read_all_any("skill_files_by_skill", (int(skill_id),))
    if rows:
        return [(r[0], int(r[1] or 0)) for r in rows]
    if scope != "official":
        return []
    return _official_skill_file_entries(skill_id)


def _ensure_official_skill_version(skill_id: int, content: str, created_at: str) -> str:
    latest = _rt_skills.read_one_any("skill_version_latest", (int(skill_id),))
    if latest:
        return latest[0] or "1.0.0"
    version = ""
    try:
        fm = parse_skill_frontmatter_from_text(content or "")
        version = (fm.get("version") or "").strip()
    except Exception:
        version = ""
    version = version or "1.0.0"
    try:
        from src.kernel.id_gen import uuid7_str
        _rt_skills.exec_any("skill_version_insert", (
            uuid7_str(), int(skill_id), version, "存量官方技能版本补录",
            created_at or "", "system"))
    except Exception:
        pass
    return version


def parse_skill_frontmatter_from_text(text: str) -> dict:
    import re as _re
    m = _re.match(r"^---\s*\n([\s\S]*?)\n---", text or "")
    if not m:
        return {}
    out = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _skill_repo_read_forbidden_detail() -> dict:
    return {
        "code": 403,
        "message": ("无权访问该技能：该技能为仓库级技能，读取需满足以下条件之一——"
                    "(1) 技能上传者本人；(2) 对技能所属仓库具备管理/成员身份的凭据"
                    "（Web 登录 JWT 或 grape_ API Key）；(3) 会话 token（tk_）绑定的仓库与技能归属仓库一致。"
                    "可在 grape skills detail/files 请求中显式携带 --repo <owner/repo> 仓库上下文重试。"),
        "required": "仓库管理/成员身份（JWT / grape_ API Key），或上传者本人，或同仓库绑定的 tk_ 会话 token",
        "hint": "如需公开分发，可将技能上传为官方技能或联系仓库管理员授权",
    }


_SESSION_TOKEN_ANON_UID = "0"


class _SkillReadContext(NamedTuple):

    uid: str
    repo_keys: frozenset
    session_repo: str
    is_session_token: bool


def _skill_read_context(user: dict) -> _SkillReadContext:
    uid = str(user.get("id") or "")
    try:
        from src.domains.mgmt.user.db import get_user_repos
        repo_keys = frozenset(r["repo_key"] for r in (get_user_repos(user.get("id")) or []))
    except Exception:
        repo_keys = frozenset()
    from src.api.auth_caps import SESSION_TOKEN, auth_type_of
    return _SkillReadContext(uid=uid, repo_keys=repo_keys,
                             session_repo=str(user.get("repo_key") or ""),
                             is_session_token=auth_type_of(user) == SESSION_TOKEN)


def _skill_repo_readable(user: dict, owner_id: str, skill_id: int, repo: str = "",
                         created_by: str | None = None,
                         ctx: _SkillReadContext | None = None) -> bool:
    ctx = ctx or _skill_read_context(user)
    if ctx.uid and ctx.uid != _SESSION_TOKEN_ANON_UID:
        cb = created_by
        if cb is None:
            row = _rt_skills.read_one_any("skill_created_by", (int(skill_id),))
            cb = row[0] if row else ""
        if (cb or "") == ctx.uid:
            return True
    if owner_id in ctx.repo_keys:
        return True
    if ctx.is_session_token and ctx.session_repo and ctx.session_repo == owner_id:
        if repo:
            return _resolve_repo_key(repo) == owner_id
        return True
    return False


def _skill_read_access(scope: str, owner_id: str, skill_id: int, user: dict,
                       repo: str = "", created_by: str | None = None,
                       ctx: _SkillReadContext | None = None) -> tuple[bool, str]:
    if str(user.get("token_type") or "") == "admin":
        if scope == "official":
            return True, "official"
        return False, "admin_official_only"
    if scope == "official":
        return True, "official"
    if scope == "user":
        if owner_id == str(user.get("id") or ""):
            return True, "owner"
        return False, "none"
    if scope == "repo":
        if _skill_repo_readable(user, owner_id, int(skill_id), repo,
                                created_by=created_by, ctx=ctx):
            return True, "repo"
        return False, "none"
    return False, "none"


def _ensure_skill_scope_visible(scope: str, owner_id: str, skill_id: int,
                                user: dict, repo: str = "") -> None:
    readable, _access = _skill_read_access(scope, owner_id, int(skill_id), user, repo)
    if readable:
        return
    if scope == "repo":
        raise HTTPException(status_code=403, detail=_skill_repo_read_forbidden_detail())
    raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该技能"})


def _ensure_skill_access(skill_id: int, user: dict, repo: str = "") -> tuple:
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    scope, owner_id = row[1] or "", row[2] or ""
    _ensure_skill_scope_visible(scope, owner_id, int(skill_id), user, repo)
    return row


def _related_skills(skill_id: int, scope: str, agent_type: str, tags: list[str],
                    user: dict) -> list[dict]:
    rows = _rt_skills.read_all_any("skills_related_pool", (int(skill_id),))
    if not rows:
        return []
    repo_keys: set[str] = set()
    if user.get("id"):
        try:
            from src.domains.mgmt.user.db import get_user_repos
            repo_keys = {r["repo_key"] for r in (get_user_repos(user["id"]) or [])}
        except Exception:
            repo_keys = set()
    def _tag_names(items) -> set:
        out = set()
        for t in items or []:
            if isinstance(t, dict):
                n = str(t.get("name") or "").strip()
                if n:
                    out.add(n)
            elif t:
                out.add(str(t))
        return out

    my_tags = _tag_names(tags)
    ranked = []
    for r in rows:
        rid, name, disp, desc, atype, rscope, owner, raw_tags = r[0], r[1], r[2], r[3], r[4], r[5], r[6] or "", r[7] or ""
        if rscope == "user" and owner != str(user.get("id") or ""):
            continue
        if rscope == "repo" and owner not in repo_keys:
            continue
        rtags = parse_tags(raw_tags, limit=SKILL_MAX_TAGS)
        shared = len(my_tags & _tag_names(rtags))
        same_agent = 1 if atype == agent_type else 0
        if my_tags and shared == 0:
            continue
        if not my_tags and not same_agent:
            continue
        ranked.append((shared, same_agent, int(r[8] or 0), {
            "id": rid,
            "name": name,
            "display_name": disp or name,
            "description": desc or "",
            "summary": _clean_summary(r[10] or desc or ""),
            "agent_type": atype or "",
            "scope": rscope or "",
            "tags": rtags,
            "like_count": int(r[8] or 0),
            "category_id": int(r[9] or 0),
        }))
    ranked.sort(key=lambda x: (-x[0], -x[1], -x[2]))
    return [x[3] for x in ranked[:_RELATED_SKILL_COUNT]]


def _decorate_skill_detail(payload: dict, user: dict, scope: str, content: str,
                           files_override: list[tuple[str, int]] | None = None) -> dict:
    sid = int(payload.get("id") or 0)
    if not sid:
        return payload
    extra = _rt_skills.read_one_any("skill_detail_extra_by_id", (sid,))
    summary = (extra[0] if extra else "") or ""
    payload["download_count"] = int((extra[1] if extra else 0) or 0)
    payload["created_at"] = (extra[2] if extra else "") or ""
    payload["updated_at"] = (extra[3] if extra else "") or ""
    payload["created_by"] = (extra[4] if extra else "") or ""
    payload["updated_by"] = (extra[5] if extra else "") or ""
    payload["summary"] = _clean_summary(summary or payload.get("description") or "")
    payload["source_plugin"] = _plugin_source_map().get(payload.get("name") or "", "")
    payload["can_edit_display_name"] = (
        scope != "official") or _is_official_skill_admin(user)
    try:
        _ov = _rt_skills.read_one_any("skill_intro_override_by_id", (sid,))
        payload["intro_override"] = json.loads((_ov[0] if _ov else "") or "{}") or {}
    except Exception:
        payload["intro_override"] = {}
    try:
        _cv = _rt_skills.read_one_any("skill_custom_vars_by_id", (sid,))
        payload["custom_vars"] = json.loads((_cv[0] if _cv else "") or "[]") or []
    except Exception as exc:
        logger.warning("skill detail: parse custom_vars failed id=%s err=%s", sid, exc)
        payload["custom_vars"] = []

    if scope == "official":
        payload["version"] = _ensure_official_skill_version(
            sid, content, payload.get("created_at") or "")
    else:
        latest = _rt_skills.read_one_any("skill_version_latest", (sid,))
        payload["version"] = (latest[0] if latest else "") or _version_from_content(content)
    versions_rows = _rt_skills.read_all_any("skill_versions_by_skill", (sid,))
    payload["versions"] = [
        {"version": r[0] or "", "uploaded_at": r[1] or "",
         "uploaded_by": r[2] or "", "change_note": r[3] or "",
         "is_latest": i == 0}
        for i, r in enumerate(versions_rows)
    ]
    files = (files_override if files_override is not None
             else _ensure_official_skill_files(sid, scope, content))
    payload["files"] = [{"path": p, "size": int(s)} for p, s in files]
    payload["file_count"] = len(files)
    try:
        payload["comment_count"] = int(
            (_rt_skills.read_one_any("skill_comment_count", (sid,)) or [0])[0] or 0)
    except Exception:
        payload["comment_count"] = 0
    payload["related"] = _related_skills(
        sid, scope, payload.get("agent_type") or "", list(payload.get("tags") or []), user)
    return payload


def _version_from_content(content: str) -> str:
    m = (content or "").split("---")
    if len(m) >= 3:
        try:
            return (parse_skill_frontmatter_from_text(content).get("version") or "").strip() or "—"
        except Exception:
            return "—"
    return "—"


REPO_PARAM_FORMAT_MESSAGE = "repo 参数格式应为 owner/repo"
REPO_PARAM_PROVIDER_PREFIXES = ("gitcode", "github")


def _plugin_source_map() -> dict[str, str]:
    try:
        from src.domains.mgmt.plugins.registry import plugin_skill_source_map
        return plugin_skill_source_map() or {}
    except Exception:
        from src.kernel.config import log
        log.exception("skills: plugin_skill_source_map failed (来源标注降级为空)")
        return {}


def _validate_repo_param(repo: str) -> None:
    from src.kernel.repo_key import split_owner_repo
    if not repo:
        return
    body, prefix_ok = repo, True
    if ":" in repo:
        prefix, _, body = repo.partition(":")
        prefix_ok = prefix in REPO_PARAM_PROVIDER_PREFIXES and ":" not in body
    owner, repo_name = split_owner_repo(body)
    if not prefix_ok or not owner or not repo_name or "/" in repo_name:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": REPO_PARAM_FORMAT_MESSAGE})


@router.get("", operation_id="skills_list", summary="List skills (repo scoping: --repo owner/repo = $REPO_FULL_NAME; no separate --owner, owner is part of repo)", description="Lists skills: official visible to all, user visible to owner, repo visible to members. Supports scope/agent_type/sub_scene filtering, sort and paging. Issue #1790: repo param format = owner/repo (optional gitcode:/github: provider prefix); bare repo names and other malformed values return 400 with a format hint instead of silently falling back to the official list. Issue #3994: repository scoping uses --repo owner/repo; $REPO_FULL_NAME is that same owner/repo form with no provider prefix, while an optional gitcode:/github: provider prefix is also accepted. There is no separate --owner option: owner is already part of the repo full name, and this list endpoint filters by that repo value and checks member access from the caller identity (it does not derive an owner).")
def list_skills(user: dict = Depends(require_org_member), repo: Annotated[str, Query(description="仓库过滤，取值 owner/repo（$REPO_FULL_NAME 为无 provider 前缀形式；另接受可选 gitcode:/github: 前缀）；无独立 `--owner`——owner 已含在 repo 全名中，列表按 repo 过滤、按调用方身份鉴权，不做 owner 派生；裸仓库名等不合规值返回 400（Issue #1790）")] = "",
                scope: Annotated[str, Query(description="按技能归属维度过滤：official=官方技能 / repo=仓库技能 / user=个人技能 / all=全部维度（官方+个人+所有仓库）；缺省不传 = 返回全部（兼容旧逻辑）")] = "",
                agent_type: Annotated[str, Query(description="按 agent_type 过滤：vod / issue / coding / qa / sre / chat")] = "",
                category_id: Annotated[int, Query(description="按分类 ID 过滤（Issue #179 一级分类），0 = 不过滤")] = 0,
                cat_l1_id: Annotated[int, Query(description="按一级分类 ID 过滤（统一分类树），0 = 不过滤")] = 0,
                cat_l2_id: Annotated[int, Query(description="按二级分类 ID 过滤（统一分类树，须与一级配套），0 = 不过滤")] = 0,
                q: Annotated[str, Query(description="搜索词，按 skill_name / display_name / description 模糊匹配；空 = 不过滤")] = "",
                sort: Annotated[str, Query(description="排序：latest=按 updated_at 降序 / hot=按 like_count 降序；缺省 = agent_type, skill_name 字典序")] = "",
                page: Annotated[int, Query(description="页码（从 1 起）；page_size>0 时生效")] = 1,
                page_size: Annotated[int, Query(description="每页条数；0 = 不分页返回全部（兼容旧逻辑）")] = 0):
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.user.db import (batch_skill_liked, get_skill_usage_stats,
                             batch_skill_scenes, list_skill_categories,
                             list_category_dict, category_path_from_map)

    _validate_repo_param(repo)
    repo_key = _resolve_repo_key(repo) if repo else ""

    _org_id = user.get("org_id", "")
    if scope == "repo" and not repo:
        return {"skills": [], "total": 0, "page": page, "page_size": page_size}

    use_paging = bool(page_size and page_size > 0)

    skills = []
    skill_ids: list[int] = []
    access_inputs: list[tuple[int, str, str]] = []
    from src.kernel.config import log as _cat_log
    cat_map = {}
    try:
        for cat in list_skill_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        _cat_log.exception("list_skills: list_skill_categories failed (分类名降级为空)")
    try:
        _cat_dict_map = {c["id"]: c for c in list_category_dict("skill")}
    except Exception:
        _cat_dict_map = {}
        _cat_log.exception("list_skills: list_category_dict failed (分类路径降级为空)")
    total = 0
    try:
        total, _skill_rows = _rt_skills.skill_search(
            scope=scope, user_id=user.get("id"), repo_key=repo_key, org_id=_org_id,
            q=q, agent_type=agent_type, category_id=category_id or 0, sort=sort,
            page=page, page_size=page_size if use_paging else 0,
            cat_l1_id=cat_l1_id or 0, cat_l2_id=cat_l2_id or 0)
        for r in _skill_rows:
            cat_id = r[10] or 0
            l1_id = r[11] if len(r) > 11 else 0
            l2_id = r[12] if len(r) > 12 else 0
            raw_tags = r[13] if len(r) > 13 else ""
            raw_summary = r[14] if len(r) > 14 else ""
            skills.append({
                "id": r[0],
                "name": r[1],
                "display_name": r[2] or r[1],
                "description": r[3] or "",
                "summary": _clean_summary(raw_summary or r[3] or ""),
                "agent_type": r[4] or "",
                "type": "official" if r[5] == "official" else "repo" if r[5] == "repo" else "user-uploaded",
                "scope": r[5] or "",
                "is_featured": r[7] or 0,
                "like_count": r[8] or 0,
                "category_id": cat_id,
                "category_name": cat_map.get(cat_id, ""),
                "cat_l1_id": l1_id or 0,
                "cat_l2_id": l2_id or 0,
                "category": category_path_from_map(_cat_dict_map, l1_id, l2_id),
                "tags": parse_tags(raw_tags, limit=SKILL_MAX_TAGS),
            })
            skill_ids.append(r[0])
            access_inputs.append((int(r[0]), r[5] or "", r[6] or ""))
    except Exception as _search_exc:
        from src.kernel.config import log
        log.exception("list_skills: skill_search failed (schema/query error): %s",
                      _search_exc)
        raise HTTPException(status_code=503, detail={
            "code": 503,
            "message": "技能列表查询失败（数据库 schema 或查询异常），请查看服务端日志",
        }) from _search_exc

    read_ctx = _skill_read_context(user)
    repo_skill_ids = [sid for sid, sc, _ow in access_inputs if sc == "repo"]
    created_by_map = _rt_skills.skill_created_by_map(repo_skill_ids) if repo_skill_ids else {}
    for s, (sid, sc, ow) in zip(skills, access_inputs):
        readable, access = _skill_read_access(
            sc, ow, sid, user, ctx=read_ctx,
            created_by=created_by_map.get(sid) if sc == "repo" else None)
        s["readable"] = readable
        s["access"] = access

    liked_map = batch_skill_liked(str(user.get("id") or ""), skill_ids) if skill_ids else {}
    usage_stats = get_skill_usage_stats(skill_ids) if skill_ids else {}
    scenes_map = batch_skill_scenes(skill_ids) if skill_ids else {}

    for s in skills:
        s["liked_by_me"] = liked_map.get(s["id"], False)
        stats = usage_stats.get(s["id"], {})
        s["scene_count"] = stats.get("scene_count", 0)
        s["repo_count"] = stats.get("repo_count", 0)
        s["scenes"] = scenes_map.get(s["id"], [])

    source_map = _plugin_source_map()
    for s in skills:
        s["source_plugin"] = source_map.get(s["name"], "")

    if use_paging:
        return {"skills": skills, "total": total, "page": page, "page_size": page_size}
    return {"skills": skills}
@router.post("/{skill_id}/like", operation_id="skills_like_toggle", summary="Toggle skill like", description="Toggles a skill like.")
@audited
def toggle_skill_like(skill_id: int, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import toggle_skill_like as _toggle

    if not _rt_skills.skill_exists_active(skill_id):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})

    liked, like_count = _toggle(str(user.get("id") or ""), skill_id)
    return {"liked": liked, "like_count": like_count}

@router.get("/featured", operation_id="skills_featured", summary="List featured skills", description="Featured skills: is_featured=1 official skills ordered by like_count desc (default limit 5).")
def list_featured_skills(user: dict = Depends(get_current_user_or_api_key), limit: int = 0):
    from src.domains.mgmt.user.db import (get_featured_skills, batch_skill_liked,
                             get_skill_usage_stats, batch_skill_scenes,
                             list_skill_categories)

    skills = get_featured_skills(limit=limit if limit > 0 else 5)
    if not skills:
        return {"skills": []}

    skill_ids = [s["id"] for s in skills]
    liked_map = batch_skill_liked(str(user.get("id") or ""), skill_ids)
    usage_stats = get_skill_usage_stats(skill_ids) if skill_ids else {}
    scenes_map = batch_skill_scenes(skill_ids) if skill_ids else {}
    cat_map = {}
    try:
        for cat in list_skill_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        pass
    for s in skills:
        s["name"] = s["skill_name"]
        s["scope"] = "official"
        s["liked_by_me"] = liked_map.get(s["id"], False)
        stats = usage_stats.get(s["id"], {})
        s["scene_count"] = stats.get("scene_count", 0)
        s["repo_count"] = stats.get("repo_count", 0)
        s["scenes"] = scenes_map.get(s["id"], [])
        s["category_name"] = cat_map.get(s.get("category_id", 0), "")
        s["cat_l1_id"] = s.get("cat_l1_id", 0)
        s["cat_l2_id"] = s.get("cat_l2_id", 0)
        s["category"] = _skill_category_payload(s["cat_l1_id"], s["cat_l2_id"])
        s["tags"] = parse_tags(s.get("tags", ""), limit=SKILL_MAX_TAGS)
        s["summary"] = _clean_summary(s.get("summary") or s.get("description") or "")
    if skills:
        try:
            from src.kernel.featured_order import get_featured_order
            _order = get_featured_order("skill")
            if _order:
                _order_map = {sid: i for i, sid in enumerate(_order)}
                skills.sort(key=lambda x: _order_map.get(x["id"], 9999))
        except Exception:
            pass
    return {"skills": skills}

@router.get("/agent-stats", operation_id="skills_agent_stats", summary="Skill stats (total + by agent_type)", description="Skill total + per agent_type counts; scope/repo filters match list_skills. User-only (web UI stats).")
def get_agent_stats(user: dict = Depends(get_current_user_or_api_key), scope: str = "", repo: str = ""):
    from src.kernel.session_manager import db, db_lock

    repo_key = _resolve_repo_key(repo) if repo else ""
    if scope == "repo" and not repo:
        return {"total": 0, "agents": []}

    agents = []
    total = 0
    try:
        for r in _rt_skills.skill_agent_counts(scope=scope, user_id=user.get("id"),
                                               repo_key=repo_key):
            agents.append({"agent_type": r[0] or "", "count": r[1]})
            total += r[1]
    except Exception:
        pass
    return {"total": total, "agents": agents}

@router.get("/stats", operation_id="skills_stats", summary="Skill usage stats (scene/repo aggregation)", description="Skill usage stats aggregated from scene_skill_ref: {skill_name: {scene_count, repo_count}}.")
def get_skill_stats(user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import get_skill_usage_stats
    return {"stats": get_skill_usage_stats()}

@router.get("/categories", operation_id="skills_categories", summary="List skill categories",
            description="Lists skill categories (Issue #179 skill-sync-category).")
def list_categories(user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.mgmt.user.db import list_skill_categories, list_category_tree
    from src.kernel.llm import AI_FILL_TIMEOUT_SECONDS
    return {
        "categories": list_skill_categories(),
        "tree": list_category_tree("skill"),
        "ai_fill": {
            "instruction_max_chars": AI_INSTRUCTION_MAX_CHARS,
            "timeout_seconds": int(AI_FILL_TIMEOUT_SECONDS),
        },
    }

@router.get("/tag-suggest", operation_id="skills_tag_suggest",
            summary="Suggest skill tags", description="Rule-based tag candidates (max 3) for skill name/description.")
def suggest_skill_tags(name: str = "", description: str = "",
                       user: dict = Depends(get_current_user_or_api_key)):
    return {"tags": _skill_tag_suggestions(name, description)}

@router.get("/search", operation_id="skills_search", summary="Search skills",
            description="Skill lookup for a task description: exact skill_name match first, then keyword match on description/display_name/agent_type.")
def search_skills(q: str = "", user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import list_skill_categories

    q = (q or "").strip()
    if not q:
        return {"skills": []}

    _read_ctx = _skill_read_context(user)

    def _row(r):
        return (int(r[0]), str(r[1] or ""), str(r[2] or ""), str(r[3] or ""),
                str(r[4] or ""), (int(r[5]) if r[5] is not None else 0),
                str(r[6] or ""), str(r[7] or ""), str(r[8] or ""))

    _SkillRow = collections.namedtuple(
        "_SkillRow", "id name display_name description agent_type category_id scope owner_id created_by")

    def _readable(rows: list) -> list:
        return [
            r for r in (_SkillRow(*_row(x)) for x in rows)
            if _skill_read_access(r.scope, r.owner_id, r.id, user,
                                  created_by=r.created_by, ctx=_read_ctx)[0]
        ]

    cat_map = {}
    try:
        for cat in list_skill_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        pass

    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_scope_exact_f
        _ru_lib_scope_exact = _ru_lib_scope_exact_f(foreign_only=True)
        if _ru_lib_scope_exact is not None:
            exact_rows = _ru_lib_scope_exact.read_all("skill_scope_exact", (q, q),)
        else:
            exact_rows = _rt_skills.read_all_any("skill_scope_exact", (q, q))

    exact_rows = _readable(exact_rows)
    if exact_rows:
        return {"skills": [
            {"skill_id": r.id, "name": r.name, "display_name": r.display_name or r.name,
             "description": r.description, "category_id": r.category_id or 0,
             "category_name": cat_map.get(r.category_id or 0, ""), "match_reason": "名称精确匹配"}
            for r in exact_rows
        ]}

    import re as _re
    keywords = [w for w in _re.split(r'[\s,，、/;；]+', q) if len(w) >= 2]
    if not keywords:
        keywords = [q]

    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_scope_all_f
        _ru_lib_scope_all = _ru_lib_scope_all_f(foreign_only=True)
        if _ru_lib_scope_all is not None:
            all_skills = _ru_lib_scope_all.read_all("skill_scope_all", ())
        else:
            all_skills = _rt_skills.read_all_any("skill_scope_all")

    results = []
    for r in _readable(all_skills):
        skill_id, name, display_name, desc, agent_type, cat_id = (r.id, r.name, r.display_name, r.description, r.agent_type, r.category_id)
        display_name = display_name or name
        desc = desc or ""
        hit_keywords = []
        searchable = f"{name} {display_name} {desc} {agent_type}".lower()
        for kw in keywords:
            if kw.lower() in searchable:
                hit_keywords.append(kw)
        if hit_keywords:
            match_reason = f"匹配关键词：{', '.join(hit_keywords)}"
            results.append({
                "skill_id": skill_id, "name": name, "display_name": display_name,
                "description": desc, "category_id": cat_id or 0,
                "category_name": cat_map.get(cat_id or 0, ""),
                "match_reason": match_reason,
                "_hit_count": len(hit_keywords),
            })

    results.sort(key=lambda x: x["_hit_count"], reverse=True)
    for r in results:
        del r["_hit_count"]

    return {"skills": results}

@router.get("/template")
def download_skill_template():
    from src.kernel.config import SKILLS_DIR

    template_dir = os.path.join(SKILLS_DIR, "_template")
    if not os.path.isdir(template_dir):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能模板未找到"})

    import io as _io
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(template_dir):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, template_dir)
                zf.write(full, rel)
    buf.seek(0)
    from src.domains.runtime.public import get_storage
    storage = get_storage()
    if storage is not None:
        key = "skills/template/skill-template.zip"
        storage.save_bytes(key, buf.getvalue())
        url = storage.temporary_url(key)
        return {"url": url, "expires_in": storage.default_expires}
    from fastapi.responses import Response
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="skill-template.zip"'},
    )

@router.get("/by-id/{skill_id}/download", operation_id="skills_download", summary="Download skill ZIP", description="Downloads a skill package zip with a short-lived signed URL; OBS mode returns {url, expires_in}.")
def download_skill_zip_by_id(skill_id: Annotated[int, Path(description="技能 id（数字，按 id 精确查询，同名多 scope 记录无歧义）")],
                            user: dict = Depends(get_current_user_or_api_key),
                            repo: Annotated[str, Query(description="可选仓库定位，取值 owner/repo（$REPO_FULL_NAME 形式）——传入时 repo 级技能仅按「声明的 repo_key 与技能归属仓库相等」匹配（只做归属相等校验，不校验调用方成员/上传者身份；成员/上传者授权口径见 skills_detail，Issue #3924）；缺省时 repo 级技能对全部可见集返回")] = ""):
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key, from_repo_key, bare_matches, same_repo_key
    _bound_repo = bound_repo_key(user)
    _is_session = bool(_bound_repo) or is_repo_session(user)
    if _is_session and not _bound_repo and repo:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": SESSION_REPO_SCOPE_ERROR,
            "message": "会话 token 未绑定仓库，不能指定 repo 下载技能包"})
    if bare_matches(_bound_repo, repo):
        repo_key = _bound_repo
    else:
        repo_key = _resolve_repo_key(repo) if repo else ""
    if _bound_repo:
        if not repo_key:
            repo_key = _bound_repo
        elif not same_repo_key(repo_key, _bound_repo):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": SESSION_REPO_SCOPE_ERROR,
                "message": "会话 token 只能访问其绑定仓库的技能包（requested=%s, bound=%s）"
                           % (repo_key, _bound_repo)})
    row = _rt_skills.skill_download_row(skill_id, user.get("id"), repo_key)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能不存在"})
    skill_id, skill_path, scope, owner_id, name = row

    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    if storage is not None:
        from src.domains.mgmt.user.db import get_skill_object_key
        object_key = get_skill_object_key(skill_id)
        if object_key:
            url = storage.temporary_url(object_key)
            if url:
                try:
                    _rt_skills.exec_any("skill_download_inc", (int(skill_id),))
                except Exception:
                    pass
                return {"url": url, "expires_in": getattr(storage, "default_expires", 300)}
            data = storage.read_bytes(object_key)
            if data is not None:
                try:
                    _rt_skills.exec_any("skill_download_inc", (int(skill_id),))
                except Exception:
                    pass
                return Response(content=data, media_type="application/zip",
                                headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})
    if scope == "official":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "官方技能为部署内置，未转集群模式不提供下载"})

    raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用且技能对象缺失，下载失败。请检查服务端存储配置后重试。"})

@router.get("/by-id/{skill_id}", operation_id="skills_detail", summary="Skill detail (incl. SKILL.md)", description="Skill detail including SKILL.md. Access: official public, user=owner, repo=managed by caller. Issue #4018: skills_list items carry access/readable flags computed by this same predicate — a list item readable=true reads 200 here, readable=false reads 403 with guidance.")
def get_skill_detail_by_id(skill_id: Annotated[str, Path(description="技能 id 或技能名（Issue #630）：纯数字按 id 精确查询；非数字按 skill_name 解析（本人 user 技能 > 可见 repo 技能 > official），未知名称返回 404 而非 422")],
                           user: dict = Depends(get_current_user_or_api_key_or_admin),
                           repo: Annotated[str, Query(description="可选仓库上下文，取值 owner/repo（$REPO_FULL_NAME 形式；另接受可选 gitcode:/github: 前缀）——repo 级技能读授权判定用（Issue #3924）；缺省不改变既有判定")] = ""):
    _raw = str(skill_id or "").strip()
    if not _raw.isdigit():
        from src.domains.mgmt.user.db import resolve_skill_id
        _repo_key = _resolve_repo_key(repo) if repo else ""
        _sid = resolve_skill_id(_raw, repo_key=_repo_key,
                                user_id=str(user.get("id", "")), allow_user=True)
        if not _sid:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
        skill_id = _sid
    else:
        skill_id = int(_raw)

    from src.kernel.session_manager import db, db_lock
    from src.kernel.config import SKILLS_DIR

    _raw = str(skill_id or "").strip()
    if _raw.isdigit():
        row = _rt_skills.read_one_any("skill_detail_by_id", (int(_raw),))
    else:
        row = _rt_skills.read_one_any("skill_detail_by_name", (_raw, str(user.get("id") or "")))

    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})

    scope = row[5]
    owner_id = row[6] or ""
    is_featured = row[8] or 0
    like_count = row[9] or 0
    category_id = row[11] or 0

    from src.domains.mgmt.user.db import get_skill_category
    cat = get_skill_category(category_id) if category_id else None
    category_name = cat["name"] if cat else ""
    l1_id = row[12] if len(row) > 12 else 0
    l2_id = row[13] if len(row) > 13 else 0
    raw_tags = row[14] if len(row) > 14 else ""
    category_payload = _skill_category_payload(l1_id, l2_id)
    tags = parse_tags(raw_tags, limit=SKILL_MAX_TAGS)

    _ensure_skill_scope_visible(scope, owner_id, int(skill_id), user, repo)

    from src.domains.mgmt.user.db import is_skill_liked, get_skill_scenes
    liked_by_me = is_skill_liked(str(user.get("id") or ""), skill_id)
    scenes = get_skill_scenes(row[7])

    skill_dir = row[4] or row[0]
    current_id = row[7]
    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    object_key = ""
    if storage is not None:
        from src.domains.mgmt.user.db import get_skill_object_key
        object_key = get_skill_object_key(current_id)
    if object_key:
        from src.domains.runtime.public import skill_md_content
        content = skill_md_content(object_key, row[0]) or ""
        zip_url = ""
        try:
            zip_url = storage.temporary_url(object_key)
        except Exception:
            zip_url = ""
        _files_override = None
        try:
            _cnt_row = _rt_skills.read_one_any("skill_file_count", (current_id,))
            if not _cnt_row or int((_cnt_row or [0])[0] or 0) == 0:
                _raw_zip = storage.read_bytes(object_key)
                _files_override = _list_zip_entries(_raw_zip or b"") or None
        except Exception:
            _files_override = None
        return _decorate_skill_detail({
            "id": current_id,
            "name": row[0], "display_name": row[1] or row[0], "description": row[2] or "",
            "agent_type": row[3] or "",
            "type": "official" if scope == "official" else "repo" if scope == "repo" else "user-uploaded",
            "scope": scope or "",
            "content": content,
            "zip_url": zip_url,
            "is_obs": True,
            "skill_path": skill_dir or "",
            "is_featured": is_featured,
            "like_count": like_count,
            "liked_by_me": liked_by_me,
            "scenes": scenes,
            "category_id": category_id,
            "category_name": category_name,
            "cat_l1_id": l1_id or 0,
            "cat_l2_id": l2_id or 0,
            "category": category_payload,
            "tags": tags,
        }, user, scope, content, files_override=_files_override)
    if scope in ("user", "repo"):
        raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用，技能详情获取失败。请检查服务端 OBS 配置后重试。"})
    from src.kernel.config import resolve_official_skill_path
    _r = resolve_official_skill_path(row[0])
    if _r:
        skill_path = _r
    else:
        _parts = skill_dir.split("/")
        if len(_parts) >= 3:
            skill_path = os.path.join(SKILLS_DIR, _parts[0], _parts[-1], "SKILL.md")
        else:
            skill_path = os.path.join(SKILLS_DIR, skill_dir, "SKILL.md")
    content = ""
    if os.path.exists(skill_path):
        with open(skill_path, encoding="utf-8") as f:
            content = f.read()
    return _decorate_skill_detail({
        "id": current_id,
        "name": row[0], "display_name": row[1] or row[0], "description": row[2] or "",
        "agent_type": row[3] or "",
        "type": "official" if scope == "official" else "repo" if scope == "repo" else "user-uploaded",
        "scope": scope or "",
        "content": content,
        "is_obs": False,
        "skill_path": skill_dir or "",
        "is_featured": is_featured,
        "like_count": like_count,
        "liked_by_me": liked_by_me,
        "scenes": scenes,
        "category_id": category_id,
        "category_name": category_name,
        "cat_l1_id": l1_id or 0,
        "cat_l2_id": l2_id or 0,
        "category": category_payload,
        "tags": tags,
    }, user, scope, content)


@router.get("/by-id/", include_in_schema=False)
def get_skill_detail_by_id_empty():
    raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid_skill_id"})


@router.get("/by-id/{skill_id}/versions", operation_id="skills_versions", summary="Skill version history", description="Returns the skill version history (latest first) for the detail page. Access matches skills_detail (Issue #3924/#4018 shared predicate).")
def list_skill_versions(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                        user: dict = Depends(get_current_user_or_api_key)):
    _ensure_skill_access(skill_id, user)
    rows = _rt_skills.read_all_any("skill_versions_by_skill", (int(skill_id),))
    return {"versions": [
        {"version": r[0] or "", "uploaded_at": r[1] or "", "uploaded_by": r[2] or "",
         "change_note": r[3] or "", "is_latest": i == 0}
        for i, r in enumerate(rows)
    ]}


@router.get("/by-id/{skill_id}/files", operation_id="skills_files", summary="Skill package file tree", description="Returns the skill package file list with sizes for the detail page resources tab. Issue #3924: optional repo param (owner/repo) supplies the repo context for read authorization, aligned with skills_detail; omitted keeps the existing behavior.")
def list_skill_files(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                     user: dict = Depends(get_current_user_or_api_key),
                     repo: Annotated[str, Query(description="可选仓库上下文，取值 owner/repo（$REPO_FULL_NAME 形式）——repo 级技能读授权判定用（Issue #3924），与 skills_detail 口径一致；缺省保持既有判定")] = ""):
    _validate_repo_param(repo)
    row = _ensure_skill_access(skill_id, user, repo)
    scope = row[1] or ""
    content = ""
    if scope == "official":
        try:
            from src.kernel.config import resolve_official_skill_path
            path = resolve_official_skill_path(row[0])
            if path and os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    content = fh.read()
        except Exception:
            content = ""
    entries = _ensure_official_skill_files(int(skill_id), scope, content)
    return {"files": [{"path": p, "size": int(s)} for p, s in entries],
            "file_count": len(entries)}


@router.get("/by-id/{skill_id}/related", operation_id="skills_related", summary="Related skills", description="Related skills: shared tags first, falls back to same agent_type.")
def list_related_skills(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                        user: dict = Depends(get_current_user_or_api_key)):
    row = _ensure_skill_access(skill_id, user)
    raw_tags = row[7] if len(row) > 7 else ""
    tags = parse_tags(raw_tags, limit=SKILL_MAX_TAGS)
    skill = _rt_skills.read_one_any("skill_detail_by_id", (int(skill_id),))
    agent_type = skill[3] if skill else ""
    return {"skills": _related_skills(int(skill_id), row[1] or "", agent_type or "", tags, user)}


@router.get("/by-id/{skill_id}/comments", operation_id="skills_comments_list", summary="List skill comments", description="Paged user comments for a skill (newest first).")
def list_skill_comments(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                        page: Annotated[int, Query(description="页码（默认 1）")] = 1,
                        page_size: Annotated[int, Query(description="每页条数（默认 20，上限 50）")] = 20,
                        user: dict = Depends(get_current_user_or_api_key)):
    _ensure_skill_access(skill_id, user)
    page = max(1, int(page or 1))
    page_size = min(_COMMENT_PAGE_MAX, max(1, int(page_size or _COMMENT_PAGE_DEFAULT)))
    total = int((_rt_skills.read_one_any("skill_comment_count", (int(skill_id),)) or [0])[0] or 0)
    rows = _rt_skills.read_all_any(
        "skill_comments_page", (int(skill_id), page_size, (page - 1) * page_size))
    return {
        "comments": [
            {"id": r[0], "user_id": r[1] or "", "user_name": r[2] or "用户",
             "content": r[3] or "", "created_at": r[4] or ""}
            for r in rows
        ],
        "total": total, "page": page, "page_size": page_size,
    }


@router.post("/by-id/{skill_id}/comments", operation_id="skills_comments_create", summary="Post skill comment", description="Posts a plain-text user comment (login required, max 1000 chars).")
@audited
def create_skill_comment(skill_id: int, body: dict,
                         user: dict = Depends(require_no_session_token)):
    _ensure_skill_access(skill_id, user)
    content = str((body or {}).get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "评论内容不能为空"})
    if len(content) > _COMMENT_MAX:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"评论最多 {_COMMENT_MAX} 字"})
    from src.kernel.id_gen import uuid7_str
    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cid = uuid7_str()
    name = user.get("username") or user.get("display_name") or "用户"
    _rt_skills.exec_any(
        "skill_comment_insert",
        (cid, int(skill_id), str(user.get("id") or ""), str(name)[:_COMMENT_NAME_MAX], content, now))
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_comment_posted",
                           user_id=str(user.get("id") or ""),
                           operator_id=str(user.get("id") or ""),
                           detail={"skill_id": int(skill_id), "comment_id": cid,
                                   "chars": len(content)})
    return {"comment": {"id": cid, "user_id": str(user.get("id") or ""),
                        "user_name": name, "content": content, "created_at": now}}


@router.post("/upload", operation_id="skills_upload", summary="Upload skill (user personal / repo)", description="Uploads a skill ZIP. scope=user stores a personal skill; scope=repo requires repo. agent_type is required.")
@audited
async def upload_skill(file: UploadFile = File(...), user: dict = Depends(get_current_user_or_api_key),
                       scope: str = Form("user"), repo: str = Form(""), agent_type: str = Form(""),
                       category_id: int = Form(0), cat_l1_id: int = Form(0),
                       cat_l2_id: int = Form(0), tags: str = Form(""),
                       summary: "str | None" = Form(None), change_note: str = Form(""),
                       clear_category: bool = Form(False),
                       display_name: "str | None" = Form(None)):
    if not isinstance(clear_category, bool):
        clear_category = False
    VALID_AGENT_TYPES = set(role_to_legacy(r) for r in ROLES) | {"chat", "auto"}
    if scope not in ("user", "repo"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 user 或 repo"})
    if scope == "repo" and not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库技能必须指定 repo"})
    if not agent_type:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须选择技能类型（agent_type）"})
    if agent_type not in VALID_AGENT_TYPES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"技能类型不合法，可选: {', '.join(sorted(VALID_AGENT_TYPES))}"})

    if is_repo_session(user):
        if scope != "repo":
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": SESSION_SCOPE_NOT_REPO_ERROR,
                "message": "会话 token 仅支持上传仓库技能（scope=repo）"})
        if not session_can_write_repo(user, repo):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": SESSION_REPO_SCOPE_ERROR,
                "message": "无权上传到该仓库技能（仓库作用域不匹配）"})

    if category_id > 0:
        from src.domains.mgmt.user.db import get_skill_category
        if not get_skill_category(category_id):
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"分类 ID {category_id} 不存在"})
    if not clear_category and (int(cat_l1_id or 0) or int(cat_l2_id or 0)):
        _normalize_skill_category(cat_l1_id, cat_l2_id)
    tag_items = _validate_skill_tags(tags)
    tags_json = encode_tags(tag_items, limit=SKILL_MAX_TAGS)

    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "Skill 文件不能超过 10MB"})

    tmp_dir = tempfile.mkdtemp()
    try:
        zip_path = os.path.join(tmp_dir, file.filename or "skill.zip")
        with open(zip_path, "wb") as f:
            f.write(content)

        extract_dir = os.path.join(tmp_dir, "extracted")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                total = sum((i.file_size or 0) for i in zf.infolist())
                if total > MAX_EXTRACT_BYTES:
                    raise HTTPException(status_code=400, detail={"code": 400, "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
                zf.extractall(extract_dir)
                for info in zf.infolist():
                    mode = info.external_attr >> 16
                    if mode and not info.is_dir():
                        p = os.path.join(extract_dir, info.filename)
                        if os.path.isfile(p):
                            os.chmod(p, mode & 0o777)
        except HTTPException:
            raise
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "不是有效的 ZIP 文件，请上传 .zip 格式"})

        entries = os.listdir(extract_dir)
        if not entries:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "ZIP 文件为空"})

        real_entries = [e for e in entries if e not in ("__MACOSX", ".DS_Store", ".git") and not e.startswith(".")]
        if not real_entries:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "ZIP 中未找到技能目录"})

        skill_dir = os.path.join(extract_dir, real_entries[0])
        if not os.path.isdir(skill_dir):
            skill_dir = extract_dir

        skill_name = os.path.basename(skill_dir) if os.path.isdir(skill_dir) else real_entries[0]
        errors = validate_custom_skill(skill_dir, skill_name)
        if errors:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "Skill 校验失败", "errors": errors})

        fm = parse_skill_frontmatter(skill_dir)
        description = fm.get("description", "") or ""
        summary_value = _resolve_skill_summary(summary, description)
        incoming_version = (fm.get("version") or "").strip()

        import shutil
        from src.kernel.session_manager import db, db_lock
        from src.kernel.config import log
        from src.domains.runtime.public import get_skill_storage
        storage = get_skill_storage()
        if storage is not None:
            from src.domains.runtime.public import skill_key, zip_cache_put, mem_cache_invalidate
            from src.domains.mgmt.user.db import upsert_skill_obs
            from src.kernel.repo_key import to_repo_key
            owner = _resolve_repo_key(repo, strict=True) if scope == "repo" else str(user["id"])
            db_scope = "repo" if scope == "repo" else "user"
            _existing = _rt_skills.read_one_any(
                "skill_id_by_owner_scope", (skill_name, db_scope, owner))
            _target_display = None
            if isinstance(display_name, str):
                _target_display = _validate_skill_display_name(
                    display_name, scope=db_scope, owner_id=owner,
                    exclude_id=int(_existing[0]) if _existing else None)
            target_version = (_next_skill_version(int(_existing[0]), incoming_version)
                              if _existing else (incoming_version or "1.0.0"))
            try:
                object_key = skill_key("custom" if db_scope == "user" else db_scope,
                                       owner, skill_name)
                zip_bytes = _normalize_skill_zip(skill_dir, skill_name)
                _prev_bytes = _read_prev_bytes_for_rollback(
                    storage, object_key, label="技能上传",
                    log_action="skill upload pre-read",
                    log_context=f"skill={skill_name} storage={storage.backend_name()}")
                storage.save_bytes(object_key, zip_bytes)
                content_hash = hashlib.sha256(zip_bytes).hexdigest()
                skill_id = upsert_skill_obs(db_scope, owner, skill_name, agent_type,
                                            description, object_key, str(user["id"]),
                                            category_id, content_hash,
                                            display_name=_target_display)
                if not skill_id:
                    if _prev_bytes is not None:
                        storage.save_bytes(object_key, _prev_bytes)
                    raise HTTPException(status_code=409, detail={"code": 409, "message": f"技能 {skill_name} 记录写入失败（同名冲突或并发上传）"})
                if cat_l1_id or cat_l2_id or tags or clear_category:
                    try:
                        from src.domains.mgmt.routes._category import prepare_category_write
                        _cur = _rt_skills.read_one_any("skill_meta_row", (skill_id,))
                        _cur_l1 = int(_cur[5] or 0) if _cur and len(_cur) > 5 else 0
                        _cur_l2 = int(_cur[6] or 0) if _cur and len(_cur) > 6 else 0
                        _cur_tags = (_cur[7] if _cur and len(_cur) > 7 else "") or ""
                        _target_l1, _target_l2 = prepare_category_write(
                            cat_l1_id, cat_l2_id, _cur_l1, _cur_l2, clear_category)
                        _target_tags = tags_json if tags else _cur_tags
                        _rt_skills.update_skill_category_tags(
                            skill_id, _target_l1, _target_l2, _target_tags)
                    except Exception as _te:
                        from src.kernel.config import log as _log
                        _log.warning(f"skill upload: category/tags update failed: {_te}")
                try:
                    _rt_skills.exec_any("skill_summary_update",
                                        (summary_value, int(skill_id)))
                    _record_skill_version(int(skill_id), target_version,
                                          change_note or "上传技能", user)
                    _replace_skill_files(int(skill_id), _list_zip_entries(zip_bytes))
                except HTTPException:
                    raise
                except Exception as _de:
                    log.warning(f"skill upload: detail metadata write failed: {_de}")
                zip_cache_put(object_key, zip_bytes, content_hash, skill_id or 0)
                mem_cache_invalidate(object_key)
                log.info(f"skill uploaded (storage={storage.backend_name()}, key={object_key})")
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=502, detail=_storage_502_detail(
                    e, label="技能上传", log_action="skill upload",
                    log_context=f"skill={skill_name} storage={storage.backend_name()}"))
            return {"message": f"技能 {skill_name} 上传成功", "skill_id": int(skill_id), "id": int(skill_id)}
        raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用且本地存储被禁用，技能上传失败。请检查服务端存储配置后重试。"})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"上传失败: {e}"})
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)

@router.delete("/by-id/{skill_id}", operation_id="skills_delete", summary="Delete skill", description="Deletes a skill by id after an ownership check. official undeletable; user=owner; repo=managed by caller.")
@audited
def delete_skill_by_id(skill_id: int, user: dict = Depends(require_no_session_token),
                        scope: str = "user", repo: str = ""):
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key

    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_f41425_f
        _ru_lib_f41425 = _ru_lib_f41425_f(foreign_only=True)
        if _ru_lib_f41425 is not None:
            row = _ru_lib_f41425.read_one("skill_f41425", (skill_id,))
        else:
            row = _rt_skills.read_one_any("skill_path_owner_scope", (skill_id,))

    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})

    skill_name = row[0]
    owner_id = row[1] or ""
    skill_scope = row[3] or "user"

    if skill_scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方技能不允许删除"})

    if skill_scope == "user" and owner_id != str(user["id"]):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权删除该技能"})
    if skill_scope == "repo":
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_keys = {r["repo_key"] for r in (get_user_repos(user["id"]) if user.get("id") else [])}
        if owner_id not in user_repo_keys:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权删除该技能"})

    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    object_key = ""
    if storage is not None:
        from src.domains.mgmt.user.db import get_skill_object_key
        try:
            object_key = get_skill_object_key(skill_id)
        except Exception:
            pass

    from src.kernel.config import log as _log_dsk
    from src.kernel.domain_read import runtime_lib as _rt_lib_dsk
    from src.kernel import cross_write as _xw_dsk
    _dsk_done = False
    _rt_dsk = _rt_lib_dsk(foreign_only=True)
    if _rt_dsk is not None:
        _rt_dsk_ok = _rt_dsk
        _dsk_done = _xw_dsk.submit_if_lib(
            _rt_dsk_ok, "runtime", "skill_delete_by_id", f"skill-del-id:{skill_id}",
            {"skill_id": int(skill_id)},
            lambda: _rt_dsk_ok.delete_skill_by_id(int(skill_id)), _log_dsk)
    if not _dsk_done:
        _rt_skills.skill_delete_by_id(skill_id)

    if storage is None:
        from src.kernel.config import log
        log.warning("存储后端不可用，仅清理 DB 记录，对象文件需手动清理 (skill_id=%s, scope=%s, name=%s)", skill_id, skill_scope, skill_name)

    if object_key:
        from src.domains.runtime.public import invalidate_skill_caches
        try:
            storage.delete_object(object_key)
        except Exception:
            pass
        invalidate_skill_caches(object_key)

    return {"message": f"技能 {skill_name} 已删除"}

VALID_SKILL_AGENT_TYPES = set(role_to_legacy(r) for r in ROLES) | {"chat", "auto"}

@router.post("/by-id/{skill_id}/update", operation_id="skills_update",
             summary="Replace a skill package with a new ZIP (Issue #561)",
             description="Overwrites an existing skill's content by uploading a new ZIP. Keeps skill id/scope/owner/scene refs/likes, refreshes content_hash and invalidates both cache levels. official skills cannot be updated; user scope requires ownership; repo scope requires the caller to manage the repo. Session tokens (tk_/tko_) may only update repo-scoped skills whose owner is their bound repository (Issue #219 write scope).")
@audited
async def update_skill_by_id(skill_id: int, file: UploadFile = File(...),
                             user: dict = Depends(get_current_user_or_api_key),
                             agent_type: str = Form(""), category_id: str = Form(""),
                             cat_l1_id: int = Form(0), cat_l2_id: int = Form(0),
                             tags: str = Form(""), summary: "str | None" = Form(None),
                             change_note: str = Form(""),
                             clear_category: bool = Form(False)):
    if not isinstance(clear_category, bool):
        clear_category = False

    from src.kernel.domain_read import runtime_lib as _ru_lib_9f2ee7_f
    _ru_lib_9f2ee7 = _ru_lib_9f2ee7_f(foreign_only=True)
    if _ru_lib_9f2ee7 is not None:
        row = _ru_lib_9f2ee7.read_one("skill_9f2ee7", (skill_id,))
    else:
        row = _rt_skills.read_one_any("skill_meta_row", (skill_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})

    skill_name, skill_scope, owner_id, cur_agent_type, cur_category_id = row[0], row[1] or "user", row[2] or "", row[3] or "", row[4] or 0
    cur_l1 = row[5] if len(row) > 5 else 0
    cur_l2 = row[6] if len(row) > 6 else 0
    cur_tags = row[7] if len(row) > 7 else ""

    if skill_scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方技能不允许更新"})
    if is_repo_session(user) and skill_scope != "repo":
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": SESSION_SCOPE_NOT_REPO_ERROR,
            "message": "会话 token 仅支持更新仓库技能（scope=repo）"})
    if skill_scope == "user" and owner_id != str(user["id"]):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权更新该技能"})
    _session_repo_ok = False
    if skill_scope == "repo" and is_repo_session(user):
        if not session_can_write_repo(user, str(owner_id)):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": SESSION_REPO_SCOPE_ERROR,
                "message": "无权更新该仓库技能（仓库作用域不匹配）"})
        _session_repo_ok = True
    if skill_scope == "repo" and not _session_repo_ok:
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_keys = {r["repo_key"] for r in (get_user_repos(user["id"]) if user.get("id") else [])}
        if owner_id not in user_repo_keys:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权更新该技能"})

    new_agent_type = (agent_type or "").strip() or cur_agent_type
    if new_agent_type not in VALID_SKILL_AGENT_TYPES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"技能类型不合法，可选: {', '.join(sorted(VALID_SKILL_AGENT_TYPES))}"})
    cat_str = (category_id or "").strip()
    if cat_str:
        try:
            new_category_id = int(cat_str)
        except ValueError:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "分类 ID 必须为整数"})
        if new_category_id > 0:
            from src.domains.mgmt.user.db import get_skill_category
            if not get_skill_category(new_category_id):
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"分类 ID {new_category_id} 不存在"})
    else:
        new_category_id = int(cur_category_id or 0)

    if not clear_category and (int(cat_l1_id or 0) or int(cat_l2_id or 0)):
        _normalize_skill_category(cat_l1_id, cat_l2_id)
    tag_items = _validate_skill_tags(tags)
    tags_json = encode_tags(tag_items, limit=SKILL_MAX_TAGS)
    update_cat_tags = bool(cat_l1_id or cat_l2_id or tags or clear_category)
    from src.domains.mgmt.routes._category import prepare_category_write
    target_l1, target_l2 = prepare_category_write(
        cat_l1_id, cat_l2_id, cur_l1, cur_l2, clear_category)
    target_tags = tags_json if tags else (cur_tags or "")

    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "Skill 文件不能超过 10MB"})

    tmp_dir = tempfile.mkdtemp()
    try:
        zip_path = os.path.join(tmp_dir, file.filename or "skill.zip")
        with open(zip_path, "wb") as f:
            f.write(content)

        extract_dir = os.path.join(tmp_dir, "extracted")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                total = sum((i.file_size or 0) for i in zf.infolist())
                if total > MAX_EXTRACT_BYTES:
                    raise HTTPException(status_code=400, detail={"code": 400, "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
                zf.extractall(extract_dir)
                for info in zf.infolist():
                    mode = info.external_attr >> 16
                    if mode and not info.is_dir():
                        p = os.path.join(extract_dir, info.filename)
                        if os.path.isfile(p):
                            os.chmod(p, mode & 0o777)
        except HTTPException:
            raise
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "不是有效的 ZIP 文件，请上传 .zip 格式"})

        entries = os.listdir(extract_dir)
        if not entries:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "ZIP 文件为空"})
        real_entries = [e for e in entries if e not in ("__MACOSX", ".DS_Store", ".git") and not e.startswith(".")]
        if not real_entries:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "ZIP 中未找到技能目录"})

        skill_dir = os.path.join(extract_dir, real_entries[0])
        if not os.path.isdir(skill_dir):
            skill_dir = extract_dir
        zip_skill_name = os.path.basename(skill_dir) if os.path.isdir(skill_dir) else real_entries[0]

        if zip_skill_name != skill_name:
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"ZIP 内技能目录名「{zip_skill_name}」与既有技能「{skill_name}」不一致，请保持同名目录后重新上传（如需新增技能请使用上传）"})

        errors = validate_custom_skill(skill_dir, skill_name)
        if errors:
            raise HTTPException(status_code=400, detail={"code": 400, "message": "Skill 校验失败", "errors": errors})

        fm = parse_skill_frontmatter(skill_dir)
        description = fm.get("description", "") or ""
        summary_value = _resolve_skill_summary(summary, description)
        incoming_version = (fm.get("version") or "").strip()
        target_version = _next_skill_version(int(skill_id), incoming_version)

        from src.kernel.config import log
        from src.domains.runtime.public import get_skill_storage
        storage = get_skill_storage()
        if storage is None:
            raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用且本地存储被禁用，技能更新失败。请检查服务端存储配置后重试。"})
        from src.domains.runtime.public import skill_key, zip_cache_put, mem_cache_invalidate
        from src.domains.mgmt.user.db import upsert_skill_obs, get_skill_object_key
        object_key = get_skill_object_key(skill_id) or skill_key(
            "custom" if skill_scope == "user" else skill_scope, owner_id, skill_name)
        try:
            zip_bytes = _normalize_skill_zip(skill_dir, skill_name)
            _prev_bytes = _read_prev_bytes_for_rollback(
                storage, object_key, label="技能更新",
                log_action="skill update pre-read",
                log_context=f"skill={skill_name} skill_id={skill_id} storage={storage.backend_name()}")
            storage.save_bytes(object_key, zip_bytes)
            content_hash = hashlib.sha256(zip_bytes).hexdigest()
            new_id = upsert_skill_obs(skill_scope, owner_id, skill_name, new_agent_type,
                                      description, object_key, str(user["id"]),
                                      new_category_id, content_hash,
                                      display_name=None)
            if not new_id or int(new_id) != int(skill_id):
                _rolled_back = False
                if _prev_bytes is not None:
                    storage.save_bytes(object_key, _prev_bytes)
                    _rolled_back = True
                _rollback_note = "已回滚，请重试" if _rolled_back else "原对象不存在，未回滚，请重试"
                raise HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": f"技能 {skill_name} 记录更新失败（并发冲突或同名记录漂移），{_rollback_note}"})
            if update_cat_tags:
                try:
                    _rt_skills.update_skill_category_tags(
                        int(new_id), target_l1, target_l2, target_tags)
                except Exception as _te:
                    from src.kernel.config import log as _log
                    _log.warning(f"skill update: category/tags update failed: {_te}")
            try:
                _rt_skills.exec_any("skill_summary_update",
                                    (summary_value, int(new_id)))
                _record_skill_version(int(new_id), target_version,
                                      change_note or "上传更新", user)
                _replace_skill_files(int(new_id), _list_zip_entries(zip_bytes))
            except Exception as _de:
                log.warning(f"skill update: detail metadata write failed: {_de}")
            zip_cache_put(object_key, zip_bytes, content_hash, int(new_id))
            mem_cache_invalidate(object_key)
            log.info(f"skill updated (storage={storage.backend_name()}, key={object_key}, skill_id={skill_id})")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=502, detail=_storage_502_detail(
                e, label="技能更新", log_action="skill update",
                log_context=f"skill={skill_name} skill_id={skill_id}"))
        return {"message": f"技能 {skill_name} 更新成功", "skill_id": int(skill_id), "skill_name": skill_name}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"更新失败: {e}"})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

@router.patch("/{skill_id}", operation_id="skills_patch_meta",
              summary="Skill metadata edit without re-uploading the package",
              description="Issue #3202: updates tags/summary/description/category/agent_type in place. Issue #3855: official skills allow display_name edits by platform admins only (other fields and non-admin callers 403); user skills require ownership; repo skills require the caller to manage the repo. Refreshes updated_at without creating a new version row.")
@audited
def patch_skill_meta(skill_id: int, body: dict = Body(...),
                     user: dict = Depends(require_no_session_token_or_admin)):
    row = _rt_skills.read_one_any("skill_detail_by_id", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    skill_name = row[0] or ""
    cur_display = row[1] or ""
    cur_desc = row[2] or ""
    cur_agent = row[3] or ""
    skill_scope = row[5] or "user"
    owner_id = row[6] or ""
    cur_cat_id = int(row[11] or 0)
    cur_l1 = int(row[12] or 0) if len(row) > 12 else 0
    cur_l2 = int(row[13] or 0) if len(row) > 13 else 0
    cur_tags = row[14] if len(row) > 14 else ""

    body = body if isinstance(body, dict) else {}
    if skill_scope == "official":
        if not _is_official_skill_admin(user):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "官方技能仅管理员可修改名称"})
        _non_name = sorted(set(body) - {"display_name"})
        if _non_name:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "官方技能仅允许修改显示名称"})
    elif str(user.get("token_type") or "") == "admin":
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "管理台账号仅可修改官方技能名称"})
    elif skill_scope == "user" and owner_id != str(user.get("id")):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权修改该技能"})
    elif skill_scope == "repo":
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_keys = {r["repo_key"] for r in (get_user_repos(user["id"]) if user.get("id") else [])}
        if owner_id not in user_repo_keys:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权修改该技能"})

    allowed = {"tags", "summary", "description", "category_id",
               "cat_l1_id", "cat_l2_id", "agent_type", "clear_category", "intro",
               "custom_vars", "display_name"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"不支持更新的字段：{'、'.join(unknown)}"})
    if not any(k in body for k in allowed):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "没有可更新的字段"})

    new_display = cur_display
    if "display_name" in body:
        new_display = _validate_skill_display_name(
            body.get("display_name"), scope=skill_scope, owner_id=owner_id,
            exclude_id=int(skill_id))

    extra = _rt_skills.read_one_any("skill_detail_extra_by_id", (int(skill_id),))
    cur_summary = (extra[0] if extra else "") or ""

    new_desc = cur_desc
    if "description" in body:
        new_desc = str(body.get("description") or "")

    new_agent = cur_agent
    if "agent_type" in body:
        new_agent = str(body.get("agent_type") or "").strip()
        if new_agent not in VALID_SKILL_AGENT_TYPES:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"技能类型不合法，可选: {', '.join(sorted(VALID_SKILL_AGENT_TYPES))}"})

    new_category_id = cur_cat_id
    if "category_id" in body:
        try:
            new_category_id = int(body.get("category_id") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "分类 ID 必须为整数"})
        if new_category_id > 0:
            from src.domains.mgmt.user.db import get_skill_category
            if not get_skill_category(new_category_id):
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"分类 ID {new_category_id} 不存在"})

    clear_category = body.get("clear_category")
    if not isinstance(clear_category, bool):
        clear_category = False
    target_l1, target_l2 = cur_l1, cur_l2
    if "cat_l1_id" in body or "cat_l2_id" in body or clear_category:
        try:
            in_l1 = int(body.get("cat_l1_id") or 0) if "cat_l1_id" in body else 0
            in_l2 = int(body.get("cat_l2_id") or 0) if "cat_l2_id" in body else 0
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "分类 ID 必须为整数"})
        if not clear_category and (in_l1 or in_l2):
            _normalize_skill_category(in_l1, in_l2)
        from src.domains.mgmt.routes._category import prepare_category_write
        target_l1, target_l2 = prepare_category_write(
            in_l1, in_l2, cur_l1, cur_l2, clear_category)

    tags_json = cur_tags or ""
    if "tags" in body:
        tag_items = _validate_skill_tags(body.get("tags"))
        tags_json = encode_tags(tag_items, limit=SKILL_MAX_TAGS)

    new_summary = cur_summary
    if "summary" in body:
        new_summary = _require_skill_summary(str(body.get("summary") or ""))

    if "intro" in body:
        intro = body.get("intro")
        if intro is None:
            intro = {}
        if not isinstance(intro, dict):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "intro 必须为对象（槽位名→文本）"})
        cleaned_intro = {}
        for k, v in (intro or {}).items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise HTTPException(status_code=400, detail={
                    "code": 400, "message": "intro 的键值必须均为字符串"})
            key = k.strip()
            val = v.strip()
            if not key or len(key) > _INTRO_KEY_MAX:
                continue
            if len(val) > _INTRO_TEXT_MAX:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "message": f"intro 单项文本不得超过 {_INTRO_TEXT_MAX} 字"})
            if val:
                cleaned_intro[key] = val
        _rt_skills.exec_any("skill_intro_override_update", (
            json.dumps(cleaned_intro, ensure_ascii=False), int(skill_id)))

    if "custom_vars" in body:
        cleaned_vars = _clean_custom_vars(body.get("custom_vars"))
        _rt_skills.exec_any("skill_custom_vars_update", (
            json.dumps(cleaned_vars, ensure_ascii=False), int(skill_id)))

    _rt_skills.exec_any("skill_meta_patch_update", (
        new_desc, new_agent, int(new_category_id or 0), int(target_l1 or 0),
        int(target_l2 or 0), tags_json, new_summary, new_display,
        str(user.get("username") or user.get("id") or "")[:_UPLOADER_MAX], int(skill_id)))
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_meta_patched",
                           user_id=str(user.get("id") or ""),
                           operator_id=str(user.get("id") or ""),
                           detail={"skill_id": int(skill_id),
                                   "fields": sorted(set(body) & allowed)})

    latest = _rt_skills.read_one_any("skill_version_latest", (int(skill_id),))
    updated = _rt_skills.read_one_any("skill_detail_extra_by_id", (int(skill_id),))
    return {
        "message": f"技能 {skill_name} 信息已更新",
        "skill_id": int(skill_id),
        "summary": new_summary,
        "display_name": new_display,
        "tags": parse_tags(tags_json, limit=SKILL_MAX_TAGS),
        "agent_type": new_agent,
        "category_id": int(new_category_id or 0),
        "cat_l1_id": int(target_l1 or 0),
        "cat_l2_id": int(target_l2 or 0),
        "updated_at": (updated[3] if updated else "") or "",
        "version": (latest[0] if latest else "") or "",
    }


class ConvertSkillRequest(BaseModel):
    skill_name: str
    repo: str
    source_scope: str = "user"

@router.post("/convert", operation_id="skills_convert", summary="Convert skill (cross scope)", description="Copies a skill between personal(user) and repo scope; the original record and directory are kept (copy, not move).")
@audited
def convert_skill(body: ConvertSkillRequest, user: dict = Depends(require_no_session_token)):
    skill_name = (body.skill_name or "").strip()
    repo = (body.repo or "").strip()
    source_scope = (body.source_scope or "user").strip()
    if not skill_name:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "技能名不能为空"})
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "目标仓库不能为空"})
    if source_scope not in ("user", "repo"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"不支持的 source_scope: {source_scope}"})

    from src.kernel.repo_key import from_repo_key
    repo_key = _resolve_repo_key(repo, strict=True)
    user_id = str(user["id"])

    from src.kernel.session_manager import db, db_lock

    if source_scope == "user":
        skill_rec = next((s for s in user_db.list_skills(user["id"]) if s["skill_name"] == skill_name), None)
        if not skill_rec:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "个人技能未找到或不属于当前用户"})
    else:
        with db_lock:
            c = db.cursor()
            from src.kernel.domain_read import runtime_lib as _ru_lib_21ba32_f
            _ru_lib_21ba32 = _ru_lib_21ba32_f(foreign_only=True)
            if _ru_lib_21ba32 is not None:
                c = _ru_lib_21ba32.read_one("skill_21ba32", (skill_name, repo_key),
            ).fetchone()
            else:
                row = _rt_skills.read_one_any("skill_repo_full_row", (skill_name, repo_key))
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "仓库技能未找到或不属于该仓库"})
        skill_rec = {
            "id": row[0], "skill_name": row[1], "agent_type": row[2] or "",
            "description": row[3] or "", "scope": row[4], "owner_id": row[5],
            "file_path": row[6] or "", "category_id": row[7] or 0,
        }

    if source_scope == "user":
        dst_scope, dst_owner = "repo", repo_key
        dst_skill_key_scope = "repo"
        dedup_msg = f"目标仓库已存在同名技能「{skill_name}」"
        exists = _rt_skills.skill_repo_count_by_name(skill_name, repo_key)
    else:
        dst_scope, dst_owner = "user", user_id
        dst_skill_key_scope = "custom"
        dedup_msg = f"个人技能已存在同名技能「{skill_name}」"
        exists = any(s["skill_name"] == skill_name for s in user_db.list_skills(user["id"]))
    if exists:
        raise HTTPException(status_code=409, detail={"code": 409, "message": dedup_msg})

    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    if storage is not None:
        from src.domains.runtime.public import skill_key, zip_cache_get, zip_cache_put, mem_cache_invalidate, zip_cache_get_with_hash, get_skill_zip_bytes
        from src.domains.mgmt.user.db import get_skill_object_key, upsert_skill_obs
        src_key = get_skill_object_key(skill_rec["id"])
        if not src_key:
            src_label = "个人" if source_scope == "user" else "仓库"
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"源{src_label}技能未在 OBS（历史数据请先执行迁移），无法转换"})
        dst_key = skill_key(dst_skill_key_scope, dst_owner, skill_name)
        if not storage.copy_object(src_key, dst_key):
            raise HTTPException(status_code=502, detail={"code": 502, "message": f"OBS 复制技能失败: {src_key} -> {dst_key}"})
        _src_zip = zip_cache_get_with_hash(src_key)
        src_zip, _src_hash = (_src_zip[:2] if _src_zip else (None, ""))
        if src_zip is None:
            src_zip = get_skill_zip_bytes(src_key) or b""
        content_hash = _src_hash or (hashlib.sha256(src_zip).hexdigest() if src_zip else "")
        _src_detail = _rt_skills.read_one_any("skill_detail_by_id", (int(skill_rec["id"]),))
        _src_display = (_src_detail[1] if _src_detail and len(_src_detail) > 1 else "") or ""
        _target_display = _converted_display_name(
            dst_scope, dst_owner, _src_display, skill_name)
        skill_id = upsert_skill_obs(dst_scope, dst_owner, skill_name, skill_rec.get("agent_type", ""),
                                    skill_rec.get("description", ""), dst_key, user_id,
                                    skill_rec.get("category_id", 0), content_hash,
                                    display_name=_target_display)
        if not skill_id:
            storage.delete_object(dst_key)
            raise HTTPException(status_code=409, detail={"code": 409, "message": dedup_msg})
        if src_zip:
            zip_cache_put(dst_key, src_zip, content_hash, skill_id or 0)
        mem_cache_invalidate(dst_key)
        dst_label = f"仓库 {repo}" if dst_scope == "repo" else "个人技能"
        return {"message": f"技能 {skill_name} 已复制到{dst_label}", "skill_name": skill_name, "scope": dst_scope, "repo": repo if dst_scope == "repo" else ""}

    raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用，技能转换失败。请检查服务端 OBS 配置后重试。"})



class ConvertScopeRequest(BaseModel):
    target_scope: str
    repo: str = ""


class CopySkillToRepoRequest(BaseModel):
    repo: str


class SkillContentRequest(BaseModel):
    content: str


_AI_INTRO_KEYS = ("scope", "steps", "products", "constraints", "review")
_SKILL_MD_MAX_BYTES = int(os.environ.get("GRAPE_SKILL_MD_MAX_BYTES", str(1024 * 1024)))


def _user_repo_keys(user: dict) -> set[str]:
    try:
        from src.domains.mgmt.user.db import get_user_repos
        return {r["repo_key"] for r in (get_user_repos(user.get("id")) or [])}
    except Exception as e:
        from src.kernel.config import log as _repo_log
        _repo_log.warning(
            f"读取用户 {user.get('id')} 托管仓库失败，按无托管处理: {e}")
        return set()


def _require_skill_write_access(row: tuple, user: dict) -> tuple[str, str, str, str]:
    skill_name = row[0] or ""
    scope = row[1] or ""
    owner_id = str(row[2] or "")
    user_id = str(user.get("id") or "")
    if scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方技能为只读，不允许修改"})
    if scope == "user" and owner_id != user_id:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权修改该技能"})
    if scope == "repo" and owner_id not in _user_repo_keys(user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权修改该技能"})
    return skill_name, scope, owner_id, user_id


def _load_skill_md_for_action(skill_id: int, skill_name: str) -> tuple[str, str, object]:
    from src.domains.runtime.public import get_skill_storage, skill_md_content
    from src.domains.mgmt.user.db import get_skill_object_key
    storage = get_skill_storage()
    if storage is None:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "OBS 存储未启用，无法处理技能内容。请检查服务端存储配置后重试。"})
    object_key = get_skill_object_key(int(skill_id))
    if not object_key:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "技能包对象缺失（历史数据未迁移），无法处理"})
    content = skill_md_content(object_key, skill_name) or ""
    return object_key, content, storage


def _rewrite_skill_md_in_zip(zip_bytes: bytes, skill_name: str, content: str) -> bytes:
    buf = _io.BytesIO()
    target = f"{skill_name}/SKILL.md"
    replaced = False
    with zipfile.ZipFile(_io.BytesIO(zip_bytes), "r") as src, \
            zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            if info.filename.lower() == target.lower() and not info.is_dir():
                mode = (info.external_attr >> 16) & 0o777
                zi = zipfile.ZipInfo(target)
                zi.external_attr = (mode or 0o644) << 16
                zi.compress_type = zipfile.ZIP_DEFLATED
                dst.writestr(zi, content.encode("utf-8"))
                replaced = True
            else:
                dst.writestr(info, src.read(info.filename))
        if not replaced:
            zi = zipfile.ZipInfo(target)
            zi.external_attr = 0o644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(zi, content.encode("utf-8"))
    return buf.getvalue()


def _extract_json_object(text: str) -> dict | None:
    import re as _re
    t = (text or "").strip()
    if t.startswith("```"):
        t = _re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", t)
        t = _re.sub(r"\s*```$", "", t)
    try:
        data = json.loads(t)
        return data if isinstance(data, dict) else None
    except Exception:
        pass
    m = _re.search(r"\{[\s\S]*\}", t)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _normalize_ai_tags(raw) -> list[dict[str, str]]:
    items = raw if isinstance(raw, list) else []
    system_names = _system_tag_names()
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        name = item.get("name") if isinstance(item, dict) else item
        name = str(name or "").strip()
        if not name:
            continue
        name = name[:MAX_TAG_LEN]
        key = name.casefold()
        if key in seen or key in system_names:
            continue
        seen.add(key)
        out.append({"name": name, "source": "manual"})
        if len(out) >= SKILL_MAX_TAGS:
            break
    return out




def _clean_custom_vars(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "custom_vars 必须为数组"})
    out, seen = [], set()
    for item in raw[:_CUSTOM_VARS_MAX]:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "custom_vars 每项必须为对象"})
        name = str(item.get("name") or "").strip().upper()
        if not name:
            continue
        if not re.match(r"^[A-Z][A-Z0-9_]{%d,%d}$" % (1, _CUSTOM_VAR_NAME_MAX - 1), name):
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"变量名不合法：{name}"})
        if name in seen:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"变量名重复：{name}"})
        desc = str(item.get("desc") or "").strip()
        if len(desc) > _CUSTOM_VAR_DESC_MAX:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"{name} 的说明不得超过 {_CUSTOM_VAR_DESC_MAX} 字"})
        row = {"name": name, "desc": desc}
        example = str(item.get("example") or "").strip()
        if example:
            row["example"] = example[:_CUSTOM_VAR_EXAMPLE_MAX]
        desc_en = str(item.get("desc_en") or "").strip()
        if desc_en:
            row["desc_en"] = desc_en[:_CUSTOM_VAR_DESC_MAX]
        example_en = str(item.get("example_en") or "").strip()
        if example_en:
            row["example_en"] = example_en[:_CUSTOM_VAR_EXAMPLE_MAX]
        seen.add(name)
        out.append(row)
    return out


def _normalize_ai_meta(raw_text: str) -> dict:
    data = _extract_json_object(raw_text) or {}
    if not data:
        return {}
    summary = _clean_summary(str(data.get("summary") or ""), limit=_SUMMARY_MAX)
    description = str(data.get("description") or "").strip()[:_AI_FILL_DESCRIPTION_MAX]
    intro_in = data.get("intro") if isinstance(data.get("intro"), dict) else {}
    intro: dict[str, str] = {}
    for key in _AI_INTRO_KEYS:
        val = str(intro_in.get(key) or "").strip()
        if val:
            intro[key] = val[:_INTRO_TEXT_MAX]
    tags = _normalize_ai_tags(data.get("tags"))
    custom_vars = []
    _cv_seen = set()
    for item in (data.get("custom_vars") if isinstance(data.get("custom_vars"), list) else [])[:_CUSTOM_VARS_MAX]:
        if not isinstance(item, dict):
            continue
        nm = str(item.get("name") or "").strip().upper()
        if not nm or nm in _cv_seen or not re.match(r"^[A-Z][A-Z0-9_]{%d,%d}$" % (1, _CUSTOM_VAR_NAME_MAX - 1), nm):
            continue
        _cv_seen.add(nm)
        row = {"name": nm, "desc": str(item.get("desc") or "").strip()[:_CUSTOM_VAR_DESC_MAX]}
        ex = str(item.get("example") or "").strip()
        if ex:
            row["example"] = ex[:_CUSTOM_VAR_EXAMPLE_MAX]
        custom_vars.append(row)
    if not summary and not description and not intro and not tags and not custom_vars:
        return {}
    return {
        "summary": summary,
        "description": description,
        "intro": intro,
        "tags": tags,
        "custom_vars": custom_vars,
        "cat_l1_id": data.get("cat_l1_id"),
        "cat_l2_id": data.get("cat_l2_id"),
    }


def _platform_llm_chat(prompt: str, *, max_tokens: int):
    from src.kernel.config import log as _log
    from src.kernel.llm import LLMConfigError, LLMRequestError, chat_completion_result

    try:
        return chat_completion_result(prompt, max_tokens=max_tokens, caller="skills.ai_fill")
    except LLMConfigError as e:
        raise HTTPException(status_code=503, detail={"code": 503, "message": str(e)})
    except LLMRequestError as e:
        _log.warning(f"skill ai-fill LLM call failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"AI 填写失败: {e}"})


def build_skill_category_prompt(cat_tree) -> tuple[str, dict]:
    cat_lines = []
    valid_l2: dict[int, set[int]] = {}
    for l1 in cat_tree or []:
        kids = l1.get("children") or []
        valid_l2[int(l1.get("id") or 0)] = {int(k.get("id") or 0) for k in kids}
        names = "、".join(f"{k.get('id')}={k.get('name')}" for k in kids) or "无"
        cat_lines.append(f"- 领域 {l1.get('id')}={l1.get('name')}；子领域 {names}")
    return "\n".join(cat_lines), valid_l2


def build_skill_meta_prompt(content: str, cat_block: str, instruction: str = "") -> str:
    prompt = (
        "你是技能市场详情页的元信息编辑。请阅读下面的 SKILL.md，只输出一个 JSON 对象，不要代码块、不要解释。\n"
        "行文总规范（全部字段适用）：\n"
        "- 主体统一用「该 Skill」，正文不出现内部技术名（qa/issue/vod 等目录名）\n"
        "- 不复述技能名与标题；Agent、Skill、PR、Issue、A2A、CI、IaC 等术语保留英文，中英文之间加半角空格\n"
        "- 不写「业界领先」「最强」「高效全面」等不可核查的营销词，能量化就量化（如「五轴审查」「≤3 次重试」）\n"
        "- 边界要写清楚：明确「不做什么」与越权时的处理方式\n"
        "- 中文全角标点，分句优先用分号；禁止出现「→」或「->」流程箭头\n"
        "字段要求：\n"
        f"- summary: 不超过{_SUMMARY_MAX}字的中文摘要，一句话说清「对谁、做什么、凭什么」，不复述概述内容\n"
        "- description: 技能概述，60-140字、2-4句，依次讲清定位、能力结构、质量原则；直接从定位与场景切入\n"
        "- intro: 对象，键为 scope/steps/products/constraints/review，每项不超过"
        f"{_INTRO_TEXT_MAX}字，无信息用空字符串。写法：scope=适用范围（覆盖哪些触发与对象、明确排除项）；"
        "steps=关键步骤链（动词开头、每步一句话、能看出前后依赖，不写命令与参数）；"
        "products=产物说明（列出可核查的交付物及其用途）；"
        "constraints=约束简述（只读/权限边界/凭据安全等硬约束）；"
        "review=人工评审点（写清哪类决策、哪种风险、什么条件下需要人工介入，不写「必要时人工确认」这类空话）。"
        "除 scope 外，steps/products/constraints/review 必须逐条列举：每条单独一行、以「1. 2. 3.」编号开头"
        "（JSON 字符串内用 \\n 换行），不要用分号把多条挤成一段\n"
        "- custom_vars: 数组，列出技能运行前必须由用户提供的变量（从 SKILL.md 的环境变量表/示例命令里判断），"
        "每项 {name: 大写变量名, desc: 不超过 40 字的填写说明, example: 格式或示例（可空）}；"
        "平台注入变量（GRAPE_*/REPO_*/ACCOUNT/ISSUE_NUMBER 等）和脚本内部赋值不要列；没有则输出 []\n"
        f"- cat_l2_id: 从下面「子领域」清单里挑 1 个最贴合的数字 id；若无合适项填 0\n"
        f"- cat_l1_id: 所挑子领域所属领域的数字 id（cat_l2_id 为 0 时从领域清单挑 1 个）\n"
        f"- tags: 4-{SKILL_MAX_TAGS}个中文标签数组，每个不超过{MAX_TAG_LEN}字，不重复、不与 Agent 类型或分类名重名，"
        "不要使用 vod/issue/coding/qa/sre/chat/auto\n"
        f"可选分类（只能从这些 id 里挑，不得自造）：\n{cat_block}\n"
        f"SKILL.md 内容：\n{content[:_AI_FILL_CONTENT_MAX_CHARS]}"
    )
    if instruction:
        prompt += f"\n额外要求（优先满足，但不得违反上面的行文总规范）：{instruction}"
    return prompt


def normalize_ai_category(meta: dict, valid_l2: dict) -> dict:
    try:
        l1_id = int(meta.get("cat_l1_id") or 0)
    except (TypeError, ValueError):
        l1_id = 0
    try:
        l2_id = int(meta.get("cat_l2_id") or 0)
    except (TypeError, ValueError):
        l2_id = 0
    if l2_id and l2_id not in valid_l2.get(l1_id, set()):
        parent = next((p for p, kids in valid_l2.items() if l2_id in kids), 0)
        if parent:
            l1_id = parent
        else:
            l2_id = 0
    meta["cat_l1_id"] = l1_id if l1_id in valid_l2 else 0
    meta["cat_l2_id"] = l2_id if meta["cat_l1_id"] else 0
    return meta


def generate_skill_meta(content: str, cat_tree, *, instruction: str = "",
                        llm_chat=None) -> tuple[dict, dict | None]:
    from src.kernel.llm import AI_FILL_MAX_TOKENS
    cat_block, valid_l2 = build_skill_category_prompt(cat_tree)
    prompt = build_skill_meta_prompt(content, cat_block, instruction)
    raw_result = (llm_chat or _platform_llm_chat)(prompt, max_tokens=AI_FILL_MAX_TOKENS)
    fill_meta = None
    if isinstance(raw_result, str):
        raw = raw_result
    else:
        from src.kernel.llm import build_fill_record
        raw = raw_result.text
        record = build_fill_record(raw_result, prompt)
        fill_meta = {
            "model_used": record["model_used"],
            "per_fill_model": record["per_fill_model"],
            "prompt_hash": record["prompt_hash"],
        }
    meta = _normalize_ai_meta(raw)
    if not meta:
        return {}, fill_meta
    normalize_ai_category(meta, valid_l2)
    if fill_meta:
        meta.update(fill_meta)
    return meta, fill_meta


def _resolve_convert_target(target: str, body_repo: str, user: dict) -> tuple[str, str]:
    user_id = str(user.get("id") or "")
    if target != "repo":
        return user_id, ""
    repo = (body_repo or "").strip()
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "转为仓库技能必须指定目标仓库"})
    target_owner = _resolve_repo_key(repo, strict=True)
    if target_owner not in _user_repo_keys(user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作该仓库的技能"})
    return target_owner, repo


def _assert_convert_uniqueness(skill_id: int, skill_name: str, target: str,
                               target_owner: str) -> None:
    if target == "user":
        existing = _rt_skills.read_one_any("skill_id_user_owner", (skill_name, target_owner))
    else:
        existing = _rt_skills.read_one_any("skill_id_repo_owner", (skill_name, target_owner))
    if existing and int(existing[0]) != int(skill_id):
        target_label = "个人" if target == "user" else "该仓库"
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": f"{target_label}已存在同名技能「{skill_name}」"})
    _disp_row = _rt_skills.read_one_any("skill_detail_by_id", (int(skill_id),))
    if _disp_row and len(_disp_row) > 1 and (_disp_row[1] or "").strip():
        _validate_skill_display_name(str(_disp_row[1]), scope=target,
                                     owner_id=target_owner, exclude_id=int(skill_id))


def _copy_skill_object_for_move(skill_id: int, skill_name: str, target: str,
                                target_owner: str):
    from src.domains.runtime.public import get_skill_storage, skill_key
    from src.domains.mgmt.user.db import get_skill_object_key
    storage = get_skill_storage()
    if storage is None:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "OBS 存储未启用，技能转换失败。请检查服务端 OBS 配置后重试。"})
    src_key = get_skill_object_key(int(skill_id))
    if not src_key:
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "技能包对象缺失（历史数据未迁移），无法原地转换"})
    dst_key = skill_key("custom" if target == "user" else "repo", target_owner, skill_name)
    if dst_key == src_key:
        raise HTTPException(status_code=409, detail={"code": 409, "message": "目标存储键与源相同，无法转换"})
    if not storage.copy_object(src_key, dst_key):
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能包复制失败: {src_key} -> {dst_key}"})
    return storage, src_key, dst_key


def _drop_source_and_warm_cache(storage, src_key: str, dst_key: str, skill_id: int) -> None:
    from src.kernel.config import log as _log
    from src.domains.runtime.public import zip_cache_put, mem_cache_invalidate
    try:
        storage.delete_object(src_key)
    except Exception as e:
        _log.warning(f"drop source object failed (orphan acceptable): {src_key}: {e}")
    mem_cache_invalidate(src_key)
    mem_cache_invalidate(dst_key)
    try:
        new_bytes = storage.read_bytes(dst_key)
        if new_bytes:
            zip_cache_put(dst_key, new_bytes, hashlib.sha256(new_bytes).hexdigest(), int(skill_id))
    except Exception:
        pass


@router.post("/by-id/{skill_id}/convert", operation_id="skills_convert_scope",
             summary="Convert skill scope in place (user ↔ repo)",
             description="Issue #3976: moves a skill between personal(user) and repo scope in place, keeping the skill id, version history, scene references and likes. official skills are read-only.")
@audited
def convert_skill_scope(skill_id: int, body: ConvertScopeRequest,
                        user: dict = Depends(require_no_session_token)):
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    skill_name, scope, _owner_id, user_id = _require_skill_write_access(row, user)
    target = (body.target_scope or "").strip()
    if target not in ("user", "repo"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "目标作用域必须为 user 或 repo"})
    if target == scope:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "技能已处于目标作用域，无需转换"})
    if scope not in ("user", "repo"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方技能为只读，不允许转换"})

    target_owner, repo = _resolve_convert_target(target, body.repo, user)
    _assert_convert_uniqueness(skill_id, skill_name, target, target_owner)
    storage, src_key, dst_key = _copy_skill_object_for_move(skill_id, skill_name, target, target_owner)

    actor = str(user.get("username") or user.get("id") or "")[:_UPLOADER_MAX]
    try:
        _rt_skills.exec_any("skill_scope_move_update",
                            (target, target_owner, dst_key, actor, int(skill_id)))
    except Exception as e:
        storage.delete_object(dst_key)
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能归属更新失败: {e}"})

    _drop_source_and_warm_cache(storage, src_key, dst_key, skill_id)

    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_scope_converted",
                           user_id=user_id, operator_id=user_id,
                           detail={"skill_id": int(skill_id), "from": scope, "to": target})
    label = f"仓库 {repo}" if target == "repo" else "个人技能"
    return {"message": f"技能 {skill_name} 已原地转换为{label}", "skill_id": int(skill_id),
            "scope": target, "repo": repo}


@router.post("/by-id/{skill_id}/copy-to-repo", operation_id="skills_copy_to_repo",
             summary="Copy a personal skill to a repo skill",
             description="Issue #6499: one-click repair for a repo scene referencing a user-scope skill. Copies a personal skill into the target repo as a repo-scope skill (the source personal skill is kept). Idempotent: returns the existing repo skill when one with the same name already exists.")
@audited
def copy_skill_to_repo(skill_id: int, body: CopySkillToRepoRequest,
                       user: dict = Depends(require_no_session_token)):
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    skill_name, scope, _owner_id, user_id = _require_skill_write_access(row, user)
    if scope != "user":
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "仅个人技能可复制为仓库技能"})
    target_owner, repo = _resolve_convert_target("repo", body.repo, user)

    existing = _rt_skills.read_one_any(
        "skill_id_repo_owner", (skill_name, target_owner))
    if existing:
        return {"message": f"仓库已存在同名技能 {skill_name}，无需复制",
                "skill_id": int(existing[0]), "target_skill_id": int(existing[0]),
                "copied": False, "scope": "repo", "repo": repo}

    from src.domains.runtime.public import (
        get_skill_storage, skill_key, zip_cache_put, mem_cache_invalidate)
    from src.domains.mgmt.user.db import (
        get_skill_object_key, upsert_skill_obs, get_skill_by_id)
    storage = get_skill_storage()
    if storage is None:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "OBS 存储未启用，技能复制失败。请检查服务端 OBS 配置后重试。"})
    src_key = get_skill_object_key(int(skill_id))
    if not src_key:
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "源技能包对象缺失（历史数据未迁移），无法复制"})
    try:
        src_bytes = storage.read_bytes(src_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能包读取失败: {e}"})
    if not src_bytes:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "源技能包对象缺失，复制失败"})

    meta = get_skill_by_id(int(skill_id)) or {}
    display_row = _rt_skills.read_one_any(
        "skill_display_name_by_id", (int(skill_id),))
    display_name = (display_row or [None])[0]
    content_hash = hashlib.sha256(src_bytes).hexdigest()
    dst_key = skill_key("repo", target_owner, skill_name)
    storage.save_bytes(dst_key, src_bytes)
    try:
        new_id = upsert_skill_obs(
            "repo", target_owner, skill_name, meta.get("agent_type") or "",
            meta.get("description") or "", dst_key, str(user.get("id") or ""),
            int(row[4] or 0), content_hash, display_name=display_name)
    except Exception as e:
        try:
            storage.delete_object(dst_key)
        except Exception:
            from src.kernel.config import log as _log
            _log.warning(f"skill copy-to-repo: rollback delete_object failed for {dst_key}: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能归属写入失败: {e}"})
    if not new_id:
        try:
            storage.delete_object(dst_key)
        except Exception:
            from src.kernel.config import log as _log
            _log.warning(f"skill copy-to-repo: rollback delete_object failed for {dst_key} (conflict)")
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": f"技能 {skill_name} 记录写入失败（同名冲突）"})

    try:
        _record_skill_version(int(new_id), "1.0.0", "从个人技能复制为仓库技能", user)
        _replace_skill_files(int(new_id), _list_zip_entries(src_bytes))
    except Exception as e:
        from src.kernel.config import log as _log
        _log.warning(f"skill copy-to-repo: detail metadata write failed: {e}")
    zip_cache_put(dst_key, src_bytes, content_hash, int(new_id))
    mem_cache_invalidate(dst_key)

    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_copied_to_repo", user_id=user_id,
                           operator_id=user_id,
                           detail={"source_skill_id": int(skill_id),
                                   "target_skill_id": int(new_id),
                                   "repo": repo})
    return {"message": f"技能 {skill_name} 已复制为仓库 {repo} 的技能",
            "skill_id": int(new_id), "target_skill_id": int(new_id),
            "copied": True, "scope": "repo", "repo": repo}


@router.put("/by-id/{skill_id}/content", operation_id="skills_save_content",
            summary="Save personal skill SKILL.md without bumping version",
            description="Issue #3976: replaces the SKILL.md inside a personal skill package in place. Refreshes content_hash/updated_at but does NOT write a version row. official/repo skills are read-only.")
@audited
def save_skill_content(skill_id: int, body: SkillContentRequest,
                       user: dict = Depends(require_no_session_token)):
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    skill_name, scope, _owner_id, user_id = _require_skill_write_access(row, user)
    if scope != "user":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅个人技能可在线编辑 SKILL.md"})

    content = body.content
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "SKILL.md 内容不能为空"})
    if len(content.encode("utf-8")) > _SKILL_MD_MAX_BYTES:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"SKILL.md 不能超过 {_SKILL_MD_MAX_BYTES // 1024}KB"})

    object_key, _old_content, storage = _load_skill_md_for_action(int(skill_id), skill_name)
    try:
        prev_bytes = storage.read_bytes(object_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能包读取失败: {e}"})
    if prev_bytes is None:
        raise HTTPException(status_code=503, detail={"code": 503, "message": "技能包对象缺失，保存失败"})
    try:
        new_zip = _rewrite_skill_md_in_zip(prev_bytes, skill_name, content)
    except zipfile.BadZipFile:
        raise HTTPException(status_code=502, detail={"code": 502, "message": "技能包不是有效的 ZIP，无法保存 SKILL.md"})

    storage.save_bytes(object_key, new_zip)
    content_hash = hashlib.sha256(new_zip).hexdigest()
    _hash_row = _rt_skills.read_one_any("skill_hash_by_id", (int(skill_id),))
    old_hash = (_hash_row[1] if _hash_row and len(_hash_row) > 1 else "") or ""
    try:
        _rt_skills.exec_any("skill_content_hash_update", (content_hash, int(skill_id)))
        _replace_skill_files(int(skill_id), _list_zip_entries(new_zip))
    except Exception as e:
        storage.save_bytes(object_key, prev_bytes)
        try:
            _rt_skills.exec_any("skill_content_hash_update", (old_hash, int(skill_id)))
            _replace_skill_files(int(skill_id), _list_zip_entries(prev_bytes))
        except Exception:
            pass
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"SKILL.md 保存失败: {e}"})

    from src.domains.runtime.public import zip_cache_put, mem_cache_invalidate
    zip_cache_put(object_key, new_zip, content_hash, int(skill_id))
    mem_cache_invalidate(object_key)

    latest = _rt_skills.read_one_any("skill_version_latest", (int(skill_id),))
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_content_saved",
                           user_id=user_id, operator_id=user_id,
                           detail={"skill_id": int(skill_id), "content_hash": content_hash[:12]})
    return {"message": f"技能 {skill_name} 的 SKILL.md 已保存（版本号不变）",
            "skill_id": int(skill_id), "content_hash": content_hash,
            "version": (latest[0] if latest else "") or ""}


@router.post("/by-id/{skill_id}/ai-fill", operation_id="skills_ai_fill",
             summary="Suggest skill metadata from SKILL.md via platform LLM",
             description="Issue #3976: reads the skill's SKILL.md and asks the platform LLM to suggest summary/description/five intro slots/tags. Returns suggestions only (nothing persisted). official skills are read-only.")
@audited
async def ai_fill_skill_meta(skill_id: int, body: dict = Body(default=None),
                             user: dict = Depends(require_no_session_token)):
    instruction = ""
    if isinstance(body, dict):
        instruction = str(body.get("instruction") or "").strip()[:AI_INSTRUCTION_MAX_CHARS]
    import asyncio
    row = await asyncio.to_thread(_rt_skills.read_one_any, "skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    skill_name, _scope, _owner_id, _user_id = await asyncio.to_thread(
        _require_skill_write_access, row, user)
    _object_key, content, _storage = await asyncio.to_thread(
        _load_skill_md_for_action, int(skill_id), skill_name)
    if not content.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "SKILL.md 为空，无法 AI 填写"})
    def _cat_options() -> dict:
        from src.domains.mgmt.user.db import list_category_tree
        try:
            return list_category_tree("skill") or []
        except Exception as e:
            logger.warning("ai_fill: category tree unavailable, degrade to empty: %s", e)
            return []
    cat_tree = await asyncio.to_thread(_cat_options)
    meta, _fill_meta = await asyncio.to_thread(
        generate_skill_meta, content, cat_tree, instruction=instruction)
    if not meta:
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "AI 填写失败：模型未返回有效字段"})
    return meta


def _get_sub_skill_zip(skill_id: int, skill_name: str) -> bytes | None:
    from src.domains.mgmt.user.db import get_skill_object_key
    from src.domains.runtime.public import get_skill_storage, get_skill_zip_bytes
    object_key = get_skill_object_key(skill_id)
    if not object_key:
        return None
    if get_skill_storage() is None:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "OBS 存储未启用，子技能读取不可用。请检查服务端 OBS 配置后重试。"})
    return get_skill_zip_bytes(object_key)

@router.get("/{skill_id}/sub", operation_id="skills_sub_list", summary="List sub-skills of a skill package", description="Lists a skill package's sub-skills from the references/ directory. Access matches skills_detail: official public, user=owner, repo=readable by caller (Issue #4018: sub list shares the detail-family read predicate).")
def list_sub_skills(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                    user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db, db_lock
    import re as _re

    row = _rt_skills.read_one_any("skill_name_path", (skill_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    _ensure_skill_access(skill_id, user)

    skill_name, skill_path = row[0], row[1] or ""
    from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
    _r = resolve_official_skill_path(skill_name)
    if _r:
        base_dir = os.path.dirname(_r)
    else:
        _parts = skill_path.split("/")
        if len(_parts) >= 3:
            base_dir = os.path.join(SKILLS_DIR, _parts[0], _parts[-1])
        else:
            base_dir = os.path.join(SKILLS_DIR, skill_path) if skill_path else ""
    ref_dir = os.path.join(base_dir, "references")

    if not os.path.isdir(ref_dir):
        from src.domains.runtime.public import list_zip_sub_skills
        zip_bytes = _get_sub_skill_zip(skill_id, skill_name)
        if zip_bytes is not None:
            return {"skill_name": skill_name, "sub_skills": list_zip_sub_skills(zip_bytes, skill_name)}
        return {"skill_name": skill_name, "sub_skills": []}

    subs = []
    for entry in sorted(os.listdir(ref_dir)):
        sub_dir = os.path.join(ref_dir, entry)
        if not os.path.isdir(sub_dir):
            continue
        sub_md = os.path.join(sub_dir, "SKILL.md")
        readable = os.path.isfile(sub_md)
        display_name = entry
        description = ""
        file_count = 0
        if readable:
            try:
                with open(sub_md, encoding="utf-8") as f:
                    front = f.read(500)
                m = _re.search(r'description:\s*["\']?(.*?)["\']?$', front, _re.MULTILINE)
                if m:
                    description = m.group(1)[:200]
                dm = _re.search(r'name:\s*["\']?(.*?)["\']?$', front, _re.MULTILINE)
                if dm:
                    display_name = dm.group(1)
            except Exception:
                pass
        for _, _, files in os.walk(sub_dir):
            file_count += len(files)
        subs.append({
            "name": entry,
            "display_name": display_name,
            "description": description,
            "file_count": file_count,
            "readable": readable,
        })

    return {"skill_name": skill_name, "sub_skills": subs}

@router.get("/{skill_id}/sub/{sub_name}", operation_id="skills_sub_get", summary="Read sub-skill SKILL.md", description="Reads a sub-skill's SKILL.md content. Access matches skills_detail: official public, user=owner, repo=readable by caller (Issue #4018: shares the detail-family read predicate).")
def read_sub_skill(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                   sub_name: Annotated[str, Path(description="子技能名（references/ 下的目录名）")],
                   user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db, db_lock

    row = _rt_skills.read_one_any("skill_name_path", (skill_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    _ensure_skill_access(skill_id, user)

    from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
    _r = resolve_official_skill_path(row[0])
    if _r:
        base_dir = os.path.dirname(_r)
    else:
        _sp = row[1] or ""
        _parts = _sp.split("/")
        if len(_parts) >= 3:
            base_dir = os.path.join(SKILLS_DIR, _parts[0], _parts[-1])
        else:
            base_dir = os.path.join(SKILLS_DIR, _sp) if _sp else ""
    sub_md = os.path.join(base_dir, "references", sub_name, "SKILL.md")

    if not os.path.isfile(sub_md):
        from src.domains.runtime.public import read_zip_sub_skill
        zip_bytes = _get_sub_skill_zip(skill_id, row[0])
        sub_data = read_zip_sub_skill(zip_bytes, row[0], sub_name) if zip_bytes else None
        if sub_data is None:
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"子技能 {sub_name} 未找到"})
        return {"name": sub_name, "content": sub_data["content"], "references": sub_data["references"]}

    try:
        with open(sub_md, encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    ref_dir = os.path.join(base_dir, "references", sub_name, "references")
    refs = []
    if os.path.isdir(ref_dir):
        for r in sorted(os.listdir(ref_dir)):
            rp = os.path.join(ref_dir, r)
            if os.path.isfile(rp):
                try:
                    with open(rp, encoding="utf-8") as f:
                        refs.append({"name": r, "content": f.read()[:2000]})
                except Exception:
                    refs.append({"name": r, "content": ""})

    return {"name": sub_name, "content": content, "references": refs}

@router.get("/package-sub/{pkg_id}/{sub_name}", operation_id="skills_package_sub_get", summary="Get sub-skill detail from package", description="Returns a sub-skill detail from a package (same shape as skill detail).")
def package_sub_skill(pkg_id: int, sub_name: str, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db, db_lock
    import re as _re

    with db_lock:
        c = db.cursor()
        from src.kernel.domain_read import runtime_lib as _ru_lib_8d3c93_f
        _ru_lib_8d3c93 = _ru_lib_8d3c93_f(foreign_only=True)
        if _ru_lib_8d3c93 is not None:
            row = _ru_lib_8d3c93.read_one("skill_8d3c93", (pkg_id,))
        else:
            row = _rt_skills.read_one_any("skill_name_path_scope", (pkg_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "父技能未找到"})

    from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
    _r = resolve_official_skill_path(row[0])
    if _r:
        base_dir = os.path.dirname(_r)
    else:
        _sp = row[1] or ""
        _parts = _sp.split("/")
        if len(_parts) >= 3:
            base_dir = os.path.join(SKILLS_DIR, _parts[0], _parts[-1])
        else:
            base_dir = os.path.join(SKILLS_DIR, _sp) if _sp else ""
    sub_md = os.path.join(base_dir, "references", sub_name, "SKILL.md")

    content = None
    if os.path.isfile(sub_md):
        try:
            with open(sub_md, encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e
    else:
        from src.domains.runtime.public import read_zip_sub_skill
        zip_bytes = _get_sub_skill_zip(pkg_id, row[0])
        sub_data = read_zip_sub_skill(zip_bytes, row[0], sub_name) if zip_bytes else None
        content = sub_data["content"] if sub_data else None
    if content is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"子技能 {sub_name} 未找到"})

    display_name = sub_name
    description = ""
    m = _re.search(r'^---\s*\n(.*?)\n---', content, _re.DOTALL)
    if m:
        front = m.group(1)
        dm = _re.search(r'name:\s*["\']?(.*?)["\']?\s*$', front, _re.MULTILINE)
        if dm:
            display_name = dm.group(1)
        desc_m = _re.search(r'description:\s*["\']?(.*?)["\']?\s*$', front, _re.MULTILINE)
        if desc_m:
            description = desc_m.group(1)[:200]

    return {
        "id": f"{pkg_id}/{sub_name}",
        "name": sub_name,
        "display_name": display_name,
        "description": description,
        "agent_type": "sre",
        "scope": row[2] or "official",
        "content": content,
        "type": "package-sub",
    }

def _safe_zip_name(filename: str | None) -> str:
    if not filename or not filename.strip():
        return "skill.zip"
    name = filename.strip()
    if "/" in name or "\\" in name or name in (".", ".."):
        return ""
    if not name.lower().endswith(".zip"):
        return ""
    return name

def _restore_zip_permissions(zf: zipfile.ZipFile, extract_dir: str) -> None:
    from src.kernel.config import log
    real_root = os.path.realpath(extract_dir)
    for info in zf.infolist():
        mode = info.external_attr >> 16
        if mode and not info.is_dir():
            p = os.path.join(extract_dir, info.filename)
            if os.path.realpath(p).startswith(real_root + os.sep):
                if os.path.isfile(p):
                    os.chmod(p, mode & 0o777)
            else:
                log.warning("skill zip member escapes extract dir, skip chmod: %r", info.filename)
