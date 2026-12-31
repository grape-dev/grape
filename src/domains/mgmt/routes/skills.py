"""Skills 路由：列表、上传、删除、个人技能转仓库技能"""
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

#: 技能标签上限（Issue #3202）：技能侧显式传参，kernel 默认 3 保持场景市场契约不变。
SKILL_MAX_TAGS = 5
#: 系统标签（agent 类型名）——用户自定义标签不得与之重名。
_SYSTEM_AGENT_TAGS = {"vod", "issue", "coding", "qa", "sre", "chat", "auto",
                      "VOD", "Issue", "Coding", "QA", "SRE", "Chat", "Auto"}

# skill 归运行域：列表/统计/单行读取走该域原语或具名查询
from src.domains.runtime import public as _rt_skills
from src.kernel.config import env_int  # CS3-08：整型 env 统一受控解析（与接管侧共用）
from src.api.auth_caps import bound_repo_key, is_repo_session, session_can_write_repo
# 会话作用域拒绝码的规范来源（git-repo 透传层同一枚码），本文件只用别名，别再写裸字面量
from src.api.session_repo_scope import ERROR_CODE as SESSION_REPO_SCOPE_ERROR
# 会话 token 动了非仓库技能（个人/官方）时的拒绝码；upload 与 update 共用
SESSION_SCOPE_NOT_REPO_ERROR = "REPO_SCOPE_NOT_SESSION_WRITABLE"

router = APIRouter(prefix="/api/skills", tags=["skills"])

from src.kernel.ttl_cache import TTLCache, env_ttl_seconds

SKILL_FEATURED_CACHE = TTLCache(
    "skills-featured",
    ttl_provider=lambda: env_ttl_seconds("SKILL_FEATURED_CACHE_TTL"),
)
SKILL_AGENT_STATS_CACHE = TTLCache(
    "skill-agent-stats",
    ttl_provider=lambda: env_ttl_seconds("SKILL_AGENT_STATS_CACHE_TTL"),
)
AI_FILL_CACHE = TTLCache(
    "skill-ai-fill",
    ttl_provider=lambda: env_ttl_seconds("SKILL_AI_FILL_CACHE_TTL"),
)


def invalidate_skill_read_caches() -> None:
    SKILL_FEATURED_CACHE.invalidate()
    SKILL_AGENT_STATS_CACHE.invalidate()


# 解压后总大小上限（zip 炸弹防护，见 obs-skill-storage-design.md §7）
MAX_EXTRACT_BYTES = env_int("SKILL_MAX_EXTRACT_BYTES", 100 * 1024 * 1024,
                            why="zip 解压后总字节上限（zip 炸弹防护，见 obs-skill-storage-design.md §7）")
# CS3-08 整改（PR #2871）：与接管侧 SKILL_ZIP_MAX_BYTES 共用同一解析（config.env_int），
# env 填错只告警回退默认，不在 import 期抛错。

#: 合规 repo 参数：owner/repo，可带已注册 provider 前缀（Issue #1790/#1786 移植）
_REPO_PARAM_RE = re.compile(r"^(?:([a-z][a-z0-9_-]{0,20}):)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
#: 400 文案与既有回归契约 tests/test_issue_1790_1786_port.py 精确对齐（完整句）。
_REPO_PARAM_FORMAT_MESSAGE = "repo 参数格式应为 owner/repo"
def _storage_502_detail(exc, *, label: str, log_action: str, log_context: str) -> dict:
    """Issue #4413 S5：存储失败兜底统一出口——ERROR 日志 + 脱敏可诊断 502 detail。

    - 日志：`<log_action> storage failed: <log_context> err=<脱敏异常串>`，带 exc_info；
    - detail：白名单 `obs_error{op,status,kind,errorCode,requestId,message}`（仅 StorageError），
      message 只回状态/错误码/请求号，**不回显对象键与凭据**；
    - 非 StorageError（普通异常）→ 通用脱敏文案，不伪造 obs_error。
    """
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
    """覆盖前留存旧对象字节，按读三态分流（Issue #4413 review Required）。

    - `ok` → 旧字节；`missing` → None（**唯一**允许「无旧值」的档）；
    - `denied/upstream/error` → 覆盖前直接 502（带 `obs_error`），绝不把故障折叠成
      None，否则随后 upsert 冲突时会跳过回滚却在 409 里谎称「已回滚」，造成
      OBS 已是新字节、DB hash 停留旧值的不一致窗口。
    """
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
    # 旧后端无 read_object：保持 read_bytes 兼容语义（无法区分故障与缺包）
    return storage.read_bytes(object_key)


def _resolve_repo_key(repo: str, strict: bool = False) -> str:
    """查 DB 确定实际 repo_key 前缀（gitcode: 或 github:）。

    strict=True（#444 根治，仅写路径 upload/convert 使用）：裸 repo 同时命中
    gitcode: 与 github: 两行时显式报错（歧义从"静默 LIMIT 1 不确定归属"变为
    "可处置的明确指引"），防止覆盖上传写错 provider 行。读路径（list/search/
    download）保持原 LIMIT 1 行为不变——读错列表无数据损害，收窄修复范围。
    """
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
            # S100/D75：歧义守卫 >= 2（候选集已卡派生多平台，写死 ==2 会漏
            # ≥3 平台同名仓）；文案动态列出命中平台，不再硬编码双平台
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
    """分类路径 {l1, l2}（Issue #2761）。"""
    from src.domains.mgmt.user.db import list_category_dict, category_path_from_map
    cat_map = {c["id"]: c for c in list_category_dict("")}
    return category_path_from_map(cat_map, int(cat_l1_id or 0), int(cat_l2_id or 0))


def _normalize_skill_category(cat_l1_id: int, cat_l2_id: int) -> tuple[int, int]:
    """校验并归一化技能分类（Issue #2761）。

    统一口径见 `_category.normalize_category_pair`（与场景写路径共用）：
    - 一级/二级 ID 必须存在且层级正确（一级 level=1、二级 level=2）；
    - 二级必须属于所给一级（只给二级时由 parent_id 反推一级）。
    """
    from src.domains.mgmt.routes._category import normalize_category_pair
    return normalize_category_pair(cat_l1_id, cat_l2_id)


def _skill_tag_suggestions(name: str = "", description: str = "") -> list[str]:
    """规则型标签候选（仅返回真实命中项，最多 3 个）。"""
    return suggest_tags(name, description, candidates=(
        "AI", "自动化", "测试", "部署", "代码评审", "文档", "安全", "监控", "数据", "协作"))


def _normalize_skill_zip(skill_dir: str, skill_name: str) -> bytes:
    """规范化重打包技能 zip：根 = {skill_name}/，逐文件保留权限位（external_attr），
    丢弃系统目录。返回 zip 字节（OBS 存储正体，见 obs-skill-storage-design.md §2.2）。"""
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
                info.external_attr = (_stat.S_IMODE(st.st_mode)) << 16  # 保留权限位
                with open(full, "rb") as fh:
                    zf.writestr(info, fh.read())
    return buf.getvalue()


# ===== Issue #3168 技能详情页：摘要 / 版本 / 文件清单 / 评论 =====
_SUMMARY_MAX = 120
_COMMENT_MAX = 1000
# 相关技能池：只取热度前 N 作为共享标签/同类型打分的候选（全库技能 ~10² 量级，
# 300 覆盖全部活跃技能且打分开销有界；detail 页只展示前 _RELATED_SKILL_COUNT 条）。
_RELATED_POOL_SIZE = 300
# 详情页「相关技能」最多展示 6 张卡片（两行 3 列网格，UI 设计值）。
_RELATED_SKILL_COUNT = 6
# 评论分页上限：防止一次拉全表（默认 20，UI「加载更多」逐页取）。
_COMMENT_PAGE_MAX = 50
# 概览 intro 槽位（#3227）：键为固定槽位名（scope/steps/products/constraints/review）
# 加 5px 余量；单项文本 400 字对齐 _clean_summary 的概述截断口径（QA B2：数值须具名）。
_INTRO_KEY_MAX = 32
_INTRO_TEXT_MAX = 400
# 自定义变量声明上限：详情页表格一屏可读范围（产品定稿）；名称对齐环境变量命名习惯
_CUSTOM_VARS_MAX = 50
_CUSTOM_VAR_NAME_MAX = 64
_CUSTOM_VAR_DESC_MAX = 200
_CUSTOM_VAR_EXAMPLE_MAX = 100
# AI 填写截断口径（Issue #3976 QA B2 登记，五源占位 + env 可配，实测定值后回填）：
# 五源登记：_AI_FILL_CONTENT_MAX_CHARS = <undecided: SKILL.md 正文字长分布 + 截断
#           导致的字段缺失率实测>，暂用 20000；
#           _AI_FILL_DESCRIPTION_MAX = <undecided: DB 列宽 / 前端展示长度约束核对>，
#           暂用 2000。
_AI_FILL_CONTENT_MAX_CHARS = int(os.environ.get("GRAPE_AI_FILL_CONTENT_MAX_CHARS", "20000"))
_AI_FILL_DESCRIPTION_MAX = int(os.environ.get("GRAPE_AI_FILL_DESCRIPTION_MAX", "2000"))
# AI 指令长度上限：前端 maxlength/计数、后端截断共用同一来源（QA B2：消除三处字面量漂移）
AI_INSTRUCTION_MAX_CHARS = int(os.environ.get("GRAPE_AI_INSTRUCTION_MAX_CHARS", "200"))
# 列宽切片上限（与 schema_ddl 的列定义逐字一致，防双后端 silent truncation 漂移）：
_VERSION_MAX = 64            # grape_t_skill_version.version VARCHAR(64)
_UPLOADER_MAX = 64           # grape_t_skill_version.uploaded_by VARCHAR(64)
_CHANGE_NOTE_MAX = 1000      # grape_t_skill_version.change_note TEXT，写入侧截断
_FILE_PATH_MAX = 512         # grape_t_skill_file.path VARCHAR(512)
_COMMENT_NAME_MAX = 128     # grape_t_skill_comment.user_name VARCHAR(128)
# 评论分页缺省 20（UI「加载更多」步长），上限见 _COMMENT_PAGE_MAX。
_COMMENT_PAGE_DEFAULT = 20
# Issue #3855：显示名称独立于 SKILL.md frontmatter name，最长 60 个 Unicode 码点
# （汉字/字母/数字/空格/emoji 各计 1，去除首尾空格后计数）。业务口径：中文企业/
# 组织名普遍超过 20 码点，用户需求放宽至 60；与前端 SkillsView.vue 的
# SKILL_DISPLAY_NAME_MAX（同为 60）双源常量必须同改，任何一侧单独调整都会让
# 前端计数器与后端校验口径分裂。
SKILL_DISPLAY_NAME_MAX = 60
# Issue #3855：复用/转换写路径 ~N 后缀去重枚举上界。
# 五源登记：DEDUP_SUFFIX_MAX = <undecided: 需要同 scope 同名变体规模测量>。
# 现为防死循环的工程护栏（无业务口径），耗尽即 409，绝不静默返回重名值。
# QA B2 同批整改：env 可配 + 占位登记，实测定值后回填五源。
DEDUP_SUFFIX_MAX = int(os.environ.get("GRAPE_DEDUP_SUFFIX_MAX", "999"))


def _normalize_skill_display_name(raw) -> str:
    """去首尾空格；None 归一为空串（必填/长度校验由 _validate 负责）。"""
    return str(raw if raw is not None else "").strip()


def _skill_display_name_conflict(scope: str, owner_id: str, name: str,
                                 exclude_id: int | None = None) -> bool:
    """同 scope 内显示名称是否重复（去首尾空格 + 大小写不敏感）。

    决策（Issue #3855 spec §7.1/§8.2）：只约束用户录入的 display_name 列；
    空名存量行回退展示的源名称不纳入重名约束，历史源名称天然重复按 §8.2
    接受（按 id 区分）。因此同 scope 可能出现「有效展示名相同」的存量行，
    这是需求明确允许的口径，而非漏检。跨 scope 允许同名；比较留在 Python
    侧 casefold，规避 MySQL/SQLite LOWER/TRIM 语义差异（含 Unicode）。
    """
    target = _normalize_skill_display_name(name).casefold()
    if not target:
        return False
    if (scope or "") == "official":
        # 官方档 owner_id 历史存在 '' 与 0 两种写法，唯一性边界只按 scope 取数。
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
    """校验显示名称：必填、≤60 Unicode 码点、同 scope 去重。

    错误语义：空值/仅空格/超长 → 400；同 scope 重名 → 409「名称已存在」。
    """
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
    """转换/复制新行的有效展示名：≤60 且同 scope 不重名。

    源自定义名称优先；缺省或超长时回退源名称并截断到上限，避免存量超长源名称
    作为 display_name 写入新行绕过 60 字约束；目标 scope 重名时追加 `~N` 后缀。
    （重名约束仍只针对 display_name 列，见 `_skill_display_name_conflict`。）
    """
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
    # ~N 去重枚举（上界见 DEDUP_SUFFIX_MAX 五源登记）：耗尽仍重名即 409，不静默返回重名值。
    for seq in range(2, DEDUP_SUFFIX_MAX + 1):
        suffix = f"~{seq}"
        head = candidate[:SKILL_DISPLAY_NAME_MAX - len(suffix)].rstrip()
        trial = f"{head}{suffix}" if head else suffix.lstrip("~")
        if not _skill_display_name_conflict(scope, owner_id, trial):
            return trial
    raise HTTPException(status_code=409, detail={"code": 409, "message": "名称已存在"})


def _is_official_skill_admin(user: dict) -> bool:
    """官方技能显示名称编辑权限：仅平台管理员（admin_accounts）可改。

    CONTRIBUTING §7「不弱化鉴权」：官方技能为部署内置物，不能任意登录用户改名。
    只信任认证依赖解析出的管理台身份：`require_admin` /
    `get_current_user_or_api_key_or_admin` 已校验 JWT role=admin 且
    admin_accounts token_version 一致后才置 `token_type='admin'`，此处直接复用
    该已解析身份，不再重复查库。**禁止**用 username 跨账户体系匹配——
    grape_accounts 与 admin_accounts 完全独立，同名普通账号不能借此取得改名权。
    """
    return (isinstance(user, dict)
            and str(user.get("token_type") or "") == "admin")


def _clean_summary(text: str, limit: int = _SUMMARY_MAX) -> str:
    """摘要清洗：禁「→」「->」链式符号，压空白后截断（D3）。"""
    import re as _re
    t = (text or "").replace("\r", " ").replace("\n", " ")
    t = _re.split(r"→|->", t, maxsplit=1)[0]
    t = _re.sub(r"\s+", " ", t).strip(" -—·")
    return t[:limit]


def _parse_version_tuple(version: str) -> tuple:
    """宽松版本比较：取数字段，缺省补 0（1.2 == 1.2.0）。"""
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
    """返回值即本次写入版本号；显式版本号不大于历史版本时 400 拦截（D6）。"""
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
    # C3 非查询操作审计：版本行写入留痕（上传/更新/重传共用，detail 不落包内容）
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_version_created",
                           user_id=str(user.get("id") or ""),
                           operator_id=str(user.get("id") or ""),
                           detail={"skill_id": int(skill_id),
                                   "version": (version or "1.0.0")[:_VERSION_MAX]})


def _validate_manual_summary(summary: str) -> str:
    """手工摘要校验：禁「→」「->」链式符号（D3），返回清洗值。"""
    import re as _re
    s = (summary or "").strip()
    if s and _re.search(r"→|->", s):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "摘要请用人话短句，不要包含「→」或「->」流程链符号"})
    return _clean_summary(s)


def _require_skill_summary(summary: str) -> str:
    """Issue #3202：摘要录入必填（≤120 字由 _clean_summary 截断保证）。"""
    s = (summary or "").strip()
    if not s:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "摘要不能为空（必填，≤120 字）"})
    return _validate_manual_summary(s)


def _resolve_skill_summary(summary, description: str) -> str:
    """上传/更新入口的摘要解析（QA A14 契约兼容）。

    - 缺省（Form 字段未携带 → None）：从 SKILL.md 的 description 推导（清洗截断），
      存量 CLI / API 客户端（`grape skills upload` 不带 summary）不受影响；
    - 显式空值 / 纯空白：按 #3202 必填规则 400；
    - 显式值：走 #3202 校验（禁流程链符号 + 截断）。
    """
    if summary is None:
        return _clean_summary(description)
    return _require_skill_summary(summary)


def _system_tag_names() -> set[str]:
    """系统标签集合：agent 类型名 + 分类名（大小写不敏感）。"""
    names = {n.lower() for n in _SYSTEM_AGENT_TAGS}
    try:
        from src.domains.mgmt.user.db import list_skill_categories
        for cat in list_skill_categories() or []:
            name = str(cat.get("name") or "").strip()
            if name:
                names.add(name.lower())
    except Exception:  # noqa: BLE001 - 分类读取失败不影响系统标签硬约束
        pass
    return names


def _validate_skill_tags(raw) -> list[dict[str, str]]:
    """技能标签写侧校验（Issue #3202）：≤5 个 / 每个 ≤12 字符 / 去重 / 禁系统标签重名。"""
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
    """解析 zip 文件清单（去公共顶层目录，路径相对技能根）。

    QA CS1-14：清单解析只有一份实现（`skill_pkg.list_zip_entries`），本函数仅做兼容转发。
    """
    from src.domains.mgmt.skill_pkg import list_zip_entries
    return list_zip_entries(zip_bytes)


def _replace_skill_files(skill_id: int, entries: list[tuple[str, int]]) -> None:
    from src.kernel.id_gen import uuid7_str
    _rt_skills.exec_any("skill_file_delete_by_skill", (int(skill_id),))
    for path, size in entries:
        _rt_skills.exec_any(
            "skill_file_insert", (uuid7_str(), int(skill_id), path[:_FILE_PATH_MAX], int(size)))


def _official_skill_file_entries(skill_id: int) -> list[tuple[str, int]]:
    """从部署内置目录解析官方技能文件清单（只读，不落库）。"""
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
    """详情读路径的文件清单解析：只读，缺失时从内置目录现算，不写库。

    官方技能为部署内置目录，无 zip 可解析；GET 语义只读，清单缺失时直接从本地
    内置目录算出返回，不在请求内写库。
    """
    rows = _rt_skills.read_all_any("skill_files_by_skill", (int(skill_id),))
    if rows:
        return [(r[0], int(r[1] or 0)) for r in rows]
    if scope != "official":
        return []
    return _official_skill_file_entries(skill_id)


def _ensure_official_skill_version(skill_id: int, content: str, created_at: str) -> str:
    """官方技能无版本行时补 1.0.0（存量迁移口径，不伪造中间版本）。"""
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
    """从 SKILL.md 文本解析 front matter 的 key/value（详情页版本兜底）。"""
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
    """Issue #3924：repo 级技能读 403 响应体——补充可执行指引（所需角色/凭据类型/替代通道）。

    契约说明：`required` / `hint` 为 #3924 引入的新增键（本文件既有错误体约定
    只有 {code, message}）；旧客户端按未知键忽略即可，不破坏 {code, message} 主契约。
    """
    return {
        "code": 403,
        "message": ("无权访问该技能：该技能为仓库级技能，读取需满足以下条件之一——"
                    "(1) 技能上传者本人；(2) 对技能所属仓库具备管理/成员身份的凭据"
                    "（Web 登录 JWT 或 grape_ API Key）；(3) 会话 token（tk_）绑定的仓库与技能归属仓库一致。"
                    "可在 grape skills detail/files 请求中显式携带 --repo <owner/repo> 仓库上下文重试。"),
        "required": "仓库管理/成员身份（JWT / grape_ API Key），或上传者本人，或同仓库绑定的 tk_ 会话 token",
        "hint": "如需公开分发，可将技能上传为官方技能或联系仓库管理员授权",
    }


#: tk_ 会话 token 的匿名 uid 哨兵：devops 事件任务无用户概念，签发时 user_id=0
#: （见 runtime/engine/service.py issue_and_inject_session_token「user_id=0，仓库身份」）。
#: created_by 归属判定须排除该哨兵，否则匿名 tk_ 会撞上 created_by="0" 的行造成假归属。
_SESSION_TOKEN_ANON_UID = "0"


class _SkillReadContext(NamedTuple):
    """Issue #4018：读授权判定的请求级预取上下文（一次/请求，杜绝逐行 N+1）。

    - uid：调用方用户 id（tk_ 匿名会话为哨兵 `_SESSION_TOKEN_ANON_UID`）；
    - repo_keys：调用方 user_repos 成员仓库集合（get_user_repos 单次查询）；
    - session_repo：tk_ 会话 token 绑定的仓库 repo_key；
    - is_session_token：调用方凭据是否为 tk_ 会话 token。
    """

    uid: str
    repo_keys: frozenset
    session_repo: str
    is_session_token: bool


def _skill_read_context(user: dict) -> _SkillReadContext:
    """预取读授权上下文（Issue #4018）：get_user_repos/凭据类型每请求只解析一次。

    list 默认全量返回（page_size=0），逐行调用 get_user_repos 会随行数线性放大；
    批量标注场景由本函数取一次上下文后传入谓词。
    """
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
    """Issue #3924：repo 级技能读授权判定（与 upload/list 口径对齐）。

    放行白名单（满足其一）：
    1. 上传者本人：skill.created_by == 调用方用户 id（匿名 uid 哨兵除外）；
    2. 仓库管理/成员身份：get_user_repos 含技能归属 repo_key（JWT / API Key 路径）；
    3. 会话 token（tk_）：绑定仓库与技能归属仓库一致（与 upload 写入口径对齐）。
    显式 repo 参数参与判定：会话 token 路径下传入时须解析到技能归属仓库（防跨仓探测）；
    缺省不改变既有判定（向后兼容）。repo 参数在 JWT / API Key 路径被忽略——用户级
    凭据的授权锚点是 user_repos 成员关系（档 2），与请求声明的仓库上下文无关。

    `created_by` / `ctx`（Issue #4018）：批量标注时由调用方预取后传入，
    避免逐行回查 `skill_created_by` 与 `get_user_repos`（list 全量场景 N+1）。
    """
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
    """Issue #4018：读授权单一谓词（list 标注与 by-id 族共用，消除谓词分裂）。

    返回 (readable, access)：
    - official → (True, "official")：公开可读；
    - user     → 本人 (True, "owner") / 其他 (False, "none")；
    - repo     → `_skill_repo_readable` 白名单命中 (True, "repo")，否则 (False, "none")；
    - 其他/未知/空 scope → (False, "none")（历史脏行不得放行）。
    `_ensure_skill_scope_visible` 直接消费本谓词结果抛 403——detail 族与 list 的
    可读性因此同源：list 项 readable=True 的 id 在 by-id 族全 2xx、False 全 403。
    注意：本谓词只做「读授权」判定；list 的可见性过滤（哪些技能出现在列表中）
    仍由 `_skill_scope_conditions` 负责——可见但不可读时由 readable=False 显式标注。
    """
    # Issue #3855（QA round-10 F2 恢复）：管理台 JWT（token_type='admin'）读能力
    # 仅限官方技能——admin_accounts.id 与 grape_accounts.id 两套独立序列，放行到
    # user/repo 分支会按撞号 id 读到他人私有技能（confused deputy）。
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
    """Issue #3924/#4018：按 scope 统一归属校验（detail 与 files/versions/related/comments/sub 共用）。

    判定唯一来源 = `_skill_read_access`（Issue #4018 收口：原先此处另写一份
    scope 映射，且对未知 scope 默认放行，导致「list readable=false / detail 200」
    的分裂面）。不可读一律 403：
    - repo 档带可执行指引（#3924）；
    - 其余档（user 非本人 / 未知或空 scope 脏行）回通用 403 文案。
    """
    readable, _access = _skill_read_access(scope, owner_id, int(skill_id), user, repo)
    if readable:
        return
    if scope == "repo":
        raise HTTPException(status_code=403, detail=_skill_repo_read_forbidden_detail())
    raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该技能"})


def _ensure_skill_access(skill_id: int, user: dict, repo: str = "") -> tuple:
    """校验技能存在与可见性，返回 skill_meta_row（同名/归属口径与 by-id 一致）。

    sub list / sub get 不接收 repo 参数（Issue #4018 边界说明）：detail 的 `--repo`
    只在 tk_ 路径追加「解析后须等于归属仓库」收窄，不传等价于不做该附加收窄，
    因此 sub 端点不会比 detail 更宽（tk_ 绑定仓库≠归属仓库时两处同样 403）。
    """
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    scope, owner_id = row[1] or "", row[2] or ""
    _ensure_skill_scope_visible(scope, owner_id, int(skill_id), user, repo)
    return row


def _related_skills(skill_id: int, scope: str, agent_type: str, tags: list[str],
                    user: dict) -> list[dict]:
    """相关技能：同标签优先，无交集降级同 agent_type（D5）。"""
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
    # tags 入参可能是字符串列表（详情 payload）或 dict 列表（parse_tags 产物），
    # 统一取「标签名」做集合交集（dict 不可 hash，混用必抛 TypeError）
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
    """by-id 返回补齐 D2/D3/D5/D6/D9/D11 字段（单一出口，两个存储分支共用）。"""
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
    # Issue #5463：详情同口径附带来源插件标注（与列表共用一次批量映射）。
    payload["source_plugin"] = _plugin_source_map().get(payload.get("name") or "", "")
    # Issue #3855：前端编辑入口与后端鉴权同源——官方技能仅管理员可改名。
    payload["can_edit_display_name"] = (
        scope != "official") or _is_official_skill_admin(user)
    # 概览 Tab 技能介绍人工改写（issue：概览可编辑）——JSON 解析失败按空处理
    try:
        _ov = _rt_skills.read_one_any("skill_intro_override_by_id", (sid,))
        payload["intro_override"] = json.loads((_ov[0] if _ov else "") or "{}") or {}
    except Exception:
        payload["intro_override"] = {}
    # 自定义变量说明（技能作者声明；场景配置项识别优先读这一份）
    try:
        _cv = _rt_skills.read_one_any("skill_custom_vars_by_id", (sid,))
        payload["custom_vars"] = json.loads((_cv[0] if _cv else "") or "[]") or []
    except Exception as exc:  # noqa: BLE001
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


# Issue #1790（#1790/#1786 移植）：repo 参数三态区分（未传 / 合规 owner/repo / 不合规）。
# 2026-11-20 修复：合并冲突时定义被吃掉、只留下调用 → list_skills NameError 500。
REPO_PARAM_FORMAT_MESSAGE = "repo 参数格式应为 owner/repo"
REPO_PARAM_PROVIDER_PREFIXES = ("gitcode", "github")


def _plugin_source_map() -> dict[str, str]:
    """Issue #5463：技能 → 来源插件标注映射（skill_name → 插件 display_name）。

    一次批量 JOIN（`registry.plugin_skill_source_map()`），列表/详情共用；
    标注是增量字段，映射查询故障时降级为空标注（log 留痕），不影响主体数据。
    """
    try:
        from src.domains.mgmt.plugins.registry import plugin_skill_source_map
        return plugin_skill_source_map() or {}
    except Exception:
        from src.kernel.config import log
        log.exception("skills: plugin_skill_source_map failed (来源标注降级为空)")
        return {}


def _validate_repo_param(repo: str) -> None:
    """Issue #1790：repo 参数三态区分（未传 / 合规 owner/repo / 不合规）。

    裸仓库名等不合规格式此前被当作「无仓库过滤」静默回退官方列表，
    调用方无法区分「该仓库无仓库级技能」与「参数格式错误」，改显式 400。
    合法格式 = owner/repo（仅可带 gitcode:/github: 白名单前缀）；其余前缀
    （foo:owner/repo）、空前缀（:owner/repo）或残留冒号（a:b:c/d）均 400。
    owner/repo 拆分复用 src.kernel.repo_key.split_owner_repo（QA 复审：消除手写重复）。
    """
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
    """返回技能列表：official 所有用户可见；user 本人可见；repo 指定仓库可见。
    scope 参数：official/repo/user 按维度过滤；all = 不限 scope（官方+个人+所有仓库）；不传 = 返回全部（兼容旧逻辑）。
    agent_type 参数：按 agent_type 过滤（vod/issue/coding/qa/sre/chat）。
    category_id 参数：按分类 ID 过滤（Issue #179）。
    q 参数：搜索词，按 skill_name / display_name / description 模糊匹配。
    sort 参数：latest（默认顺序）/ hot（按 like_count 降序）。
    page/page_size：分页参数，page_size=0 时不分页（返回全部，兼容旧逻辑）。
    扩展返回字段：is_featured, like_count, liked_by_me, scene_count, repo_count, scenes, category_id, category_name
    """
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.user.db import (batch_skill_liked, get_skill_usage_stats,
                             batch_skill_scenes, list_skill_categories,
                             list_category_dict, category_path_from_map)

    # Issue #1790（#1790/#1786 移植）：区分「未传 repo / 合规 owner/repo / 不合规」三态，
    # 不合规（裸仓库名/非法前缀/残留冒号）直接 400，不再静默回退官方列表。
    _validate_repo_param(repo)
    # repo 参数可能是 fullName（xiaowu2119/hello-skill），转成 repo_key（gitcode:xiaowu2119/hello-skill）
    repo_key = _resolve_repo_key(repo) if repo else ""

    # 可见范围/搜索/排序/分页都交给 owner 域（skill 归运行域）
    _org_id = user.get("org_id", "")
    if scope == "repo" and not repo:
        return {"skills": [], "total": 0, "page": page, "page_size": page_size}

    use_paging = bool(page_size and page_size > 0)

    skills = []
    skill_ids: list[int] = []
    #: 读授权判定输入 (skill_id, scope, owner_id)——owner_id 仅内部判定用，不对外输出
    #: （Issue #4018 QA Standards #2：非契约字段，避免文档漂移）。
    access_inputs: list[tuple[int, str, str]] = []
    # 批量查分类名称（避免 N+1）— 在 db_lock 外查，避免 SQLite cursor 复用冲突。
    # QA（#3648）：schema 缺列/缺表时分类名与分类树降级为空可接受，但禁止
    # 裸 except 静默吞掉（Issue 事故形态之一就是「列表为空且无报错」），
    # 必须 log.exception 留痕（堆栈进日志，可定位到具体缺失列/表）。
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
        # Issue #3648：schema 故障（如 skill 缺 cat_l1_id）不得伪装成 200 空列表。
        # 记录完整堆栈并显式 5xx；前端/运维能据此定位，而不是被误导成「没有技能」。
        from src.kernel.config import log
        log.exception("list_skills: skill_search failed (schema/query error): %s",
                      _search_exc)
        raise HTTPException(status_code=503, detail={
            "code": 503,
            "message": "技能列表查询失败（数据库 schema 或查询异常），请查看服务端日志",
        }) from _search_exc

    # Issue #4018：读授权谓词统一——list 项显式标注 access/readable，与 by-id 族
    # （detail/versions/files/related，_ensure_skill_scope_visible → _skill_read_access）
    # 同一判定。消除「list 200 / detail 族 403」谓词分裂：调用方读 list 即可判定
    # 可读性，无需试探 detail。可见性过滤（哪些行出现）不变，只追加标注。
    # 判定所需的 uid/repo_keys 与 repo 行 created_by 均按请求预取一次
    # （QA Standards #1：list 默认 page_size=0 全量，逐行回查会随行数线性放大）。
    read_ctx = _skill_read_context(user)
    repo_skill_ids = [sid for sid, sc, _ow in access_inputs if sc == "repo"]
    created_by_map = _rt_skills.skill_created_by_map(repo_skill_ids) if repo_skill_ids else {}
    for s, (sid, sc, ow) in zip(skills, access_inputs):
        readable, access = _skill_read_access(
            sc, ow, sid, user, ctx=read_ctx,
            created_by=created_by_map.get(sid) if sc == "repo" else None)
        s["readable"] = readable
        s["access"] = access

    # Issue #6837：同名跨档显式标记。列表对同名（skill_name）出现在不同 (scope, owner_id)
    # 的多档给出 name_collisions，作为列表 API 的增量输出字段（当前仅 API 输出，
    # 前端消费未纳入本次范围），不再只在选择时可见。
    # 输出只回 `{skill_id, scope}`：owner_id 仅供读授权内部判定（见 access_inputs 口径），
    # 不进响应体（Issue #4018）。
    _collision_groups: dict[str, list] = {}
    for s, (sid, sc, _ow) in zip(skills, access_inputs):
        _collision_groups.setdefault(s["name"], []).append(
            {"skill_id": int(sid), "scope": sc})
    for s in skills:
        _group = _collision_groups.get(s["name"]) or []
        if len(_group) > 1:
            s["name_collisions"] = [
                g for g in _group if int(g["skill_id"]) != int(s["id"])]

    # 批量查 liked_by_me
    liked_map = batch_skill_liked(str(user.get("id") or ""), skill_ids) if skill_ids else {}
    # 批量查使用统计（按本页 skill_ids 过滤）
    usage_stats = get_skill_usage_stats(skill_ids) if skill_ids else {}
    # 批量查所属场景
    scenes_map = batch_skill_scenes(skill_ids) if skill_ids else {}

    # 补充扩展字段
    for s in skills:
        s["liked_by_me"] = liked_map.get(s["id"], False)
        stats = usage_stats.get(s["id"], {})
        s["scene_count"] = stats.get("scene_count", 0)
        s["repo_count"] = stats.get("repo_count", 0)
        s["scenes"] = scenes_map.get(s["id"], [])

    # Issue #5463：技能市场「来自插件 X」来源标注——整页一次批量映射（无 N+1）。
    source_map = _plugin_source_map()
    for s in skills:
        s["source_plugin"] = source_map.get(s["name"], "")

    if use_paging:
        return {"skills": skills, "total": total, "page": page, "page_size": page_size}
    return {"skills": skills}
@router.post("/{skill_id}/like", operation_id="skills_like_toggle", summary="Toggle skill like", description="Toggles a skill like.")
@audited
def toggle_skill_like(skill_id: int, user: dict = Depends(require_no_session_token)):
    """点赞 toggle：已赞→取消，未赞→点赞"""
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import toggle_skill_like as _toggle

    # 校验技能存在
    if not _rt_skills.skill_exists_active(skill_id):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})

    liked, like_count = _toggle(str(user.get("id") or ""), skill_id)
    invalidate_skill_read_caches()
    return {"liked": liked, "like_count": like_count}

def _load_featured_skill_items(limit: int) -> list[dict]:
    from src.domains.mgmt.user.db import (get_featured_skills, get_skill_usage_stats,
                                          batch_skill_scenes, list_skill_categories)

    skills = get_featured_skills(limit=limit)
    if not skills:
        return []
    skill_ids = [s["id"] for s in skills]
    # 补充使用统计和所属场景（按 skill_id 关联）
    usage_stats = get_skill_usage_stats(skill_ids) if skill_ids else {}
    scenes_map = batch_skill_scenes(skill_ids) if skill_ids else {}
    # 批量查分类名称
    cat_map = {}
    try:
        for cat in list_skill_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        pass
    for s in skills:
        s["name"] = s["skill_name"]  # 前端用 name 字段
        s["scope"] = "official"
        s["liked_by_me"] = False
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
    # 精选技能按 admin 管理台设置的顺序排列
    try:
        from src.kernel.featured_order import get_featured_order
        _order = get_featured_order("skill")
        if _order:
            _order_map = {sid: i for i, sid in enumerate(_order)}
            skills.sort(key=lambda x: _order_map.get(x["id"], 9999))
    except Exception:
        pass
    return skills


@router.get("/featured", operation_id="skills_featured", summary="List featured skills", description="Featured skills: is_featured=1 official skills ordered by like_count desc (default limit 5).")
def list_featured_skills(user: dict = Depends(get_current_user_or_api_key), limit: int = 0):
    """精选技能：is_featured=1 的 official 技能，按 like_count 降序。limit=0 时默认 5"""
    from src.domains.mgmt.user.db import batch_skill_liked

    limit_n = limit if limit > 0 else 5
    skills = SKILL_FEATURED_CACHE.get_or_compute(
        limit_n, lambda: _load_featured_skill_items(limit_n))
    if not skills:
        return {"skills": []}
    # 补充 liked_by_me
    liked_map = batch_skill_liked(str(user.get("id") or ""), [s["id"] for s in skills])
    items = [{**s, "liked_by_me": liked_map.get(s["id"], False)} for s in skills]
    return {"skills": items}

@router.get("/agent-stats", operation_id="skills_agent_stats", summary="Skill stats (total + by agent_type)", description="Skill total + per agent_type counts; scope/repo filters match list_skills. User-only (web UI stats).")
def get_agent_stats(user: dict = Depends(get_current_user_or_api_key), scope: str = "", repo: str = ""):
    """返回技能总数 + 每个 agent_type 的技能数量。

    scope/repo 参数与 list_skills 一致，用于按维度统计。
    分类列表由 /api/skills/categories 独立获取，不在本接口返回。

    user_only：仅 Web UI / 用户级调用方消费（skills.js 页面统计），Agent 执行期无此场景；
    且 tk_ 会话 token 的 user_id 在仓库身份下为 0，scope=user 过滤 owner_id=0 亦无可达数据——故禁 session。
    """
    from src.kernel.session_manager import db, db_lock

    repo_key = _resolve_repo_key(repo) if repo else ""
    if scope == "repo" and not repo:
        return {"total": 0, "agents": []}

    key = (scope, str(user.get("id") or ""), repo_key)
    agents = SKILL_AGENT_STATS_CACHE.get(key)
    if agents is None:
        # 可见范围条件与列表接口同一套（owner 域）
        try:
            agents = [{"agent_type": r[0] or "", "count": r[1]} for r in
                      _rt_skills.skill_agent_counts(scope=scope, user_id=user.get("id"),
                                                     repo_key=repo_key)]
        except Exception as exc:
            logger.warning(
                "skills: agent_stats query failed (scope=%s user=%s repo=%s err=%s)",
                scope, user.get("id"), repo_key, type(exc).__name__)
            agents = []
        else:
            SKILL_AGENT_STATS_CACHE.set(key, agents)
    total = sum(r["count"] for r in agents)
    return {"total": total, "agents": agents}

@router.get("/stats", operation_id="skills_stats", summary="Skill usage stats (scene/repo aggregation)", description="Skill usage stats aggregated from scene_skill_ref: {skill_name: {scene_count, repo_count}}.")
def get_skill_stats(user: dict = Depends(get_current_user_or_api_key)):
    """技能使用统计（通过 scene_skill_ref 关联表 SQL 聚合）。

    返回 {skill_name: {scene_count: N, repo_count: N}}。
    """
    from src.domains.mgmt.user.db import get_skill_usage_stats
    return {"stats": get_skill_usage_stats()}

@router.get("/categories", operation_id="skills_categories", summary="List skill categories",
            description="Lists skill categories (Issue #179 skill-sync-category).")
def list_categories(user: dict = Depends(get_current_user_or_api_key)):
    """返回技能分类列表（Issue #179）；附统一分类树（Issue #2761）。"""
    from src.domains.mgmt.user.db import list_skill_categories, list_category_tree
    from src.kernel.llm import AI_FILL_TIMEOUT_SECONDS
    return {
        "categories": list_skill_categories(),
        "tree": list_category_tree("skill"),
        # AI 填写契约：前端 maxlength / 计数 / 请求超时都读这里，不再各自写字面量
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
    """技能查找：根据任务描述推荐相关技能。

    先按 skill_name 精确匹配，匹配到则按名称过滤；
    匹配不到则按 description + display_name + agent_type 做关键词匹配。
    不调 LLM（第一期简单实现）——分词后匹配技能描述。
    取数覆盖 official / repo / user 三档（Issue #6989），结果按调用方读授权过滤
    （repo 档 `_skill_repo_readable`、user 档只认本人），不可读的技能不出现。
    返回 [{skill_id, name, display_name, description, category_id, category_name, match_reason}]
    """
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import list_skill_categories

    q = (q or "").strip()
    if not q:
        return {"skills": []}

    # 读授权判定输入（uid / 可读仓库集合 / tk_ 绑定仓库）每请求预取一次
    # （Issue #6989）：repo 档沿用 `_skill_repo_readable`，user 档只认本人。
    # 不可读的行不出现在检索结果里——检索不该暴露其他仓库的技能名与描述。
    _read_ctx = _skill_read_context(user)

    def _row(r):
        # 列序契约与 skill_scope_exact/skill_scope_all 的 SELECT 对齐(单一解析点, 防列序漂移)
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

    # 批量查分类名称（在 db_lock 外查，避免 SQLite cursor 复用）
    cat_map = {}
    try:
        for cat in list_skill_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        pass

    # 1. 先按 skill_name 精确匹配（official / repo / user 三档，official 行优先）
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

    # 2. 关键词匹配：分词后匹配 description + display_name + agent_type
    # 简单分词：按空格/中文常见分隔符拆分，过滤太短的词
    import re as _re
    keywords = [w for w in _re.split(r'[\s,，、/;；]+', q) if len(w) >= 2]
    if not keywords:
        # 整个 q 作为单个关键词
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
        # 计算命中关键词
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

    # 按命中数降序
    results.sort(key=lambda x: x["_hit_count"], reverse=True)
    for r in results:
        del r["_hit_count"]

    return {"skills": results}

@router.get("/template")
def download_skill_template():
    """下载技能模板 ZIP（skills/_template 目录打包）。免鉴权（token 通过 query 传递）。"""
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
    # ===== OBS 分支（N8）：打包 → 传 OBS → 返回临时签名 URL（前端点击下载时动态获取）=====
    from src.domains.runtime.public import get_storage
    storage = get_storage()
    if storage is not None:
        key = "skills/template/skill-template.zip"
        storage.save_bytes(key, buf.getvalue())
        url = storage.temporary_url(key)
        return {"url": url, "expires_in": storage.default_expires}
    # ===== local 分支（原逻辑不变）=====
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
    """下载技能包 zip（点击时动态签发，见 obs-skill-storage-design.md N8 下载模式）。

    按技能 id 精确查询（同名多 scope 记录无歧义）；OBS 模式返回 {url, expires_in}
    临时签名 URL（300s，不落库），浏览器直连 OBS 下载；local 模式返回 zip 文件流。
    官方技能（scope=official）为部署内置物，未转集群不提供下载。
    """
    from src.kernel.session_manager import db, db_lock
    from src.kernel.repo_key import to_repo_key, from_repo_key, bare_matches, same_repo_key
    # 2026-11-30 read-scope：download 改 dual 后，repo 作用域会话（tk_ 与 tko_）必须按绑定仓库收窄。
    # 旧行为：repo 缺省 → repo_key="" → SQL 放行**全部** repo 范围技能包（对任何登录用户成立）；
    # 对会话而言这是跨仓读取面，故缺省回落绑定 repo_key，显式传别的仓直接 403。
    # 判定用能力位（bound_repo_key），不用 auth_type 字面量；空绑定 + 显式 repo → fail-closed。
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
            if url:  # OBS：签名 URL
                try:
                    _rt_skills.exec_any("skill_download_inc", (int(skill_id),))
                except Exception:
                    pass
                return {"url": url, "expires_in": getattr(storage, "default_expires", 300)}
            # 本地模式：直接回 zip 字节流
            data = storage.read_bytes(object_key)
            if data is not None:
                try:
                    _rt_skills.exec_any("skill_download_inc", (int(skill_id),))
                except Exception:
                    pass
                return Response(content=data, media_type="application/zip",
                                headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})
    # 官方技能未转集群模式：无对象存储对象，不提供下载
    if scope == "official":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "官方技能为部署内置，未转集群模式不提供下载"})

    raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用且技能对象缺失，下载失败。请检查服务端存储配置后重试。"})

@router.get("/by-id/{skill_id}", operation_id="skills_detail", summary="Skill detail (incl. SKILL.md)", description="Skill detail including SKILL.md. Access: official public, user=owner, repo=managed by caller. Issue #4018: skills_list items carry access/readable flags computed by this same predicate — a list item readable=true reads 200 here, readable=false reads 403 with guidance.")
def get_skill_detail_by_id(skill_id: Annotated[str, Path(description="技能 id 或技能名（Issue #630）：纯数字按 id 精确查询；非数字按 skill_name 解析（本人 user 技能 > 可见 repo 技能 > official），未知名称返回 404 而非 422")],
                           user: dict = Depends(get_current_user_or_api_key_or_admin),
                           repo: Annotated[str, Query(description="可选仓库上下文，取值 owner/repo（$REPO_FULL_NAME 形式；另接受可选 gitcode:/github: 前缀）——repo 级技能读授权判定用（Issue #3924）；缺省不改变既有判定")] = ""):
    """返回技能详情（含 SKILL.md 内容）——支持技能 id 或技能名（Issue #630）。

    - 纯数字：按 id 精确查询；
    - 非数字：按 skill_name 解析（本人 user 技能 > 可见 repo 技能 > official），
      未知名称返回 404 而非 422，避免把「名称当 id 解析失败」暴露成参数错误。
    查到后按 scope 校验归属权限：official 可见；user 需本人；repo 需当前用户托管。
    """
    # Issue #630：name→sid 解析（复用 resolve_skill_id 的 user scope 逻辑）
    _raw = str(skill_id or "").strip()
    if _raw.lower() in ("", "undefined", "null"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid_skill_id"})
    if not _raw.isdigit():
        from src.domains.mgmt.user.db import resolve_skill_id
        _repo_key = _resolve_repo_key(repo) if repo else bound_repo_key(user)
        # 用户自助按名查技能保留「本人 user 技能 > 可见 repo 技能 > official」语义
        # （接口文档即此口径），故显式 allow_user=True；resolve_skill_id 默认只看
        # repo→official，避免共享配置通道被同名个人档污染。
        _sid = resolve_skill_id(_raw, repo_key=_repo_key,
                                user_id=str(user.get("id", "")), allow_user=True)
        if not _sid:
            raise HTTPException(status_code=404, detail={
                "code": 404,
                "message": "技能未找到，请补充 --repo <owner/repo> 指定仓库作用域，或改用数字 skill_id 查询"})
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

    # 查分类名称
    from src.domains.mgmt.user.db import get_skill_category
    cat = get_skill_category(category_id) if category_id else None
    category_name = cat["name"] if cat else ""
    l1_id = row[12] if len(row) > 12 else 0
    l2_id = row[13] if len(row) > 13 else 0
    raw_tags = row[14] if len(row) > 14 else ""
    category_payload = _skill_category_payload(l1_id, l2_id)
    tags = parse_tags(raw_tags, limit=SKILL_MAX_TAGS)

    # 归属校验（Issue #3924：repo 分支与 upload/list 口径对齐，403 含可执行指引；
    # user/repo 两档与 files/versions/related/comments 共用 _ensure_skill_scope_visible）
    _ensure_skill_scope_visible(scope, owner_id, int(skill_id), user, repo)

    # 扩展字段：liked_by_me + 所属场景
    from src.domains.mgmt.user.db import is_skill_liked, get_skill_scenes
    liked_by_me = is_skill_liked(str(user.get("id") or ""), skill_id)
    scenes = get_skill_scenes(row[7])  # row[7] = skill.id

    skill_dir = row[4] or row[0]
    current_id = row[7]
    # ===== 存储分支（N5）：两级缓存 + 内存解压提取 + zip_url 临时地址/local 直接读 =====
    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    object_key = ""
    if storage is not None:
        from src.domains.mgmt.user.db import get_skill_object_key
        object_key = get_skill_object_key(current_id)  # 官方技能转集群后 skill_path 也是对象键
    if object_key:
        from src.domains.runtime.public import skill_md_content
        content = skill_md_content(object_key, row[0]) or ""
        zip_url = ""
        try:
            zip_url = storage.temporary_url(object_key)  # 用户点击下载时动态签发
        except Exception:
            zip_url = ""
        # 文件清单缺失时从对象包解析（D9 存量官方技能/历史上传）；读请求内只解析
        # 并返回，不落库（Issue #6784）。
        _files_override = None
        try:
            _cnt_row = _rt_skills.read_one_any("skill_file_count", (current_id,))
            if not _cnt_row or int((_cnt_row or [0])[0] or 0) == 0:
                _raw_zip = storage.read_bytes(object_key)
                # 空/损坏 zip 返回 []，必须保持 None 让内置目录回退生效。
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
            "is_obs": True,  # OBS/集群模式（skill_path 为对象键）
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
    # ===== local 分支 =====
    # user/repo 技能：均衡负载环境下 local 存储会导致文件只存在单机，OBS 不可用时直接报 503
    if scope in ("user", "repo"):
        raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用，技能详情获取失败。请检查服务端 OBS 配置后重试。"})
    # official 技能：目录在代码仓库中，两台机器都有，保留磁盘读取
    from src.kernel.config import resolve_official_skill_path
    _r = resolve_official_skill_path(row[0])
    if _r:
        skill_path = _r
    else:
        # fallback: skill_dir 可能是 3 层路径，尝试去掉中间层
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
    """空 id（路径末段缺失）属参数错误，返回 400 而非 404「技能未找到」（Issue #4260）。"""
    raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid_skill_id"})


@router.get("/by-id/{skill_id}/versions", operation_id="skills_versions", summary="Skill version history", description="Returns the skill version history (latest first) for the detail page. Access matches skills_detail (Issue #3924/#4018 shared predicate).")
def list_skill_versions(skill_id: Annotated[int, Path(description="技能 id（数字）")],
                        user: dict = Depends(get_current_user_or_api_key)):
    """技能版本历史（D6）。"""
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
    """技能包文件清单（D9）。repo 参数可选（Issue #3924）：与 detail 授权口径一致。"""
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
    """相关技能（D5）。"""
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
    """技能用户评论（D11）：默认最新在前，每页 20 条。"""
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
    """发表技能评论（D11）：纯文本，限 1000 字。"""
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
    # C3 非查询操作审计：评论发布留痕（detail 只记标识与字数，不落评论原文）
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
    """上传技能 ZIP。scope=user 存个人技能；scope=repo 存仓库技能（需指定 repo）。agent_type 必填（技能类型）。category_id 可选（分类ID，Issue #179）。

    Issue #3855：display_name 为新增技能必填名称（表单必传）。为兼容无名称的
    历史 API 调用，缺省（None）时回退源名称；显式传入空串/仅空格/超长/同 scope
    重名均阻断保存。
    """
    # 直接调用（非 FastAPI 注入）时 Form 默认值不是 bool，避免误判为「清空分类」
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

    # #219 会话 token（tk_/tko_）上传：仅支持 scope=repo，且仓库必须是 token 绑定仓库（防越权写）。
    # 判定统一走 auth_caps.session_can_write_repo（与 skills update 同源），别在这里自拼比较。
    if is_repo_session(user):
        if scope != "repo":
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": SESSION_SCOPE_NOT_REPO_ERROR,
                "message": "会话 token 仅支持上传仓库技能（scope=repo）"})
        if not session_can_write_repo(user, repo):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": SESSION_REPO_SCOPE_ERROR,
                "message": "无权上传到该仓库技能（仓库作用域不匹配）"})

    # 校验 category_id 存在性（0=未分类，>0 时必须在 skill_category 表中存在）
    if category_id > 0:
        from src.domains.mgmt.user.db import get_skill_category
        if not get_skill_category(category_id):
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"分类 ID {category_id} 不存在"})
    if not clear_category and (int(cat_l1_id or 0) or int(cat_l2_id or 0)):
        _normalize_skill_category(cat_l1_id, cat_l2_id)
    tag_items = _validate_skill_tags(tags)
    tags_json = encode_tags(tag_items, limit=SKILL_MAX_TAGS)

    content = await file.read()
    from src.domains.runtime.storage.upload_guard import validate_upload
    validate_upload(file.filename or "", file.content_type, content, {".zip"},
                    max_size=10 * 1024 * 1024, label="Skill 文件")

    tmp_dir = tempfile.mkdtemp()
    try:
        zip_path = os.path.join(tmp_dir, file.filename or "skill.zip")
        with open(zip_path, "wb") as f:
            f.write(content)

        extract_dir = os.path.join(tmp_dir, "extracted")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                # zip 炸弹防护：解压后总大小上限（见设计文档 §7）
                total = sum((i.file_size or 0) for i in zf.infolist())
                if total > MAX_EXTRACT_BYTES:
                    raise HTTPException(status_code=400, detail={"code": 400, "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
                zf.extractall(extract_dir)
                # Python 3.12+ extractall 不再恢复 Unix 权限位 → 手动恢复
                # （否则后续规范化重打包读 st_mode 拿不到上传时的权限，见 obs-skill-storage-design.md §7）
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

        # 过滤系统杂项目录（macOS __MACOSX、.DS_Store 等），取第一个真实目录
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

        # 从 SKILL.md Front Matter 提取描述（上传后技能列表需要展示）
        fm = parse_skill_frontmatter(skill_dir)
        description = fm.get("description", "") or ""
        summary_value = _resolve_skill_summary(summary, description)
        incoming_version = (fm.get("version") or "").strip()

        import shutil
        from src.kernel.session_manager import db, db_lock
        # ===== OBS/本地存储分支（N4）：规范化重打包 → 存固定 key（原子覆盖）→ DB upsert → 缓存 =====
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
            # 直接调用（非 FastAPI 注入）时缺省值是 Form 对象而非 None，按未传处理。
            if isinstance(display_name, str):
                _target_display = _validate_skill_display_name(
                    display_name, scope=db_scope, owner_id=owner,
                    exclude_id=int(_existing[0]) if _existing else None)
            target_version = (_next_skill_version(int(_existing[0]), incoming_version)
                              if _existing else (incoming_version or "1.0.0"))
            try:
                # 固定 key（v2.4 去版本化）：putObject 同 key 原子覆盖（最后写者胜）；
                # user 不同 owner 段天然隔离，repo 同仓库同名覆盖不限角色
                object_key = skill_key("custom" if db_scope == "user" else db_scope,
                                       owner, skill_name)
                zip_bytes = _normalize_skill_zip(skill_dir, skill_name)
                # Issue #444 收尾（P-B）：save 前留存旧对象字节——upsert 失败（并发
                # 同名 409）时恢复，防止"存储已是新字节、DB hash 停留旧值"的指纹
                # 失真窗口（写序 save_bytes → upsert，最后写者胜；409 输者恢复旧字节
                # 使存储与 DB 记录回到一致）。对齐 convert 409 分支的回滚语义。
                _prev_bytes = _read_prev_bytes_for_rollback(
                    storage, object_key, label="技能上传",
                    log_action="skill upload pre-read",
                    log_context=f"skill={skill_name} storage={storage.backend_name()}")
                storage.save_bytes(object_key, zip_bytes)
                # Issue #444 (P47)：写入 content_hash，使另一进程读时校验可感知覆盖更新
                content_hash = hashlib.sha256(zip_bytes).hexdigest()
                skill_id = upsert_skill_obs(db_scope, owner, skill_name, agent_type,
                                            description, object_key, str(user["id"]),
                                            category_id, content_hash,
                                            display_name=_target_display)
                if not skill_id:
                    if _prev_bytes is not None:
                        storage.save_bytes(object_key, _prev_bytes)   # 恢复旧对象（DB 行未动）
                    raise HTTPException(status_code=409, detail={"code": 409, "message": f"技能 {skill_name} 记录写入失败（同名冲突或并发上传）"})
                if cat_l1_id or cat_l2_id or tags or clear_category:
                    try:
                        # 仅写实际提供的字段：未提供的一侧回填既有值，避免仅改标签时
                        # 以 0 覆盖既有分类（Issue #2761 QA）；clear_category 显式清空。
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
                    except Exception as _te:  # noqa: BLE001 - 分类/标签写入失败不阻断主流程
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
                except Exception as _de:  # noqa: BLE001 - 详情附加数据失败不阻断主流程
                    log.warning(f"skill upload: detail metadata write failed: {_de}")
                zip_cache_put(object_key, zip_bytes, content_hash, skill_id or 0)  # put 覆盖同名 key + hash + id 锚点供读时校验
                mem_cache_invalidate(object_key)      # 覆盖后显式失效内存提取缓存（object_key 口径，P49）
                invalidate_skill_read_caches()
                log.info(f"skill uploaded (storage={storage.backend_name()}, key={object_key})")
            except HTTPException:
                raise
            except Exception as e:
                # Issue #4413 S5：存储失败不能只回客户端——ERROR 级日志 + 脱敏可诊断 body
                raise HTTPException(status_code=502, detail=_storage_502_detail(
                    e, label="技能上传", log_action="skill upload",
                    log_context=f"skill={skill_name} storage={storage.backend_name()}"))
            return {"message": f"技能 {skill_name} 上传成功", "skill_id": int(skill_id), "id": int(skill_id)}
        # 存储后端不可用（obs-only 且 OBS 未配置）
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
    """删除技能——按主键 id 精确查询，查到后做归属校验，再删除。

    权限校验：official 不允许删除；user 需本人；repo 需当前用户托管该仓库。
    """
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

    # official 不允许删除
    if skill_scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方技能不允许删除"})

    # 归属校验
    if skill_scope == "user" and owner_id != str(user["id"]):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权删除该技能"})
    if skill_scope == "repo":
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_keys = {r["repo_key"] for r in (get_user_repos(user["id"]) if user.get("id") else [])}
        if owner_id not in user_repo_keys:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权删除该技能"})

    # 存储对象清理（OBS 或单机本地）
    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    object_key = ""
    if storage is not None:
        from src.domains.mgmt.user.db import get_skill_object_key
        try:
            object_key = get_skill_object_key(skill_id)
        except Exception:
            pass

    # 物理删除（按主键 id）
    # P3-5f：skill 在 runtime 域；lib 不可用回落本地 SQL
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

    invalidate_skill_read_caches()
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
    """按 skill_id 上传 ZIP 覆盖更新既有技能（Issue #561：卡片直接更新，免删了重传）。

    权限对齐 delete：official 不允许更新；user 需本人；repo 技能的授权分两种身份——
    人类调用方需托管该仓库，会话 token（tk_/tko_）只认令牌绑定仓库（auth_caps.
    session_can_write_repo，空绑定 fail-closed，且不查托管表：匿名会话 user_id=0）。
    写序对齐 #444：save 前留存旧对象字节，upsert 失败回滚；成功后两级缓存失效。
    ZIP 内技能目录名必须与既有 skill_name 一致（upsert 按 (name, scope, owner) 命中
    原行，保留 id/场景引用/点赞）；不一致返回 400 明确指引。
    agent_type / category_id 可选，缺省沿用原记录值。
    """
    if not isinstance(clear_category, bool):
        clear_category = False

    # 1. 查既有记录（按主键 id 精确）——只读，不持有 db_lock（Issue #3168：
    # 单库拓扑下 _rt_skills 内部会再取 db_lock，非重入锁会自锁）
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

    # 2. 权限校验（对齐 delete）：官方技能只读，个人技能只认本人
    if skill_scope == "official":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "官方技能不允许更新"})
    # 2b. 会话 token（tk_/tko_）只能动仓库技能；个人/官方技能对它没有可写面。
    # 放在 official/user 判之后，官方技能仍拿到「官方不允许更新」而不是笼统的 scope 文案。
    if is_repo_session(user) and skill_scope != "repo":
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": SESSION_SCOPE_NOT_REPO_ERROR,
            "message": "会话 token 仅支持更新仓库技能（scope=repo）"})
    if skill_scope == "user" and owner_id != str(user["id"]):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权更新该技能"})
    # 3. repo 技能：会话 token 只认「令牌绑定仓库」，人类身份仍按托管仓库。
    # 不能只把依赖换成 dual——匿名会话 user_id=0，get_user_repos 为空，托管校验会恒 403，
    # 事件任务等于打不开；故会话路径跳过托管查询。判定统一走 auth_caps.session_can_write_repo
    # （与 upload 同源，provider/大小写归一，空绑定 fail-closed）。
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

    # 4. 可选字段：缺省沿用原值；提供则校验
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

    # 5. ZIP 校验（复用 upload 链：大小/炸弹/结构/SKILL.md）
    content = await file.read()
    from src.domains.runtime.storage.upload_guard import validate_upload
    validate_upload(file.filename or "", file.content_type, content, {".zip"},
                    max_size=10 * 1024 * 1024, label="Skill 文件")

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

        # 名称一致性（核心：upsert 按 (name, scope, owner) 命中原行；名称漂移会新建行而非更新）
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

        # 6. 存储写序（对齐 #444：留存旧字节 → 覆盖 → upsert → 失败回滚 → 缓存失效）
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
                                      display_name=None)  # #3855：保留已录入名称，为空才回填源名称
            if not new_id or int(new_id) != int(skill_id):
                _rolled_back = False
                if _prev_bytes is not None:
                    storage.save_bytes(object_key, _prev_bytes)  # 回滚旧对象（DB 行未动）
                    _rolled_back = True
                # Issue #4413 review：原对象不存在时不会回滚，409 文案不得谎称「已回滚」
                _rollback_note = "已回滚，请重试" if _rolled_back else "原对象不存在，未回滚，请重试"
                raise HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": f"技能 {skill_name} 记录更新失败（并发冲突或同名记录漂移），{_rollback_note}"})
            if update_cat_tags:
                try:
                    _rt_skills.update_skill_category_tags(
                        int(new_id), target_l1, target_l2, target_tags)
                except Exception as _te:  # noqa: BLE001 - 分类/标签写入失败不阻断主流程
                    from src.kernel.config import log as _log
                    _log.warning(f"skill update: category/tags update failed: {_te}")
            try:
                _rt_skills.exec_any("skill_summary_update",
                                    (summary_value, int(new_id)))
                _record_skill_version(int(new_id), target_version,
                                      change_note or "上传更新", user)
                _replace_skill_files(int(new_id), _list_zip_entries(zip_bytes))
            except Exception as _de:  # noqa: BLE001 - 详情附加数据失败不阻断主流程
                log.warning(f"skill update: detail metadata write failed: {_de}")
            zip_cache_put(object_key, zip_bytes, content_hash, int(new_id))
            mem_cache_invalidate(object_key)
            invalidate_skill_read_caches()
            log.info(f"skill updated (storage={storage.backend_name()}, key={object_key}, skill_id={skill_id})")
        except HTTPException:
            raise
        except Exception as e:
            # Issue #4413 S5：同 upload——ERROR 日志 + 脱敏可诊断 body（不含对象键/凭据）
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
    """免传包更新技能元信息（C8）：tags/summary/description/category/agent_type。

    权限对齐 delete/update：user 需本人；repo 需当前用户托管该仓库。
    Issue #3855：official 技能仅放开 display_name（其余元信息维持 403）；
    user/repo 在既有字段白名单上追加 display_name。
    版本号不变（不写 grape_t_skill_version），仅刷新 updated_at。
    """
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
        # 官方技能改名为管理员专属操作（否则任意 JWT/API Key 可改名官方技能）；
        # 且只放开名称编辑，任何其它元信息字段仍拒绝。
        if not _is_official_skill_admin(user):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "官方技能仅管理员可修改名称"})
        _non_name = sorted(set(body) - {"display_name"})
        if _non_name:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "官方技能仅允许修改显示名称"})
    elif str(user.get("token_type") or "") == "admin":
        # Issue #3855：管理台 JWT 只允许改官方技能名称。admin_accounts.id 与
        # grape_accounts.id 独立自增，撞号时不能按 owner_id/托管仓库放行到
        # user/repo 技能（否则管理员可改他人技能元信息）。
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
    invalidate_skill_read_caches()
    # C3 非查询操作审计：元信息免传包更新留痕（detail 只记字段名，不记值）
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
    repo: str  # 目标仓库 repo_key（如 Jason7602/skill-evaluator）
    source_scope: str = "user"  # 源技能 scope：user 或 repo（默认 user 兼容旧调用）

@router.post("/convert", operation_id="skills_convert", summary="Convert skill (cross scope)", description="Copies a skill between personal(user) and repo scope; the original record and directory are kept (copy, not move).")
@audited
def convert_skill(body: ConvertSkillRequest, user: dict = Depends(require_no_session_token)):
    """将技能在个人(scope=user)与仓库(scope=repo)之间双向复制。

    原技能记录与目录保留（复制而非移动）。
    source_scope='user' → 复制到仓库技能；source_scope='repo' → 复制到个人技能。
    """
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
    repo_key = _resolve_repo_key(repo, strict=True)  # 写路径（convert）：歧义显式报错（#444 根治）
    user_id = str(user["id"])

    from src.kernel.session_manager import db, db_lock

    # 1. 查源技能记录
    if source_scope == "user":
        # 个人技能 → 仓库技能：从 user_db 查
        skill_rec = next((s for s in user_db.list_skills(user["id"]) if s["skill_name"] == skill_name), None)
        if not skill_rec:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "个人技能未找到或不属于当前用户"})
    else:
        # 仓库技能 → 个人技能：从 skill 表查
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

    # 2. 确定目标方向 + 去重检查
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

    # ===== 存储分支：copy → DB 回写（OBS copyObject / 本地 copy）=====
    from src.domains.runtime.public import get_skill_storage
    storage = get_skill_storage()
    if storage is not None:
        from src.domains.runtime.public import skill_key, zip_cache_get, zip_cache_put, mem_cache_invalidate, zip_cache_get_with_hash, get_skill_zip_bytes
        from src.domains.mgmt.user.db import get_skill_object_key, upsert_skill_obs
        src_key = get_skill_object_key(skill_rec["id"])
        if not src_key:
            src_label = "个人" if source_scope == "user" else "仓库"
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"源{src_label}技能未在 OBS（历史数据请先执行迁移），无法复制"})
        dst_key = skill_key(dst_skill_key_scope, dst_owner, skill_name)
        if not storage.copy_object(src_key, dst_key):
            raise HTTPException(status_code=502, detail={"code": 502, "message": f"OBS 复制技能失败: {src_key} -> {dst_key}"})
        # Issue #444 (P47)：convert 同款写 content_hash——copy 的 zip 字节与源一致，
        # hash 复用源缓存条目的 hash；源无 hash（存量）则对 src_zip 现算
        _src_zip = zip_cache_get_with_hash(src_key)
        src_zip, _src_hash = (_src_zip[:2] if _src_zip else (None, ""))
        if src_zip is None:
            src_zip = get_skill_zip_bytes(src_key) or b""
        content_hash = _src_hash or (hashlib.sha256(src_zip).hexdigest() if src_zip else "")
        # Issue #3855：复制/转换保留源自定义显示名称（新建行不再回退 skill_name）。
        # 显式计算有效展示名：≤60 字上限 + 目标 scope 唯一，避免存量超长源名称
        # 因传 display_name=None 回填而绕过长度限制写入新行。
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
        # 源 zip 若在磁盘缓存，复制到目标 key（懒加载兜底亦可）；写侧拿到新行 id，
        # 直接锚定（目标行是新 upsert 的行，id 即 dst 锚点）
        if src_zip:
            zip_cache_put(dst_key, src_zip, content_hash, skill_id or 0)
        mem_cache_invalidate(dst_key)  # Issue #444 (P49)：object_key 口径（原 skill_name 会失效错键）
        invalidate_skill_read_caches()
        dst_label = f"仓库 {repo}" if dst_scope == "repo" else "个人技能"
        return {"message": f"技能 {skill_name} 已复制到{dst_label}", "skill_name": skill_name, "skill_id": int(skill_id or 0), "scope": dst_scope, "repo": repo if dst_scope == "repo" else ""}

    # local 分支已移除：均衡负载环境下 local 存储会导致文件只存在单机
    raise HTTPException(status_code=503, detail={"code": 503, "message": "OBS 存储未启用，技能复制失败。请检查服务端 OBS 配置后重试。"})


# ===== Issue #3976：详情页原地改 scope / 在线保存 SKILL.md / AI 填写 =====

class ConvertScopeRequest(BaseModel):
    target_scope: str  # user 或 repo
    repo: str = ""      # target_scope=repo 时必填


class CopySkillToRepoRequest(BaseModel):
    repo: str  # 目标仓库（owner/repo）


class SkillContentRequest(BaseModel):
    content: str


#: AI 填写允许的概览槽位（与前端 metaCtx.intro 的五个键一致）
_AI_INTRO_KEYS = ("scope", "steps", "products", "constraints", "review")
#: 在线保存 SKILL.md 的正文大小上限（1MB，远小于 zip 的 10MB 上限）
# 五源登记：_SKILL_MD_MAX_BYTES = <undecided: SKILL.md 正文字长分布实测>，
# 暂用 1MB（相对 zip 10MB 上限的工程护栏），env 可配（QA Informational 2 登记形态对齐）。
_SKILL_MD_MAX_BYTES = int(os.environ.get("GRAPE_SKILL_MD_MAX_BYTES", str(1024 * 1024)))


def _user_repo_keys(user: dict) -> set[str]:
    """当前用户托管仓库的 repo_key 集合（技能归属校验共用）。"""
    try:
        from src.domains.mgmt.user.db import get_user_repos
        return {r["repo_key"] for r in (get_user_repos(user.get("id")) or [])}
    except Exception as e:  # noqa: BLE001 - 仓库读取失败按「无托管」处理（403 兜底）
        from src.kernel.config import log as _repo_log
        _repo_log.warning(
            f"读取用户 {user.get('id')} 托管仓库失败，按无托管处理: {e}")
        return set()


def _require_skill_write_access(row: tuple, user: dict) -> tuple[str, str, str, str]:
    """按 id 校验技能写权限，返回 (skill_name, scope, owner_id, user_id)。

    口径对齐 update/delete：official 只读；user 需本人；repo 需托管该仓库。
    """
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
    """读取技能包 SKILL.md 正文，返回 (object_key, content, storage)。"""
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
    """重写 zip 内 {skill_name}/SKILL.md，保留其它条目与权限位（Issue #3976）。"""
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
    """从模型输出中健壮提取 JSON 对象（容忍代码块围栏/前后说明）。"""
    import re as _re
    t = (text or "").strip()
    if t.startswith("```"):
        t = _re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", t)
        t = _re.sub(r"\s*```$", "", t)
    try:
        data = json.loads(t)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - 继续尝试括号截取
        pass
    m = _re.search(r"\{[\s\S]*\}", t)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - 模型输出不可解析
        return None


def _normalize_ai_tags(raw) -> list[dict[str, str]]:
    """AI 标签规整：≤5 个 / 每个 ≤12 字 / 去重 / 过滤系统标签（AI 输出不可信，过滤不报错）。"""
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
    """校验并规整技能自定义变量声明；非法即 400。

    规则：数组、每项对象；名称大写且匹配 ^[A-Z][A-Z0-9_]{1,63}$、不重复；
    说明 ≤200 字；示例 ≤100 字；最多 50 条。desc_en/example_en 为可选英文文案。
    """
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
    """把模型输出规整为前端可直接回填的结构；无有效内容返回空 dict。"""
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
    # 合法 JSON 但字段全空：返回空 dict，让上层按 502 处理，避免前端误报「AI 已填写」。
    if not summary and not description and not intro and not tags and not custom_vars:
        return {}
    return {
        "summary": summary,
        "description": description,
        "intro": intro,
        "tags": tags,
        "custom_vars": custom_vars,
        # 分类建议（原样透传，合法性在上层按分类树校验）
        "cat_l1_id": data.get("cat_l1_id"),
        "cat_l2_id": data.get("cat_l2_id"),
    }


def _platform_llm_chat(prompt: str, *, max_tokens: int):
    """调用平台既有 LLM（公共封装 `src/kernel/llm.py`），返回结构化调用结果。

    Issue #6079：返回值由纯文本升级为 `LLMCallResult`，携带实际使用模型与回退标记，
    供 fill meta 记录 requested vs actual。max_tokens 无默认值：数值单一来源在
    kernel 侧 AI_FILL_*（QA B2，消除双处维护）。
    """
    from src.kernel.config import log as _log
    from src.kernel.llm import LLMConfigError, LLMRequestError, chat_completion_result

    try:
        return chat_completion_result(prompt, max_tokens=max_tokens, caller="skills.ai_fill")
    except LLMConfigError as e:  # 配置缺失/不完整 → 503
        raise HTTPException(status_code=503, detail={"code": 503, "message": str(e)})
    except LLMRequestError as e:  # 网络/上游失败 → 502 由前端提示
        _log.warning(f"skill ai-fill LLM call failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"AI 填写失败: {e}"})


def build_skill_category_prompt(cat_tree) -> tuple[str, dict]:
    """把技能分类树渲染成提示词清单，并返回 {一级 id: {二级 id}} 供合法性校验。

    分类树缺失（迁移未执行/测试库）时 cat_tree 为空，返回空清单与空映射：
    模型仍可产出概述，分类建议统一落 0。
    """
    cat_lines = []
    valid_l2: dict[int, set[int]] = {}
    for l1 in cat_tree or []:
        kids = l1.get("children") or []
        valid_l2[int(l1.get("id") or 0)] = {int(k.get("id") or 0) for k in kids}
        names = "、".join(f"{k.get('id')}={k.get('name')}" for k in kids) or "无"
        cat_lines.append(f"- 领域 {l1.get('id')}={l1.get('name')}；子领域 {names}")
    return "\n".join(cat_lines), valid_l2


def build_skill_meta_prompt(content: str, cat_block: str, instruction: str = "") -> str:
    """构造 skill ai-fill 提示词（单技能端点与批量脚本的唯一来源）。

    文案规范见 grape_skill/rewrite/CONVENTIONS.md（详情页信息稿统一口径）：
    概述用「该 Skill」作主体、可核查能力与边界说话、不写营销词与流程箭头。
    提示词只依赖正文与分类清单，两个调用方传入同样的 content/cat_block/instruction
    即得到逐字一致的提示词（批量与详情页同源可断言）。
    """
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
    """按分类树校验模型建议的领域/子领域，非法值归 0（端点与批量共用口径）。"""
    try:
        l1_id = int(meta.get("cat_l1_id") or 0)
    except (TypeError, ValueError):
        l1_id = 0
    try:
        l2_id = int(meta.get("cat_l2_id") or 0)
    except (TypeError, ValueError):
        l2_id = 0
    if l2_id and l2_id not in valid_l2.get(l1_id, set()):
        # 给了子领域但父领域不匹配：按子领域反查父领域，查不到则丢弃子领域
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
    """把已读取的 SKILL.md 正文 → 平台 LLM → 规整后的概览 meta（空 dict 表示无有效字段）。

    返回值 (meta, fill_meta)；fill_meta 记录实际使用模型与提示词哈希（Issue #6079）。
    这是单技能端点与批量脚本共用的生成内核：同一 content/cat_tree/instruction 下
    两者走同一提示词、同一规整、同一分类校验。
    """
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
    """校验目标 scope 并解析目标 owner，返回 (target_owner, repo_label)。"""
    user_id = str(user.get("id") or "")
    if target != "repo":
        return user_id, ""
    repo = (body_repo or "").strip()
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "复制到仓库技能必须指定目标仓库"})
    target_owner = _resolve_repo_key(repo, strict=True)
    if target_owner not in _user_repo_keys(user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作该仓库的技能"})
    return target_owner, repo


def _assert_convert_uniqueness(skill_id: int, skill_name: str, target: str,
                               target_owner: str) -> None:
    """目标 scope 的同名/显示名唯一性校验（原地保留 id，排除自身）。"""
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
    """把技能包复制到目标 scope 的对象键，返回 (storage, src_key, dst_key)。"""
    from src.domains.runtime.public import get_skill_storage, skill_key
    from src.domains.mgmt.user.db import get_skill_object_key
    storage = get_skill_storage()
    if storage is None:
        raise HTTPException(status_code=503, detail={
            "code": 503, "message": "OBS 存储未启用，技能复制失败。请检查服务端 OBS 配置后重试。"})
    src_key = get_skill_object_key(int(skill_id))
    if not src_key:
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "技能包对象缺失（历史数据未迁移），无法原地复制"})
    dst_key = skill_key("custom" if target == "user" else "repo", target_owner, skill_name)
    if dst_key == src_key:
        raise HTTPException(status_code=409, detail={"code": 409, "message": "目标存储键与源相同，无法复制"})
    if not storage.copy_object(src_key, dst_key):
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能包复制失败: {src_key} -> {dst_key}"})
    return storage, src_key, dst_key


def _drop_source_and_warm_cache(storage, src_key: str, dst_key: str, skill_id: int) -> None:
    """删除源对象并回填目标缓存（缓存失败不影响主流程）。"""
    from src.kernel.config import log as _log
    from src.domains.runtime.public import zip_cache_put, mem_cache_invalidate
    try:
        storage.delete_object(src_key)
    except Exception as e:  # QA #2234 I1：删除失败不阻断主流程，仅告警（源对象残留可接受）
        _log.warning(f"drop source object failed (orphan acceptable): {src_key}: {e}")
    mem_cache_invalidate(src_key)
    mem_cache_invalidate(dst_key)
    try:
        new_bytes = storage.read_bytes(dst_key)
        if new_bytes:
            zip_cache_put(dst_key, new_bytes, hashlib.sha256(new_bytes).hexdigest(), int(skill_id))
    except Exception:  # noqa: BLE001, S110 - 缓存写失败不影响主流程
        pass


@router.post("/by-id/{skill_id}/convert", operation_id="skills_convert_scope",
             summary="Convert skill scope in place (user ↔ repo)",
             description="Issue #3976: moves a skill between personal(user) and repo scope in place, keeping the skill id, version history, scene references and likes. official skills are read-only.")
@audited
def convert_skill_scope(skill_id: int, body: ConvertScopeRequest,
                        user: dict = Depends(require_no_session_token)):
    """原地改 scope：校验 → 复制存储对象 → 更新归属 → 删除旧对象；失败回滚新对象。"""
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
    except Exception as e:  # noqa: BLE001 - DB 失败回滚新对象
        storage.delete_object(dst_key)
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"技能归属更新失败: {e}"})

    _drop_source_and_warm_cache(storage, src_key, dst_key, skill_id)
    invalidate_skill_read_caches()

    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_scope_converted",
                           user_id=user_id, operator_id=user_id,
                           detail={"skill_id": int(skill_id), "from": scope, "to": target})
    label = f"仓库 {repo}" if target == "repo" else "个人技能"
    return {"message": f"技能 {skill_name} 已原地转换为{label}", "skill_id": int(skill_id),
            "scope": target, "repo": repo}


# 复制到个人技能失败的原因 → 界面文案键（QA D1：后端只回语言无关的 key，
# 中文/英文文案由前端按当前语言从 skills.toast.* 渲染；未登记的原因走 unknown）。
_COPY_TO_USER_FAIL_KEYS = {
    "missing_skill": "skills.toast.copy_to_user_failed_missing_skill",
    "no_owner": "skills.toast.copy_to_user_failed_no_owner",
    "storage_disabled": "skills.toast.copy_to_user_failed_storage_disabled",
    "source_object_missing": "skills.toast.copy_to_user_failed_source_object_missing",
    "upsert_failed": "skills.toast.copy_to_user_failed_upsert_failed",
    "conflict": "skills.toast.copy_to_user_failed_conflict",
}


@router.post("/by-id/{skill_id}/copy-to-user", operation_id="skills_copy_to_user",
             summary="Copy a repo skill to the personal skill repo",
             description=("Internal UI channel: called by the web app only; no grape CLI command "
                          "is exposed in this change. ") +
                         "Copies a repo-scope skill into the caller's personal skill repo "
                         "(scope=user). The source repo skill is kept; idempotent: returns the "
                         "existing personal skill when one with the same name already exists.")
@audited
def copy_skill_to_user(skill_id: int, user: dict = Depends(require_no_session_token)):
    """仓库技能 → 个人技能（复制而非转移，源技能保留）。

    与 copy-to-repo 同一幂等口径：同名个人技能已存在时直接复用（copied=False）。
    """
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    # `_require_skill_write_access` 已对 official 抛 403（官方技能随平台下发，无需复制），
    # 这里只保留「非仓库档不可复制」的语义分支
    skill_name, scope, _owner_id, user_id = _require_skill_write_access(row, user)
    if scope != "repo":
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "仅仓库技能可复制为个人技能"})

    from src.domains.mgmt import skill_personal
    res = skill_personal.ensure_personal_skill(int(skill_id), user)
    if not res.get("skill_id"):
        reason = res.get("reason") or "copy_failed"
        # 语言无关返回：「message」给 API/CLI，前端按 message_key 走语言包（QA D1）
        _code = 502 if reason != "conflict" else 409
        raise HTTPException(status_code=_code, detail={
            "code": _code, "reason": reason,
            # message_params 为空：界面文案不再拼内部 reason token（D1 / CS1-17）
            "message_key": _COPY_TO_USER_FAIL_KEYS.get(
                reason, "skills.toast.copy_to_user_failed_unknown"),
            "message_params": {},
            "message": f"copy to the personal skill repo failed ({reason})"})
    if res.get("copied"):
        invalidate_skill_read_caches()
    from src.domains.mgmt.auth import audit as _skill_audit
    _skill_audit.log_audit("skill_copied_to_user", user_id=user_id, operator_id=user_id,
                           detail={"source_skill_id": int(skill_id),
                                   "target_skill_id": int(res["skill_id"]),
                                   "skill_name": skill_name})
    # 语言无关返回：「message」是给 API/CLI 的英文文本，界面文案由 message_key + 语言包渲染
    msg = (f"skill {skill_name} copied to the personal skill repo (repo skill kept)"
           if res.get("copied")
           else f"a personal skill named {skill_name} already exists; nothing to copy")
    return {"message": msg,
            "message_key": ("skills.toast.copy_to_user_ok" if res.get("copied")
                            else "skills.toast.copy_to_user_exists"),
            "message_params": {"name": skill_name},
            "skill_id": int(skill_id),
            "target_skill_id": int(res["skill_id"]), "copied": bool(res.get("copied")),
            "scope": "user"}


@router.post("/by-id/{skill_id}/copy-to-repo", operation_id="skills_copy_to_repo",
             summary="Copy a personal skill to a repo skill",
             description="Issue #6499: one-click repair for a repo scene referencing a user-scope skill. Copies a personal skill into the target repo as a repo-scope skill (the source personal skill is kept). Idempotent: returns the existing repo skill when one with the same name already exists.")
@audited
def copy_skill_to_repo(skill_id: int, body: CopySkillToRepoRequest,
                       user: dict = Depends(require_no_session_token)):
    """Issue #6499：个人技能一键复制为仓库级技能（场景 scope 冲突的修复动作）。

    复制而非移动：源个人技能保留，目标仓库新增同名 repo 技能，场景节点无需改写。
    同名仓库技能已存在时直接返回既有 id（幂等），供存量场景批量修复重复调用。
    """
    row = _rt_skills.read_one_any("skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    skill_name, scope, _owner_id, user_id = _require_skill_write_access(row, user)
    if scope != "user":
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "仅个人技能可复制为仓库技能"})
    target_owner, repo = _resolve_convert_target("repo", body.repo, user)

    # 复制链只有一份实现（skill_personal）：读源包、写对象、落归属/版本/文件清单、
    # 刷缓存、写审计。这里只做权限/scope 校验与 HTTP 语义映射（QA CS1-14）。
    from src.domains.mgmt import skill_personal
    res = skill_personal.ensure_repo_skill(int(skill_id), target_owner, user)
    reason = str(res.get("reason") or "")
    if not res.get("skill_id"):
        status = {"storage_disabled": 503, "source_object_missing": 409,
                  "conflict": 409, "upsert_failed": 502}.get(reason, 502)
        message = {
            "storage_disabled": "OBS 存储未启用，技能复制失败。请检查服务端 OBS 配置后重试。",
            "source_object_missing": "源技能包对象缺失（历史数据未迁移），无法复制",
            "conflict": f"技能 {skill_name} 记录写入失败（同名冲突）",
        }.get(reason, f"技能归属写入失败（{reason}）")
        raise HTTPException(status_code=status, detail={"code": status, "message": message})
    new_id = int(res["skill_id"])
    if not res.get("copied"):
        return {"message": f"仓库已存在同名技能 {skill_name}，无需复制",
                "skill_id": new_id, "target_skill_id": new_id,
                "copied": False, "scope": "repo", "repo": repo}
    invalidate_skill_read_caches()
    return {"message": f"技能 {skill_name} 已复制为仓库 {repo} 的技能",
            "skill_id": new_id, "target_skill_id": new_id,
            "copied": True, "scope": "repo", "repo": repo}


@router.put("/by-id/{skill_id}/content", operation_id="skills_save_content",
            summary="Save personal skill SKILL.md without bumping version",
            description="Issue #3976: replaces the SKILL.md inside a personal skill package in place. Refreshes content_hash/updated_at but does NOT write a version row. official/repo skills are read-only.")
@audited
def save_skill_content(skill_id: int, body: SkillContentRequest,
                       user: dict = Depends(require_no_session_token)):
    """在线保存个人技能 SKILL.md：只替换包内正文与内容指纹，版本号不递增。"""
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
    except Exception as e:  # noqa: BLE001 - 读取失败按存储不可用处理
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
    except Exception as e:  # noqa: BLE001 - DB 失败回滚 zip 字节 + 内容指纹 + 文件表
        storage.save_bytes(object_key, prev_bytes)
        try:
            _rt_skills.exec_any("skill_content_hash_update", (old_hash, int(skill_id)))
            _replace_skill_files(int(skill_id), _list_zip_entries(prev_bytes))
        except Exception:  # noqa: BLE001, S110 - 回滚尽力而为，不掩盖原始错误
            pass
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"SKILL.md 保存失败: {e}"})

    from src.domains.runtime.public import zip_cache_put, mem_cache_invalidate
    zip_cache_put(object_key, new_zip, content_hash, int(skill_id))
    mem_cache_invalidate(object_key)
    invalidate_skill_read_caches()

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
    """AI 填写：读 SKILL.md → 平台 LLM → 返回结构化建议（不落库）。

    body.instruction 可选：把编写者的额外要求拼进提示词（如「语气更专业」「关键步骤拆成 4 条」），
    只影响本次生成，不落库。
    body.force=true 可选：跳过 AI_FILL_CACHE 读取，强制重新调用 LLM（「全部重新生成」使用）。
    """
    instruction = ""
    force = False
    if isinstance(body, dict):
        instruction = str(body.get("instruction") or "").strip()[:AI_INSTRUCTION_MAX_CHARS]
        force = bool(body.get("force"))
    import asyncio
    # QA A4：async handler 内不做同步 DB / OBS 读——全部卸载到线程，避免阻塞事件循环。
    row = await asyncio.to_thread(_rt_skills.read_one_any, "skill_meta_row", (int(skill_id),))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    # QA #2234 round-4 Critical-1：权限校验内部有同步 SQL（db_lock），同样卸载到线程
    skill_name, _scope, _owner_id, _user_id = await asyncio.to_thread(
        _require_skill_write_access, row, user)
    _object_key, content, _storage = await asyncio.to_thread(
        _load_skill_md_for_action, int(skill_id), skill_name)
    # 空内容校验先于任何读库：保持既有 400 语义，也避免无谓查询
    if not content.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "SKILL.md 为空，无法 AI 填写"})
    # 分类候选（Issue：领域/子领域也要能 AI 选）——读库在线程里做；
    # 分类表缺失（迁移未执行/测试库）时降级为空树，AI 仍可产出概述，分类保持 0
    def _cat_options() -> dict:
        from src.domains.mgmt.user.db import list_category_tree
        try:
            return list_category_tree("skill") or []
        except Exception as e:  # noqa: BLE001 — 分类表异常不得阻断 AI 填写
            logger.warning("ai_fill: category tree unavailable, degrade to empty: %s", e)
            return []
    cat_tree = await asyncio.to_thread(_cat_options)
    cache_key = _ai_fill_cache_key(int(skill_id), row[0] if row else "", content, instruction, cat_tree)
    cached_meta = None if force else AI_FILL_CACHE.get(cache_key)
    if cached_meta is not None:
        return cached_meta
    # Issue #6776：提示词/LLM/规整/分类校验统一走 generate_skill_meta，
    # 批量脚本与详情页「全部重新生成」共用同一内核（同源可断言）。
    meta, _fill_meta = await asyncio.to_thread(
        generate_skill_meta, content, cat_tree, instruction=instruction)
    if not meta:
        raise HTTPException(status_code=502, detail={
            "code": 502, "message": "AI 填写失败：模型未返回有效字段"})
    AI_FILL_CACHE.set(cache_key, meta)
    return meta


def _ai_fill_cache_key(skill_id: int, skill_name: str, content: str, instruction: str, cat_tree) -> tuple:
    content_hash = hashlib.sha256((content or "").encode("utf-8")).hexdigest()[:32]
    cat_hash = hashlib.sha256(
        json.dumps(cat_tree or [], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return (int(skill_id), str(skill_name or ""), content_hash, instruction or "", cat_hash)


def _get_sub_skill_zip(skill_id: int, skill_name: str) -> bytes | None:
    """子技能端点 OBS 分支共用（Issue #448）：取技能 zip 字节。

    本地 references/ 目录未命中时调用。对象键缺失（历史数据未迁移）返回 None
    （沿用既有 404/空列表口径）；有对象键但存储未启用 → 503（对齐 detail 端点）。
    """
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
    """返回技能包的子技能列表（从 skill_path 的 references/ 目录读取）

    Issue #4018：sub list 可读性与 detail 同谓词（_ensure_skill_access）——
    修复前本端点无授权校验，无权第三方可枚举他人 repo 技能的子技能目录，
    与 detail 族口径分裂。现与 detail/versions/files/related 共用判定。
    """
    from src.kernel.session_manager import db, db_lock
    import re as _re

    row = _rt_skills.read_one_any("skill_name_path", (skill_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    # Issue #4018：与 detail 族同一读授权判定（403 响应含可执行指引）
    _ensure_skill_access(skill_id, user)

    skill_name, skill_path = row[0], row[1] or ""
    from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
    _r = resolve_official_skill_path(skill_name)
    if _r:
        base_dir = os.path.dirname(_r)
    else:
        # fallback: skill_path 可能是 3 层，尝试去掉中间层
        _parts = skill_path.split("/")
        if len(_parts) >= 3:
            base_dir = os.path.join(SKILLS_DIR, _parts[0], _parts[-1])
        else:
            base_dir = os.path.join(SKILLS_DIR, skill_path) if skill_path else ""
    ref_dir = os.path.join(base_dir, "references")

    if not os.path.isdir(ref_dir):
        # ===== OBS 分支（Issue #448）：user/repo 技能从 zip 提取 references/ =====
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
        # Issue #509（维护方回退口径「列出 + 标注」）：列表恢复枚举 references/ 全部目录（不静默过滤），
        # 新增 readable 标注（= 该目录下是否存在 SKILL.md）；无 SKILL.md 详情仍 404（read_sub_skill 不变）。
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
    """读取技能包子技能的 SKILL.md 内容

    Issue #4018：与 detail 族同一读授权判定——内容读取比 sub list 更深，
    不可比 sub list 更宽（否则「list 403 / sub get 200」形成新的分裂）。
    """
    from src.kernel.session_manager import db, db_lock

    row = _rt_skills.read_one_any("skill_name_path", (skill_id,))
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "技能未找到"})
    # Issue #4018：与 detail 族同一读授权判定（403 响应含可执行指引）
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
        # ===== OBS 分支（Issue #448）：user/repo 技能从 zip 提取子技能 =====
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

    # 也读取 references/ 下的文件列表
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
    """返回技能包子技能详情（格式与 skill detail 一致，支持导航到独立详情页）"""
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
        # ===== OBS 分支（Issue #448）：user/repo 技能从 zip 提取子技能 =====
        from src.domains.runtime.public import read_zip_sub_skill
        zip_bytes = _get_sub_skill_zip(pkg_id, row[0])
        sub_data = read_zip_sub_skill(zip_bytes, row[0], sub_name) if zip_bytes else None
        content = sub_data["content"] if sub_data else None
    if content is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"子技能 {sub_name} 未找到"})

    # 从 frontmatter 解析 name 和 description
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
    """净化 multipart filename 为安全 .zip 文件名（CWE-22 路径穿越防护，Issue #856）。

    - None/空白 → 默认 "skill.zip"（保持原有缺省行为）
    - 含 / 或 \\ 路径分隔符（绝对路径、目录穿越片段）→ 非法（返回空串，调用方返回 400）
    - 必须以 .zip 结尾，否则非法
    """
    if not filename or not filename.strip():
        return "skill.zip"
    name = filename.strip()
    if "/" in name or "\\" in name or name in (".", ".."):
        return ""
    if not name.lower().endswith(".zip"):
        return ""
    return name

def _restore_zip_permissions(zf: zipfile.ZipFile, extract_dir: str) -> None:
    """恢复解压成员的 Unix 权限位（Python 3.12+ extractall 不再恢复）。

    chmod 前对每个成员做 realpath 前缀校验（Issue #856 纵深防御）：
    不在 extract_dir 下的成员跳过并记日志，杜绝 info.filename 伪造穿越。
    """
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
