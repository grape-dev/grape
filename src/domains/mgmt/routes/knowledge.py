"""Knowledge 路由：项目知识看板聚合（项目级维度 + DevOps Agent 维度）。

见 docs/new-version2/knowledge-board-design.md：
- GET  /api/knowledge         聚合返回两类维度知识清单（项目级 + Agent 维度）
- POST /api/knowledge/entry   创建知识条目（用户写 source=manual；任务会话写 source=agent）
- GET  /api/knowledge/{id}    读取单个知识全文（按 id）
- PUT  /api/knowledge/{id}    更新知识内容
- DEL  /api/knowledge/{id}    删除知识条目（按 id）
"""
import os, time, uuid, hashlib, json
from src.kernel.repo_key import knowledge_obs_prefix
from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel
from src.api.deps import (get_current_user_or_api_key, require_knowledge_entry_writer,
                          require_no_session_token)
from src.api.knowledge import read_entry_content
from src.domains.mgmt.auth.audit import log_audit
from src.kernel.config import log, WORKSPACE_DIR
from src.kernel.localfs import write_text as _atomic_write
from src.api.time_utils import normalize_event_time
from src.api.auth_caps import (capability_required_detail, is_worker_session,
                                session_can_write_repo)

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


def _mock_knowledge(repo_key: str, page: int, page_size: int) -> dict:
    """临时演示 mock：GRAPE_MOCK=1 时返回模拟知识条目，不落库。"""
    _topics = [
        ("服务架构总览", "微服务拓扑、依赖关系与部署架构说明"),
        ("编码规范与提交约定", "团队代码风格、分支策略与 Commit 规范"),
        ("部署手册：灰度与回滚", "QA Agent 沉淀的灰度发布与回滚操作手册"),
        ("账单服务排障笔记", "billing-service 常见故障与排查步骤"),
        ("API 接口设计规范", "RESTful 接口命名、版本与错误码约定"),
        ("数据库表设计准则", "主键、索引、外键与分区设计的最佳实践"),
        ("缓存使用指南", "Redis 缓存键设计、过期策略与击穿防护"),
        ("消息队列接入手册", "Kafka 主题规划、消费组与幂等消费"),
        ("日志规范与采集", "结构化日志字段、级别与采集链路"),
        ("监控告警阈值基线", "核心指标阈值、告警分级与通知渠道"),
        ("CI/CD 流水线配置", "构建、测试、部署流水线的标准模板"),
        ("容器镜像最佳实践", "镜像分层、体积优化与安全扫描"),
        ("K8s 部署清单规范", "Deployment/Service/ConfigMap 的标准写法"),
        ("安全编码检查清单", "注入、越权、敏感信息泄露的防范要点"),
        ("性能优化手册", "慢查询定位、缓存预热与批处理优化"),
        ("故障演练预案", "降级、熔断、限流与故障复盘流程"),
        ("需求评审模板", "需求背景、验收标准与影响面清单"),
        ("上线发布检查表", "发布前检查项、回滚方案与观察窗口"),
        ("数据迁移操作手册", "双写、校验、切换与兜底的迁移步骤"),
        ("团队协作约定", "代码评审、任务流转与知识沉淀的约定"),
    ]
    _topics += [(f"知识条目 {i}", f"第 {i} 条模拟知识，用于分页展示") for i in range(21, 31)]
    _sources = ["system", "agent", "manual"]
    _scenes = ["通用开发", "云原生开发", "IaC 开发", "Agent 开发"]
    _agents = ["vod", "issue", "coding", "qa", "sre"]
    items = []
    for i, (name, desc) in enumerate(_topics):
        refs = []
        if i % 2 == 0:
            refs.append({"scene_id": f"s{i % 4 + 1}", "agent_type": "", "enabled": 1,
                         "scene_name": _scenes[i % 4]})
        if i % 3 == 0:
            refs.append({"scene_id": "", "agent_type": _agents[i % 5], "enabled": 1,
                         "scene_name": ""})
        items.append({
            "id": 101 + i, "name": name, "source": _sources[i % 3],
            "description": desc, "issue_tag": "",
            "updated_at": f"2026-12-{18 - i % 15:02d} 10:30",
            "created_at": f"2026-11-{1 + i % 20:02d} 09:00",
            "refs": refs,
            "ref_summary": "mock", "archived": 0,
        })
    start = (page - 1) * page_size
    paged = items[start:start + page_size]
    return {"repo_key": repo_key, "knowledge": paged, "total": len(items),
            "page": page, "page_size": page_size}


def _mock_knowledge_stats() -> dict:
    return {"system": 2, "agent": 1, "manual": 1, "unlinked": 1,
            "content_limit_bytes": 5242880, "content_limit_display": "5MB"}


def _mock_knowledge_detail(knowledge_id: int) -> dict:
    """临时演示 mock：按 id 返回模拟知识全文。"""
    all_items = _mock_knowledge("", 1, 1000)["knowledge"]
    for it in all_items:
        if it["id"] == knowledge_id:
            refs = [{"id": i, "scene_id": r["scene_id"], "agent_type": r["agent_type"],
                     "enabled": r["enabled"], "created_by": 0, "created_at": "",
                     "scene_name": r.get("scene_name", ""),
                     "scene_display_name": r.get("scene_name", ""),
                     "scene_description": "", "scene_pipeline": "VOD → Issue → Coding → QA → SRE"}
                    for i, r in enumerate(it["refs"], 1)]
            return {
                "id": knowledge_id, "source": it["source"], "scope": "",
                "repo_key": "gitcode:grape-local-demo/developer-portal", "agent_type": "",
                "issue_num": "", "file_path": "", "obs_key": "",
                "content": f"# {it['name']}\n\n{it['description']}\n\n这是模拟知识正文，用于展示知识详情页。",
                "archived": 0, "created_by": 0,
                "created_at": it["created_at"], "description": it["description"],
                "name": it["name"], "refs": refs,
            }
    raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})


def _repo_base(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return workspace_repo_dir(repo_key)


def _resolve_repo_key(repo: str) -> str:
    """将前端传入的 owner/repo 解析为 DB 中实际使用的 repo_key。
    
    to_repo_key 默认 gitcode: 前缀，但 GitHub OAuth 仓库在 DB 中是 github: 前缀。
    查 managed_repos 表确定实际前缀，找不到则回退 to_repo_key 默认值。
    """
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo)
    if ":" in repo:
        return repo_key  # 已带前缀，直接返回
    # 查 DB 确定实际前缀（D16/S25：候选集由平台卡清单派生）
    from src.kernel.repo_key import repo_key_candidates
    candidates = repo_key_candidates(repo)
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            placeholders = ",".join("?" * len(candidates))
            row = c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({placeholders}) LIMIT 1", candidates).fetchone()
            if row:
                return row[0]
            # member-only 仓回落：managed_repos 无记录但用户已加入（user_repos 带
            # provider 前缀，如 github:example-user/demo）。带前缀候选优先于裸名精确
            # 匹配（裸名在 user_repos 中不作为 repo_key 存储），保持候选集顺序。
            rows = c.execute(f"SELECT repo_key FROM user_repos WHERE repo_key IN ({placeholders})", candidates).fetchall()
            if rows:
                found = {r[0] for r in rows}
                for cand in candidates:
                    if ":" in cand and cand in found:
                        return cand
    except Exception:
        pass
    return repo_key


def _check_repo_member(user: dict, repo_key: str):
    """校验知识读取权限。

    - 会话 token（`tk_`，devops agent 无 user_repos）：按 token 绑定的仓库作用域匹配
      （provider + owner/repo 一致才放行，防绑 A 读 B，见 issue-219 知识按需获取）。
    - 用户（JWT / `grape_` API Key）：仓库成员（托管者或已加入）。
    """
    if is_worker_session(user):
        from src.kernel.repo_key import parse_repo_key
        _tok_prov, _tok_owner, _tok_repo = parse_repo_key(user.get("repo_key") or "")
        _req_prov, _req_owner, _req_repo = parse_repo_key(repo_key)
        if _tok_owner and (_tok_prov, _tok_owner, _tok_repo) == (_req_prov, _req_owner, _req_repo):
            return
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问此仓库的知识库（仓库作用域不匹配）"})
    from src.domains.mgmt.user.db import get_user_repos
    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无法识别用户身份"})
    try:
        repos = get_user_repos(user_id) or []
        is_member = any(r.get("repo_key") == repo_key for r in repos)
        if not is_member:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问此仓库的知识库"})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "权限校验失败"})


def _check_agent_entry_repo(user: dict, repo_key: str):
    """任务会话写知识条目的仓库绑定校验（Issue #5974）。

    与 `_check_repo_member` 同样 fail-closed，但拒绝体带 `capability=repo_scope`，
    调用方可把「越界」与「凭据缺 knowledge:write」区分开。
    """
    if session_can_write_repo(user, repo_key):
        return
    raise HTTPException(status_code=403, detail=capability_required_detail(
        "repo_scope", user, "任务会话只能写入其绑定仓库的知识库"))


def _agent_issue_num(task_id: str) -> int:
    """任务绑定的 Issue 编号（数字），用于 source=agent 条目的溯源；无法解析时返回 0。

    `task_issue_repo` 的 issue_id 可能是 PR 订阅伪 id（`#pr_<PR号>_<scene>`，见
    event_pipeline 的 PR 订阅任务），首个数字是 PR 号而非 Issue 号；正则截取会把
    PR 号写进溯源字段。这里收敛到 `issue_ident` 判据：归一后必须是可执行的原生
    Issue 编号且为数字，否则记 0（知识表 issue_num 是数字列，字符串 ident 同样记 0）。
    """
    if not task_id:
        return 0
    try:
        from src.domains.runtime import public as runtime_public
        row = runtime_public.task_issue_repo(task_id)
        issue_id = str(row[0] or "") if row else ""
    except Exception as e:
        log.debug(f"[knowledge] task issue lookup failed for {task_id}: {e}")
        return 0
    from src.kernel.issue_ident import is_actionable_issue_number, normalize_issue_ident
    ident = normalize_issue_ident(issue_id)
    if not ident or not is_actionable_issue_number(ident) or not ident.isdigit():
        return 0
    return int(ident)


_ORG_SCOPE = "org"


def _reject_org_scope(row: dict):
    """组织知识（scope='org'）只能走 /api/orgs/{id}/knowledge，旧端点一律 404。

    Issue #2150 PR #1278 审查：组织知识复用 agent_shared_knowledge 后，旧
    /api/knowledge/{id} 详情无成员校验、PUT/DELETE 只校验 created_by，可跨组织
    读取正文并绕过 org 角色与生命周期（deprecated/archived 不可改）规则。
    """
    if (row or {}).get("scope") == _ORG_SCOPE:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})


@router.get("", operation_id="knowledge_list", summary="List knowledge (paged)", description="Unified knowledge list: paged rows from DB only (stats live in a separate endpoint).")
def list_knowledge(user: dict = Depends(get_current_user_or_api_key),
                         repo: str = Query("", description="repo_key"),
                         source: str = Query("", description="按来源筛选：system/agent/manual"),
                         page: int = Query(1, ge=1, description="页码，从1开始"),
                         page_size: int = Query(50, ge=1, le=200, description="每页条数，默认50，1-200"),
                         sort: str = Query("", description="排序：latest=按更新时间倒序"),
                         q: str = Query("", description="搜索关键词（匹配 name/description）")):
    """统一知识列表——只查 DB 返回分页列表（不含统计，统计走独立接口）。"""
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须指定 repo"})
    repo_key = _resolve_repo_key(repo)
    if os.environ.get("GRAPE_MOCK") == "1":
        return _mock_knowledge(repo_key, page, page_size)
    _check_repo_member(user, repo_key)

    from src.kernel.session_manager import db, db_lock

    # 构建 WHERE 条件（组织知识 scope='org' 由 /api/orgs/{id}/knowledge 独占，旧看板不展示）
    where = "WHERE repo_key=? AND (scope IS NULL OR scope<>?)"
    params = [repo_key, _ORG_SCOPE]
    if source:
        where += " AND source=?"
        params.append(source)
    if q:
        where += " AND (name LIKE ? OR description LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])

    with db_lock:
        c = db.cursor()
        total = c.execute(f"SELECT COUNT(*) FROM agent_shared_knowledge {where}", params).fetchone()[0]

        # 分页查询
        offset = (page - 1) * page_size
        rows = c.execute(
            f"SELECT id, scope, repo_key, agent_type, issue_num, file_path, status, "
            f"source_seq, created_by, created_at, obs_key, content_hash, updated_at, source, archived, description, name "
            f"FROM agent_shared_knowledge {where} "
            f"ORDER BY {'updated_at DESC,' if sort == 'latest' else ''} id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset]
        ).fetchall()

    # 构建统一列表（不读 content，只返回 description——提高性能）
    all_knowledge = []
    for r in rows:
        all_knowledge.append({
            "id": r[0],
            "scope": r[1],
            "repo_key": r[2],
            "agent_type": r[3] or "",
            "issue_num": r[4] or 0,
            "file_path": r[5] or "",
            "status": r[6] or "accepted",
            "source_seq": r[7] or 0,
            "created_by": r[8] or "",
            "created_at": normalize_event_time(r[9] or ""),
            "obs_key": r[10] or "",
            "source": r[13] or "",
            "description": r[15] or "",
            "name": r[16] or "",
            "issue_tag": f"Issue #{r[4]}" if r[4] and r[1] in ("issue", "issue_agent") else "",
        })

    # 查关联记录
    kid_list = [k["id"] for k in all_knowledge if k["id"]]
    if kid_list:
        placeholders = ",".join("?" * len(kid_list))
        try:
            # QA #3007（CS7-10）：命中行必须在游标仍持有连接时取完。原先把
            # fetchall() 挪到 ``with db_lock`` 之外，共享连接上的游标可能被其它
            # 线程复用而错乱；这里改用域连接原语 cursor_for("mgmt")——自带独立
            # 游标并在块内关闭，既不做跨线程共享，也不在 db_lock 上做长扫描。
            from src.kernel.db_registry import cursor_for

            with cursor_for("mgmt") as _ref_cur:
                _ref_cur.execute(
                    f"SELECT r.knowledge_id, r.scene_id, r.agent_type, r.enabled, s.name "
                    f"FROM scene_knowledge_ref r "
                    f"LEFT JOIN devops_pipeline_scene s ON r.scene_id = s.scene_id AND s.repo_key = ? AND s.is_active=1 "
                    f"WHERE r.knowledge_id IN ({placeholders})",
                    [repo_key] + kid_list
                )
                ref_rows = _ref_cur.fetchall()
            ref_map = {}
            for kid, sid, at, en, sname in ref_rows:
                ref_map.setdefault(kid, []).append(
                    {"scene_id": sid, "agent_type": at, "enabled": en, "scene_name": sname or ""})
            for k in all_knowledge:
                refs = ref_map.get(k["id"], [])
                k["refs"] = refs
                k["ref_summary"] = _build_ref_summary(refs)
        except Exception:
            for k in all_knowledge:
                k["refs"] = []
                k["ref_summary"] = "未关联"
    else:
        for k in all_knowledge:
            k["refs"] = []
            k["ref_summary"] = "未关联"

    return {
        "repo_key": repo_key,
        "knowledge": all_knowledge,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/stats", operation_id="knowledge_stats", summary="Knowledge stats", description="Knowledge counts grouped by system/agent/manual/unlinked.")
def knowledge_stats(user: dict = Depends(get_current_user_or_api_key),
                     repo: str = Query("")):
    """独立统计接口——返回 system/agent/manual/unlinked 数量。"""
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须指定 repo"})
    repo_key = _resolve_repo_key(repo)
    if os.environ.get("GRAPE_MOCK") == "1":
        return _mock_knowledge_stats()
    _check_repo_member(user, repo_key)

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        stats_row = db.cursor().execute(
            "SELECT "
            "SUM(CASE WHEN source='system' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN source='agent' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN source='manual' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN id NOT IN (SELECT DISTINCT knowledge_id FROM scene_knowledge_ref WHERE enabled=1) THEN 1 ELSE 0 END) "
            "FROM agent_shared_knowledge WHERE repo_key=? AND (scope IS NULL OR scope<>?)",
            (repo_key, _ORG_SCOPE)
        ).fetchone()
    return {
        "system": stats_row[0] or 0,
        "agent": stats_row[1] or 0,
        "manual": stats_row[2] or 0,
        "unlinked": stats_row[3] or 0,
        "content_limit_bytes": MAX_CONTENT_BYTES,
        "content_limit_display": _format_content_limit(MAX_CONTENT_BYTES),
    }


# ===== Issue #67：知识 CRUD + 关联管理 + 归档 API =====

class KnowledgeEntryBody(BaseModel):
    repo: str = ""
    content: str = ""
    agent_type: str = ""
    description: str = ""
    name: str = ""
    scene_ids: list[str] = []
    agent_types: list[str] = []

class KnowledgeUpdateBody(BaseModel):
    content: str = ""
    description: str = ""
    name: str = ""

MAX_NAME_LEN = 50
MAX_DESC_LEN = 200
# Issue #358：知识正文大小上限从硬编码 10KB 改为环境变量可配置；Issue #372：默认值提升至 5MB
_DEFAULT_MAX_CONTENT_BYTES = 5 * 1024 * 1024
_MIN_CONTENT_BYTES = 1024  # 下限 1KB：<=0 之类的值会导致所有 content 被拒，钳制到可用下限
# Issue #372：超限报错追加配置方法提示
_CONTENT_LIMIT_CONFIG_HINT = "，可通过环境变量 KNOWLEDGE_MAX_CONTENT_BYTES 调整"


def _resolve_max_content_bytes() -> int:
    """解析 KNOWLEDGE_MAX_CONTENT_BYTES：非数字回退默认值并告警；<=下限钳制到下限并告警。"""
    raw = os.environ.get("KNOWLEDGE_MAX_CONTENT_BYTES")
    if raw is None or raw == "":
        return _DEFAULT_MAX_CONTENT_BYTES
    try:
        value = int(raw)
    except ValueError:
        log.warning(
            f"[knowledge] KNOWLEDGE_MAX_CONTENT_BYTES={raw!r} 不是合法整数，"
            f"回退默认值 {_DEFAULT_MAX_CONTENT_BYTES}"
        )
        return _DEFAULT_MAX_CONTENT_BYTES
    if value < _MIN_CONTENT_BYTES:
        log.warning(
            f"[knowledge] KNOWLEDGE_MAX_CONTENT_BYTES={value} 低于下限 {_MIN_CONTENT_BYTES}，"
            f"已钳制为 {_MIN_CONTENT_BYTES}"
        )
        return _MIN_CONTENT_BYTES
    return value


MAX_CONTENT_BYTES = _resolve_max_content_bytes()


def _format_content_limit(limit_bytes: int) -> str:
    """把字节数上限格式化为人类可读的 KB/MB 文案（用于报错信息）。"""
    if limit_bytes >= 1024 * 1024 and limit_bytes % (1024 * 1024) == 0:
        return f"{limit_bytes // (1024 * 1024)}MB"
    return f"{max(1, limit_bytes // 1024)}KB"


VALID_AGENT_TYPES = {'vod', 'issue', 'coding', 'qa', 'sre', 'chat'}

# name 是展示名，不强制唯一——用 id 做唯一标识
# 如需重名警告，前端可查列表对比提示，后端不拦截

class KnowledgeRefBody(BaseModel):
    scene_id: str = ""
    agent_type: str = ""

class KnowledgeRefBatchBody(BaseModel):
    scene_ids: list[str] = []
    agent_types: list[str] = []

class KnowledgeRefUpdateBody(BaseModel):
    enabled: bool = True



def _build_ref_summary(refs: list) -> str:
    """根据关联记录生成摘要文本。"""
    if not refs:
        return "未关联"
    enabled_refs = [r for r in refs if r.get("enabled")]
    if not enabled_refs:
        return "未关联"
    scene_count = sum(1 for r in enabled_refs if r.get("scene_id"))
    agent_types = [r.get("agent_type") for r in enabled_refs if r.get("agent_type")]
    parts = []
    if scene_count:
        parts.append(f"已关联 {scene_count} 个场景")
    if agent_types:
        parts.append(f"已关联 {', '.join(set(agent_types))}")
    return " · ".join(parts) if parts else "已关联"


def _get_knowledge_by_id(knowledge_id: int):
    """按 id 查询单条知识记录。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT id, scope, repo_key, agent_type, issue_num, file_path, "
            "status, source_seq, created_by, created_at, obs_key, content_hash, "
            "updated_at, source, archived, description, name "
            "FROM agent_shared_knowledge WHERE id = ?",
            (knowledge_id,)
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "scope": row[1], "repo_key": row[2],
        "agent_type": row[3] or "", "issue_num": row[4] or 0,
        "file_path": row[5], "status": row[6] or "accepted",
        "source_seq": row[7] or 0, "created_by": row[8] or "",
        "created_at": row[9] or "", "obs_key": row[10] or "",
        "content_hash": row[11] or "", "updated_at": row[12] or "",
        "source": row[13] or "", "archived": row[14] or 0,
        "description": row[15] or "",
        "name": row[16] or "",
    }


def _require_repo_admin(user: dict, repo_key: str, message: str):
    """仓库托管者（`user_repos.is_admin`）校验，fail-closed。"""
    from src.domains.mgmt.user.db import get_user_repos
    user_id = user.get("id")
    try:
        repos = get_user_repos(user_id) or []
        is_admin = any(r.get("repo_key") == repo_key and r.get("is_admin") for r in repos)
        if not is_admin:
            raise HTTPException(status_code=403, detail={"code": 403, "message": message})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "权限校验失败"})


def _check_ref_permission(knowledge_id: int, user: dict):
    """校验用户是否有权限管理该知识的关联。"""
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)
    if row["source"] == "manual":
        if row["created_by"] != user.get("username"):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅创建者可管理关联"})
    else:
        # system/agent 知识——仓库托管者可管理
        _require_repo_admin(user, row.get("repo_key", ""), "仅仓库托管者可管理系统知识的关联")
    return row


def _update_knowledge_content(knowledge_id: int, row: dict, new_content: str):
    """更新知识内容：写文件 + OBS + DB content_hash + updated_at。"""
    repo_key = row["repo_key"]
    file_path = row["file_path"]
    from src.kernel.repo_key import workspace_repo_dir
    from src.kernel.localfs import safe_workspace_path
    try:
        full = safe_workspace_path(file_path)
    except ValueError:
        # 旧格式 file_path 不含 provider/owner/repo 前缀
        full = os.path.normpath(os.path.join(workspace_repo_dir(repo_key), file_path))
    _atomic_write(full, new_content)

    obs_key = row.get("obs_key", "")
    content_hash = ""
    try:
        from src.domains.runtime.public import get_storage
        storage = get_storage()
        if storage is not None and obs_key:
            with open(full, "rb") as f:
                file_bytes = f.read()
            storage.save_bytes(obs_key, file_bytes)
            content_hash = hashlib.sha256(file_bytes).hexdigest()
    except Exception as e:
        log.warning(f"[knowledge] OBS update failed for {obs_key}: {e}")

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_shared_knowledge "
            "SET content_hash = ?, updated_at = datetime('now') WHERE id = ?",
            (content_hash, knowledge_id)
        )
        db.commit()


def _delete_knowledge_full(knowledge_id: int, row: dict):
    """删除知识：OBS 对象 + 本地文件 + DB 记录 + 关联记录。"""
    from src.kernel.session_manager import db, db_lock

    obs_key = row.get("obs_key", "")
    if obs_key:
        try:
            from src.domains.runtime.public import get_storage
            storage = get_storage()
            if storage is not None:
                storage.delete_object(obs_key)
        except Exception as e:
            log.warning(f"[knowledge] OBS delete failed for {obs_key}: {e}")

    file_path = row.get("file_path", "")
    if file_path:
        from src.kernel.repo_key import workspace_repo_dir
        from src.kernel.localfs import safe_workspace_path
        try:
            full = safe_workspace_path(file_path)
        except ValueError:
            # 旧格式 file_path 不含 provider/owner/repo 前缀
            full = os.path.normpath(os.path.join(workspace_repo_dir(row.get("repo_key", "")), file_path))
        if os.path.isfile(full):
            try:
                os.remove(full)
            except Exception:
                pass

    with db_lock:
        db.cursor().execute("DELETE FROM scene_knowledge_ref WHERE knowledge_id = ?", (knowledge_id,))
        db.cursor().execute("DELETE FROM agent_shared_knowledge WHERE id = ?", (knowledge_id,))
        db.commit()


# ===== CRUD API（固定路径在 {id} 之前） =====

@router.post("/entry", operation_id="knowledge_entry_create", summary="Create knowledge entry", description=(
    "Creates a knowledge entry from plain text. Credentials: user JWT / grape_ API Key / internal "
    "(user_scope, source=manual, repo membership checked), or a task session (tk_) holding the "
    "knowledge:write scope (source=agent, limited to the session's bound repo; out-of-scope "
    "repo/scene returns 403 with capability=repo_scope/scene_scope, missing scope returns 403 "
    "capability=knowledge:write)."))
def create_knowledge_entry(body: KnowledgeEntryBody,
                           user: dict = Depends(require_knowledge_entry_writer)):
    """创建知识条目（用户 source=manual；任务会话 source=agent）。

    Issue #199：支持 scene_ids / agent_types 参数，创建条目 + 绑定关联在同一个事务内完成。
    校验在 INSERT 之前——校验失败不 commit，自动回滚，无副作用。
    Issue #5974：任务会话凭据走动作级 knowledge:write + 本任务 repo/scene 绑定，
    source=agent 并写入 task/issue 溯源字段，不落用户私有目录。
    """
    if not (body.name or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "name 必填"})
    if len(body.name.strip()) > MAX_NAME_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"name 不能超过 {MAX_NAME_LEN} 字符"})
    if not (body.content or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "content 必填"})
    if len(body.content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"content 不能超过 {_format_content_limit(MAX_CONTENT_BYTES)}{_CONTENT_LIMIT_CONFIG_HINT}"})
    if body.description and len(body.description) > MAX_DESC_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"description 不能超过 {MAX_DESC_LEN} 字符"})
    if not body.repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须指定 repo"})

    scene_ids = body.scene_ids or []
    agent_types = body.agent_types or []

    # 校验 agent_types（内存比对，不查 DB）
    if agent_types:
        invalid = [at for at in agent_types if at not in VALID_AGENT_TYPES]
        if invalid:
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"不支持的 Agent 类型: {invalid}"})

    repo_key = _resolve_repo_key(body.repo)
    is_agent = is_worker_session(user)
    if is_agent:
        _check_agent_entry_repo(user, repo_key)
    else:
        _check_repo_member(user, repo_key)

    # 校验 scene_ids 存在性（批量查，不循环）；越界场景对任务会话按 403 返回
    if scene_ids:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            placeholders = ",".join("?" * len(scene_ids))
            valid_rows = db.cursor().execute(
                f"SELECT scene_id FROM devops_pipeline_scene "
                f"WHERE is_active=1 AND repo_key=? AND scene_id IN ({placeholders})",
                [repo_key] + scene_ids
            ).fetchall()
        valid_ids = {r[0] for r in valid_rows}
        invalid = [sid for sid in scene_ids if sid not in valid_ids]
        if invalid:
            if is_agent:
                raise HTTPException(status_code=403, detail=capability_required_detail(
                    "scene_scope", user, f"任务会话不能绑定本仓库之外的场景: {invalid}"))
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"场景不存在: {invalid}"})

    base = _repo_base(repo_key)
    if is_agent:
        task_id = str(user.get("session_key") or "")
        agent_type = str(user.get("agent_type") or "")
        issue_num = _agent_issue_num(task_id)
        created_by = f"agent:{task_id}" if task_id else "agent"
        source = "agent"
        owner_dir = os.path.join("agent", agent_type or "agent")
        obs_owner = f"agent/{agent_type or 'agent'}"
    else:
        username = str(user.get("username") or user.get("id") or "user")
        issue_num = 0
        created_by = username
        source = "manual"
        owner_dir = os.path.join("member", username)
        obs_owner = f"member/{username}"
    filename = f"entry_{int(time.time())}_{uuid.uuid4().hex[:6]}.md"
    entry_dir = os.path.join(base, "project-info", owner_dir)
    file_path = os.path.join(entry_dir, filename)
    _atomic_write(file_path, body.content.strip())

    rel = os.path.relpath(file_path, WORKSPACE_DIR)
    content_hash = hashlib.sha256(body.content.encode("utf-8")).hexdigest()

    obs_key = ""
    try:
        from src.domains.runtime.public import get_storage
        storage = get_storage()
        if storage is not None:
            obs_key = f"{knowledge_obs_prefix(repo_key)}/{obs_owner}/{filename}"
            with open(file_path, "rb") as f:
                storage.save_bytes(obs_key, f.read())
    except Exception as e:
        log.warning(f"[knowledge] entry OBS save failed: {e}")

    # 构建关联列表
    items = [(sid, "") for sid in scene_ids] + [("", at) for at in agent_types]

    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            # 1. INSERT 条目
            c.execute(
                "INSERT INTO agent_shared_knowledge "
                "(scope, repo_key, agent_type, issue_num, file_path, obs_key, content_hash, status, source_seq, created_by, source, description, name) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("member", repo_key, body.agent_type or "", issue_num, rel, obs_key, content_hash, "accepted", 0, created_by, source, body.description or "", body.name.strip())
            )
            kid = c.lastrowid

            # 2. 绑定关联（幂等，跳过已存在）
            # 任务会话只能校验「场景属于本仓库」，无法证明场景归属本任务；agent 来源
            # 的关联若直接启用，本仓该场景全部 issue 的 agent 上下文立刻拿到这条知识。
            # 因此 agent 来源落 enabled=0，由仓库托管者在关联管理里启用（PUT /ref/{id}）。
            ref_enabled = 0 if is_agent else 1
            for scene_id, agent_type in items:
                if not scene_id and not agent_type:
                    continue
                existing = c.execute(
                    "SELECT id FROM scene_knowledge_ref "
                    "WHERE knowledge_id=? AND scene_id=? AND agent_type=?",
                    (kid, scene_id, agent_type)
                ).fetchone()
                if not existing:
                    c.execute(
                        "INSERT INTO scene_knowledge_ref "
                        "(knowledge_id, scene_id, agent_type, enabled, created_by) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (kid, scene_id, agent_type, ref_enabled, created_by)
                    )

            # 3. 全部成功才 commit
            db.commit()
    except Exception as e:
        # DB 失败——回滚事务 + 清理本地文件 + OBS 对象，避免残留
        try:
            db.rollback()
        except Exception:
            pass
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
        except Exception:
            pass
        if obs_key:
            try:
                from src.domains.runtime.public import get_storage
                storage = get_storage()
                if storage is not None:
                    storage.delete_object(obs_key)
            except Exception:
                pass
        log.warning(f"[knowledge] entry create failed, cleaned up {file_path}: {e}")
        raise

    log_audit("knowledge_entry_create",
              user_id=str(user.get("id") or ""),
              operator_id=str(user.get("id") or ""),
              detail={"knowledge_id": kid, "repo_key": repo_key,
                      "source": source, "created_by": created_by,
                      "session_key": str(user.get("session_key") or "")})

    return {"ok": True, "message": "知识已创建", "file_path": rel, "id": kid}


# ===== {id} 路由 =====

@router.get("/{knowledge_id}", operation_id="knowledge_detail", summary="Knowledge detail", description="Returns a single knowledge full text by id.")
def get_knowledge_detail(knowledge_id: int, user: dict = Depends(get_current_user_or_api_key)):
    """按 id 查询单条知识全文。"""
    if os.environ.get("GRAPE_MOCK") == "1":
        return _mock_knowledge_detail(knowledge_id)
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)

    content = read_entry_content(row["repo_key"], row.get("obs_key", ""), row.get("file_path", ""), row.get("content_hash", ""))

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        refs = db.cursor().execute(
            "SELECT r.id, r.scene_id, r.agent_type, r.enabled, r.created_by, r.created_at, "
            "s.name, s.description, s.display_name, s.scene_id, s.nodes_json "
            "FROM scene_knowledge_ref r "
            "LEFT JOIN devops_pipeline_scene s ON r.scene_id = s.scene_id AND s.repo_key = ? AND s.is_active=1 "
            "WHERE r.knowledge_id = ? ORDER BY r.id",
            (row["repo_key"], knowledge_id)
        ).fetchall()

    # Issue #199: 批量查 pipeline 信息（消除 N+1——原来逐个调 get_pipeline_config）
    ref_list = []
    for r in refs:
        scene_name = r[6] or ""
        scene_description = r[7] or ""
        scene_display_name = r[8] or scene_name
        # nodes_json 已在 JOIN 中查出，直接解析
        pipeline_chain = ""
        if r[10]:
            try:
                nodes = json.loads(r[10])
                pipeline_chain = " → ".join(n.get("tag", n.get("id", "")) for n in nodes if n.get("enabled", True))
            except Exception:
                pass
        ref_list.append({
            "id": r[0], "scene_id": r[1], "agent_type": r[2], "enabled": r[3],
            "created_by": r[4], "created_at": r[5],
            "scene_name": scene_name, "scene_display_name": scene_display_name,
            "scene_description": scene_description,
            "scene_pipeline": pipeline_chain,
        })

    return {
        "id": knowledge_id,
        "source": row["source"], "scope": row["scope"],
        "repo_key": row["repo_key"], "agent_type": row["agent_type"],
        "issue_num": row["issue_num"], "file_path": row["file_path"],
        "obs_key": row["obs_key"], "content": content,
        "archived": row["archived"], "created_by": row["created_by"],
        "created_at": row["created_at"], "description": row.get("description", ""),
        "name": row.get("name", ""),
        "refs": ref_list,
    }


@router.put("/{knowledge_id}", operation_id="knowledge_update", summary="Update knowledge", description="Edits knowledge content (only source=manual).")
def update_knowledge(knowledge_id: int, body: KnowledgeUpdateBody,
                     user: dict = Depends(require_no_session_token)):
    """编辑知识内容，仅 source=manual 可编辑。"""
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)
    if row["source"] != "manual":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "系统生成的知识不可编辑"})
    if row["created_by"] != user.get("username"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅创建者可编辑"})

    # 校验
    if not (body.name or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "name 必填"})
    if len(body.name.strip()) > MAX_NAME_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"name 不能超过 {MAX_NAME_LEN} 字符"})
    if not (body.content or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "content 必填"})
    if len(body.content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"content 不能超过 {_format_content_limit(MAX_CONTENT_BYTES)}{_CONTENT_LIMIT_CONFIG_HINT}"})
    if body.description and len(body.description) > MAX_DESC_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"description 不能超过 {MAX_DESC_LEN} 字符"})

    _update_knowledge_content(knowledge_id, row, body.content)

    # 更新描述 + 名称
    if body.description is not None or body.name is not None:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            sets = []
            vals = []
            if body.description is not None:
                sets.append("description=?")
                vals.append(body.description)
            if body.name is not None and body.name.strip():
                sets.append("name=?")
                vals.append(body.name.strip())
            if sets:
                vals.append(knowledge_id)
                db.cursor().execute(
                    f"UPDATE agent_shared_knowledge SET {', '.join(sets)} WHERE id=?",
                    vals
                )
                db.commit()

    return {"ok": True, "message": "知识已更新"}


@router.delete("/{knowledge_id}", operation_id="knowledge_delete", summary="Delete knowledge entry", description="Deletes a source=manual knowledge entry (creator only) or a source=agent entry (repository admin).")
def delete_knowledge_by_id(knowledge_id: int, user: dict = Depends(require_no_session_token)):
    """删除知识条目：source=manual 仅创建者；source=agent 由仓库托管者撤销。"""
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)
    if row["source"] == "manual":
        if row["created_by"] != user.get("username"):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅创建者可删除"})
    elif row["source"] == "agent":
        # 任务会话登记的条目没有可回到的创建者账号，撤销权归仓库托管者——否则错写的
        # 内容只能靠停用关联止血，知识行 / 工作区文件 / OBS 对象永久留存。
        _require_repo_admin(user, row.get("repo_key", ""), "仅仓库托管者可撤销任务会话登记的知识")
    else:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "系统生成的知识不可删除"})

    _delete_knowledge_full(knowledge_id, row)
    log_audit("knowledge_entry_delete",
              user_id=str(user.get("id") or ""),
              operator_id=str(user.get("id") or ""),
              detail={"knowledge_id": knowledge_id, "repo_key": row.get("repo_key", ""),
                      "source": row.get("source", ""), "name": row.get("name", "")})
    return {"ok": True, "message": "知识已删除"}




# ===== 关联管理 API =====

@router.get("/{knowledge_id}/refs", operation_id="knowledge_refs_list", summary="List knowledge refs", description="Lists all refs of a knowledge item.")
def get_knowledge_refs(knowledge_id: int, user: dict = Depends(require_no_session_token)):
    """获取知识的所有关联关系。"""
    _check_ref_permission(knowledge_id, user)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        rows = db.cursor().execute(
            "SELECT id, scene_id, agent_type, enabled, created_by, created_at, updated_at, updated_by "
            "FROM scene_knowledge_ref WHERE knowledge_id = ? ORDER BY id",
            (knowledge_id,)
        ).fetchall()
    return {"refs": [{"id": r[0], "scene_id": r[1], "agent_type": r[2], "enabled": r[3],
                        "created_by": r[4], "created_at": r[5], "updated_at": r[6], "updated_by": r[7]}
                       for r in rows]}


@router.post("/{knowledge_id}/refs", operation_id="knowledge_ref_create", summary="Add knowledge ref", description="Adds a scene/agent ref to a knowledge item.")
def add_knowledge_ref(knowledge_id: int, body: KnowledgeRefBody,
                      user: dict = Depends(require_no_session_token)):
    """为知识新增场景/Agent 关联。"""
    _check_ref_permission(knowledge_id, user)

    # 校验关联数量——同一 scene_id + agent_type 最多 20 条
    from src.kernel.session_manager import db, db_lock
    scene_id = body.scene_id or ""
    agent_type = body.agent_type or ""
    # Issue #95：禁止空关联——scene_id 和 agent_type 不能同时为空（否则全局注入）
    if not scene_id and not agent_type:
        raise HTTPException(status_code=400,
            detail={"code": 400, "message": "scene_id 和 agent_type 不能同时为空，必须绑定到场景或 Agent"})
    with db_lock:
        count = db.cursor().execute(
            "SELECT COUNT(*) FROM scene_knowledge_ref "
            "WHERE knowledge_id=? AND scene_id=? AND agent_type=? AND enabled=1",
            (knowledge_id, scene_id, agent_type)
        ).fetchone()[0]
    if count >= 20:
        raise HTTPException(status_code=400,
            detail={"code": 400, "message": "每个场景每个 Agent 节点最多关联 20 条知识"})

    username = str(user.get("username") or "")
    try:
        with db_lock:
            c = db.cursor()
            # 先查有没有已存在（含 enabled=0 软删除）的记录
            existing = c.execute(
                "SELECT id, enabled FROM scene_knowledge_ref "
                "WHERE knowledge_id=? AND scene_id=? AND agent_type=?",
                (knowledge_id, scene_id, agent_type)
            ).fetchone()
            if existing:
                # 已存在 → UPDATE enabled=1（恢复软删除的记录）
                if existing[1] == 0:
                    c.execute(
                        "UPDATE scene_knowledge_ref SET enabled=1, updated_by=? WHERE id=?",
                        (username, existing[0])
                    )
                    db.commit()
                # enabled=1 的记录直接跳过（已绑定）
            else:
                c.execute(
                    "INSERT INTO scene_knowledge_ref "
                    "(knowledge_id, scene_id, agent_type, enabled, created_by) "
                    "VALUES (?, ?, ?, 1, ?)",
                    (knowledge_id, scene_id, agent_type, username)
                )
                db.commit()
    except Exception as e:
        err_msg = str(e).upper()
        if "UNIQUE" in err_msg or "DUPLICATE" in err_msg:
            raise HTTPException(status_code=409,
                detail={"code": 409, "message": "该知识已绑定此场景/Agent 类型"})
        raise
    return {"ok": True}


@router.post("/{knowledge_id}/refs/batch", operation_id="knowledge_add_refs_batch",
             summary="Add knowledge refs (batch)",
             description="Batch-adds scene/agent refs to a knowledge item (idempotent, skips existing).")
def add_knowledge_refs_batch(knowledge_id: int, body: KnowledgeRefBatchBody,
                              user: dict = Depends(require_no_session_token)):
    """批量新增场景/Agent 关联（幂等，跳过已存在的）。"""
    row = _check_ref_permission(knowledge_id, user)
    username = str(user.get("username") or "")
    from src.kernel.session_manager import db, db_lock

    scene_ids = body.scene_ids or []
    agent_types = body.agent_types or []

    # Issue #199: 校验 agent_types（内存比对，不查 DB）
    if agent_types:
        invalid = [at for at in agent_types if at not in VALID_AGENT_TYPES]
        if invalid:
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"不支持的 Agent 类型: {invalid}"})

    # Issue #199: 校验 scene_ids 存在性（批量查，不循环）
    repo_key = row.get("repo_key", "")
    if scene_ids:
        with db_lock:
            placeholders = ",".join("?" * len(scene_ids))
            valid_rows = db.cursor().execute(
                f"SELECT scene_id FROM devops_pipeline_scene "
                f"WHERE is_active=1 AND repo_key=? AND scene_id IN ({placeholders})",
                [repo_key] + scene_ids
            ).fetchall()
        valid_ids = {r[0] for r in valid_rows}
        invalid = [sid for sid in scene_ids if sid not in valid_ids]
        if invalid:
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"场景不存在: {invalid}"})

    added = 0
    items = []
    for sid in scene_ids:
        items.append((sid, ""))
    for at in agent_types:
        items.append(("", at))
    try:
        with db_lock:
            c = db.cursor()
            for scene_id, agent_type in items:
                # 禁止空关联——scene_id 和 agent_type 不能同时为空（否则全局注入）
                if not scene_id and not agent_type:
                    continue
                existing = c.execute(
                    "SELECT id FROM scene_knowledge_ref "
                    "WHERE knowledge_id=? AND scene_id=? AND agent_type=?",
                    (knowledge_id, scene_id, agent_type)
                ).fetchone()
                if not existing:
                    c.execute(
                        "INSERT INTO scene_knowledge_ref "
                        "(knowledge_id, scene_id, agent_type, enabled, created_by) "
                        "VALUES (?, ?, ?, 1, ?)",
                        (knowledge_id, scene_id, agent_type, username)
                    )
                    added += 1
            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        err_msg = str(e).upper()
        if "UNIQUE" in err_msg or "DUPLICATE" in err_msg:
            # 并发竞态：另一个请求已插入同一条记录，视为幂等成功
            try:
                with db_lock:
                    count = db.cursor().execute(
                        "SELECT COUNT(*) FROM scene_knowledge_ref "
                        "WHERE knowledge_id=? AND enabled=1",
                        (knowledge_id,)
                    ).fetchone()[0]
                return {"ok": True, "added": 0, "message": "关联已存在（并发去重）", "total": count}
            except Exception:
                raise HTTPException(status_code=409,
                    detail={"code": 409, "message": "该知识已绑定此场景/Agent 类型"})
        raise
    return {"ok": True, "added": added}


@router.put("/ref/{ref_id}", operation_id="knowledge_ref_update", summary="Update knowledge ref", description="Toggles a ref's enabled switch.")
def update_knowledge_ref(ref_id: int, body: KnowledgeRefUpdateBody,
                         user: dict = Depends(require_no_session_token)):
    """修改关联的 enabled 开关。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT k.repo_key FROM scene_knowledge_ref r "
            "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
            "WHERE r.id = ?", (ref_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "关联记录不存在"})
    _check_repo_member(user, row["repo_key"] if isinstance(row, dict) else row[0])
    username = str(user.get("username") or "")
    with db_lock:
        db.cursor().execute(
            "UPDATE scene_knowledge_ref SET enabled = ?, updated_by = ? WHERE id = ?",
            (1 if body.enabled else 0, username, ref_id)
        )
        db.commit()
    return {"ok": True}


@router.delete("/ref/{ref_id}", operation_id="knowledge_ref_delete", summary="Delete knowledge ref", description="Deletes a ref of a knowledge item.")
def delete_knowledge_ref(ref_id: int, user: dict = Depends(require_no_session_token)):
    """删除知识的某条关联。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT k.repo_key FROM scene_knowledge_ref r "
            "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
            "WHERE r.id = ?", (ref_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "关联记录不存在"})
    _check_repo_member(user, row["repo_key"] if isinstance(row, dict) else row[0])
    with db_lock:
        db.cursor().execute("DELETE FROM scene_knowledge_ref WHERE id = ?", (ref_id,))
        db.commit()
    return {"ok": True}
