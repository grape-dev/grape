"""Webhook & A2A 端点 — 集成事件管道"""
import json, os, re, time
from typing import Optional
from fastapi import APIRouter, Request, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from src.kernel.config import log
from src.api.event_store import REPLAYABLE_EVENT_STATUSES  # Issue #2741
from src.kernel.issue_ident import (
    is_native_issue_ident, is_actionable_issue_number, native_issue_number,
)  # Issue #3055
# Issue #4091：A2A 目标仓错误码单点定义（解析失败/上游 404 的事件终态与响应共用）
from src.kernel.repo_key import (  # noqa: E402
    A2A_AGENT_NOT_IN_SCENE,
    A2A_ALREADY_TAKEN_OVER,
    A2A_ISSUE_CLOSED,
    A2A_ISSUE_STATUS_DRIFT,
    A2A_MISSING_CROSS_PIPELINE_FIELDS,
    A2A_TASK_CANCELLED,
    A2A_TASK_FAILED,
    A2A_TARGET_INVALID_PROVIDER,
    A2A_TARGET_LOOKUP_FAILED,
    A2A_TARGET_NOT_MANAGED,
    A2A_TARGET_SCENE_MISSING_NODE,
    A2A_TARGET_SCENE_NOT_FOUND,
    A2A_TARGET_SCENE_NOT_IN_REPO,
    A2A_UPSTREAM_FORBIDDEN,
    A2A_UPSTREAM_NOT_FOUND,
    A2A_UPSTREAM_UNREACHABLE,
    a2a_gate_error_code,
)
from src.api.deps import get_user_or_none
from src.api.auth_caps import is_jwt_or_api_key
from src.domains.runtime.pipeline.event_pipeline import run_pipeline, resolve_actor_account
from src.api.a2a_dispatch import _on_handoff_dispatch, run_a2a_dispatch
from src.kernel import webhook_metrics as _webhook_metrics  # Issue #3906：投递/拒绝指标
from src.api.pipeline_constants import (
    DISPATCHABLE_AGENTS,
    HANDOFF_FALLBACK_FIELD,
    HANDOFF_RESULT_FAILED,
    HANDOFF_RESULT_OK,
    HANDOFF_RESULT_PENDING_REVIEW,
    HANDOFF_RESULT_REJECTED,
    QA_INFRA_ERROR_RETRY_REASON,
    QA_VERDICT_INFRA_ERROR,
)
# Issue #3758：模块级导入 = 符号缺失时进程启动即失败（fail-fast）；
# 不再在请求内 import 后被 except Exception 吞成静默 WARNING（#1841 失效根因）。
from src.domains.runtime.engine.repogit import resolve_work_branch
# Issue #6540：门禁标记构造器随模块导入，符号缺失时进程启动即失败。
from src.domains.runtime.engine.qa_review_dispatch_guard import qa_review_gate_markers
from src.api.scene_targets import REASON_NOT_IN_SCENE  # Issue #3582 复审：409 skipped/conflict_reason 同源常量

router = APIRouter(tags=["webhook"])


def _runtime_db():
    """runtime 域连接句柄（issue/events/agent_tasks 都在这套库里）。

    分域库部署下 `session_manager.db` 是**进程本域**库：event 进程恰好就是 runtime
    （历史写法闭眼能用），但本文件的跨流水线交办实现会被 **mgmt 进程**的
    `POST /api/issues/{id}/handoff` 服务内直调（`_dispatch_a2a` 同进程），那里主库
    是 mgmt 库、没有 issue 表 → 1146 被 except 吞成 WARNING，场景/stage/assignee
    全不落库。统一走 runtime 句柄，两条入口同行为。只用于读；写路径走
    `session_store` 的 runtime public 原语。
    """
    from src.domains.runtime.issues_center import _rt_db as _proxy
    return _proxy


# Issue #340：仓库删除 webhook 事件名（GitCode/GitHub，大小写不敏感匹配）
_REPO_DELETE_EVENT_HEADERS = {
    "repo.destroyed", "repository.destroyed", "repo.deleted", "repository.deleted",
    "repository destroyed", "repository deleted", "project.destroyed",
}
_REPO_DELETE_ACTION_EVENTS = {"delete", "deleted", "destroyed"}


def _webhook_config(repo: str, provider: str) -> dict:
    """webhook 验签配置：预期 `webhook_token` + 平台记录的 `webhook_id`，单次读。

    Issue #699 四进程拆分遗留（yaw 实弹 2026-11-13 发现）：webhook 端点挂载在
    event 进程（连 runtime 库），而 managed_repos / grape_t_repo_credentials 是
    mgmt 域表——直查本地库在分域库形态下 1146 → 误判 unmanaged 404。改走 GSB
    服务总线（get_service("mgmt").get_repo_webhook_config）：单机=LocalProvider
    行为与直查完全一致；集群+remote=内部 API 跨进程读 mgmt 库。

    Issue #3906 复审 Optional：拒绝日志需要 token 与 hook id 两项，此前分两次读
    （期望 token 一次、`managed_hook` 一次，每次内含 `SELECT *`）。陈旧 hook 风暴下
    一轮两次同步读落 async 路由，现统一从这一次读里取，读次数 2 → 1。
    读失败（GSB 抖动 / 旧库无该列）返回空 dict，调用方各自降级（token 空 → unmanaged，
    hook id 空 → `absent`），不影响拒绝语义。
    """
    try:
        from src.kernel.gsb.provider import get_service
        cfg = get_service("mgmt").get_repo_webhook_config(f"{provider}:{repo}")
        return cfg if isinstance(cfg, dict) else {}
    except Exception as e:
        log.warning(f"webhook config lookup via GSB failed (repo={repo}): {e}")
        return {}


def _webhook_web_url(payload: dict) -> str:
    """从 webhook payload 提取仓库/项目 web URL（跨平台字段并集）。"""
    if not isinstance(payload, dict):
        return ""
    project = payload.get("project")
    if isinstance(project, dict) and project.get("web_url"):
        return str(project.get("web_url") or "")
    repository = payload.get("repository")
    if isinstance(repository, dict):
        for key in ("html_url", "web_url", "url"):
            if repository.get(key):
                return str(repository.get(key) or "")
    for key in ("web_url", "html_url"):
        if payload.get(key):
            return str(payload.get(key) or "")
    return ""


def _webhook_instance_mismatch(provider: str, payload: dict) -> bool:
    """Issue #3580/R10：payload web_url 的 host 必须与平台卡 host 一致。

    只做 host（含端口）强校验，防跨实例同名仓伪造投递；url 缺失时不判定
    （旧平台形态兼容）。
    """
    import urllib.parse as _up
    from src.domains.runtime.vcs.platform_card import get_platform_card
    url = _webhook_web_url(payload)
    if not url:
        return False
    card = get_platform_card(provider)
    if card is None:
        return False
    try:
        got = (_up.urlsplit(url).netloc or "").lower()
    except Exception:
        return True
    return got != (card.host or "").lower()


def persist_webhook_event(repo_key: str, provider: str, event_header: str,
                          body: bytes, headers) -> dict:
    """P3 统一入口：**所有**平台 webhook（gitcode/github 专用端点 + 通用路由）
    验签通过后先持久化入队，再由 Event 进程 worker 幂等消费/重放。

    入队失败抛异常——调用方必须转 500，让上游重投（at-least-once）；静默吞掉
    等于丢事件。返回 {"id","status","duplicate"}。
    """
    from src.domains.runtime.webhook_inbox import enqueue_webhook

    return enqueue_webhook(repo_key=repo_key, provider=provider,
                           event_header=event_header, body=body, headers=headers)


def _issue_opened_number(payload: dict) -> str:
    payload = payload if isinstance(payload, dict) else {}
    _obj = payload.get("object_attributes")
    _obj = _obj if isinstance(_obj, dict) else {}
    _issue = payload.get("issue")
    _issue = _issue if isinstance(_issue, dict) else {}
    _num = _obj.get("iid") or _obj.get("number") or _issue.get("number") or _issue.get("iid")
    return str(_num or "").lstrip("#").strip()


def _skip_no_dispatch_issue_opened(repo_key: str, provider: str, event_header: str,
                                   body: bytes) -> bool:
    """Issue #6715：接入侧拦截 trigger_pipeline=false 建单的 issue_opened 回声。

    与 event_pipeline 派发入口共用同一标记读取；命中即不落 events，只写一条
    event_skipped 审计，避免默认场景在回声到达时被拉起。
    """
    try:
        from src.domains.runtime.vcs.adapter import normalize_event
        evt = normalize_event(body, event_header, provider or "gitcode")
        if evt.get("type") != "issue_opened":
            return False
        _num = _issue_opened_number(evt.get("payload") or {})
        if not _num:
            return False
        from src.domains.runtime.issues_center import is_issue_dispatch_suppressed
        if not is_issue_dispatch_suppressed(repo_key, f"#{_num}"):
            return False
        from src.api.event_store import append_skipped_event
        append_skipped_event(repo_key, "issue_opened", "trigger_pipeline_false",
                             detail=f"phase=ingress reason=trigger_pipeline_false issue=#{_num}",
                             issue_id=f"#{_num}")
        log.info(f"Webhook: issue_opened #{_num} suppressed — trigger_pipeline=false "
                 f"no-dispatch marker, repo={repo_key}")
        return True
    except Exception as _e:  # noqa: BLE001 - 判定失败不得阻断正常接入
        log.warning(f"Webhook: no-dispatch ingress check failed (allow-through): {_e}")
        return False


def _no_dispatch_skip_response(event_header: str, repo_key: str) -> dict:
    return {"status": "ok", "seq": 0, "inbox_id": "", "duplicate": False,
            "event_type": event_header, "skipped": "trigger_pipeline_false",
            "repo_key": repo_key, "message": "issue_opened suppressed (trigger_pipeline=false)"}


def _token_fingerprint(value: str) -> str:
    """验签日志用 token 指纹：sha256 前 12 位（不可逆），空值 → ``absent``。

    Issue #3897：`Webhook rejected: token mismatch for repo=...` 只有 repo，运维无法判断
    是「平台端 Secret 与 Grape 端配置不同」还是「请求根本没带 token」。两端各打指纹后，
    看一眼日志即可区分（相同 = 配置一致但比对失败的另一类问题；不同 = Secret 不一致；
    absent = 平台没带）。绝不打印明文（验收 C-3）。

    Issue #3750：指纹实现收敛到 `insight.webhook_rejects.token_fingerprint`——日志与落库
    （`grape_t_obs_webhook_rejects.token_fp/expected_fp`）必须是**同一套**口径，否则按日志查表会错配。
    本函数只保留薄包装（#3897 源级用例断言的是这个名字）。
    """
    from src.domains.insight.public import token_fingerprint
    return token_fingerprint(value)


def _reject_reason(token: str) -> str:
    """403 拒绝原因（`absent`/`mismatch`）：与落库口径共用 insight 侧唯一实现（Issue #3750）。"""
    from src.domains.insight.public import reject_reason
    return reject_reason(token)


def _record_webhook_reject(repo: str, provider: str, event: str, ip: str,
                           token: str, expected: str) -> None:
    """落一条拒绝事实（Issue #3750）。诊断链路任何异常都不得影响 403 返回。

    指纹/理由由 insight 侧统一计算（`record_webhook_reject`），本处只传原始值——
    避免「日志里算一套、落库里算另一套」导致按日志查表错配。
    """
    try:
        from src.domains.insight.public import record_webhook_reject
        record_webhook_reject(repo_key=f"{provider}:{repo}", provider=provider,
                              event=event, ip=ip, token=token, expected=expected)
    except Exception as e:  # noqa: BLE001 - 拒绝事实是诊断数据，403 语义优先
        log.debug(f"webhook reject ledger skipped repo={repo}: {e}")


# 请求侧 hook id 头名（各平台命名不一，按可能性从高到低；GitCode 实测多数不带头，
# 缺失时以 token 指纹区分 hook，日志里落 absent）
_HOOK_ID_HEADERS = (
    "x-gitcode-hook-id", "x-gitcode-hook", "x-gitee-hook-id", "x-gitlab-webhook-id",
    "x-github-hook-id", "x-hub-hook-id", "x-hook-id", "x-webhook-id",
)


def _header_get(headers, name: str) -> str:
    """大小写不敏感取头（headers 可能是 Starlette Headers、普通 dict 或小写 dict）。"""
    if headers is None:
        return ""
    for key in (name, name.lower(), "-".join(p.capitalize() for p in name.split("-"))):
        try:
            v = headers.get(key)
        except Exception:
            v = None
        if v:
            return str(v)
    try:  # 兜底：逐项小写比较（历史调用方传的是混合大小写 dict）
        for k, v in headers.items():
            if str(k).lower() == name and v:
                return str(v)
    except Exception:
        pass
    return ""


_HOOK_ID_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


def _clean_hook_id(value) -> str:
    """hook id 落日志前过滤控制字符/换行（payload 可被外部构造，防 Loki 行注入）。"""
    return _HOOK_ID_UNSAFE.sub("", str(value or ""))[:64]


def _webhook_hook_id(headers, payload: dict | None = None) -> str:
    """拒绝日志用 hook id：请求头优先 → payload（hook_id / hook.id）兜底 → ``absent``。

    Issue #3906：拒绝日志此前只有 repo 与 token 指纹。指纹能区分「两个不同的 token」，
    但运维还要知道**该保留哪一条 hook**——配合 `managed_hook=` 输出的平台记录
    id（`managed_repos.webhook_id`），一眼即可判断「哪条是平台建的、另一条该删」。
    """
    for name in _HOOK_ID_HEADERS:
        v = _header_get(headers, name).strip()
        if v:
            return f"header:{_clean_hook_id(v)}"
    if isinstance(payload, dict):
        for key in ("hook_id", "hookId"):
            v = payload.get(key)
            if v:
                return f"payload:{_clean_hook_id(v)}"
        hook = payload.get("hook")
        if isinstance(hook, dict):
            for key in ("id", "hook_id"):
                if hook.get(key):
                    return f"payload:{_clean_hook_id(hook.get(key))}"
    return "absent"


def _hook_id_label(cfg) -> str:
    """配置里的平台 hook id → 日志字段值（缺失/脏值 → ``absent``，绝不抛）。"""
    try:
        hid = (cfg or {}).get("webhook_id")
        return str(int(hid)) if hid else "absent"
    except (TypeError, ValueError, AttributeError):
        return "absent"


# 明文 token 比对头（token_compare 卡的真实凭据头名）与 HMAC 签名头；
# 用于把方言的 `signature mismatch` 归到 card 决定的 reason（Issue #3906 复审）。
_TOKEN_COMPARE_HEADERS = ("x-gitcode-token", "x-gitee-token", "x-gitee-signature",
                          "x-gitlab-token", "x-github-token")
_HMAC_SIGNATURE_HEADERS = ("x-hub-signature-256", "x-hub-signature")


def _verify_reject_reason(provider: str, reason: str, headers) -> str:
    """把方言验签失败的 reason 归到指标枚举（Issue #3906 复审 Required）。

    归因由平台卡的 `webhook_verify` 决定，不再按「reason 文案里有没有 signature」猜——
    Gitee 卡是 `token_compare`（明文密码比对，dialects.GiteeDialect 失败文案也叫
    "signature mismatch"），旧写法把它记成 `signature_mismatch`，值班会去查 HMAC，
    与本单「按 reason 分派」的目标相悖。

    - 缺凭据（方言 `missing*`）→ `missing_credentials`；
    - 卡 = `token_compare` 且请求带了 token 头 → `token_mismatch`（陈旧/不一致的 hook）；
    - 卡 = `token_compare` 但请求只带 HMAC 签名头（Gitee `X-Hub-Signature-256`）
      → `signature_mismatch`（真 HMAC 校验，不能记成 token）；
    - 其余（卡 = `hmac` / 卡未知）→ `signature_mismatch`。
    """
    if "missing" in str(reason):
        return "missing_credentials"
    verify = ""
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        verify = str(getattr(get_platform_card(provider), "webhook_verify", "") or "")
    except Exception:
        verify = ""
    if verify == "token_compare":
        if any(_header_get(headers, h) for h in _TOKEN_COMPARE_HEADERS):
            return "token_mismatch"
        if any(_header_get(headers, h) for h in _HMAC_SIGNATURE_HEADERS):
            return "signature_mismatch"
        return "token_mismatch"
    return "signature_mismatch"


def _is_repo_delete_event(event_header: str, payload: dict) -> bool:
    """识别 webhook 事件是否为仓库删除（Issue #340 触发路径二）。

    - GitCode：X-Gitcode-Event 头（如 repo.destroyed）或 body action；
    - GitHub：X-GitHub-Event=repository 且 action=deleted；
    - 兼容部分平台把 action 放在 body 顶层或 event 字段。
    """
    header = (event_header or "").strip().lower()
    if header in _REPO_DELETE_EVENT_HEADERS:
        return True
    # 头名含 repo/repository 且动词为删除/销毁（宽松匹配，防平台命名差异）
    if ("repo" in header or "project" in header) and (
            "delet" in header or "destroy" in header or "remove" in header):
        return True
    action = ""
    if isinstance(payload, dict):
        action = str(payload.get("action", "") or payload.get("event", "") or "").strip().lower()
    if header in ("repository", "repo", "project") and action in _REPO_DELETE_ACTION_EVENTS:
        return True
    return False


def _handle_repo_deleted(repo: str, provider: str, trigger_detail: str) -> dict:
    """仓库删除事件处理：级联清空平台内全部关联数据（Issue #340）。

    与平台侧"解除托管"等价：cascade_cleanup_repo_data + 移除 managed_repos。
    """
    from src.kernel.repo_key import to_repo_key
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data, RepoCleanupError
    from src.domains.mgmt import public as user_db

    repo_key = to_repo_key(repo, provider=provider)
    owner, _, repo_name = repo.partition("/")

    # 读取托管记录（清理前取 owner/repo 名，删除后即失效）
    _owner, _repo_name = owner, repo_name
    try:
        from src.domains.mgmt import public as _mg_pub_b939bc
        row = _mg_pub_b939bc.repo_owner_name_any(repo_key)
        if row and row[0] and row[1]:
            _owner, _repo_name = row[0], row[1]
    except Exception:
        pass

    try:
        stats = cascade_cleanup_repo_data(repo_key, _owner, _repo_name,
                                          trigger="webhook")
        log.info(f"Webhook repo-deleted: cascade cleanup {repo_key} done ({trigger_detail}): {stats}")
    except RepoCleanupError as e:
        # 事务已回滚；保留 managed 记录，等 owner 显式解除托管或上游再次投递
        log.warning(f"Webhook repo-deleted: cascade cleanup {repo_key} failed (rolled back, "
                    f"no automatic retry): {e}")
        return {"status": "cleanup_failed_retryable", "message": str(e)}

    try:
        user_db.remove_managed_repo(repo_key)
    except Exception as e:
        log.warning(f"Webhook repo-deleted: remove managed_repos {repo_key} failed: {e}")
    return {"status": "repo_deleted", "message": "repository deleted, cascade cleanup done"}


# Issue #5407：仓库改名 webhook —— 主动刷新（缓存 + 托管登记迁移）
_REPO_RENAME_ACTION_EVENTS = {"renamed"}


def _is_repo_rename_event(event_header: str, payload: dict) -> bool:
    """识别 webhook 是否为仓库改名（Issue #5407）。

    与 ``_is_repo_delete_event`` 同族判据：
    - GitHub：``X-GitHub-Event: repository`` + ``action=renamed``；
    - 平台把动词放进头名（``repo.renamed`` / ``project.renamed``）同样命中；
    - 头名是仓库族但动词在 body（GitCode 的 repo 事件）也认；
    - 其它事件（push / issue_comment / pull_request…）一律不误判。
    """
    header = (event_header or "").strip().lower()
    action = ""
    if isinstance(payload, dict):
        action = str(payload.get("action", "") or payload.get("event", "") or "").strip().lower()
    if ("repo" in header or "project" in header) and "rename" in header:
        return True
    _repo_family = "repo" in header or "project" in header
    if not _repo_family:
        return False
    return action in _REPO_RENAME_ACTION_EVENTS


def _handle_repo_renamed(payload: dict, provider: str) -> dict:
    """仓库改名事件处理：迁移托管登记并写「旧名→新名」缓存（Issue #5407）。

    顺序有讲究（Issue #5407 复审 F4）：
    1. **先迁移托管登记**（`migrate_repo_key`，与 #540 转仓同一条原子改写链路）——
       登记是 `REPO_KEY` 的主键来源，先写缓存后迁移会在失败时留下「注入新名、
       登记仍旧名」的并存窗口（凭据/登记按旧键，用户面按新名）；
    2. 迁移成功后才写 id 主键改名缓存，新名从此刻起对任务注入与上游请求生效；
    3. 迁移失败如实返回 ``rename_refresh_failed``，**不写缓存**：保持旧名一套口径，
       不阻断 webhook 入队（下一次旧名请求由上游 3xx 跟随路径继续自愈）。

    旧名只从 ``changes.repository.name.from``（owner 变更时再拼
    ``changes.repository.owner.from``）取——取不到宁可跳过，绝不猜（猜错会把别的
    仓库的登记改写掉）。
    """
    repo_obj = payload.get("repository") if isinstance(payload, dict) else None
    if not isinstance(repo_obj, dict):
        return {"status": "repo_renamed_skipped", "message": "missing repository object"}
    new_full = str(repo_obj.get("full_name") or "").strip()
    repo_id = str(repo_obj.get("id") or "").strip()
    if not new_full or "/" not in new_full:
        return {"status": "repo_renamed_skipped", "message": "missing repository.full_name"}

    changes = payload.get("changes") if isinstance(payload.get("changes"), dict) else {}
    change_repo = changes.get("repository") if isinstance(changes.get("repository"), dict) else {}
    old_name = ""
    for key in ("name", "full_name"):
        _val = change_repo.get(key)
        if isinstance(_val, dict):
            old_name = str(_val.get("from") or "").strip()
            if old_name:
                break
    if not old_name:
        return {"status": "repo_renamed_skipped",
                "message": "missing changes.repository.name.from"}
    if "/" in old_name:
        old_full = old_name
    else:
        _owner_change = change_repo.get("owner") if isinstance(change_repo.get("owner"), dict) else {}
        old_owner = str(_owner_change.get("from") or "").strip()
        if not old_owner:
            _owner_obj = repo_obj.get("owner") if isinstance(repo_obj.get("owner"), dict) else {}
            old_owner = str(_owner_obj.get("login") or "").strip()
        if not old_owner:
            return {"status": "repo_renamed_skipped", "message": "missing old owner"}
        old_full = f"{old_owner}/{old_name}"

    prov = str(provider or "").strip().lower()
    from src.kernel import repo_rename

    new_owner, _, new_repo = new_full.partition("/")
    old_repo_key = f"{prov}:{old_full}"
    result = {"status": "repo_renamed", "repo_key": f"{prov}:{new_full}",
              "old_repo_key": old_repo_key, "new_full_name": new_full}
    try:
        from src.kernel.repo_key import to_repo_key
        from src.kernel.repo_migrate import migrate_repo_key

        stats = migrate_repo_key(to_repo_key(old_repo_key), new_owner, new_repo,
                                 operator_id=0)
        result["migrated"] = stats
    except Exception as e:  # noqa: BLE001 - 登记迁移失败：不写缓存，留给旧名请求自愈
        log.warning(f"Webhook repo-renamed: refresh managed repo {old_repo_key} -> "
                    f"{prov}:{new_full} failed: {e}")
        result.update({"status": "rename_refresh_failed", "message": str(e)[:200]})
        return result

    # 登记已迁移成功，再让新名对外生效（避免「新名注入 + 旧登记」并存窗口）
    repo_rename.remember_rename(prov, repo_id, old_full, new_full, source="webhook")
    log.info(f"Webhook repo-renamed: {old_repo_key} -> {prov}:{new_full} refreshed "
             f"(id={repo_id or '-'}): {stats}")
    return result


from src.api.a2a_context import a2a_context_key as _a2a_context_key
from src.api.a2a_context import a2a_event_context_key as _a2a_event_context_key
from src.api.a2a_skip_nodes import (
    DEPLOY_TARGET_AGENTS as _DEPLOY_TARGET_AGENTS,
    REJECT_FORWARD_SKIP as _REJECT_FORWARD_SKIP,
    attach_skipped_nodes as _attach_skipped_nodes,
    build_skipped_nodes_notice as _build_skipped_nodes_notice,
    collect_node_terminal_states as _collect_node_terminal_states,
    compute_skipped_nodes as _compute_skipped_nodes,
    is_deploy_class as _is_deploy_class,
    is_legal_forward_skip as _is_legal_forward_skip,
)


def _has_active_a2a_event(repo_key: str, issue_id: str, agent_type: str,
                          scene_id: str | None = None, context_key: str = "",
                          degraded: dict | None = None) -> int:
    """Issue #587：A2A 去重判定键 = 「事件活跃(running/dispatched)」。

    仅同 issue + 同 agent_type 且事件仍处于活跃态才视为重复（返回该事件 seq）；
    事件已终态（completed/failed/cancelled）不阻断新交接（返回 0）。
    scene_id 提供时限定跨流水线目标场景。

    Issue #1667：额外引入 context_key（context/idempotency_key 维度）——
    - 未提供 context_key（旧调用方）→ 保持 #587 原语义，任何活跃事件都算重复；
    - 提供 context_key → 仅活跃事件上下文键相同（或历史行无上下文键）才判重复，
      不同上下文（不同 idempotency_key/context）放行，不再静默丢弃。

    Issue #3865：`events` 属 runtime 域，改走 `cursor_for("runtime")`。查询失败仍
    fail-open（返回 0，不因 DB 抖动全量阻断 A2A），但降级写入 `degraded` 供响应
    detail 透出——「查询失败」不再等价于「无重复」。
    """
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            if scene_id:
                c.execute(
                    "SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                    "AND event_type='a2a_event' AND status IN ('running','dispatched') "
                    "AND scene_id=? ORDER BY seq DESC LIMIT 1",
                    (repo_key, issue_id, scene_id))
                row = c.fetchone()
                return (row[0] if row else 0)
            c.execute(
                "SELECT seq, idempotency_key, payload FROM events "
                "WHERE repo_key=? AND issue_id=? AND agent_type=? "
                "AND event_type='a2a_event' AND status IN ('running','dispatched') "
                "ORDER BY seq DESC LIMIT 50",
                (repo_key, issue_id, agent_type))
            rows = c.fetchall() or []
        if not context_key:
            return (rows[0][0] if rows else 0)
        for _seq, _ik, _payload in rows:
            _row_key = _a2a_event_context_key(_ik or "", _payload or "")
            if not _row_key or _row_key == context_key:
                # 历史活跃事件无上下文键 → 无法区分，按旧语义保守判重复
                return _seq
        return 0
    except Exception as _de:
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=issue_id,
                           agent=agent_type, exc=_de, sink=degraded)
        return 0


def _active_a2a_event_seqs(repo_key: str, issue_id: str, agent_type: str,
                           scene_id: str | None = None,
                           degraded: dict | None = None) -> list:
    """同 Issue 同目标 agent 的全部活跃事件 seq（含 queued），可按场景收窄。

    Issue #1973 复审残留 2：入队阻塞集合此前只取最新一条活跃目标事件且未按场景
    收窄——多活跃会漏判（旧事件仍 running 时补派出第二份同 agent 任务），异场景
    活跃会过度阻塞本单排队。此处与 drain 的活跃语义（running/dispatched/queued）
    对齐，返回全部 seq；scene_id 提供时仅取本场景及历史无场景行，避免跨场景误拦。

    Issue #3865：同域读 + 降级标记——异常返回空列表时必须同时打 `dedup_unavailable`，
    否则「空集合 = 无阻塞」会被当成事实（静默 fail-open）。

    Issue #7083：阻塞集合必须完整——截断会丢掉较早的 running seq，令下游终态后
    drain 补派出第二份同 agent 任务（#1973 双跑）。查询靠
    ``events(repo_key, issue_id, agent_type, status)`` 复合索引收敛，不设上限。
    """
    _statuses = ("running", "dispatched", "queued")
    _scene = str(scene_id or "").strip()
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            _sql = (
                "SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                "AND event_type='a2a_event' AND agent_type=? "
                f"AND status IN ({','.join('?' for _ in _statuses)})")
            _params = [repo_key, issue_id, agent_type, *_statuses]
            if _scene:
                _sql += " AND (scene_id=? OR scene_id IS NULL OR scene_id='')"
                _params.append(_scene)
            _sql += " ORDER BY seq ASC"
            c.execute(_sql, tuple(_params))
            rows = c.fetchall() or []
        return sorted({int(r[0]) for r in rows if r and r[0]})
    except Exception as _ae:
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=issue_id,
                           agent=agent_type, exc=_ae, sink=degraded)
        return []


def _queued_a2a_events(repo_key: str, issue_id: str, agent_type: str,
                       degraded: dict | None = None) -> list:
    """Issue #1667：列出同 issue+agent 的排队 A2A 事件（status='queued'）。

    返回 [{"seq", "payload", "queue": {...}}]，供 queue 幂等复用与 force 取代使用。
    Issue #3865：`events` 属 runtime 域，改域读；失败与去重门禁同源标记。
    """
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT seq, payload FROM events WHERE repo_key=? AND issue_id=? "
                "AND agent_type=? AND event_type='a2a_event' AND status='queued' "
                "ORDER BY seq ASC",
                (repo_key, issue_id, agent_type))
            rows = c.fetchall() or []
    except Exception as _qe:
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=issue_id,
                           agent=agent_type, exc=_qe, sink=degraded)
        return []
    out = []
    for _seq, _raw in rows:
        _p = {}
        try:
            _p = json.loads(_raw or "{}")
        except Exception:
            _p = {}
        if not isinstance(_p, dict):
            _p = {}
        out.append({"seq": _seq, "payload": _p, "queue": _p.get("_a2a_queue") or {}})
    return out


def _cancel_superseded_queued_a2a(repo_key: str, issue_id: str, agent_type: str,
                                  context_key: str, reason: str,
                                  degraded: dict | None = None) -> list:
    """Issue #1667：force 下发后取消同上下文的旧排队记录，避免终态后重复派发。"""
    cancelled = []
    if not context_key:
        return cancelled
    for _item in _queued_a2a_events(repo_key, issue_id, agent_type, degraded=degraded):
        _p = _item["payload"]
        _row_key = _a2a_context_key(
            str(_p.get("idempotency_key") or ""), str(_p.get("context") or ""))
        if _row_key != context_key:
            continue
        try:
            from src.api.event_store import update_event_complete
            update_event_complete(_item["seq"], "cancelled",
                                  result=f"superseded by {reason}", exit_code=None)
            cancelled.append(_item["seq"])
            log.info(f"A2A: queued event cancelled (superseded by {reason}) seq={_item['seq']}")
        except Exception as _ce:
            log.warning(f"A2A: cancel superseded queued event failed seq={_item['seq']}: {_ce}")
    return cancelled


def _duplicate_a2a_original_refs(repo_key: str, existing_seq: int) -> dict:
    """Issue #729：duplicate_a2a 拦截时回查原事件的任务产物引用。

    返回 original_event 结构（seq / agent / status / issue_id / created_at +
    task_ref / result_ref），随拦截响应透传给调用方，下游可凭引用定位并续接
    原任务产物（task_id + query_path 轮询 / result 摘要）：
    - 原任务在途（queued/dispatched/running）→ result_ref.status=pending，
      仅 task_ref 可用于轮询（Spec：result pending 边界）；
    - 无关联任务 / 查询失败 → unavailable 显式标注，不阻断拦截响应本身。
    全部为新增可选字段，向后兼容。
    """
    from src.api.pipeline_status import (
        _UNAVAILABLE_RESULT_REF,
        _UNAVAILABLE_TASK_REF,
        load_segment_task_refs,
    )
    evt = {"seq": existing_seq, "agent": "", "status": "",
           "issue_id": "", "created_at": ""}
    # PR #2002 R2（Required）：events 属 runtime 域表，session_manager.db 在三库
    # 拓扑下必 1146 → agent/status/created_at 静默为空，违反 #729 引用契约。
    # 改走 cursor_for("runtime")；失败保留 unavailable 引用语义（拦截响应不阻断）。
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT agent_type, status, issue_id, created_at FROM events "
                "WHERE repo_key=? AND seq=? LIMIT 1",
                (repo_key, existing_seq))
            row = c.fetchone()
        if row:
            evt = {"seq": existing_seq, "agent": row[0] or "",
                   "status": row[1] or "", "issue_id": row[2] or "",
                   "created_at": row[3] or ""}
    except Exception as _re:
        try:
            from src.kernel import db_registry as _dbreg
            _route = _dbreg.route_of("runtime")
        except Exception as _rr:  # noqa: BLE001 - 仅日志字段
            _route = f"unavailable:{type(_rr).__name__}"
        log.warning(
            f"A2A #729: load original event failed seq={existing_seq}: "
            f"runtime domain read failed (route={_route} target_db=runtime "
            f"pid={os.getpid()} host={_host_label()}): {_re}")
    pair = (load_segment_task_refs([repo_key], [existing_seq]) or {}).get(existing_seq)
    if pair:
        evt["task_ref"] = pair[0]
        evt["result_ref"] = pair[1]
    else:
        evt["task_ref"] = dict(_UNAVAILABLE_TASK_REF)
        evt["result_ref"] = dict(_UNAVAILABLE_RESULT_REF)
    return evt


def _a2a_force_resend_hint() -> str:
    """Issue #1942：重复交办被门禁跳过后，一次成功重发的统一提示句。

    明确 force 的放置位置（顶层 ``force`` 与 ``payload.force`` 等价）与
    「更换 idempotency_key 无效」（幂等窗口键 = issue+scene+agent），
    避免调用方在断链恢复时反复试错。保留 ``force=true to dispatch immediately``
    关键子串，兼容既有日志检索与 runbook 引用。
    """
    return ("Use force=true to dispatch immediately — set it at the top level "
            '("force": true) or inside payload (payload.force=true); both are '
            "equivalent. Changing idempotency_key will not bypass this guard: "
            "the idempotency window key is issue+scene+agent.")


def _advance_a2a_issue_stage(repo_key: str, issue_number, agent_name: str,
                               context: str = "") -> None:
    """A2A 交办后把 Issue 归属推进到目标 agent（末节点 → pending_review）。

    Issue #1973（复审 c）：排队分支此前在 stage 推进之前直接返回，补派后 Issue
    归属可能仍停在阻塞的下游 agent，影响后续流水线路由。排队与直接派发共用本函数。
    """
    try:
        from src.api.session_store import get_issue_stage
        _stage_info = get_issue_stage(repo_key, f"#{issue_number}")
        _current_stage = _stage_info["stage"] if _stage_info else ""
        _pipeline_next = {}
        try:
            # Issue #2118：不能直读 configs/pipelines.json——组织等仓库级自定义场景
            # 只存在于 DB/场景市场，必须经 get_pipeline_config 并按 repo_key 解析。
            _pipeline_next = _scene_node_order(repo_key, issue_number)
        except Exception as _cfg_err:
            log.warning(f"A2A: pipeline next-node resolution failed: {_cfg_err}")
            _pipeline_next = {}
        _stage_order = list(_pipeline_next.keys())
    except Exception as _pe:
        log.warning(f"A2A: pipeline order check failed: {_pe}")
        return

    try:
        from src.api.session_store import set_issue_stage
        # Issue #51: 最后节点完成后不再自动 done，改为 pending_review 等待开发者审核
        _expected_next = _pipeline_next.get(_current_stage, "") if _pipeline_next else ""
        if agent_name == "done" or (_expected_next == "done" and agent_name not in (_stage_order or [])):
            _stage = "pending_review"
            log.info(f"A2A: last node completed → pending_review issue=#{issue_number} (awaiting user review)")
        else:
            # 不做跳步修正——agent 有权 A2A 到任意目标 agent（含回滚），
            # pipeline 顺序由 skill 逻辑保证，A2A 层不干预。
            _stage = agent_name if agent_name in ("vod", "issue", "coding", "qa", "sre", "pending_review", "done") else "issue"
        # Issue #1211 缺口 2（#2419 移植）：换用带通知的 set_issue_stage 包装——stage 真实变更为
        # pending_review（末节点完成等待人工审核）时同步触发待审核通知，
        # A2A context 作为审核点透传；其余语义与 set_issue_stage 一致。
        from src.domains.runtime.issues_center import set_issue_stage_with_pending_review_notify
        set_issue_stage_with_pending_review_notify(
            repo_key, f"#{issue_number}", _stage, agent_name, a2a_seq=None,
            review_points=(context or "").strip() or "流水线末节点已完成，请审核确认交付结果")
        log.info(f"A2A: issue_state updated issue=#{issue_number} stage={_stage} owner={agent_name}")
    except Exception as _e:
        log.warning(f"A2A: issue_state update failed: {_e}")


def _a2a_dedup_suggested_actions(agent_name: str, existing_seq: int = 0) -> list:
    """Issue #5339：同 issue+agent 活跃去重冲突的结构化恢复建议。

    调用方（CLI / Agent）一次即可读到「怎么恢复」；显式 queue=true 才入队，
    绝不隐式调度。``allow_queue`` 与 ``queue`` 同时用于接管 placeholder 场景。
    """
    _agent = agent_name or "<agent>"
    _existing = int(existing_seq or 0)
    return [
        {
            "action": "queue",
            "description": ("retry with queue=true to enqueue this handoff behind the "
                            f"active {_agent} event (existing_seq={_existing}); the queued "
                            "event is dispatched automatically after the active event "
                            "reaches a terminal state"),
            "params": {"queue": True},
            "expected_result": "skipped=queued, queued=true, queue_seq>0",
        },
        {
            "action": "allow_queue",
            "description": ("when the target node uses a takeover/placeholder dispatch, "
                            "also set allow_queue=true so the queued placeholder can be "
                            "claimed after the active event finishes"),
            "params": {"queue": True, "allow_queue": True},
            "expected_result": "skipped=queued",
        },
        {
            "action": "idempotency_key",
            "description": ("derive a stable idempotency_key from the source task id and "
                            "target agent (1-128 chars of [A-Za-z0-9_:.-]) so timeout/retry "
                            "reuses the same handoff instead of creating a duplicate"),
            "params": {"idempotency_key": f"<source_task_id>:{_agent}"},
            "expected_result": "same event seq returned or skipped=queued (safe retry)",
        },
    ]


def _duplicate_a2a_skip_response(agent_name: str, repo_key: str, existing_seq: int,
                                 reason: str = "active_a2a_event", source_seq: int = 0):
    """Issue #729：同 issue 同 agent 重复 A2A 的拦截响应体（含原任务产物引用）。

    Issue #1667：补充 queued=False / reason，明确与「排队」响应区分；
    existing_seq 恒指向被去重/排队的那个前序活跃事件 seq。
    Issue #1942：追加共用恢复提示句（force 位置 + 换 key 无效）。
    """
    return _a2a_skip_response(
        "duplicate_a2a", agent=agent_name, source_seq=source_seq,
        reason=reason,
        # A14: duplicate_a2a keeps the historical HTTP 200 (an idempotent
        # duplicate is "already dispatched", not a client error); the #4811
        # envelope still carries reason_code/retryable/queue for attribution.
        message=(f"same issue+agent stage already has a running a2a event "
                 f"(agent={agent_name}, existing_seq={int(existing_seq or 0)}); "
                 "this handoff was NOT dispatched. Retry with queue=true to queue it "
                 "behind the active event (returns skipped=queued). "
                 + _a2a_force_resend_hint()),
        detail={"existing_seq": int(existing_seq or 0)},
        extra={
            "queued": False, "existing_seq": existing_seq,
            "original_event": _duplicate_a2a_original_refs(repo_key, existing_seq),
        },
        suggested_actions=_a2a_dedup_suggested_actions(agent_name, existing_seq),
        dedup_reason_code="duplicate_active_event",
        mirror_message_to_detail=True)


def _a2a_idempotent_message(kind: str, agent_name: str, existing_seq: int,
                            existing_status: str) -> str:
    """Issue #6531：已登记/进行中 → 幂等成功文案（明确「已派发勿重试」）。"""
    _seq = int(existing_seq or 0)
    _state = str(existing_status or "unknown")
    _new_round_hint = " Only if a real new round is needed: " + _a2a_force_resend_hint()
    if kind == "active_dispatch":
        return (f"same issue+scene+agent already has an active a2a event "
                f"(agent={agent_name}, existing_seq={_seq}, status={_state}); this "
                "retry was treated as already dispatched and created no task — do NOT "
                "retry." + _new_round_hint)
    if kind == "duplicate_fingerprint":
        return (f"same issue+agent+payload fingerprint was already dispatched "
                f"(existing_seq={_seq}, status={_state}); this retry was treated as "
                "already dispatched and created no task — do NOT retry." + _new_round_hint)
    return (f"same issue+scene+agent handoff was already dispatched within the "
            f"idempotency window (agent={agent_name}, existing_seq={_seq}, "
            f"status={_state}); this retry was treated as already dispatched and "
            "created no task — do NOT retry." + _new_round_hint)


def _a2a_idempotent_dispatch_response(
        kind: str, *, repo_key: str, issue_number, agent_name: str,
        existing_seq: int, existing_status: str, detail: dict,
        extra: dict, message: str) -> JSONResponse:
    """Issue #6531：去重命中的「已登记/进行中」统一返回幂等成功（HTTP 200）。

    调用方据此判定「已派发、勿重试」：`handoff_result=ok` + `already_dispatched=true`
    + `retryable=false`，并回带原事件 `seq` / `existing_seq` / `existing_status`。
    不再输出 `ok=false` 与失败型 `skipped`——旧消费方仍可读 `dedup_reason` /
    `existing_seq` / `existing_status` 归因。
    """
    _seq = int(existing_seq or 0)
    _status = str(existing_status or "")
    _detail = dict(detail or {})
    _extra = dict(extra or {})
    _details = {
        **_detail,
        "already_dispatched": True,
        "existing_seq": _seq,
        "existing_status": _status,
        "reason_code": "already_dispatched",
        "dedup_kind": kind,
    }
    _content = {
        "status": "ok",
        "seq": _seq,
        "agent": agent_name,
        "ok": True,
        "handoff_result": HANDOFF_RESULT_OK,
        "source_seq": 0,
        "idempotent": True,
        "already_dispatched": True,
        "existing_seq": _seq,
        "existing_status": _status,
        "reason_code": "already_dispatched",
        "reason": message,
        "message": message,
        "detail": _detail,
        "details": _details,
        "retryable": False,
        "queue": False,
        "repo_key": repo_key,
        "dedup_kind": kind,
    }
    for _key in ("dedup_reason", "dup_of", "handoff_seq", "fingerprint",
                 "original_event", "active_event", "downstream_event",
                 "event_type", "stage_key", "pending_claim"):
        _val = _extra.get(_key)
        if _val not in (None, "", [], {}):
            _content[_key] = _val
            _details.setdefault(_key, _val)
    if _seq > 0:
        _content["event"] = _a2a_event_payload(
            _seq, _status, agent_name, f"#{issue_number}" if issue_number else "")
    else:
        # 无 seq 时（极短在途窗口，守卫已登记但事件尚未回填）保留 skipped 标记，
        # 避免仅读 skipped 的旧 CLI 把 seq=0 的幂等命中误判为「无事件失败」。
        _content["skipped"] = "already_dispatched"
    return JSONResponse(status_code=200, content=_content)


def _a2a_guard_skip_response(repo_key: str, issue_number, agent_name: str,
                             scene_id: str, kind: str, info: dict) -> JSONResponse:
    """Issue #1770：派发门禁统一跳过响应（留痕 + 短窗告警 + 结构化字段）。

    覆盖 downstream_running / duplicate_fingerprint / active_dispatch /
    cross_channel_active，以及兜底 duplicate_key；跳过路径先写 event_skipped
    再统计告警（跳过次数已落库，upcoming=0 避免重复计数）。
    """
    from src.api.a2a_dispatch_guard import (
        record_skip, detect_dispatch_storm, window_key as _guard_window_key)
    _seq = int((info or {}).get("seq") or 0)
    _wkey = _guard_window_key(issue_number, scene_id, agent_name)
    _extra = {"queued": False, "scene": scene_id, "window_key": _wkey}
    _resp_detail = {"existing_seq": _seq}
    _status = "ok"
    if kind == "downstream_running":
        _reason = f"downstream_running:{_seq}"
        _detail = (f"target={agent_name} downstream={info.get('agent', '')} "
                   f"seq={_seq} status={info.get('status', '')}")
        _resp_detail.update({"downstream_agent": info.get("agent", ""),
                             "status": info.get("status", "")})
        # Issue #1973：该分支只在「真实下游 running 且未声明 queue」时到达，
        # 必须显式返回「未入队」语义，不能以 status=ok + skipped + queued=false
        # 让调用方误以为已排队。queueable=true 提示唯一恢复路径 queue=true。
        _status = "not_queued"
        # Issue #4913（S3）：非合并重试分支不透传 dup_of/handoff_seq；
        # dedup_reason 标 active，区分「已有活跃执行」与「重复合并」。
        _extra.update(
            downstream_event=info, queueable=True, retry_with_queue=True,
            dedup_reason="active",
            action="retry_with_queue_true",
            message=f"same issue already has a running downstream event "
                    f"('{info.get('agent', '')}' seq={_seq}); this handoff was "
                    f"NOT queued and NOT dispatched. Retry with queue=true to "
                    f"queue it behind the blocking event. "
                    + _a2a_force_resend_hint())
    elif kind == "duplicate_fingerprint":
        _reason = f"duplicate_fingerprint:{_seq}"
        _detail = (f"target={agent_name} fingerprint={info.get('fingerprint', '')} "
                   f"existing_seq={_seq} dup_of={_seq} dedup_reason=fingerprint "
                   f"status={info.get('status', '')}")
        _resp_detail["status"] = info.get("status", "")
        _extra.update(
            existing_seq=_seq, fingerprint=info.get("fingerprint", ""),
            dup_of=int((info or {}).get("dup_of") or _seq or 0),
            handoff_seq=int((info or {}).get("handoff_seq") or _seq or 0),
            dedup_reason=str((info or {}).get("dedup_reason") or "fingerprint"),
            message="same issue+agent+payload fingerprint already dispatched within "
                    "the idempotency window; duplicate dispatch dropped (no second "
                    "task created). Use force=true to dispatch a new round. "
                    + _a2a_force_resend_hint(),
            original_event=_duplicate_a2a_original_refs(repo_key, _seq))
    elif kind == "active_dispatch":
        _reason = f"active_dispatch:{_seq}"
        _detail = (f"target={agent_name} scene={scene_id} active_seq={_seq} "
                   f"status={info.get('status', '')}")
        _resp_detail["status"] = info.get("status", "")
        _extra.update(
            existing_seq=_seq, active_event=info, dedup_reason="active",
            message=f"same issue+scene+agent already has an active a2a event "
                    f"(agent={agent_name}, existing_seq={_seq}); dispatch skipped to "
                    "avoid a duplicate idle run. Retry with queue=true to queue it "
                    "behind the active event (returns skipped=queued). "
                    + _a2a_force_resend_hint())
    elif kind == "cross_channel_active":
        # Issue #5119：同 Issue 同阶段已有 issue_updated/a2a 在跑（共用
        # event_active_guard 抢占），本路跳过并复用已有执行，不新建 runtime。
        _reason = f"cross_channel_active:{_seq}"
        _detail = (f"target={agent_name} stage={info.get('stage_key', '')} "
                   f"existing_seq={_seq} event_type={info.get('event_type', '')} "
                   f"status={info.get('status', '')}")
        _resp_detail.update({
            "status": info.get("status", ""),
            "event_type": info.get("event_type", ""),
            "stage_key": info.get("stage_key", ""),
        })
        # Issue #5119 P4：守卫 seq=0 = 已抢占但事件尚未回填（极短在途窗口），
        # existing_seq=0 不代表「无前序」，显式标注 pending 避免调用方误判。
        if _seq <= 0:
            _resp_detail["pending_claim"] = True
        _extra.update(
            existing_seq=_seq, active_event=info,
            stage_key=info.get("stage_key", ""),
            queueable=True, retry_with_queue=True, action="retry_with_queue_true",
            pending_claim=_seq <= 0,
            message=f"same issue+agent stage already has a running event from another "
                    f"trigger channel (issue_updated/a2a; agent={agent_name}, "
                    f"existing_seq={_seq}); duplicate dispatch skipped and the existing "
                    "execution is reused. Retry after it reaches a terminal state, or "
                    "retry with queue=true to queue it behind the blocking execution "
                    "(returns skipped=queued). "
                    + _a2a_force_resend_hint())
    else:
        _reason = f"duplicate_key:{_seq}"
        # Issue #4913（SPEC-2）：审计 detail 显式写入 dup_of/dedup_reason/fingerprint，
        # 让 event_skipped 可按 dup_of 检索并区分「120s 窗口去重」与「稳定指纹合并」。
        _dedup_reason = str((info or {}).get("dedup_reason") or "window")
        # Issue #4913（S3）：仅「重复合并重试」分支透传 dup_of/handoff_seq。
        _extra.update({
            "dup_of": int((info or {}).get("dup_of") or _seq or 0),
            "handoff_seq": int((info or {}).get("handoff_seq") or _seq or 0),
            "dedup_reason": _dedup_reason,
        })
        _detail = (f"target={agent_name} scene={scene_id} existing_seq={_seq} "
                   f"dup_of={_seq} dedup_reason={_dedup_reason} "
                   f"fingerprint={info.get('fingerprint', '')} "
                   f"existing_status={info.get('status', '')} "
                   f"created_at={info.get('created_at', '')}")
        _resp_detail["status"] = info.get("status", "")
        if info.get("fingerprint"):
            _resp_detail["fingerprint"] = info.get("fingerprint")
        _extra.update(
            existing_seq=_seq,
            message="same issue+scene+agent already dispatched within the "
                    "idempotency time window; duplicate dispatch dropped. "
                    + _a2a_force_resend_hint(),
            original_event=_duplicate_a2a_original_refs(repo_key, _seq))
    _queueable = kind in _A2A_QUEUEABLE_SKIPS
    if kind in ("downstream_running", "active_dispatch", "cross_channel_active"):
        _extra.setdefault("dedup_reason_code", "duplicate_active_event")
    _idempotent = kind in _A2A_IDEMPOTENT_DISPATCH_KINDS
    if _idempotent:
        _extra["message"] = _a2a_idempotent_message(
            kind, agent_name, _seq, str(_resp_detail.get("status", "") or ""))
    record_skip(repo_key, issue_number, agent_name, _reason, detail=_detail)
    detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    log.info(f"A2A #1770: dispatch skipped — issue=#{issue_number} agent={agent_name} "
             f"reason={_reason}")
    if _idempotent:
        # Issue #6531：已登记/进行中不是失败——按幂等成功回原事件，明确「勿重试」。
        return _a2a_idempotent_dispatch_response(
            kind, repo_key=repo_key, issue_number=issue_number, agent_name=agent_name,
            existing_seq=_seq, existing_status=str(_resp_detail.get("status", "") or ""),
            detail=_resp_detail, extra=_extra, message=_extra["message"])
    return _a2a_skip_response(
        kind, agent=agent_name, reason=_reason, status=_status,
        message=str(_extra.get("message", "") or ""),
        detail=_resp_detail, extra=_extra,
        # Issue #5339：可排队冲突附带结构化恢复建议，并镜像到 detail.message，
        # 让仅读 detail 的旧版 CLI 也能展示服务端可读原因（不再回落 request failed）。
        suggested_actions=(
            _a2a_dedup_suggested_actions(agent_name, _seq) if _queueable else None),
        dedup_reason_code=str(_extra.get("dedup_reason_code", "") or ""),
        mirror_message_to_detail=_queueable,
        # Issue #4811 复审：四类冲突子原因（downstream_running / active_dispatch /
        # duplicate_key / duplicate_handoff）统一 HTTP 409，调用方不再把「被门禁
        # 拦下」误判为 2xx 成功。
        status_code=409 if kind in _A2A_CONFLICT_SKIPS else 200,
        # Issue #4091：门禁跳过同样回结构化错误码 + 目标仓键，调用方无需靠 reason
        # 文案猜「是不是丢单了」；略过原因（duplicate_key / downstream_running /
        # active_dispatch）即 retry 语义，不需要改仓库键。
        error_code=a2a_gate_error_code(kind),
        repo_key=repo_key,
        # Issue #4811：downstream_running / active_dispatch 可排队 → queue=true
        # 仅作提示（显式 queue=true 才入队，绝不隐式调度）；三者都可重试。
        reason_code=_A2A_SKIP_REASON_CODES.get(kind, kind), retryable=True,
        queue=kind in _A2A_QUEUEABLE_SKIPS)


def _qa_verdict_dispatch_markers(gate: dict) -> dict:
    """Issue #5034 R2：coding 派发幂等键维度，仅在真实「按 verdict 派发」时落库。

    head_mismatch / live_head_unresolved 等 fail-open 分支的 verdict 并非本轮派发
    依据，写入会污染幂等键、后续可能误命中 dedupe。Issue #6909：新结论覆盖旧 pass
    的放行同属按 verdict 派发，幂等键取新结论 seq，同轮重试仍命中 dedupe。
    """
    if not isinstance(gate, dict):
        return {}
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        REASON_VERDICT_SUPERSEDED,
    )
    if str(gate.get("reason") or "") not in (
            "verdict_fail_dispatch", REASON_VERDICT_SUPERSEDED):
        return {}
    if str(gate.get("verdict") or "") not in ("pass", "fail"):
        return {}
    try:
        verdict_seq = int(gate.get("verdict_seq") or 0)
    except (TypeError, ValueError):
        verdict_seq = 0
    if verdict_seq <= 0:
        return {}
    return {"_qa_verdict_seq": verdict_seq,
            "_qa_verdict": str(gate.get("verdict") or ""),
            "_qa_verdict_head_sha": str(gate.get("verdict_head_sha") or ""),
            "_qa_verdict_live_head_sha": str(gate.get("live_head_sha") or "")}


def _qa_verdict_force_guidance() -> dict:
    """Issue #5270：qa_verdict 门禁拒绝响应里的 force 开关说明与合规边界。"""
    return {
        "switch": "force=true",
        "placement": ("顶层 force（body 顶层）或 payload.force=true，二者等价，"
                      "任一处为 true 即越过本门禁立即派发"),
        "usage": ("仅在确认本次交办不改代码（纯 rebase/squash/基线同步/门禁维护）"
                  "或已人工核实无需重新修复时才使用；正常工序交办优先在 payload 标注 "
                  "task_kind=procedure 或 context 明示『未引入任何代码改动』，"
                  "守卫会自动放行"),
        "boundary": ("force 只越过派发去重门禁，不改变 QA 结论、不修复真实 head 不一致，"
                     "也不代表 QA Required 已处理；不得用于掩盖未完成的代码修复，"
                     "滥用会重复派发 coding 代码修复"),
        "audit": ("force=true 越过本门禁时写审计留痕：a2a_force_handoff + "
                  "a2a_qa_verdict_force_bypass（含 verdict_seq/verdict_head/live_head）"),
    }


def _qa_verdict_procedure_hint() -> str:
    """Issue #5270：工序类交办的可读放行判据（拒绝响应里给出正路）。"""
    return ("纯 rebase/squash 等不改代码工序：在 payload 传 task_kind=procedure，"
            "或在 context 同时写明 rebase/squash 等工序且『未引入任何代码改动』，"
            "守卫在 QA pass + head 一致时直接放行，无需 force")


def _qa_verdict_reanchor_guidance() -> dict:
    """Issue #6406：显式 head_sha 重锚自愈路径（对齐判定以 worktree HEAD 为准）。"""
    return {
        "switch": "payload.head_sha=<worktree HEAD>",
        "placement": "payload.head_sha（也接受 worktree_head_sha / delivery_sha）",
        "usage": ("当 verdict=pass 且 worktree HEAD 与远端 PR head.sha 指向同一提交时，"
                  "在 payload 传 head_sha；守卫据此重锚对齐并放行"),
        "boundary": ("重锚只改变对齐判定锚点，不改变 QA 结论；锚点无法证明与远端 head "
                     "一致时 fail-open 放行并留断言日志，绝不静默派发过期代码"),
    }


def _qa_verdict_suggestion_request_qa_review(pr_number) -> dict:
    """Issue #6909：同 head 已有 pass 时，先让 QA 产出覆盖旧 pass 的新结论。"""
    return {
        "action": "request_qa_review",
        "params": {"agent": "qa",
                   "payload": {"pr_number": str(pr_number or ""),
                               "context": "同 head 复审：确认本轮是否出现新的 Required 发现"}},
        "description": ("同 head 已有 pass 结论；已发现新的 Required 时，先让 QA 在同一 "
                        "head 上产出一轮新结论"),
        "expected_result": ("QA 产出晚于旧 pass 的新 verdict；新结论含未解决 Required 时 "
                            "coding 交办放行（reason=qa_verdict_superseded_dispatch），"
                            "否则维持本拒绝"),
    }


def _qa_verdict_suggestion_reanchor() -> dict:
    return {
        "action": "reanchor_head",
        "params": {"payload": {"head_sha": "<worktree HEAD>"}},
        "description": ("worktree HEAD 与远端 PR head 指向同一提交时，用该提交显式"
                        "重锚对齐判定"),
        "expected_result": ("对齐即放行（reason=head_anchor_aligned_reanchor）；无法证明"
                            "一致时 fail-open 并留断言日志"),
    }


def _qa_verdict_suggestion_procedure() -> dict:
    return {
        "action": "procedure_dispatch",
        "params": {"payload": {"task_kind": "procedure"}},
        "description": "纯 rebase/squash/基线同步等不改代码的交办",
        "expected_result": ("放行（reason=qa_verdict_procedure_dispatch），不进入代码修复"
                            "去重阻断"),
    }


def _qa_verdict_suggestion_force() -> dict:
    return {
        "action": "force_dispatch",
        "params": {"force": True},
        "description": "人工确认本次交办无需重新代码修复时，越过本门禁立即派发",
        "expected_result": ("派发并写 a2a_force_handoff / a2a_qa_verdict_force_bypass 审计；"
                            "不改变 QA 结论、不代表 Required 已处理"),
    }


def _qa_verdict_suggestion_wait(existing_seq) -> dict:
    return {
        "action": "wait_existing",
        "params": {"existing_seq": int(existing_seq or 0)},
        "description": "同一轮 fail verdict 已派发过 coding",
        "expected_result": ("等待该 coding 事件到终态，由新一轮 QA 结论决定后续；同一轮不再"
                            "重复派发"),
    }


def _qa_verdict_suggestion_retry_qa() -> dict:
    return {
        "action": "retry_qa",
        "params": {"agent": "qa"},
        "description": "QA 会话被基础设施中断，不是审查结论",
        "expected_result": "重试 QA 会话（可重试，非审查失败）；coding 整改不派发",
    }


def _qa_verdict_suggestions(kind: str, gate_reason: str, pr_number,
                            existing_seq=0) -> list:
    """Issue #6909：qa_verdict 拒绝响应的可执行 suggestion（按分支给出正路）。

    每条含 action / params / description / expected_result，调用方无需读 --help
    或试错即可确定 force / task_kind 的适用条件。
    """
    if gate_reason == QA_INFRA_ERROR_RETRY_REASON:
        return [_qa_verdict_suggestion_retry_qa()]
    if kind == "dedupe":
        return [_qa_verdict_suggestion_wait(existing_seq),
                _qa_verdict_suggestion_force()]
    return [_qa_verdict_suggestion_request_qa_review(pr_number),
            _qa_verdict_suggestion_reanchor(),
            _qa_verdict_suggestion_procedure(),
            _qa_verdict_suggestion_force()]


def _a2a_qa_verdict_skip_response(repo_key: str, issue_number, agent_name: str,
                                  gate: dict, pr_number,
                                  source_seq: int = 0) -> JSONResponse:
    """Issue #5034：最新 QA verdict/head 对齐门禁命中响应（先留痕，再返回）。

    命中语义：
    - ``qa_verdict_head_aligned``：最新 verdict 通过且 head 与 PR 当前 head 一致，
      本轮 coding 复核已无必要；
    - ``qa_verdict_duplicate``：同一轮 verdict（fail）已派发过 coding，幂等键
      (repo, pr, head_sha, verdict) 命中；
    - ``qa_verdict_infra_error_retry``：最新 QA 会话被基础设施中断（Issue #6133），
      归一为可重试 infra_error，不按审查失败派发 coding 整改。

    Issue #5270：拒绝响应必须以结构化字段给出诊断（verdict_head / pr_live_head /
    aligned / criterion），并说明 force 开关的用法与合规边界，取代「只有裸错误码」。
    """
    from src.api.a2a_dispatch_guard import record_skip, detect_dispatch_storm

    kind = str((gate or {}).get("action") or "")
    gate_reason = str((gate or {}).get("reason") or "")
    verdict_seq = int((gate or {}).get("verdict_seq") or 0)
    verdict_head = str((gate or {}).get("verdict_head_sha") or "")
    live_head = str((gate or {}).get("live_head_sha") or "")
    verdict_issue = str((gate or {}).get("verdict_issue_number") or "")
    verdict_at = str((gate or {}).get("verdict_created_at") or "")
    _origin_extra = {"verdict_issue_number": verdict_issue,
                     "verdict_created_at": verdict_at}
    _force_guide = _qa_verdict_force_guidance()
    _procedure_hint = _qa_verdict_procedure_hint()
    response_detail = None
    # QA 复审：message/reason_code/retryable 属 _A2A_SKIP_RESERVED_KEYS，放 extra 会被
    # 过滤降级；infra 分支必须走关键字参数，才能透出可读文案与真实原因码。
    skip_message = ""
    skip_reason_code = ""
    skip_retryable = None
    _reanchor = _qa_verdict_reanchor_guidance()
    # Issue #6406：两枚比对 sha + 显式 head_sha 重锚自愈路径；adopted tip /
    # pushed commit 只作诊断回显，不参与判定。
    _anchor_extra = {
        "compared_head_sha": str((gate or {}).get("compared_head_sha") or verdict_head),
        "compared_live_head_sha": str((gate or {}).get("compared_live_head_sha") or live_head),
        "head_anchor": str((gate or {}).get("head_anchor_sha") or ""),
        "head_anchor_source": str((gate or {}).get("head_anchor_source") or ""),
        "adopted_tip_sha": str((gate or {}).get("adopted_tip_sha") or ""),
        "pushed_commit_sha": str((gate or {}).get("pushed_commit_sha") or ""),
        "reanchor": _reanchor,
    }
    # Issue #6909：拒绝响应统一带 conflict_reason（与 skipped/reason_code 同源）与
    # 可执行 suggestion；调用方无需读 --help 或试错即可确定 force/task_kind 前提。
    _suggestions = _qa_verdict_suggestions(
        kind, gate_reason, pr_number, int((gate or {}).get("existing_seq") or 0))
    if kind == "dedupe":
        reason = f"qa_verdict_duplicate:{verdict_seq}"
        skipped = "qa_verdict_duplicate"
        error_code = "A2A_QA_VERDICT_DUPLICATE"
        _existing = int((gate or {}).get("existing_seq") or 0)
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict={gate.get('verdict') or ''} "
                  f"head={verdict_head[:12]} existing_seq={_existing} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        criterion = ("同一轮 QA fail verdict（按 verdict_seq + head_sha）已派发过 "
                     "coding 代码修复，幂等键 repo+pr+head_sha+verdict 命中；"
                     "重复派发会被丢弃")
        extra = {"existing_seq": _existing,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": gate.get("verdict") or "",
                 "head_sha": verdict_head,
                 "verdict_head": verdict_head,
                 "pr_live_head": live_head,
                 "aligned": True,
                 "criterion": criterion,
                 "force": _force_guide,
                 "procedure_hint": _procedure_hint,
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_anchor_extra, **_origin_extra}
    elif gate_reason == QA_INFRA_ERROR_RETRY_REASON:
        reason = f"qa_verdict_infra_error_retry:{verdict_seq}"
        skipped = "qa_verdict_infra_error_retry"
        error_code = "A2A_QA_VERDICT_INFRA_ERROR"
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict=infra_error "
                  f"cause={gate.get('infra_cause') or '-'} "
                  f"duration={gate.get('infra_duration') if gate.get('infra_duration') is not None else '-'} "
                  f"reason_code={gate.get('infra_reason_code') or '-'} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        response_detail = {
            "verdict": QA_VERDICT_INFRA_ERROR,
            "reason_code": gate.get("infra_reason_code") or "",
            "cause": gate.get("infra_cause") or "",
            "signal": gate.get("infra_signal") or "",
            "duration": gate.get("infra_duration"),
            "retry_agent": "qa",
        }
        # 结构化字段保留在 extra/detail；契约键走关键字参数，避免被 reserved 过滤。
        skip_message = ("QA session was interrupted by infrastructure "
                        "(SIGHUP/sandbox_evict/exit_code=-1), not a review "
                        "verdict; coding remediation was NOT dispatched, retry QA.")
        skip_reason_code = gate.get("infra_reason_code") or ""
        skip_retryable = True
        extra = {"existing_seq": 0,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": QA_VERDICT_INFRA_ERROR,
                 "infra_cause": gate.get("infra_cause") or "",
                 "infra_signal": gate.get("infra_signal") or "",
                 "duration": gate.get("infra_duration"),
                 "next_step": "retry_qa",
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_origin_extra}
    else:
        reason = f"qa_verdict_head_aligned:{verdict_seq}"
        skipped = "qa_verdict_head_aligned"
        error_code = "A2A_QA_VERDICT_ALIGNED"
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict={gate.get('verdict') or ''} "
                  f"head={verdict_head[:12]} live_head={live_head[:12]} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        criterion = ("最新 QA 结论为 pass，且 verdict 依据的 head "
                     "(verdict_head) 与 PR 当前 live head 一致 → 该 head "
                     "已审完，默认不再派发 coding 代码修复（aligned=true）；"
                     "仅拒绝「代码修复去重」，编辑工序不在此列")
        extra = {"existing_seq": 0,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": gate.get("verdict") or "",
                 "head_sha": verdict_head,
                 "verdict_head": verdict_head,
                 "pr_live_head": live_head,
                 "aligned": True,
                 "criterion": criterion,
                 "force": _force_guide,
                 "procedure_hint": _procedure_hint,
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_anchor_extra, **_origin_extra}
    if gate_reason == QA_INFRA_ERROR_RETRY_REASON:
        message = skip_message
    else:
        # Issue #5270 复审：message 属 _A2A_SKIP_RESERVED_KEYS，放 extra 会被过滤降级
        # 为 reason 裸码；必须走 _a2a_skip_response 的 message 关键字参数才能透出可读
        # 文案。CLI `a2a handoff` 取 error→skipped→message，skipped 为裸码优先级更高，
        # 故补顶层可读 error 让 force/criterion/工序正路进可见文案（error 不在 reserved）。
        message = (f"{reason} — {criterion}. "
                   f"工序放行：{_procedure_hint}. "
                   f"重锚自愈：{_reanchor.get('switch')}（{_reanchor.get('placement')}）。 "
                   f"确需重派：{_force_guide.get('switch')}（{_force_guide.get('placement')}），"
                   f"仅越过派发去重门禁，不改 QA 结论、不修复真实 head 不一致，越界写审计留痕。")
        extra["error"] = message
    record_skip(repo_key, issue_number, agent_name, reason, detail=detail)
    try:
        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    except Exception as _se:
        log.warning(f"A2A #5034: storm detection failed: {_se}")
    log.info(f"A2A #5034: coding dispatch gated — issue=#{issue_number} "
             f"agent={agent_name} pr=#{pr_number} reason={reason} "
             f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
    return _a2a_skip_response(
        skipped, agent=agent_name, reason=reason, extra=extra,
        detail=response_detail, message=message,
        error_message=message, mirror_message_to_detail=True,
        reason_code=skip_reason_code, retryable=skip_retryable,
        details={"conflict_reason": skipped, "suggestion": list(_suggestions)},
        error_code=error_code, repo_key=repo_key, source_seq=int(source_seq or 0))


def _a2a_target_repo_skip_response(repo_key: str, issue_number, agent_name: str,
                                   gate: dict, source_seq: int = 0) -> JSONResponse:
    """Issue #6101：coding 派发前目标实现仓能力不匹配阻断响应（先留痕，再返回）。

    阻断语义：场景声明了与宿主仓分离的目标实现仓，Spec 声明的语言栈 / Affected
    Modules 在目标仓不存在（或探测失败无法证明匹配）→ fail-closed，不派发 coding。
    ``mismatch_action=fallback_issue`` 时以 ``target_repo_fallback_issue`` 提示回退
    issue 阶段补配置仓库。
    """
    from src.api.a2a_dispatch_guard import record_skip, detect_dispatch_storm

    reason = str((gate or {}).get("reason") or "target_repo_capability_mismatch")
    skipped = (reason if reason in ("target_repo_capability_mismatch",
                                    "target_repo_fallback_issue",
                                    "target_repo_requirements_unverified")
               else "target_repo_capability_mismatch")
    missing_langs = list((gate or {}).get("missing_languages") or [])
    missing_mods = list((gate or {}).get("missing_modules") or [])
    unverified_mods = list((gate or {}).get("unverified_modules") or [])
    target_repo = str((gate or {}).get("target_repo") or "")
    target_branch = str((gate or {}).get("target_branch") or "")
    if reason == "target_repo_requirements_unverified":
        hint = ("目标实现仓已声明，但 Spec 的 Affected Modules 为无法自动探测的描述性"
                "模块，无法证明目标仓具备所需能力。请在场景高级选项显式配置 "
                "required_languages / required_modules，或回到 issue 阶段补充目标实现仓"
                "配置后重试。")
    else:
        hint = ("目标实现仓缺少 Spec 声明的能力，未派发 coding。请检查场景高级选项 "
                "target_repo / required_languages / required_modules，或回到 issue 阶段"
                "补充目标实现仓配置后重试。")
    detail = (f"target={agent_name} target_repo={target_repo} "
              f"target_branch={target_branch} "
              f"missing_languages={','.join(missing_langs) or '-'} "
              f"missing_modules={','.join(missing_mods) or '-'} "
              f"unverified_modules={','.join(unverified_mods) or '-'}")
    # QA 复审：message 属 _A2A_SKIP_RESERVED_KEYS，放 extra 会被过滤降级为 reason 码；
    # 必须走 _a2a_skip_response 的 message 关键字参数才能透出可读英文说明。
    message = ("coding dispatch blocked: target implementation repo does not "
               "satisfy the Spec-declared language stack / affected modules "
               "(fail-closed, not dispatched).")
    extra = {
        "target_repo": target_repo,
        "target_branch": target_branch,
        "missing_languages": missing_langs,
        "missing_modules": missing_mods,
        "unverified_modules": unverified_mods,
        "requirements": (gate or {}).get("requirements") or {},
    }
    record_skip(repo_key, issue_number, agent_name, reason, detail=detail)
    try:
        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    except Exception as _se:
        log.warning(f"A2A #6101: storm detection failed: {_se}")
    log.info(f"A2A #6101: coding target-repo gate hit — issue=#{issue_number} "
             f"agent={agent_name} reason={reason} target={target_repo}")
    return _a2a_skip_response(
        skipped, agent=agent_name, reason=reason, extra=extra, hint=hint,
        message=message, mirror_message_to_detail=True,
        error_code="A2A_TARGET_REPO_CAPABILITY_MISMATCH",
        repo_key=repo_key, source_seq=int(source_seq or 0))


def _qa_review_retry_after_seconds() -> int:
    """Issue #5379：下游 coding 占用时建议的重试间隔（秒）。

    下游 coding 的剩余时长不可预知，默认 60s 给 Agent 一个可程序化等待的节拍，
    可用 ``A2A_QA_REVIEW_RETRY_AFTER_SECONDS`` 覆盖（非法值回退默认）。

    # 数值五源（架构闸 §9）：来源=本项目既有基线（本人已验证）。base
    # repo_bot_status.py:35-36 _PROBE_BACKOFF_SECONDS 缺省 60s（取上游 429
    # Retry-After 典型值，QA F2 已含 rationale 记录）——同项目、同语义（上游
    # 429 退避节拍）的真实同值先例，本值沿用 60s 保持仓内 Retry-After 口径一致。
    取 60s 为可程序化等待的重试节拍——小到不空转、大到跨过下游 coding 评审的
    典型步进。
    Five-source status: anchored to a verified prior baseline (repo_bot_status.py
    _PROBE_BACKOFF_SECONDS=60, arch gate §9).
    """
    raw = os.environ.get("A2A_QA_REVIEW_RETRY_AFTER_SECONDS", "")
    try:
        val = int(raw) if raw not in (None, "") else 60
    except (TypeError, ValueError):
        val = 60
    return max(1, val)


def _qa_review_same_head_force_guide(ctx: dict) -> dict:
    """Issue #6540：``qa_review_same_head_duplicate`` 拒绝响应的可执行 ``force`` 指引。

    入参为单条结构化上下文（``repository`` / ``issue_number`` / ``pr_number`` /
    ``agent`` / ``dedupe_reason`` / ``last_qa_seq`` / ``head_sha`` / ``round``），
    输出字段名、放置位置、可复制示例与命令、判重原因与合规边界，调用方一次即可
    正确重推，无需失败试错。force 只越过派发去重门禁，不改 QA 结论、不修复真实
    head 不一致。
    """
    repository = str(ctx.get("repository") or "").strip()
    issue_number = str(ctx.get("issue_number") or "").strip()
    pr_number = str(ctx.get("pr_number") or "").strip()
    agent = str(ctx.get("agent") or "qa").strip() or "qa"
    last_qa_seq = int(ctx.get("last_qa_seq") or 0)
    head_sha = str(ctx.get("head_sha") or "")
    round_number = int(ctx.get("round") or 0)
    reason = str(ctx.get("dedupe_reason") or "qa_review_same_head_duplicate")
    example_body = {
        "agent": agent,
        "force": True,
        "payload": {
            "repository": repository,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "context": "仅评论/登记类整改，未改代码，请同 head 复审",
        },
    }
    return {
        "field": "force",
        "switch": "force=true",
        "placement": ("顶层 force（body 顶层）或 payload.force=true，二者等价，"
                      "任一处为 true 即越过同 head 判重门禁立即派发"),
        "example": example_body,
        "command": ("grape a2a handoff --json '%s'" % json.dumps(
            example_body, ensure_ascii=False, separators=(",", ":"))),
        "reason": reason,
        "criterion": ("同一 (repo, pr, head_sha, round) 已有完成的 QA 结论"
                      + (f"（last_qa_seq={last_qa_seq}）" if last_qa_seq else "")
                      + "；若本次确为仅评论/登记类整改、未改代码，可在 context 显式"
                      "声明「评论类整改/登记类整改」或「未改代码+复审」由守卫自动放行，"
                      "或显式 force=true 越过"),
        "boundary": ("force 只越过派发去重门禁，不改变 QA 结论、不修复真实 head 不一致；"
                     "不得用于掩盖未完成的代码修复，否则会重复产出审查报告"),
        "audit": ("force=true 越过派发门禁时写审计留痕：a2a_force_handoff"
                  "（含 repo/issue/pr/agent/reason）"),
        "head_sha": head_sha,
        "round": round_number,
    }


def _a2a_qa_review_skip_response(repo_key: str, issue_number, agent_name: str,
                                 gate: dict, pr_number,
                                 repository: str = "") -> JSONResponse:
    """Issue #5132 / #5202：QA 复审幂等/延迟门禁命中响应（先留痕，再返回）。

    - ``qa_review_same_head_duplicate``：同 ``(repo, pr, head_sha, round)`` 已
      完成复审，重复触发不再产出审查报告、不再重复 A2A，直接复用既有结论；
    - ``qa_review_downstream_coding_active``：下游 coding 仍 running/queued，
      本次复审合并/延迟，待其终态或 head/轮次变更后再触发。

    Issue #5202：响应显式给出 ``duplicate / skip / downstream_running`` 标识与
    可执行指引（复用结论 / 新轮次键 / queue=true / retry_after），调用方无需
    靠字符串猜「是重复还是丢单」。

    Issue #6540：``qa_review_same_head_duplicate`` 响应附结构化 ``force`` 指引
    （字段名 / 放置位置 / 可复制示例 / 判重原因 / 合规边界），并在 hint 指明
    「仅评论/登记类整改、未改代码」的自动放行写法，调用方无需失败重试反推。
    """
    from src.api.a2a_dispatch_guard import record_skip, detect_dispatch_storm

    kind = str((gate or {}).get("action") or "")
    head = str((gate or {}).get("head_sha") or "")
    last_seq = int((gate or {}).get("last_qa_seq") or 0)
    cur_round = int((gate or {}).get("round") or 0)
    last_round = int((gate or {}).get("last_qa_round") or 0)
    last_key = str((gate or {}).get("last_qa_idempotency_key") or "")
    key_hit = bool((gate or {}).get("idempotency_key_hit"))
    last_status = str((gate or {}).get("last_qa_status") or "")
    down_seq = int((gate or {}).get("downstream_seq") or 0)
    down_status = str((gate or {}).get("downstream_status") or "")
    next_round = (cur_round or last_round) + 1
    if kind == "dedupe":
        skipped = "qa_review_same_head_duplicate"
        reason = f"qa_review_same_head_duplicate:{last_seq}"
        error_code = "A2A_QA_REVIEW_SAME_HEAD_DUPLICATE"
        detail = (f"target={agent_name} pr=#{pr_number} head={head[:12]} "
                  f"round={cur_round or last_round} last_qa_seq={last_seq} "
                  f"idempotency_key_hit={key_hit}")
        message = ("same (repo, pr, head_sha, round) already reviewed by QA; "
                   "duplicate review trigger dropped and existing conclusion reused.")
        extra = {
            "decision": "duplicate",
            "duplicate": True,
            "skip": True,
            "skip_kind": "duplicate",
            "dedupe_kind": "same_head_same_round",
            "downstream_running": False,
            "reuse_event_seq": last_seq,
            "reuse_conclusion": True,
            "action": "reuse_existing_qa_conclusion",
        }
        _force_guide = _qa_review_same_head_force_guide({
            "repository": repository,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "agent": agent_name,
            "dedupe_reason": reason,
            "last_qa_seq": last_seq,
            "head_sha": head,
            "round": cur_round or last_round,
        })
        extra["force"] = _force_guide
        _hint = (f"同一 (repo, pr, head_sha, round={cur_round or last_round}) 已有 QA "
                 f"结论（seq={last_seq}），直接复用即可、无需重复回帖；如需合法开启"
                 f"新一轮复测，请带新轮次键（如 ...-qa-r{next_round}）重发。若本次确为"
                 f"仅评论/登记类整改且未改代码：在 payload.context 显式声明「评论类整改/"
                 f"登记类整改」会自动放行；「未改代码」需与复审语义同现才放行。或按 "
                 f"force 字段显式重发：{_force_guide.get('command')}。")
        _retryable = False
        _queue = False
        _status = "ok"
    else:
        skipped = "qa_review_downstream_coding_active"
        reason = f"qa_review_downstream_coding_active:{down_seq}"
        error_code = "A2A_QA_REVIEW_DOWNSTREAM_ACTIVE"
        detail = (f"target={agent_name} pr=#{pr_number} head={head[:12]} "
                  f"round={cur_round or last_round} downstream_seq={down_seq} "
                  f"downstream_status={down_status}")
        message = ("downstream coding is still running/queued for this PR; "
                   "review trigger merged/deferred until it reaches a terminal "
                   "state or the PR head/round changes.")
        extra = {
            "decision": "defer",
            "duplicate": False,
            "skip": True,
            "skip_kind": "downstream_running",
            "dedupe_kind": "downstream_coding_active",
            "downstream_running": True,
            "reuse_event_seq": 0,
            "reuse_conclusion": False,
            "action": "retry_after_downstream_terminal",
        }
        _hint = ""
    extra.update({
        "pr_number": str(pr_number or ""),
        "head_sha": head,
        "round": cur_round,
        "last_qa_round": last_round,
        "last_qa_seq": last_seq,
        "last_qa_status": last_status,
        "last_qa_idempotency_key": last_key,
        "idempotency_key_hit": key_hit,
        "downstream_seq": down_seq,
        "downstream_status": down_status,
        "gate": qa_review_gate_markers(gate),
        "message": message,
    })
    if kind != "dedupe":
        # Issue #5379：拒绝路径必须给出可程序化解析的重试信号，避免 Agent 固定
        # 重试 3 次后放弃。retry_after 是节拍建议；blocking_seqs 精确定位全部
        # 下游 coding 占用；queue=true 可改为入队，前序终态后自动补派。
        _blocking = [int(s) for s in ((gate or {}).get("blocking_seqs") or [])
                     if int(s or 0) > 0]
        if down_seq and down_seq not in _blocking:
            _blocking.append(down_seq)
        _blocking = sorted(set(_blocking))
        extra.update({
            "queueable": True,
            "retry_with_queue": True,
            "retry_after": _qa_review_retry_after_seconds(),
            "blocking_seqs": _blocking,
            "blocking_event": {"seq": down_seq, "agent": "coding",
                               "status": down_status},
            "downstream_event": {"seq": down_seq, "agent": "coding",
                                 "status": down_status},
            "queued": False,
        })
        _retryable = True
        _queue = True
        _status = "not_queued"
        _hint = ("If the blocker is your own running event (source=self), pass "
                 "source_event_seq=<your event seq>; to wait programmatically use "
                 "queue=true (queued until the blocking coding event is terminal) "
                 "or retry after retry_after seconds/force=true for a legal re-review. "
                 "No duplicate comment is posted while waiting.")
    record_skip(repo_key, issue_number, agent_name, reason, detail=detail)
    try:
        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    except Exception as _se:
        log.warning(f"A2A #5132: storm detection failed: {_se}")
    log.info(f"A2A #5132: qa review gated — issue=#{issue_number} "
             f"agent={agent_name} pr=#{pr_number} reason={reason}")
    return _a2a_skip_response(
        skipped, agent=agent_name, reason=reason, extra=extra,
        error_code=error_code, repo_key=repo_key, status=_status,
        retryable=_retryable, queue=_queue, hint=_hint, message=message,
        idempotency_key=str((gate or {}).get("idempotency_key") or ""))


_A2A_SKIP_REASON_STATIC = {
    "task_cancelled": ("Issue #{issue_number} 的当前任务已被终止（task_status=cancelled），"
                       "A2A 已拒绝且未创建任务；如需继续请重新触发该环节"
                       "（重新派发任务），或由人工恢复任务后重试。"),
    "task_failed": ("Issue #{issue_number} 的当前任务已失败（task_status=failed），"
                    "A2A 已拒绝且未创建任务；请先排查失败原因并重新触发该环节，"
                    "或人工恢复任务后重试。"),
    "issue_closed": ("Issue #{issue_number} 已关闭（平台与 VCS 均为关闭），"
                     "A2A 已拒绝且未创建任务；如需继续请先重新打开该 Issue（reopen），"
                     "或新建 Issue 后再交办。"),
    "issue_status_drift": ("Issue #{issue_number} 平台状态与 VCS 状态不一致"
                           "（platform_status={platform_status},vcs_state={vcs_state}），"
                           "A2A 已拒绝且未创建任务；可带 force=true 重发，"
                           "或先恢复平台任务后重试。"),
    "issue_closed_prematurely": ("Issue #{issue_number} 在关联 PR 合入前即被关闭"
                                 "（issue_closed_prematurely），疑为创建 PR 阶段误关；"
                                 "A2A 已拒绝且未创建任务。请先重新打开该 Issue（reopen）后重试。"),
    "repo_mismatch": ("payload.repository 与 Issue 归属不一致："
                      "该 Issue 属于 {expected_repository}，本次收到 {actual_repository}；"
                      "请改用实际归属仓库重试。"),
    "not_in_scene": ("目标 Agent 不在当前场景流水线节点中，A2A 被拦截；"
                     "请确认场景已配置 {agent} 节点后重试。"),
    "target_scene_not_found": "目标场景不存在，跨流水线交办被拦截；请确认目标场景配置后重试。",
    "target_scene_not_in_repo": "目标场景未在本仓库应用，跨流水线交办被拦截；请先在场景中心将该场景应用到本仓库，或改用本仓库已有场景。",
    "target_scene_missing_node": "目标场景未配置对应节点，跨流水线交办被拦截；请确认目标场景配置后重试。",
    "duplicate_handoff": "目标场景已有进行中的同类交接事件，本次交办被判定为重复；请等待前序交接完成后再试。",
    "dispatch_failed": "跨流水线交办派发失败，事件未能启动；请稍后重试或检查运行节点状态。",
    "pr_subscription_a2a_disabled": "PR 订阅触发的 QA 仅做审查、不参与流水线流转，本次 A2A 已禁用；如需流转请从 Issue 流水线发起。",
    "sre_subscribed": "SRE 已订阅 PR 合并事件，该 A2A 交办视为重复；无需重复派发，已由订阅链路处理。",
}


# Issue #4811：失败响应统一 reason 枚举（机器可读子原因），与既有 `skipped` /
# `conflict_reason` 并行输出——`skipped` 保持历史字面量（旧消费方与帮助文档按它
# 判定），`reason_code` 给调用方做分支处置。四类 409 子原因：
#   agent_not_in_scene / node_disabled / skill_unresolvable（未挂 scene / 节点不可解析）
#   downstream_running / active_dispatch（可排队，queue=true 仅提示不隐式调度）
#   duplicate_handoff（跨场景重复交办）
_A2A_SKIP_REASON_CODES = {
    "not_in_scene": "agent_not_in_scene",
    "node_disabled": "node_disabled",
    "skill_unresolvable": "skill_unresolvable",
    "target_scene_not_found": "target_scene_unresolvable",
    "target_scene_missing_node": "target_scene_unresolvable",
    "downstream_running": "downstream_running",
    "active_dispatch": "active_dispatch",
    "duplicate_key": "duplicate_dispatch",
    # Issue #4811 复审：同 issue+agent 的活跃去重（可 queue=true 排队）与跨场景
    # duplicate_handoff（只能等前序/force）语义不同，不再共用 duplicate_handoff。
    "duplicate_a2a": "duplicate_dispatch",
    "cross_channel_active": "duplicate_dispatch",
    "duplicate_handoff": "duplicate_handoff",
    "already_taken_over": "already_taken_over",
    "agent_disabled": "agent_disabled",
    "forward_skip_rejected": "forward_skip_rejected",
    "processing_failed": "processing_failed",
    "event_store_failed": "event_store_failed",
    "repo_mismatch": "repo_mismatch",
    "task_cancelled": "task_cancelled",
    "task_failed": "task_failed",
    "issue_closed": "issue_closed",
    "issue_status_drift": "issue_status_drift",
    "issue_closed_prematurely": "issue_closed_prematurely",
    "pr_subscription_a2a_disabled": "pr_subscription_a2a_disabled",
    "sre_subscribed": "sre_subscribed",
    "dispatch_failed": "dispatch_failed",
}
"""跳过码 → 稳定 reason 枚举；未登记的码按原字面量透传（新增码不回退）。"""

_A2A_NON_RETRYABLE_SKIPS = {
    "not_in_scene", "node_disabled", "skill_unresolvable",
    "target_scene_not_found", "target_scene_missing_node",
    "task_cancelled", "task_failed", "issue_closed", "issue_status_drift",
    "issue_closed_prematurely", "repo_mismatch",
    "pr_subscription_a2a_disabled",
    "sre_subscribed", "forward_skip_rejected", "already_taken_over",
}
"""这些跳过原因需修正目标/单号/权限后才能重试，直接重试无意义。"""

_A2A_QUEUEABLE_SKIPS = {"downstream_running", "active_dispatch", "duplicate_a2a",
                        "cross_channel_active"}
"""可排队场景：响应 `queue=true` 仅作提示，绝不隐式调度（显式 queue=true 才入队）。

Issue #5119 P2：`cross_channel_active` 也支持显式 queue=true 排队（落 queued 行，
等持守卫的前序终态后由 drain 补派），避免跨流水线同 agent 的合法 handoff 被 409
硬拒断链。
"""

_A2A_IDEMPOTENT_DISPATCH_KINDS = {
    "duplicate_key", "active_dispatch", "duplicate_fingerprint",
}
"""Issue #6531：命中去重门禁时派发已达登记/进行中，按幂等成功返回而非失败。

这三类的语义是「同一个 handoff 已经在册」——completed 的窗口重复、同上下文的
活跃事件、同 payload 指纹。调用方据 `already_dispatched=true` + `retryable=false`
判定「已派发、勿重试」，不再从 `active_dispatch` / `duplicate_key` 的失败语义猜测。
不在此列的两类仍按失败/冲突处理：
- `downstream_running`：目标 handoff 尚未派发（被下游挡住），可排队等待；
- `cross_channel_active`：另一触发通道持有阶段守卫、复用其执行，本 handoff 并未派发，
  静默当作成功会丢掉合法交办，保留 #5119 的 409 + queue 语义。
"""

_A2A_CONFLICT_SKIPS = {
    # A14 (platform arch gate 2026-11-30, MR !2638): the legacy gate-skip
    # codes keep their historical HTTP 200 so existing clients that treat
    # 2xx as "already dispatched / skipped" do not break (downstream_running
    # / active_dispatch / duplicate_key / duplicate_a2a / duplicate_handoff /
    # target_scene_not_found / target_scene_missing_node / node_disabled /
    # skill_unresolvable all stay 200). Only the codes that were already
    # 409 on the weekly-13 baseline remain 409: the scene gate
    # (not_in_scene, see the explicit 409 at the call site) plus
    # already_taken_over and target_scene_not_in_repo, which pass explicit
    # status_code at their call sites. The 409 migration for the legacy
    # codes is deferred until grape-cli / agent templates read reason_code
    # instead of treating 4xx as failure (see MR Pending decisions).
    "not_in_scene",
    # Issue #5119：跨通道阶段门禁是新增硬冲突，命中即 409 + existing_seq，
    # 调用方应等待已有执行到终态后重试（继续沿用本周新码的 409 语义）。
    "cross_channel_active",
}
"""Issue #4811 envelope fields stay; legacy skip codes keep HTTP 200 per platform A14 ruling."""


def _repo_key_to_repository(repo_key: str) -> str:
    """repo_key（provider:owner/repo）→ 面向调用方的 owner/repo 形式。"""
    _key = str(repo_key or "")
    return _key.split(":", 1)[1] if ":" in _key else _key


def _a2a_skip_reason(skipped: str, *, issue_number=None, agent: str = "",
                     expected_repository: str = "",
                     actual_repository: str = "",
                     platform_status: str = "",
                     vcs_state: str = "") -> str:
    """Issue #2555：跳过码 → 中文可读原因（为什么被跳过 + 下一步怎么做）。

    只暴露调用方可理解的信息（单号/仓库/目标 Agent/双态状态），不含 token、内部
    路径、scene id 或节点清单。Issue #5990：``issue_status_drift`` 模板含
    ``{platform_status}``/``{vcs_state}`` 占位符，必须在此一并格式化，否则无 reason
    调用会原样返回花括号模板。
    """
    _template = _A2A_SKIP_REASON_STATIC.get(skipped)
    if not _template:
        return f"A2A 交办被跳过（{skipped}）；请根据 detail 定位原因后重试。"
    try:
        return _template.format(
            issue_number="" if issue_number is None else issue_number,
            agent=agent, expected_repository=expected_repository or "-",
            actual_repository=actual_repository or "-",
            platform_status=platform_status or "unknown",
            vcs_state=vcs_state or "unknown")
    except (KeyError, IndexError, ValueError):
        return _template


# Issue #5357：生命周期失败码 → 可执行恢复指引（机器可读 hint，补充中文 message）。
_A2A_LIFECYCLE_HINTS = {
    "task_cancelled": ("平台任务已终止；若 VCS Issue 仍 open（状态漂移），可带 force=true "
                       "重发，或先 grape issues resume 恢复任务后重试；真实关闭不可越过。"),
    "task_failed": ("先排查任务失败原因并重新触发该环节；或人工恢复任务后重试。"),
    "issue_status_drift": ("平台已是终态但 VCS Issue 仍 open（状态漂移）；可带 force=true "
                           "重发，或先 grape issues reopen 恢复平台状态后重试。"),
    "issue_closed": ("平台与 VCS 均为关闭（真实关闭）；先重新打开 Issue（reopen）或新建 "
                     "Issue 后再交办；不要对已关闭 Issue 原样重试。"),
    "issue_closed_prematurely": ("该 Issue 在关联 PR 合入前被提前关闭（疑为建 PR 阶段误关）；"
                                 "重新打开 Issue（reopen）后再交办，合入链路会继续。"),
}


def _a2a_lifecycle_hint(code: str) -> str:
    return _A2A_LIFECYCLE_HINTS.get(str(code or ""), "")


_A2A_SKIP_RESERVED_KEYS = (
    "status", "seq", "agent", "ok", "skipped", "reason", "detail", "message",
    "handoff_result", "source_seq",
    # Issue #4091：结构化上下文不得被调用方的同名 extra 静默覆盖。
    "error_code", "repo_key", "resolution_source", "idempotency_key",
    # Issue #4922：409/跳过响应必须透出可读原因、缺失字段与可执行提示。
    "error_message", "missing_fields", "hint", "example",
    # Issue #5357：失败码细分后回填的生命周期上下文只由构造器写。
    "task_status", "issue_state", "state_source",
    # Issue #4811：统一失败信封字段只由构造器写，extra 不得覆盖。
    "code", "reason_code", "retryable", "queue", "details",
    # Issue #5339：去重原因码与结构化恢复建议只由构造器写。
    "dedup_reason_code", "suggested_actions",
)


# Issue #4922：跨流水线交办的可复制样例（错误提示 / 帮助文本共用同一形状）。
# Issue #6438：样例与 mgmt 侧 405 重定向共用内核单点常量（含 carried_context），
# 避免两处各写一份 target_scene_id/target_node 而漂移。
from src.kernel.a2a_handoff_hint import (
    CROSS_PIPELINE_HANDOFF_EXAMPLE as _CROSS_PIPELINE_HANDOFF_EXAMPLE,
)

# Issue #4922：跨流水线跳过码 → 结构化错误码 / 需补齐的字段。
_CROSS_PIPELINE_SKIP_CONTRACT = {
    "target_scene_not_found": (A2A_TARGET_SCENE_NOT_FOUND, ["target_scene_id"]),
    "target_scene_not_in_repo": (A2A_TARGET_SCENE_NOT_IN_REPO, ["target_scene_id"]),
    "target_scene_missing_node": (A2A_TARGET_SCENE_MISSING_NODE, ["target_node"]),
}


def _cross_pipeline_missing_fields_detail(missing: list[str]) -> dict:
    """Issue #4922：跨流水线必填字段缺失 → 400 detail（指明字段 + 可复制样例）。"""
    _names = "、".join(missing)
    return {
        "code": 400,
        "error_code": A2A_MISSING_CROSS_PIPELINE_FIELDS,
        "error_message": f"跨流水线交办缺少必填字段：{_names}",
        "message": (f"missing payload.{_names.replace('、', ', payload.')}: "
                    "cross-pipeline handoff must name the target scene and node "
                    "(use POST /api/a2a for in-scene dispatch)"),
        "missing_fields": list(missing),
        "hint": ("请在 payload 同时提供 target_scene_id 与 target_node；"
                 "target_scene_id 为目标流水线 ID，target_node 为目标场景内起始节点"),
        "example": _CROSS_PIPELINE_HANDOFF_EXAMPLE,
    }


def _a2a_issue_has_merged_pr(repo_key: str, issue_number) -> bool:
    """Issue #6386：目标 Issue 是否存在真实 PR 合入证据。

    只认 events 表 VCS 权威的 ``pull_request_merged`` 事件；读失败按「未合入」
    处理（fail-closed），避免把人为关闭/提前误关当成已合入回落。
    """
    try:
        from src.domains.runtime.issues_center import _issue_has_merged_pr
        return bool(_issue_has_merged_pr(repo_key, issue_number))
    except Exception as exc:  # noqa: BLE001 - 读失败不得把未合入当合入
        log.debug(f"A2A #6386: merged-PR evidence probe failed "
                  f"repo={repo_key} issue=#{issue_number}: {exc}")
        return False


def _a2a_closed_issue_pending_review(
        block_code: str, issue_number, agent: str, pr_number,
        repository: str, task_status: str, issue_state: str,
        state_source: str, source_seq: int) -> JSONResponse:
    """Issue #6386：已合入 PR 且关联 Issue 关闭时的 A2A 派发回落出口。

    直接失败会让下游修复项静默丢失；这里显式回落为 pending_review 留证，响应
    detail 带证据、顶层 fallback 标明已回落，区分「交办成功」（ok）与「已回落
    留证」（pending_review）。原因/消息统一为回落语义，不复用拒绝文案。
    """
    evidence = {
        "issue_number": int(issue_number) if str(issue_number).isdigit() else str(issue_number),
        "pr_number": str(pr_number or ""),
        "repository": repository,
        "agent": agent or "",
        "block_code": block_code,
        HANDOFF_FALLBACK_FIELD: HANDOFF_RESULT_PENDING_REVIEW,
    }
    pending_reason = (
        f"Issue #{issue_number} 已关闭且关联 PR #{pr_number} 已合入："
        "A2A 未创建新任务，已回落 pending-review 留证；无需重新打开 Issue，"
        "可直接在对应 PR 评论继续。")
    hint = (
        "目标 PR 已合入且 Issue 已关闭。A2A 未创建新任务，已回落 pending-review "
        "留证；请确认修复项是否已随 PR 合入，或直接在对应 PR 评论中继续。")
    return _a2a_skip_response(
        block_code, agent=agent, source_seq=source_seq,
        reason=pending_reason, message=pending_reason,
        error_message=pending_reason,
        status=HANDOFF_RESULT_PENDING_REVIEW, status_code=200,
        retryable=False, queue=False,
        error_code=A2A_ISSUE_CLOSED,
        hint=hint,
        handoff_result=HANDOFF_RESULT_PENDING_REVIEW,
        extra={HANDOFF_FALLBACK_FIELD: HANDOFF_RESULT_PENDING_REVIEW},
        detail={HANDOFF_RESULT_PENDING_REVIEW: evidence},
        task_status=task_status, issue_state=issue_state,
        state_source=state_source)


def _a2a_skip_response(skipped: str, *, reason: str = "", detail: dict | None = None,
                       agent: str = "", source_seq: int = 0,
                       status: str = "ok", status_code: int | None = None,
                       message: str = "",
                       original_event: dict | None = None,
                       extra: dict | None = None,
                       error_code: str = "", repo_key: str = "",
                       resolution_source: str = "",
                       idempotency_key: str = "",
                       error_message: str = "",
                       missing_fields: list | None = None,
                       hint: str = "",
                       example: dict | None = None,
                       reason_code: str = "",
                       retryable: bool | None = None,
                       queue: bool | None = None,
                       details: dict | None = None,
                       suggested_actions: list | None = None,
                       dedup_reason_code: str = "",
                       mirror_message_to_detail: bool = False,
                       task_status: str = "",
                       issue_state: str = "",
                       state_source: str = "",
                       handoff_result: str = HANDOFF_RESULT_REJECTED) -> JSONResponse:
    """Issue #2555：A2A 跳过响应单点收口（只增不删，既有键保持原值）。

    统一补齐 ok=false + skipped + reason + detail；status/seq/agent/
    handoff_result/source_seq 与调用方原有键保持，extra 仅透传分支特有条目，
    不得覆盖契约字段（见 `_A2A_SKIP_RESERVED_KEYS`）。
    `status` 显式声明（默认 ok，not_in_scene 等历史分支显式传 skipped），
    避免调用方靠 extra 覆盖契约字段。

    Issue #4091：409（not_in_scene / 已在接管）与门禁跳过响应补
    `error_code` / `repo_key` / `resolution_source` / `idempotency_key`——
    调用方据此区分「重复/在途，无需改键重试」与「真的丢单」，也让 409 重试
    耗尽后**保留原始幂等键与理由**（不改写仓库键重派）。

    Issue #6871：``skipped`` 是封闭枚举（`src.kernel.a2a_skip_contract`）。未登记
    取值按失败信封收口——HTTP 500 + ``handoff_result=failed`` + ``retryable=true``，
    原始取值转存 ``detail.skipped_raw``，不再作为 skipped 透传（否则下游会把它当
    「无需派发」永久丢单）。
    """
    from src.kernel.a2a_skip_contract import (
        A2A_UNREGISTERED_SKIP_REASON, is_registered_skip_reason,
    )
    # Issue #6871：校验与输出共用去空白后的同一取值，避免带空白的登记码通过
    # 校验却以原值外放而违反 enum。
    skipped = str(skipped or "").strip()
    _detail = dict(detail or {})
    _unregistered_skip = not is_registered_skip_reason(skipped)
    if _unregistered_skip:
        _skipped_raw = str(skipped or "").strip()[:64] or "<empty>"
        log.error(
            f"[a2a-skip] unregistered skipped reason={_skipped_raw!r} "
            f"repo={repo_key or '-'} agent={agent or '-'}: fail-closed as failure")
        skipped = A2A_UNREGISTERED_SKIP_REASON
        status = "failed"
        status_code = 500
        handoff_result = HANDOFF_RESULT_FAILED
        retryable = True
        queue = False
        reason = f"unregistered a2a skip reason: {_skipped_raw}"
        reason_code = A2A_UNREGISTERED_SKIP_REASON
        error_code = "A2A_UNREGISTERED_SKIP_REASON"
        _detail.setdefault("skipped_raw", _skipped_raw)
    if not reason:
        reason = _a2a_skip_reason(
            skipped,
            issue_number=_detail.get("issue_number"),
            agent=agent,
            expected_repository=_detail.get("expected_repository", ""),
            actual_repository=_detail.get("actual_repository", ""))
    _reason_code = reason_code or _A2A_SKIP_REASON_CODES.get(skipped, skipped)
    if status_code is None:
        # Issue #4811：冲突类跳过（四类 409 子原因）默认 409，避免调用点漏传
        # 又退化成 2xx；非冲突跳过保持历史 200。
        status_code = 409 if skipped in _A2A_CONFLICT_SKIPS else 200
    if retryable is None:
        retryable = skipped not in _A2A_NON_RETRYABLE_SKIPS
    if queue is None:
        queue = skipped in _A2A_QUEUEABLE_SKIPS
    # Issue #4811：details 为 detail 的结构化副本（含子原因定位字段），供调用方
    # 按结构处置；既有 `detail` 键保持原值以兼容存量消费方。
    _details = dict(_detail)
    if details:
        _details.update(details)
    content = {
        "status": status, "seq": 0, "agent": agent,
        "ok": False, "skipped": skipped,
        "reason": reason, "detail": _detail,
        "code": int(status_code),
        "reason_code": _reason_code,
        "retryable": bool(retryable),
        "queue": bool(queue),
        "details": _details,
        "message": message or reason,
        "handoff_result": handoff_result,
        "source_seq": int(source_seq or 0),
    }
    if dedup_reason_code:
        content["dedup_reason_code"] = dedup_reason_code
    if suggested_actions:
        content["suggested_actions"] = list(suggested_actions)
    # Issue #6516：任何 409 冲突信封都必须把可读原因镜像进 detail。部分 CLI 只读
    # detail.message，顶层带 message 而 detail 缺失时仍退化为 "request failed"，
    # 调用方无法定位冲突类别。409 由显式 status_code 或冲突码默认产出，这里单点
    # 覆盖全部 409 分支，不依赖各调用点逐一传参。
    if mirror_message_to_detail or int(status_code) == 409:
        # 兼容仅解析 detail 的存量 CLI：把可读 message / 原因码 / 恢复建议同步进
        # detail，避免顶层已带 message 但调用方仍显示 "request failed"。
        _detail.setdefault("code", int(status_code))
        _detail.setdefault("message", content["message"])
        _detail.setdefault("reason_code", _reason_code)
        _detail.setdefault("retryable", bool(retryable))
        _detail.setdefault("queue", bool(queue))
        if suggested_actions:
            _detail.setdefault("suggested_actions", list(suggested_actions))
        _details.update(_detail)
    # Issue #5357：生命周期门禁失败时回填上下文，调用方无需回查 issues detail。
    if task_status:
        content["task_status"] = str(task_status)
    if issue_state:
        content["issue_state"] = str(issue_state)
    # Issue #6047：状态来源（vcs / platform_task）与生命周期上下文字段并列透出，
    # 调用方无需解析 detail 即可判断恢复路径。
    if state_source:
        content["state_source"] = str(state_source)
    if original_event:
        content["original_event"] = original_event
    if error_code:
        content["error_code"] = error_code
    if repo_key:
        content["repo_key"] = repo_key
    if resolution_source:
        content["resolution_source"] = resolution_source
    if idempotency_key:
        content["idempotency_key"] = idempotency_key
    # Issue #4922：跳过响应同样透出可读原因、缺失字段与可执行提示，调用方无需
    # 解析 body 长度/哈希，也不必反推历史事件。
    content["error_message"] = error_message or reason
    if missing_fields:
        content["missing_fields"] = list(missing_fields)
    if hint:
        content["hint"] = hint
    if example:
        content["example"] = example
    if extra:
        content.update(
            {k: v for k, v in extra.items() if k not in _A2A_SKIP_RESERVED_KEYS})
    return JSONResponse(status_code=status_code, content=content)


def _a2a_skip_binding_mismatch(exc, *, agent: str = "",
                               source_seq: int = 0) -> JSONResponse:
    """Issue #6820 A：name/skill_id 错档 → 结构化可重试拒绝（不落普通 failed）。

    与 ``ERROR_REPO_DISPATCH_BUSY`` 同口径：调用方据 ``retryable`` / ``error_code``
    判定为可重试派发错误，而不是把事件标成终态失败。
    """
    _error_code = getattr(exc, "error_code", "") or "SKILL_BINDING_MISMATCH"
    _retryable = bool(getattr(exc, "retryable", True))
    _details = {
        "binding_name": getattr(exc, "binding_name", ""),
        "skill_id": int(getattr(exc, "skill_id", 0) or 0),
        "row_skill_name": getattr(exc, "row_skill_name", ""),
        "package_root": getattr(exc, "package_root", ""),
        "obs_key": getattr(exc, "obs_key", ""),
    }
    return _a2a_skip_response(
        "skill_binding_mismatch", agent=agent, source_seq=source_seq,
        status="skipped", status_code=409,
        reason=str(exc)[:300],
        reason_code=_error_code, error_code=_error_code,
        retryable=_retryable, queue=False,
        details=_details, handoff_result=HANDOFF_RESULT_REJECTED,
        hint=("场景节点绑定的技能名与技能 id 指向不同技能（name/skill_id 错档）；"
              "请修正场景节点绑定，或让 payload.skill 与 payload.skill_id 一致后重试"))


def _a2a_event_store_failed_response(source_seq: int = 0, *, agent: str = "",
                                     detail: dict | None = None) -> JSONResponse:
    """Issue #4811：事件落库失败 500 统一走同一失败信封（可重试、不可排队）。

    与 skip/409/400 共用 ``_a2a_skip_response``，补齐 skipped/detail/agent，
    避免调用方需要按「裸 500」与「信封 409」两套形态解析。
    """
    return _a2a_skip_response(
        "event_store_failed", agent=agent, source_seq=source_seq,
        status="failed", status_code=500,
        reason="event store failed, retry A2A",
        detail=detail or {},
        retryable=True, queue=False,
        handoff_result=HANDOFF_RESULT_FAILED,
        hint="retry with the same idempotency_key, or verify via "
             "GET /api/a2a/status")


def _a2a_http_error(status_code: int, *, reason_code: str, message: str,
                    detail: dict | None = None, retryable: bool = False,
                    queue: bool = False, agent: str = "", source_seq: int = 0,
                    handoff_result: str = HANDOFF_RESULT_FAILED,
                    error_code: str = "") -> HTTPException:
    """Issue #4811：A2A 4xx/5xx 统一失败信封（HTTPException 形态）。

    FastAPI 默认把 ``detail`` 包在 ``{"detail": ...}`` 下；这里给异常打
    ``_grape_flat_envelope`` 标记，由 ``install_exception_handlers`` 的
    Starlette HTTPException handler **把同一批字段提升到顶层，同时保留
    ``detail`` 副本**——新调用方读顶层 ``code/reason_code``，老调用方仍可读
    ``detail.error_code``。
    """
    _detail = dict(detail or {})
    _detail.setdefault("code", int(status_code))
    _detail.setdefault("reason", reason_code)
    _detail.setdefault("reason_code", reason_code)
    _detail.setdefault("message", message)
    _detail.setdefault("retryable", bool(retryable))
    _detail.setdefault("queue", bool(queue))
    _detail.setdefault("details", dict(detail or {}))
    _detail.setdefault("handoff_result", handoff_result)
    _detail.setdefault("source_seq", int(source_seq or 0))
    if agent:
        _detail.setdefault("agent", agent)
    if error_code:
        _detail.setdefault("error_code", error_code)
    _exc = HTTPException(status_code=int(status_code), detail=_detail)
    setattr(_exc, "_grape_flat_envelope", True)
    return _exc


from src.kernel.db_registry import host_label as _host_label  # PR #2002 R2 Nit：收敛 kernel 单点


def _a2a_gate_degraded(flag: str, *, repo_key: str = "", issue_id: str = "",
                       agent: str = "", exc: BaseException | None = None,
                       sink: dict | None = None) -> dict:
    """Issue #3865：A2A 前置门禁读取失败 → 结构化告警 + 显式降级标记。

    旧行为是 `log.warning(...)` 后 `return 0` / `return []` / 继续派发——三库拓扑下
    `events` / `issue` 读不到时，调用方与运维都无法区分「确实没有活跃事件」与
    「查询失败」，重复派发因此不被拦截（静默 fail-open）。

    这里保留 fail-open 的派发语义（DB 抖动不阻断 A2A），但：
    ① WARNING 带 repo/issue/agent/路由/目标库/pid/host，运维可直接定位；
    ② 标记返回给调用方并入响应 detail（`dedup_unavailable` / `cancel_check_unavailable`）。
    """
    from src.kernel import db_registry as _dbreg

    try:
        _route = _dbreg.route_of("runtime")
    except Exception as _re:  # noqa: BLE001 - 路由标签本身失败也要给出原因
        _route = f"unavailable:{type(_re).__name__}"
    # PR #2002 R2（Optional）：拓扑标签（local/domain）只进日志，不并入响应 detail——
    # 对外仅保留业务语义标记 dedup_unavailable / cancel_check_unavailable，
    # 避免内部路由形态外泄（Spec 只定义这两枚标记）。
    marks = {flag: True}
    log.warning(
        f"A2A: {flag} gate degraded — runtime domain read failed: "
        f"repo={repo_key} issue={issue_id} agent={agent} route={_route} "
        f"target_db=runtime pid={os.getpid()} host={_host_label()}: {exc}")
    if sink is not None:
        sink.update(marks)
    return marks


_ENTITY_HEADERS = ("content-length", "content-type")


def _a2a_stamp_degraded(resp, degraded: dict | None):
    """Issue #3865：把门禁降级标记并入响应 `detail`（dict / JSONResponse 两态）。

    无降级时原样返回（不复制、不改写），保证既有响应对象语义零变化。
    PR #2002 R2（Critical）：重建 JSONResponse 时只透传非实体头——`content-length`
    是被打标前旧 body 的长度，直接复制会使「头里的长度 < 实际 body」，uvicorn
    抛 `RuntimeError: Response content longer than Content-Length`，客户端只收到
    截断 JSON。剔除 `content-length` / `content-type` 让 Starlette 按新 body 重算，
    其余自定义头原样透传。
    """
    if not degraded:
        return resp
    if isinstance(resp, JSONResponse):
        try:
            _raw = resp.body
            if isinstance(_raw, (bytes, bytearray, memoryview)):
                _raw = bytes(_raw).decode("utf-8")
            content = json.loads(_raw)
        except Exception as _e:  # noqa: BLE001 - 打标失败不得影响已生成响应
            log.debug(f"A2A: cannot stamp degraded detail: {_e}")
            return resp
        if not isinstance(content, dict):
            return resp
        detail = content.get("detail")
        if not isinstance(detail, dict):
            detail = {}
            content["detail"] = detail
        detail.update(degraded)
        _kept = {}
        for _hk, _hv in resp.raw_headers:
            _hk = _hk.decode("latin-1", "replace")
            if _hk.lower() in _ENTITY_HEADERS:
                continue
            _kept.setdefault(_hk, _hv.decode("latin-1", "replace"))
        return JSONResponse(status_code=resp.status_code, content=content,
                            headers=_kept)
    if isinstance(resp, dict):
        detail = resp.get("detail")
        if not isinstance(detail, dict):
            detail = {}
            resp["detail"] = detail
        detail.update(degraded)
    return resp


def _issue_repo_mismatch(repo_key: str, issue_number) -> str:
    """Issue #2555/#3055：归属正向证据反查（实现见 IssueRepoScope）。

    仅作为「仓库不匹配」的正向证据：本仓无该编号、**同 provider** 他仓存在才返回
    他仓 repo_key；调用方须先确认本仓不存在再调用（新单未同步/跨仓回填不误拒）。
    """
    from src.domains.runtime.a2a_repo_scope import IssueRepoScope
    return IssueRepoScope(repo_key).other_repo_with_issue(issue_number)


def _a2a_event_payload(seq, status, agent, issue_id, created_at=None) -> dict:
    """Issue #1691：统一 A2A 事件字段口径（seq/status/agent/issue_id[/created_at]），
    避免幂等、排队与并发回查等响应的 event 字面量再次漂移。"""
    payload = {
        "seq": seq,
        "status": status,
        "agent": agent,
        "issue_id": issue_id,
    }
    if created_at is not None:
        payload["created_at"] = created_at
    return payload


_A2A_TERMINAL_STATUSES = ("completed", "failed", "cancelled", "timeout")
# Issue #2741：这些终态不再永久占用幂等键，默认/force/queue 均可重派。
# 复用 event_store 的单一来源常量，避免两处集合后续新增状态时漂移。
_A2A_REPLAYABLE_STATUSES = REPLAYABLE_EVENT_STATUSES


def _force_round_idempotency_key(repo_key: str, base_key: str, existing_seq: int) -> str:
    """Issue #2248 / #2741：重派终态旧事件时派生新轮次幂等键。

    `(repo_key, idempotency_key)` 唯一索引要求新事件使用不同 key；以
    `-fr-<existing_seq>` 后缀派生，被占用时递增序号。基键按长度截断，
    满足 1-128 位键格式约束。派生逻辑统一收敛到 event_store。
    """
    from src.api.event_store import next_replay_idempotency_key
    return next_replay_idempotency_key(repo_key, base_key, existing_seq)


def _a2a_resolve_replay_successor(repo_key: str, existing: dict) -> dict:
    """Issue #2741：沿 payload.superseded_by_seq 找到最新一次重派尝试。

    旧终态事件被标记 superseded 后，同键幂等查询仍会先命中它。此处回溯重派链，
    让重复请求返回最新尝试（running/completed 不再重复派发；再次 failed 才继续重派）。
    """
    from src.api.event_store import find_event_by_seq
    _cur = existing or {}
    _seen = set()
    for _ in range(10):
        _seq = int(_cur.get("seq") or 0)
        if not _seq or _seq in _seen:
            break
        _seen.add(_seq)
        try:
            _p = json.loads(_cur.get("payload") or "{}")
        except Exception:
            _p = {}
        if not isinstance(_p, dict):
            break
        _next = int(_p.get("superseded_by_seq") or 0)
        if not _next:
            break
        _row = find_event_by_seq(repo_key, _next)
        if not _row:
            break
        _cur = _row
    return _cur


def _a2a_supersede_old_event(repo_key: str, old_seq: int, new_seq: int, reason: str) -> None:
    """Issue #2741：重派成功后把旧终态事件标记 superseded 留痕（失败不影响主流程）。"""
    if not old_seq or not new_seq:
        return
    try:
        from src.api.event_store import mark_event_superseded
        if mark_event_superseded(int(old_seq), superseded_by_seq=int(new_seq), reason=reason):
            log.info(f"A2A #2741: old event seq={old_seq} superseded by seq={new_seq}")
    except Exception as _se:
        log.warning(f"A2A #2741: mark superseded failed old={old_seq} new={new_seq}: {_se}")


def _a2a_idempotent_hit_response(existing: dict, *, agent_name: str,
                                 source_seq: int = 0, message: str = "",
                                 suggested_idempotency_key: str = "") -> JSONResponse:
    """Issue #544 L2 / #2248 / #2741：幂等键命中统一响应。

    返回原事件 seq/status/event，并补 `existing_status` / `replayable`，
    供调用方判定终态旧事件是否可重派（避免盲试）。Issue #2741：failed/cancelled/
    superseded 命中附带 `suggested_idempotency_key`（派生可用重派键）。
    """
    _seq = int(existing.get("seq") or 0)
    _status = str(existing.get("status") or "")
    return JSONResponse(status_code=200, content={
        "status": "ok", "seq": _seq, "agent": existing.get("agent_type") or agent_name,
        "idempotent": True, "handoff_result": HANDOFF_RESULT_OK,
        "source_seq": int(source_seq or 0),
        "existing_status": _status,
        "replayable": _status in _A2A_TERMINAL_STATUSES,
        "replayable_by_default": _status in _A2A_REPLAYABLE_STATUSES,
        "suggested_idempotency_key": suggested_idempotency_key or "",
        "message": message or "duplicate idempotency_key, existing event returned",
        "event": _a2a_event_payload(
            _seq, _status, existing.get("agent_type", ""),
            existing.get("issue_id", ""), existing.get("created_at", "")),
    })


def _queued_a2a_response(agent_name: str, issue_number, *, reason: str,
                         scene_id: str | None = None, existing_seq: int = 0,
                         blocking_seqs=None, queue_seq: int = 0,
                         message: str = "", downstream_event=None,
                         idempotent: bool = False,
                         source_seq: int = 0) -> JSONResponse:
    """Issue #1973 复审：A2A 排队响应统一组装，供下游排队与活跃去重两个分支复用。

    原先两个入队分支各自拼装「幂等复用 / 成功」响应（约 40 行近逐行重复），
    字段极易发散。此处集中输出 queued/queue_seq/event 等公共字段，按分支传入
    downstream_event / blocking_seqs / scene（仅下游排队分支需要）与 idempotent。
    Issue #2050：保留结构化 handoff_result/source_seq，契约字段不因排队分支丢失。
    """
    _content = {
        "status": "ok", "seq": 0, "agent": agent_name,
        "skipped": "queued", "queued": True,
        "handoff_result": HANDOFF_RESULT_OK, "source_seq": int(source_seq or 0),
        "reason": reason, "existing_seq": existing_seq,
        "queue_seq": queue_seq, "message": message,
        "event": _a2a_event_payload(
            queue_seq, "queued", agent_name,
            f"#{issue_number}" if issue_number else ""),
    }
    if idempotent:
        _content["idempotent"] = True
    if scene_id:
        _content["scene"] = scene_id
    if blocking_seqs is not None:
        _content["blocking_seqs"] = sorted({int(s) for s in blocking_seqs if s})
    if downstream_event is not None:
        _content["downstream_event"] = downstream_event
    # Issue #6407：排队响应同样回显批量汇总与逐条 seq+原因，口径与派发响应一致。
    from src.api.a2a_dispatch_rate_limit import build_summary
    _item = {"seq": int(queue_seq or 0), "status": "queued", "reason": reason}
    _content.setdefault("items", [_item])
    _content.setdefault("summary", build_summary([_item]))
    # Issue #6871：排队回执的 skipped=queued 必须落在封闭枚举（防御性收敛）。
    if _a2a_close_skip_enum(_content, path="queued"):
        return JSONResponse(status_code=500, content=_content)
    return JSONResponse(status_code=200, content=_content)


def _handoff_result_of(status: str, seq, skipped: bool = False) -> str:
    """Issue #2050：结构化 handoff 返回值归一（ok / failed / rejected）。

    - ok：事件已创建且派发成功（seq>0）；
    - rejected：门禁/权限/场景校验主动拒绝（未派发，属预期拦截）；
    - failed：派发链路失败（无引擎/事件落库失败/异常）。
    """
    if skipped:
        return HANDOFF_RESULT_REJECTED
    if str(status or "") == "failed":
        return HANDOFF_RESULT_FAILED
    try:
        if int(seq or 0) > 0:
            return HANDOFF_RESULT_OK
    except (TypeError, ValueError):
        pass
    return HANDOFF_RESULT_FAILED


def _a2a_close_skip_enum(content: dict, *, path: str = "") -> bool:
    """把直接构造响应里的 ``skipped`` 收敛进封闭枚举（Issue #6871）。

    与 ``_a2a_skip_response`` 同口径：登记取值去空白后回写；未登记取值按失败
    信封收口（``status=failed`` + ``handoff_result=failed`` + ``retryable=true``，
    原始值转存 ``detail.skipped_raw``）。返回是否已收口成失败，调用方据此选择
    HTTP 500 还是原状态码——直传路径不得再原样外放未登记取值。
    """
    if not isinstance(content, dict) or "skipped" not in content:
        return False
    from src.kernel.a2a_skip_contract import (
        A2A_UNREGISTERED_SKIP_REASON,
        normalize_skip_reason,
    )
    _raw = str(content.get("skipped") or "").strip()
    _normalized = normalize_skip_reason(_raw)
    if _normalized != A2A_UNREGISTERED_SKIP_REASON:
        content["skipped"] = _normalized
        return False
    _label = _raw[:64] or "<empty>"
    log.error(f"[a2a-skip] unregistered skipped reason={_label!r} "
              f"path={path or '-'}: fail-closed as failure")
    content["skipped"] = A2A_UNREGISTERED_SKIP_REASON
    content["ok"] = False
    content["status"] = "failed"
    content["handoff_result"] = HANDOFF_RESULT_FAILED
    content["retryable"] = True
    content["queue"] = False
    content["reason"] = f"unregistered a2a skip reason: {_label}"
    content["reason_code"] = A2A_UNREGISTERED_SKIP_REASON
    content["error_code"] = "A2A_UNREGISTERED_SKIP_REASON"
    _detail = content.get("detail")
    if not isinstance(_detail, dict):
        _detail = {}
    _detail.setdefault("skipped_raw", _label)
    content["detail"] = _detail
    return True


def _augment_a2a_dispatch_response(result, agent_name: str, issue_number,
                                   source_seq: int = 0, skipped_nodes=None):
    """Issue #1691：成功派发响应补 `event`（seq/status/agent/issue_id）。

    与幂等/排队响应口径一致，CLI 可直接读取下游派发状态，无需再猜 seq=0/ok 的语义。
    门槛以派发结果自身的 `seq>0` 为准：`run_a2a_dispatch` 在 auto-select 无引擎 /
    异常时会先 `_fail_event(seq)` 把已建事件置 failed，再返回 `{"status":"ok","seq":0}`，
    此时不得补 `event.status=running`，须保持与事件库真实状态一致。

    Issue #2792：`skipped_nodes` 非空时回传，调用方/前端无需再回查事件 payload；
    空集合不落键（与 payload 口径一致）。

    Issue #6871：`run_a2a_dispatch` 直传的 `skipped` 同样落在封闭枚举内；未登记取值
    收口为失败并改以 HTTP 500 返回，不随 dict 的 200 静默外放。
    """
    if isinstance(result, dict):
        result.setdefault("source_seq", int(source_seq or 0))
        if _a2a_close_skip_enum(result, path="run_a2a_dispatch"):
            return JSONResponse(status_code=500, content=result)
        result.setdefault("handoff_result", _handoff_result_of(
            result.get("status"), result.get("seq"), bool(result.get("skipped"))))
        _skipped = [str(n).strip() for n in (skipped_nodes or []) if str(n).strip()]
        if _skipped:
            result.setdefault("skipped_nodes", _skipped)
        # Issue #6407：逐条回显本次派发 seq+原因，并汇总 dispatched/queued/
        # cancelled/failed 计数（单次调用即一条，批量调用方按响应累加）。
        _st = str(result.get("status") or "").strip().lower()
        _skipped_reason = str(result.get("skipped") or "").strip()
        if _skipped_reason == "queued" or _st == "queued":
            _item_status = "queued"
        elif _st == "failed":
            _item_status = "failed"
        elif _st == "cancelled" or _st == "canceled":
            _item_status = "cancelled"
        elif _st == "ok" or _st == "dispatched":
            # status=ok 但 seq=0 表示派发无引擎/异常，事件已落 failed（见 _handoff_result_of），
            # 只有真正建出事件（seq>0）才算 dispatched，否则汇总会把失败记成成功。
            try:
                _has_seq = int(result.get("seq") or 0) > 0
            except (TypeError, ValueError):
                _has_seq = False
            _item_status = "dispatched" if _has_seq else "failed"
        else:
            _item_status = _st or "unknown"
        _item = {
            "seq": int(result.get("seq") or result.get("queue_seq") or 0),
            "status": _item_status,
            "reason": str(result.get("reason") or result.get("error")
                          or result.get("skipped") or "")[:300],
        }
        result.setdefault("items", [_item])
        from src.api.a2a_dispatch_rate_limit import build_summary
        # 事件驱动（plugin）路径在 listener 之前即返回，下游取消是事后收敛，无法出现在
        # 本次 HTTP 汇总里：故立即返回体的 cancelled 恒为 0，取消终态以事件 seq 状态为准。
        result.setdefault("summary", build_summary([_item]))
    if isinstance(result, dict) and result.get("status") == "ok":
        dispatch_seq = result.get("seq")
        if isinstance(dispatch_seq, int) and dispatch_seq > 0:
            result.setdefault("handoff_seq", dispatch_seq)
            result.setdefault("event", _a2a_event_payload(
                dispatch_seq, "running", agent_name,
                f"#{issue_number}" if issue_number else ""))
    return result


def _a2a_source_event_seq(session_info) -> int:
    """取 A2A 调用方（源事件）seq：会话 token 的 session_key=调用方任务 id → agent_tasks.event_seq。

    Issue #476：A2A 失败诊断需要"引用 seq"（触发本次交办的源事件 seq）。
    无 session / 无任务关联时返回 0（不阻断诊断写入）。
    """
    try:
        if session_info and session_info.get("session_key"):
            from src.kernel.session_manager import db_lock
            with db_lock:
                c = _runtime_db().cursor()
                c.execute("SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1",
                          (session_info["session_key"],))
                row = c.fetchone()
            if row and row[0]:
                return int(row[0])
    except Exception as e:
        log.warning(f"A2A: resolve source event seq failed: {e}")
    return 0


def _resolve_a2a_current_stage(repo_key: str, issue_number) -> str:
    """Issue #2792：读 A2A 交办「之前」的 Issue 阶段（跳步差集的起点）。

    必须在 `_advance_a2a_issue_stage` 之前调用——阶段一推进，起点就变成目标
    节点，差集恒为空，跳步就再也算不出来。读不到时返回空串（降级不标注）。
    """
    try:
        from src.api.session_store import get_issue_stage
        _st = get_issue_stage(repo_key, f"#{issue_number}")
        return str((_st or {}).get("stage") or "")
    except Exception as e:
        log.warning(f"A2A #2792: read stage for skipped_nodes failed: {e}")
        return ""


def _skipped_nodes_notice_timeout() -> float:
    """Issue #2792：提醒投递的硬超时（秒，env 可调，默认 5）。

    提醒是「异常路径的附加动作」，不能让一次无响应的 VCS 外呼把 A2A 交办拖住——
    Spec 要求失败不阻断，超时即按失败处理并告警。
    """
    try:
        return max(0.1, float(os.environ.get("GRAPE_A2A_SKIPPED_NOTICE_TIMEOUT", "5")))
    except (TypeError, ValueError):
        return 5.0


async def _notify_skipped_nodes(repo_key: str, repository: str, issue_number,
                                target_agent: str, skipped_nodes, scene_id: str = "",
                                source_seq: int = 0) -> bool:
    """Issue #2792：前向跳步的用户可见提醒（Issue 评论）。

    Spec 实现路径 3：`skipped_nodes` 非空时经既有 VCS 评论能力在 Issue 上提醒，
    **失败不阻断交办**（仅告警）。投递放到线程里执行 + 硬超时，避免阻塞事件循环；
    调用方 await 它，保证响应返回时提醒已发出或已判失败（不含"既没发也没报错"的窗口）。

    先判 bot 身份再投递：没有 bot token 就**不发**——否则一次异常交办会同步触发一次
    无凭据外呼（拖慢交办，且评论会挂到错误身份下）。这类降级只告警。
    """
    notice = _build_skipped_nodes_notice(
        issue_number, target_agent, skipped_nodes, scene_id=scene_id,
        seq=source_seq)
    if not notice:
        return False
    _bot_tok = ""
    try:
        from src.kernel.token_service import get_bot_identity_token
        _bot_tok = get_bot_identity_token(repo_key) or ""
    except Exception as e:
        log.warning(f"A2A #2792: resolve bot identity for notice failed "
                    f"issue=#{issue_number}: {e}")
    if not _bot_tok:
        log.warning(f"A2A #2792: skipped_nodes notice skipped (no bot identity) "
                    f"issue=#{issue_number} target={target_agent} skipped={skipped_nodes}")
        return False
    try:
        import asyncio as _aio
        from src.domains.runtime.pipeline.event_pipeline import _post_issue_comment_ledgered
        await _aio.wait_for(
            _aio.to_thread(
                _post_issue_comment_ledgered, repository or repo_key, str(issue_number),
                notice, _bot_tok, repo_key),
            timeout=_skipped_nodes_notice_timeout())
        log.info(f"A2A #2792: skipped_nodes notice posted issue=#{issue_number} "
                 f"target={target_agent} skipped={skipped_nodes}")
        return True
    except Exception as e:
        log.warning(f"A2A #2792: skipped_nodes notice failed issue=#{issue_number} "
                    f"target={target_agent} skipped={skipped_nodes}: {e}")
        return False


def _enqueue_a2a_queued(repo_key: str, issue_number, agent_name: str, *,
                        repository: str, account: str, pr_number, context: str,
                        carried_context, target_scene_id, engine_config,
                        ref_seq: int, idem_key: str, fingerprint: str,
                        context_key: str, existing_seq: int, reason: str,
                        runtime_id, backend: str, skill_name: str, skill_id,
                        skill_path: str, evt: dict, summary: str,
                        blocking_seqs=None, qa_verdict_markers=None,
                        compensation_info: dict | None = None) -> int:
    """Issue #1948 / #1973：A2A 排队事件统一落库，供「下游 running」与「活跃去重」两个入队分支复用。

    返回排队事件 seq：>0 = 新建；<0 = 幂等命中（绝对值即已有排队 seq）；0 = 落库失败。
    payload 结构（context/ref_seq/idempotency_key/_a2a_queue.dispatch 等）在此集中组装，
    避免两处队列语义日后漂移。

    ``blocking_seqs`` 为入队时全部阻塞前序（多个下游活跃事件 + 目标 agent 自身活跃
    事件）；drain/reconcile 必须等全部终态后才补派（#1973 复审 a/b）。缺省时回退为
    ``[existing_seq]``，保持 #1948/#1667 兼容。
    """
    from src.api.event_store import append_queued_a2a_event
    from datetime import datetime, timezone
    _title = ""
    try:
        from src.api.issues_center import _get_issue_title
        _title = _get_issue_title(repo_key, native_issue_number(issue_number)) or ""
    except Exception:
        pass
    if not _title:
        _title = f"A2A: {agent_name}"
    _blocking = []
    for _s in (blocking_seqs or []):
        try:
            _v = int(_s or 0)
        except Exception:
            _v = 0
        if _v > 0 and _v not in _blocking:
            _blocking.append(_v)
    if not _blocking:
        try:
            _existing_v = int(existing_seq or 0)
        except Exception:
            _existing_v = 0
        if _existing_v > 0:
            _blocking = [_existing_v]
    _blocking.sort()
    # Issue #6675：同 fingerprint 恒落成同一条幂等键，避免同一派发语义
    # 因显式键不同而各落一行、空键（NULL）绕过 events(repo_key, idempotency_key)
    # 唯一约束。派发 fingerprint 存在时即为该键；只有缺失时才用显式键兜底。
    _evt_payload = evt.get("payload") if isinstance(evt, dict) else {}
    _dispatch_fp = (str(_evt_payload.get("dispatch_fingerprint") or "").strip()
                    if isinstance(_evt_payload, dict) else "")
    _queue_idem = _dispatch_fp or str(idem_key or "").strip()
    _payload = {
        "repository": repository, "account": account,
        "issue_number": issue_number, "pr_number": pr_number,
        "context": context[:500],
        "carried_context": carried_context if (target_scene_id or carried_context) else {},
        "engine_config": engine_config if (target_scene_id or engine_config) else None,
        "ref_seq": ref_seq,
        "source_seq": ref_seq,
        "idempotency_key": _queue_idem,
        "fingerprint": fingerprint,
        "dispatch_fingerprint": _dispatch_fp,
        "queued": True,
        "_a2a_queue": {
            # existing_seq 保留兼容（取最早阻塞前序）；blocking_seqs 为全量约束。
            "existing_seq": (_blocking[0] if _blocking else existing_seq),
            "blocking_seqs": _blocking,
            "reason": reason,
            "enqueued_at": datetime.now(timezone.utc).isoformat(),
            "dispatch": {
                "runtime_id": runtime_id or 0,
                "backend": backend,
                "skill_name": skill_name,
                "skill_id": skill_id,
                "skill_path": skill_path,
                "evt": evt,
            },
        },
    }
    # Issue #5034 R2：排队后由 drain 补派，不经本门禁；必须把幂等键维度随队列
    # payload 透传，否则补派事件缺 _qa_verdict_seq，同轮重复触发仍会再派发。
    if qa_verdict_markers:
        _payload.update({k: v for k, v in qa_verdict_markers.items() if v})
    # Issue #5168：补发事件被排队时，结构化标记/源 seq/缺 PR 标识必须随队列
    # payload 落库，否则 drain 补派后会丢失补发语义（QA 二轮 Spec#2）。
    if compensation_info:
        _payload["compensated_by"] = compensation_info.get("compensated_by") or ""
        _payload["source_event_seq"] = int(
            compensation_info.get("source_event_seq") or 0)
        if compensation_info.get("source_pr_number_missing"):
            _payload["source_pr_number_missing"] = True
    return append_queued_a2a_event(
        repo_key, issue_id=f"#{issue_number}", agent_type=agent_name,
        title=_title, summary=summary, payload=_payload,
        context_key=context_key, idempotency_key=_queue_idem)


# Issue #514：非 POST 方法显式拒绝（405），防止落入 SPA catch-all 兜底返回 200 HTML，
# 误导健康探针/监控把 webhook 入口误判为成功。仅 POST 是合法的 webhook 入口方法。
_WEBHOOK_REJECTED_METHODS = ["GET", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]

# Issue #3580：通用 webhook 载荷上限（超限 413，不落库/不消费）。
# 取值来源（登记于 docs/issue-3580/measurements.md §4/§6）：
#   ① 方向约束：应用上限必须**低于**入口代理上限（仓内部署配置 `deploy/nginx-*.conf`
#      分别为 50m / 200m），否则超限请求在代理层就被 413，两处口径分裂；
#   ② 平台口径：GitHub 单次投递载荷硬上限 25MB（厂商文档），在册平台均不超过它；
#   ③ 与附件 200MB 上限无关：附件走独立上传通道，不经过本入口。
# 10MB 本身是**安全默认值**（25MB 的 40%，给流式解析留内存余量），不是实测值：
# 当前环境 inbox 表为空、无投递样本可量，定稿前调整请按 §4 待决策条目补测。
_WEBHOOK_MAX_BODY_BYTES = 10 * 1024 * 1024


@router.api_route("/webhook/gitcode", methods=_WEBHOOK_REJECTED_METHODS,
                  include_in_schema=False, name="gitcode_webhook_method_reject")
async def gitcode_webhook_method_reject():
    """非 POST 方法访问 /webhook/gitcode → 405 Method Not Allowed（Issue #514）。"""
    return JSONResponse(
        status_code=405,
        content={"code": 405, "message": "method not allowed: webhook endpoint accepts POST only"},
    )


def _webhook_repo_hint(body: bytes) -> str:
    """从载荷里尽力提取 repo 全名（5xx 落 last_error 用；失败返回空串）。"""
    try:
        payload = json.loads(body or b"")
    except Exception:  # noqa: BLE001 - 非法体不阻断失败落库
        return ""
    if isinstance(payload, dict):
        repo = payload.get("repository") if isinstance(payload.get("repository"), dict) else None
        if repo and repo.get("full_name"):
            return str(repo.get("full_name"))
        project = payload.get("project") if isinstance(payload.get("project"), dict) else None
        if project and project.get("path_with_namespace"):
            return str(project.get("path_with_namespace"))
    return ""


def _record_webhook_5xx(request: Request, body: bytes, exc: BaseException,
                        provider: str = "gitcode") -> None:
    """5xx 前把异常写进 inbox 行（Issue #4458 C 组；全局锁外短事务，失败吞掉）。"""
    if request.scope.get("webhook_failure_recorded"):
        return
    try:
        from src.domains.runtime.webhook_inbox import record_webhook_failure
        repo = _webhook_repo_hint(body)
        if not repo:
            return
        from src.kernel.repo_key import canonicalize_repo_full_name
        try:
            repo = canonicalize_repo_full_name(repo, provider) or repo
        except Exception:  # noqa: BLE001
            pass
        record_webhook_failure(
            repo_key=f"{provider}:{repo}", provider=provider,
            headers=dict(request.headers), body=body,
            error=f"{type(exc).__name__}: {exc!r}")
        request.scope["webhook_failure_recorded"] = True
    except Exception:  # noqa: BLE001 - 埋点绝不影响响应码
        pass


def _log_webhook_5xx(request: Request, exc: BaseException, reason: str = "") -> str:
    """路由**自行**返回 500 时的四项 ERROR 日志（Issue #4458 复审 Required-3）。

    这两条分支不抛异常 → 不进全局处理器，此前只有一条 warning，没有
    ``exc_type / exc_repr / request_id / 截断堆栈``。这里复用全局处理器的唯一实现
    （``exception_handlers.log_api_error``），日志前缀同为 ``API error (<path>)``，
    Loki 规则 ``API error (/webhook/gitcode)`` 因此对两条路径一视同仁。返回 request_id。
    """
    try:
        from src.api.exception_handlers import log_api_error
        return log_api_error(request, exc, reason=reason)
    except Exception:  # noqa: BLE001 - 日志失败不得改变响应码
        return str(request.scope.get("request_id") or "")


def _webhook_5xx_response(request: Request, body: bytes, exc: BaseException,
                          content: dict, *, reason: str) -> JSONResponse:
    """两条 500 分支的统一收尾：先 ERROR（四项字段）再落 inbox，最后带 request_id 返回。"""
    rid = _log_webhook_5xx(request, exc, reason)
    _record_webhook_5xx(request, body, exc)
    payload = {"code": 500, **(content or {})}
    if rid:
        payload["request_id"] = rid
    headers = {"X-Request-ID": rid} if rid else None
    return JSONResponse(status_code=500, content=payload, headers=headers)


async def _gitcode_webhook_impl(request: Request, body: bytes):
    # GitHub webhook 误入 /webhook/gitcode 时直接处理（不转发，body 已消费）
    gh_event = request.headers.get("X-GitHub-Event", "")
    if gh_event:
        log.info(f"GitCode webhook: GitHub event detected ({gh_event}), processing as GitHub webhook")
        return await _process_github_webhook(body, request.headers, request)

    token = request.headers.get("X-GitCode-Token", "")
    event_header = request.headers.get("X-Gitcode-Event", "unknown")

    # 记录来源 IP（用于排查 GitCode webhook IP 变更后防火墙/白名单问题）
    client_host = request.client.host if request.client else "unknown"
    xff = request.headers.get("X-Forwarded-For", "")
    xri = request.headers.get("X-Real-IP", "")
    log.info(f"Webhook: from ip={client_host}, xff={xff or 'none'}, xri={xri or 'none'}, "
             f"event={event_header}, body_size={len(body)}, token={'present' if token else 'absent'}")

    # 1. 解析事件体获取 repo 名
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        log.warning("Webhook: invalid JSON body")
        return JSONResponse(status_code=400, content={"code": 400, "message": "invalid body"})

    # Issue #3397：优先 repository.full_name（VCS 实际路径，大小写权威），
    # project.path_with_namespace 仅在缺失时回退（webhook 该字段可能被归一为全小写）。
    repo = ""
    if isinstance(payload.get("repository"), dict):
        repo = payload["repository"].get("full_name", "") or ""
    if not repo and isinstance(payload.get("project"), dict):
        repo = payload["project"].get("path_with_namespace", "") or ""

    if not repo:
        log.warning("Webhook: could not extract repo from payload")
        return JSONResponse(status_code=400, content={"code": 400, "message": "missing repository"})

    # Issue #3397：按已存登记回填权威大小写，避免全小写路径导致 managed_repos 查不到
    try:
        from src.kernel.repo_key import canonicalize_repo_full_name
        repo = canonicalize_repo_full_name(repo, "gitcode") or repo
    except Exception as e:
        log.warning(f"Webhook: canonicalize repo path failed (repo={repo}): {e}")

    log.info(f"Webhook: extracted repo={repo}")
    # Issue #3906：投递计数（比率告警的分母）——只数已解析出仓库的投递
    _webhook_metrics.record_delivery("gitcode")

    # 2. 用 repo 查 managed_repos 的预期 token
    # 扫雷⑦（中危④）：显式传 provider——跨平台同名仓不互串预期 token
    # Issue #699 四进程：经 GSB 读 mgmt 域（event 进程本地库无 managed_repos）
    # Issue #3906 复审：这里只读一次，token 与平台 hook id 同取，拒绝分支不再二次读。
    _wh_cfg = _webhook_config(repo, "gitcode")
    expected = str(_wh_cfg.get("webhook_token") or "")
    log.info(f"Webhook: expected_token={'found' if expected else 'none (unmanaged repo)'}")

    # 3. 未托管仓库拒绝：不在 managed_repos 的仓库不接收事件（防止幽灵 webhook / 无主事件 / 绕过校验）
    if not expected:
        # Issue #3750：与 403 同口径带 event/ip——unmanaged 404 同样要能脱离 request_id 定位来源
        # Issue #3906：再带 hook id（请求头/payload，缺失=absent），运维可定位该保留哪条 hook。
        log.warning(f"Webhook rejected: unmanaged repo={repo} event={event_header} "
                    f"hook={_webhook_hook_id(request.headers, payload)} "
                    f"ip={client_host} xff={xff or 'none'}")
        _webhook_metrics.record_reject("gitcode", "unmanaged")
        return JSONResponse(status_code=404, content={"code": 404, "message": "repository not managed"})

    # 4. token 对比验证（Issue #860：hmac.compare_digest 恒定时间比较，防时序侧信道）
    import hmac
    if not hmac.compare_digest(str(token), str(expected)):
        # Issue #3897：带两端指纹与来源 IP（不含明文），运维可直接定位 Secret 不一致。
        # Issue #3906：再带 hook id（请求头/payload，缺失=absent）与平台记录的 hook id，
        # 用于判断「该保留哪一条 hook、哪一条是陈旧副本」。
        # Issue #3750：再补 event/reason（absent=平台没带 token，mismatch=Secret 不一致），
        # 并落一条拒绝事实（速率告警 + (ip, token_fp) 反查残留旧 secret）。
        _reason = _reject_reason(token)
        # 字段名对齐 Issue #3750 验收（token_fp=实收 / expected_fp=期望）；值仍是
        # #3897 的 `sha256:<12>` 短指纹（不可逆、不含任何前缀）。
        log.warning(f"Webhook rejected: token mismatch for repo={repo} "
                    f"event={event_header} "
                    f"token_fp={_token_fingerprint(token)} "
                    f"expected_fp={_token_fingerprint(expected)} "
                    f"reason={_reason} "
                    f"hook={_webhook_hook_id(request.headers, payload)} "
                    f"managed_hook={_hook_id_label(_wh_cfg)} "
                    f"ip={client_host} xff={xff or 'none'}")
        _record_webhook_reject(repo, "gitcode", event_header, client_host, token, expected)
        # Issue #3906 复审 Optional：完全没带 token（`_reason=absent`）与「Secret 不一致」
        # 是两件事，分派到不同枚举——否则 `missing_credentials` 永不命中，值班按 reason
        # 会被派去查 Secret，而现场其实是平台侧没配 Secret。
        _webhook_metrics.record_reject(
            "gitcode", "missing_credentials" if _reason == "absent" else "token_mismatch")
        return JSONResponse(status_code=403, content={"code": 403, "message": "invalid webhook token"})

    log.info(f"Webhook: token OK, repo={repo}, event={event_header}")

    # Issue #340 触发路径二：仓库删除事件 → 级联清空平台内全部关联数据
    if _is_repo_delete_event(event_header, payload):
        result = _handle_repo_deleted(repo, "gitcode", f"event={event_header}")
        if result.get("status") == "repo_deleted":
            return JSONResponse(status_code=200, content=result)
        # Issue #4458 复审（Required-3）：这条分支自己返回 500、不进全局处理器，
        # 因此必须显式落四项 ERROR（exc_type/exc_repr/request_id/截断堆栈）再写
        # inbox last_error/attempts（占位行 upsert），否则失败现场只剩一条 warning。
        return _webhook_5xx_response(
            request, body, RuntimeError(f"repo delete failed: {result}"), result,
            reason="repo_delete_failed")

    # Issue #5407：仓库改名事件 → 写旧名→新名缓存并迁移托管登记（先持久化前处理，
    # 属平台自身身份刷新，不再进入流水线调度，避免无 Issue 上下文的事件空转）。
    if _is_repo_rename_event(event_header, payload):
        _rn_result = _handle_repo_renamed(payload, "gitcode")
        log.info(f"Webhook repo-renamed: repo={repo} provider=gitcode "
                 f"status={_rn_result.get('status')}")
        return JSONResponse(status_code=200, content=_rn_result)

    # 5. 处理事件 — 异步执行，立即返回 200 避免 GitCode webhook 超时 (503)
    import asyncio as _aio
    loop = _aio.get_event_loop()
    # Issue #6715：trigger_pipeline=false 的建单回声在接入侧直接跳过
    if _skip_no_dispatch_issue_opened(f"gitcode:{repo}", "gitcode", event_header, body):
        return _no_dispatch_skip_response(event_header, f"gitcode:{repo}")
    # Issue #3580/P3：先持久化再 200（入队失败 → 500 让上游重投）
    try:
        _enq = persist_webhook_event(f"gitcode:{repo}", "gitcode", event_header,
                                     body, dict(request.headers))
    except Exception as _e:
        log.warning(f"Webhook: enqueue failed repo={repo}: {_e}")
        # Issue #4458 复审（Required-3）：同上——四项 ERROR + 占位行落库，
        # 并在响应体/响应头带 request_id 便于与日志对账。
        return _webhook_5xx_response(
            request, body, _e,
            {"message": "event store failed, retry webhook"}, reason="enqueue_failed")
    log.info(f"Webhook: pipeline queued for repo={repo}, event={event_header}, "
             f"inbox={_enq.get('id')} duplicate={_enq.get('duplicate')}")
    return {"status": "ok", "seq": 0, "inbox_id": _enq.get("id"),
            "duplicate": bool(_enq.get("duplicate")),
            "event_type": event_header, "message": "event persisted"}


@router.post("/webhook/gitcode")
async def gitcode_webhook(request: Request):
    """接收 GitCode Webhook 事件（也兼容误入的 GitHub webhook）。

    Issue #4458 C 组：任何未处理异常在这里先落 inbox ``last_error``/``attempts``
    （全局锁外短事务），再抛给全局处理器返回 500——失败可回溯且日志可诊断。
    """
    body = await request.body()
    try:
        return await _gitcode_webhook_impl(request, body)
    except Exception as exc:
        _record_webhook_5xx(request, body, exc, provider="gitcode")
        raise


@router.post("/webhook/github")
async def github_webhook(request: Request):
    """接收 GitHub Webhook 事件"""
    body = await request.body()
    return await _process_github_webhook(body, request.headers, request)


async def _process_github_webhook(body: bytes, headers, request: Optional[Request] = None) -> dict:
    """GitHub Webhook 核心处理逻辑（body 已消费，直接传入）。

    `request` 可选：路由入口传入后即可拿到 `client.host`，使 403/404 日志与
    `grape_t_obs_webhook_rejects.ip` 与 GitCode 入口同口径（否则该列恒空、无法按来源反查残留 hook）。
    直接调用的测试/内部路径不传时退化为空 IP（行为与改造前一致）。
    """
    event_header = headers.get("X-GitHub-Event", "unknown")

    client_host = ""
    xff = ""
    if request is not None:
        client_host = request.client.host if request.client else "unknown"
        xff = request.headers.get("X-Forwarded-For", "") or ""
    log.info(f"GitHub Webhook: event={event_header}, body_size={len(body)}")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        log.warning("GitHub Webhook: invalid JSON body")
        return JSONResponse(status_code=400, content={"code": 400, "message": "invalid body"})

    repo_obj = payload.get("repository", {})
    repo = repo_obj.get("full_name", "") if isinstance(repo_obj, dict) else ""
    if not repo:
        log.warning("GitHub Webhook: could not extract repo from payload")
        return JSONResponse(status_code=400, content={"code": 400, "message": "missing repository"})

    log.info(f"GitHub Webhook: extracted repo={repo}, event={event_header}")
    _webhook_metrics.record_delivery("github")

    # Issue #699 四进程：经 GSB 读 mgmt 域；Issue #3906 复审：一次读拿 token + hook id
    _wh_cfg = _webhook_config(repo, "github")
    expected = str(_wh_cfg.get("webhook_token") or "")

    if not expected:
        # Issue #3750：404 与 403 同口径带 event/ip（request 传入后本入口同样有来源 IP）
        # Issue #3906：再带 hook id（请求头/payload，缺失=absent）。
        log.warning(f"GitHub Webhook rejected: unmanaged repo={repo} event={event_header} "
                    f"hook={_webhook_hook_id(headers)} "
                    f"ip={client_host} xff={xff or 'none'}")
        _webhook_metrics.record_reject("github", "unmanaged")
        return JSONResponse(status_code=404, content={"code": 404, "message": "repository not managed"})

    # GitHub webhook 验证（安全加固）：至少提供一种凭据且校验通过才放行。
    # - X-Hub-Signature-256 存在 → 校验 HMAC-SHA256（失败 403）
    # - 否则 X-GitHub-Token 必须存在且与仓库密钥一致（失败 403）
    # - 两者皆缺 → 401 拒绝，绝不进入流水线调度
    import hashlib, hmac
    signature = headers.get("X-Hub-Signature-256", "")
    token_header = headers.get("X-GitHub-Token", "")
    if not signature and not token_header:
        log.warning(f"GitHub Webhook rejected: missing signature & token for repo={repo} "
                    f"hook={_webhook_hook_id(headers)}")
        _webhook_metrics.record_reject("github", "missing_credentials")
        return JSONResponse(status_code=401, content={"code": 401, "message": "missing signature or token"})
    if signature:
        computed = hmac.new(expected.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(f"sha256={computed}", signature):
            # Issue #3750：签名类拒绝不是 token 比对，不落 token 指纹行，但同样要能定位事件来源
            # Issue #3906：再带 hook id，用于定位平台侧是哪条 hook 投递失败。
            log.warning(f"GitHub Webhook rejected: signature mismatch for repo={repo}, "
                        f"event={event_header}, ip={client_host}, body_size={len(body)} "
                        f"hook={_webhook_hook_id(headers)} "
                        f"secret_source={_wh_cfg.get('webhook_secret_source') or 'unknown'}")
            _webhook_metrics.record_reject("github", "signature_mismatch")
            return JSONResponse(status_code=403, content={"code": 403, "message": "invalid signature"})
    else:
        if not hmac.compare_digest(str(token_header), str(expected)):
            # Issue #3750：补 event/reason 并落拒绝事实（与 GitCode 同口径，ip 本入口不可得）
            # Issue #3906：再带 hook id 与平台记录的 hook id，用于判断该保留哪条 hook。
            _reason = _reject_reason(token_header)
            log.warning(f"GitHub Webhook rejected: token mismatch for repo={repo} "
                        f"event={event_header} "
                        f"token_fp={_token_fingerprint(token_header)} "
                        f"expected_fp={_token_fingerprint(expected)} "
                        f"reason={_reason} "
                        f"hook={_webhook_hook_id(headers)} "
                        f"managed_hook={_hook_id_label(_wh_cfg)} "
                        f"secret_source={_wh_cfg.get('webhook_secret_source') or 'unknown'} "
                        f"ip={client_host} xff={xff or 'none'}")
            _record_webhook_reject(repo, "github", event_header, client_host,
                                   token_header, expected)
            _webhook_metrics.record_reject("github", "token_mismatch")
            return JSONResponse(status_code=403, content={"code": 403, "message": "invalid token"})

    log.info(f"GitHub Webhook: verified, repo={repo}, event={event_header}")

    # Issue #340 触发路径二：仓库删除事件（X-GitHub-Event=repository + action=deleted）
    try:
        _gh_payload = json.loads(body)
    except Exception:
        _gh_payload = {}
    if _is_repo_delete_event(event_header, _gh_payload):
        result = _handle_repo_deleted(repo, "github", f"event={event_header}")
        status_code = 200 if result.get("status") == "repo_deleted" else 500
        return JSONResponse(status_code=status_code, content=result)

    # Issue #5407：仓库改名（X-GitHub-Event=repository + action=renamed）→ 主动刷新
    # 旧名→新名缓存与托管登记，避免后续任务注入与写请求长期命中旧名。
    if _is_repo_rename_event(event_header, _gh_payload):
        _rn_result = _handle_repo_renamed(_gh_payload, "github")
        log.info(f"GitHub Webhook repo-renamed: repo={repo} status={_rn_result.get('status')}")
        return JSONResponse(status_code=200, content=_rn_result)

    # Issue #6715：trigger_pipeline=false 的建单回声在接入侧直接跳过
    if _skip_no_dispatch_issue_opened(f"github:{repo}", "github", event_header, body):
        return _no_dispatch_skip_response(event_header, f"github:{repo}")
    # Issue #3580/P3：与 gitcode 端点和通用路由同口径——先持久化再 200
    try:
        _enq = persist_webhook_event(f"github:{repo}", "github", event_header,
                                     body, dict(headers))
    except Exception as _e:
        log.warning(f"GitHub Webhook: enqueue failed repo={repo}: {_e}")
        return JSONResponse(status_code=500, content={
            "code": 500, "message": "event store failed, retry webhook"})
    log.info(f"GitHub Webhook: pipeline queued for repo={repo}, event={event_header}, "
             f"inbox={_enq.get('id')} duplicate={_enq.get('duplicate')}")
    return {"status": "ok", "seq": 0, "inbox_id": _enq.get("id"),
            "duplicate": bool(_enq.get("duplicate")),
            "event_type": event_header, "message": "event persisted"}


def _resolve_a2a_repo_scope(repository: str):
    """A2A 目标仓解析单点（Issue #544 / #3055 C 项 / #4091 / #5193 收敛）。

    返回 `RepoKeyResolution`：`resolved=True` 才是可派发的键（explicit /
    managed_repos / 既有受理事件证据）；未注册且无事件证据时只有 `probe_key`
    （可达性探测，禁止派发）+ 结构化 `error()`。POST /api/a2a 与
    GET /api/a2a/status 共用本口径（Issue #5193：两侧托管判定必须一致）。
    """
    from src.domains.runtime.a2a_repo_scope import resolve_a2a_target
    return resolve_a2a_target(repository)


# Issue #4091：可达性探测结论 → 结构化错误码（单一映射表，禁止分支里散落字面量）。
# 码值来自 `src.kernel.repo_key`（A2A 目标仓错误码单点定义）。
_A2A_REPO_VERDICT_CODES = {
    "not_found": A2A_UPSTREAM_NOT_FOUND,
    "no_permission": A2A_UPSTREAM_FORBIDDEN,
    "unreachable": A2A_UPSTREAM_UNREACHABLE,
    "no_token": A2A_TARGET_NOT_MANAGED,
    # 审查 Optional D：探测结论「平台不支持该 provider」与「仓库未注册」必须可区分——
    # 运维据错误码决定是「换平台/校正前缀」还是「补登记仓库」。
    "unsupported": A2A_TARGET_INVALID_PROVIDER,
    # Issue #4887：provider 构造抛 PortNotBound（装配缺失/平台卡解析失败）单独成码，
    # 不再被并进 no_token（误导为「没有凭据」）。
    "assembly_unavailable": "A2A_ASSEMBLY_UNAVAILABLE",
}


def _a2a_target_failure(*, repo_key: str, repository: str, issue_number="",
                        agent_name: str = "", account: str = "", error_code: str,
                        resolution_source: str = "", attempted_keys=(),
                        context: str = "", idempotency_key: str = "",
                        fingerprint: str = "", message: str = "") -> HTTPException:
    """Issue #4091：A2A 目标仓解析/探测失败统一收口（落终态 + 结构化 400）。

    事故路径是「解析失败被 defer 吞成已交付」——调用方拿不到 404、事件表没有终态。
    这里把失败同时写进 `events`（status=failed，payload 带 error_code/repo_key/
    resolution_source/attempted_keys）并回给调用方同一批字段（含 `seq` 可回查）。
    落库失败不阻断拒绝（结构化错误仍然返回），只多打一条 WARNING。
    """
    from src.domains.runtime.event_store import record_a2a_resolution_failure

    _attempted = [str(k) for k in (attempted_keys or ()) if str(k)]
    _error = {
        "error_code": error_code,
        "repo_key": repo_key,
        "attempted_keys": _attempted,
        "resolution_source": resolution_source,
    }
    _seq = 0
    try:
        _seq = record_a2a_resolution_failure(
            repo_key, error=_error, repository=repository,
            issue_number=str(issue_number or ""), agent_type=agent_name, actor=account,
            context=context, idempotency_key=idempotency_key, fingerprint=fingerprint)
    except Exception as _fe:  # noqa: BLE001 - 留痕失败不得变成 500 掩盖真实原因
        log.warning(f"A2A #4091: failure trace write failed: {_fe}")
    # 审查 Nit F：不再保留 ``_seq < 0``（幂等撞键负值）分支——失败留痕恒以空幂等键
    # 落库（event_store.record_a2a_resolution_failure），负值路径不可达；写失败即 0。
    _traced = _seq > 0
    log.info(f"A2A #4091: target resolution failed — error_code={error_code} "
             f"repo_key={repo_key} resolution_source={resolution_source or 'none'} "
             f"attempted_keys={_attempted} issue=#{issue_number} agent={agent_name} "
             f"seq={_seq} traced={_traced}")
    _message = message or (
        f"A2A 目标仓库解析/可达性校验失败（{error_code}）：repository='{repository}' "
        f"未取得可派发的仓库键，本次交办未派发"
        + (f"、已落事件终态（seq={_seq}）" if _traced
           else "；失败留痕写入失败（未落事件终态），请检查事件库可用性")
    )
    # Issue #4811：目标仓解析失败同样走统一失败信封（子原因 = error_code），
    # 须先校正仓库/托管关系，不能原样重试或排队；顶层由全局 handler 提升。
    _exc = _a2a_http_error(
        400, reason_code=error_code, message=_message,
        error_code=error_code,
        detail={
            "error_code": error_code,
            "repo_key": repo_key,
            "attempted_keys": _attempted,
            "resolution_source": resolution_source,
            "seq": _seq,
            "hint": ("请先在平台上托管该仓库（或校正 owner/repo 拼写）后重试；"
                     "不要改用账号名作为仓库属主重试"),
        })
    return _exc


def _a2a_repo_known(repo_key: str) -> bool:
    """Issue #4091：仓库是否在本平台托管（``managed_repos`` 有行）。

    判据用途：`_authorize_a2a` 的 defer 放行只对**已托管**仓库开放（「已托管但无
    bot token」的用户 token 托管形态，具体 token 由下游策略链解析）；未托管仓库
    一律 fail-fast。读口异常按**未托管**处理（fail-closed）——不得凭异常放行，
    那正是原实现把失败吞成「已交给下游」的入口。

    判据只取 `managed_repos`：`devops_agent_session` 行可能残留（仓库已下线但会话
    未清），不足以证明仓库存在。
    """
    if not repo_key:
        return False
    try:
        from src.domains.mgmt.public import repo_registered_any
        return bool(repo_registered_any(repo_key))
    except Exception as _re:
        log.warning(f"A2A: managed_repos lookup failed during auth (treated as unknown): "
                    f"{repo_key}: {_re}")
        return False


def _classify_a2a_session_failure(token: str, repo_key: str) -> str:
    """A2A 鉴权失败原因：只对**同仓** ``tk_`` 会话 token 复用 #2508 的分类。

    跨仓 token 一律返回空串——它证明不了「本仓任务已终态」，若把它提升成停机
    语义，调用方会因拿错仓的凭据而误判自己的任务已结束。查无此行同理：没有
    repo 归属就无法确认是哪个仓库的会话，只能保持不可区分。

    终态判定需要任务状态，而 ``agent_tasks`` 归 runtime 域（kernel 不直查，
    check-arch A11），所以由本域经 runtime public 原语取值后传给分类器。
    """
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_PREFIX, classify_session_token_failure, inspect_session_token)
    from src.kernel.repo_key import same_repo_key
    if not token or not token.startswith(SESSION_TOKEN_PREFIX):
        return ""
    state = inspect_session_token(token) or {}
    info = state.get("info") or {}
    if not same_repo_key(str(info.get("repo_key") or ""), repo_key):
        return ""
    _session_key = state.get("session_key") or info.get("session_key") or ""
    _task_status = ""
    if _session_key:
        from src.domains.runtime import public as _rt_public
        _task_status = _rt_public.task_status_by_id(_session_key)
    return classify_session_token_failure(token, _task_status)


def _authorize_a2a(request: Request, repo_key: str) -> dict | None:
    """A2A 端点仓库级鉴权：bot token 或会话级临时 token（repo 作用域）二选一通过。

    - bot token：仓库级（managed_repos / devops_agent_session），支持远端 worker；
    - 会话 token（GRAPE_SESSION_TOKEN，M2）：校验 repo_key 匹配——该仓库执行期 agent 凭据。
    仅当仓库**已托管**（managed_repos 有行）但没有可解析的 bot token 时，才把「无 token」
    交给下游策略链（用户 token 托管形态）；未托管仓库只认「该仓库自己的有效会话
    token」或信任域放行。

    Issue #4091：原「仓库未托管且调用方无任何有效凭据 → defer to downstream 放行」分支
    已收回——该分支等价于未认证调用方可向**未注册**仓库派发，而事件一旦创建、派发必然
    上游 404，失败又被当成「已交付下游」吞掉（grape-skills#4797 交办丢失）。defer 的语义
    是「已交付」，未经下游确认不得使用 → 未托管仓库现在 fail-fast 403 + `error_code`；
    已托管仓库保持原有策略链语义，行为不变。

    返回 session token info（含 session_key），供调用方反查调用方身份；
    bot token 通道返回 None（无身份信息）。

    关联仓库信任域（Issue #15 修复）：会话 token 绑定的仓库与目标仓库若属于同一 Issue
    场景的关联仓库集合（GRAPE_LINKED_REPOS），或两仓 bot token 相同（同一运维主体），
    则放行——打通 QA→coding(关联仓库) 的审查-修复闭环。信任域放行走 bot 通道语义
    （返回 None，调用方无法反查身份，A2A 拦截对其放行）。
    """
    _auth = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    if not _auth:
        _auth = request.headers.get("X-Bot-Token", "") or ""
    if not repo_key:
        log.warning("A2A: missing repository, reject")
        raise _a2a_http_error(400, reason_code="missing_repository", retryable=True,
                                 message="missing repository in payload")
    from src.domains.mgmt.public import get_repo_bot_token_no_global
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_FAILURE_ACTIONS, TOKEN_REVOKED_OR_TASK_FINISHED,
        verify_session_token, verify_session_token_for_repo)
    _expected = get_repo_bot_token_no_global(repo_key) or ""
    _bot_ok = bool(_expected) and _auth == _expected
    # 严格匹配：会话 token 绑定仓库 == 目标仓库 → 返回 info（可反查调用方身份）
    _session_info = verify_session_token_for_repo(_auth, repo_key)
    _session_ok = bool(_session_info)
    if _bot_ok or _session_ok:
        log.info(f"A2A: token OK (bot={_bot_ok}, session={_session_ok}) repo={repo_key}")
        return _session_info if _session_ok else None
    # 关联仓库信任域：会话 token 的仓库与目标仓库属于同一场景关联集合 → 放行
    _raw_session_info = verify_session_token(_auth)
    if _raw_session_info and _raw_session_info.get("repo_key"):
        _session_repo = _raw_session_info["repo_key"]
        from src.kernel.repo_key import same_repo_key as _same_session_repo
        if not _same_session_repo(_session_repo, repo_key):
            # 检查 1: 两仓 bot token 相同（同一运维主体）
            _session_bot_token = get_repo_bot_token_no_global(_session_repo) or ""
            if _session_bot_token and _session_bot_token == _expected:
                log.info(f"A2A: trust domain (same bot token) session_repo={_session_repo} → target_repo={repo_key}")
                return None
            # Issue #372: 检查 1b: 两仓 host_user_id 相同（路径 B 用户 token 托管场景）
            try:
                from src.domains.mgmt.public import get_host_user_id
                # D105 后 host_user_id 是 UUID TEXT（get_host_user_id 返回 str）——
                # 原 `_session_host > 0` 会对 str 抛 TypeError 并被下面的 except 吞掉，
                # 导致 A2A 同信任域判定恒不成立（静默）。按该函数文档口径字符串判定。
                _session_host = str(get_host_user_id(_session_repo) or "")
                _target_host = str(get_host_user_id(repo_key) or "")
                if _session_host not in ("", "0") and _session_host == _target_host:
                    log.info(f"A2A: trust domain (same host_user_id={_session_host}) session_repo={_session_repo} → target_repo={repo_key}")
                    return None
            except Exception:
                pass
            # 检查 2: 目标仓库是会话仓库的关联仓库（查场景 linked_repos）
            try:
                from src.domains.mgmt import public as _mg_pub_lr
                import json as _json
                # 查会话仓库的所有场景的 linked_repos（SQL 只在 mgmt 域留一份）
                for row in _mg_pub_lr.scene_linked_repos_rows_any(_session_repo):
                    _lr = row[0] or ""
                    _adv = row[1] or ""
                    for _lr_str in (_lr, _json.loads(_adv).get("linked_repos", "[]") if _adv else "[]"):
                        if not _lr_str:
                            continue
                        try:
                            _lr_list = _json.loads(_lr_str) if isinstance(_lr_str, str) else _lr_str
                        except Exception:
                            continue
                        for _lr_item in (_lr_list or []):
                            if isinstance(_lr_item, dict) and _lr_item.get("repo_key") == repo_key:
                                log.info(f"A2A: trust domain (linked repo) session_repo={_session_repo} → target_repo={repo_key}")
                                return None
            except Exception as _le:
                log.warning(f"A2A: linked repo trust check failed: {_le}")
    if not _expected:
        # Issue #4091：`defer to downstream` 的放行只允许「**本平台已知**但没有可解析
        # bot token」的仓库（用户 token 托管形态，具体 token 由下游策略链解析）；
        # **未知**仓库一律 fail-fast。原实现不区分这两者，未注册仓库也被放行，等于
        # 未认证调用方可向不存在的仓库派发；事件一旦创建、派发必然上游 404，失败又被
        # 当成「已交给下游」吞掉 → 跨仓交办静默丢失（grape-skills#4797）。
        if _a2a_repo_known(repo_key):
            log.info(f"A2A: repo known without resolvable bot token, downstream token "
                     f"resolution applies: {repo_key}")
            return None
        log.warning(f"A2A: rejected — repository not managed and no matching session token "
                    f"(error_code={A2A_TARGET_NOT_MANAGED}) repo={repo_key}")
        raise _a2a_http_error(
            403, reason_code=A2A_TARGET_NOT_MANAGED, error_code=A2A_TARGET_NOT_MANAGED,
            retryable=False, detail={"repo_key": repo_key},
            message=("目标仓库未托管且调用方无该仓库凭据：本次 A2A 未派发、也不会"
                     "以 'defer to downstream' 放行；请先在平台上托管该仓库后重试"))
    _fail_code = _classify_a2a_session_failure(_auth, repo_key)
    if _fail_code == TOKEN_REVOKED_OR_TASK_FINISHED:
        # 任务终态后 token 按宽限撤销：这是「不必再等」的信号。若与「凭据不对」
        # 共用 invalid_token，调用方会按可恢复处理继续轮询直到自身超时。
        log.warning(
            f"A2A: unauthorized — 任务已终态，会话 token 已撤销，调用方应停止轮询 "
            f"repo={repo_key} auth_code={TOKEN_REVOKED_OR_TASK_FINISHED}")
        raise _a2a_http_error(
            403, reason_code="token_revoked_task_finished", error_code="invalid_token",
            retryable=False,
            detail={
                "auth_code": TOKEN_REVOKED_OR_TASK_FINISHED,
                "action": SESSION_TOKEN_FAILURE_ACTIONS[TOKEN_REVOKED_OR_TASK_FINISHED],
                "repo_key": repo_key,
            },
            message=("会话 token 所属任务已终态、token 已被撤销：请立即停止轮询"
                     "（stop_task_no_recovery），不要重试或恢复"))
    log.warning(f"A2A: unauthorized (token mismatch) for repo={repo_key}")
    raise _a2a_http_error(403, reason_code="invalid_token", retryable=False,
                          message="invalid token")


class A2AHandoffBody(BaseModel):
    agent: str = ""
    payload: dict = {}
    # Issue #544 L2：显式幂等键（客户端由来源 task_id + 目标角色派生）。
    # 同仓同键的重复请求返回已有事件，不创建新事件；缺省 payload.idempotency_key 兜底。
    # Issue #2248：修复轮使用带轮次/PR head sha 的新键，避免永久命中首轮事件。
    idempotency_key: str = Field(
        default="",
        description="幂等键（Issue #544，1-128 位 [A-Za-z0-9_:.-]）：同仓同键返回已有事件；"
                    "也可放 payload.idempotency_key（body 顶层优先）。Issue #2248：修复轮应"
                    "使用带轮次/PR head sha 的新键（如 issue-<N>-a2a-qa-r<轮次>-<sha7>）；"
                    "命中终态旧事件时 force=true 可越过幂等短路。")
    # Issue #1667：命中同 issue+agent 活跃事件时的处置方式。
    # queue=true → 排队，前序事件终态后自动派发；force=true → 立即新建事件（跳过活跃去重）。
    # 两者均可在 payload 中兜底传入；默认保持 #587 duplicate 语义。
    # Issue #1942：description 随 OpenAPI 契约下发，明确 force 位置等价与 queue 差异。
    queue: bool = Field(
        default=False,
        description="仅排队，不立即派发：命中同 issue+scene+agent 活跃事件时把本次交办"
                    "排队，前序事件终态后自动派发；不越过 downstream_running 门禁。"
                    "Issue #5379：QA 复审命中 qa_review_downstream_coding_active 时，"
                    "queue=true 会把复审落 queued 事件（阻塞前序=全部活跃 coding seq），"
                    "coding 终态后自动补派；未声明 queue 则返回 retryable/retry_after/"
                    "blocking_seqs 供程序化等待。也可放 payload.queue（body 顶层优先）。")
    force: bool = Field(
        default=False,
        description="立即派发：越过 downstream_running / duplicate_key / active_dispatch "
                    "三类派发门禁并立即新建事件。顶层 force（body 顶层）与 payload.force=true "
                    "语义等价，任一处为 true 即生效。Issue #2248：idempotency_key 命中终态"
                    "旧事件（completed/failed/cancelled/timeout）时，force=true 同样越过幂等"
                    "命中短路，按派生新轮次键落库；活跃事件命中仍返回原事件。注意：对派发"
                    "门禁（issue+scene+agent 时间窗）更换 idempotency_key 无效。修复轮建议"
                    "使用带轮次/PR head sha 的新键（如 issue-<N>-a2a-qa-r<轮次>-<sha7>）。"
                    "Issue #5379：force=true 同时放行 QA 复审的 qa_review_* 门禁（合法重审/"
                    "人工强制场景），不绕过真实并发保护。Issue #6047：对「平台任务 cancelled "
                    "且 VCS Issue 仍 open」的生命周期门禁，force=true 可越过并立即重发；"
                    "VCS Issue 已 closed / VCS 状态不可确认（unknown）时 force=true 一律不放行。")
    source_event_seq: int = Field(
        default=0,
        description="Issue #2050：源段事件 seq（结构化 handoff 调用必带）。"
                    "用于审计交棒来源段与幂等键派生；兼容 payload.source_event_seq / payload.source_seq。"
                    "Issue #5379：该 seq 同时用于下游 active 守卫的 source=self 排除——"
                    "会话 token 不可反查时，显式传入可避免自身 running 事件造成自我阻塞。")
    allow_queue: Optional[bool] = Field(
        default=None,
        description="Issue #4360：允许本地绑定引擎接管当前 stage 的 queued 节点。"
                    "开启后，场景节点 engine_runtime_ids 命中本机时派发前 hold 形成接管窗口；"
                    "默认关闭，未显式请求行为与现状一致。也可放 payload.allow_queue。"
                    "三态：未传→环境变量；显式 false→禁用（覆盖 env=1）；显式 true→启用。")
    # Issue #4429：请求级 STRICT 覆盖（也可放 payload.workspace_strict，body 顶层优先）。
    # 仅显式 0/false/off/no 才降级为 warn 不阻断；其它非法值保持默认 1，不静默放宽。
    workspace_strict: str = Field(
        default="",
        description="Issue #4429：请求级基线闸门 STRICT 覆盖（1/0，也接受 true/false/on/off）。"
                    "优先级：请求 > worker 进程 GRAPE_WORKSPACE_STRICT > 默认 1；非法值保持默认。"
                    "传 0 表示基线分叉无法自愈时降级为告警并继续复用工作区。")



class A2ABaseShaResolveBody(BaseModel):
    """Issue #6609：目标 base sha 重新解析请求（pr_number=0 的建 PR 卡闭环入口）。"""
    repository: str = Field(
        default="", description="Repository in 'owner/repo' format.")
    issue_number: int | str | None = Field(
        default=None,
        description="Issue anchor. When event_seq is omitted the latest a2a_event "
                    "of this Issue is backfilled with the resolved snapshot.")
    pr_number: int | str | None = Field(
        default=None,
        description="Optional PR anchor; its base.sha is the first resolution source. "
                    "0 / empty means 'no PR' (build card) and resolves via target branch.")
    task_id: str = Field(
        default="",
        description="Optional execution task anchor. When set, the task's issue/event "
                    "is used for backfill and the response reports runtime readiness "
                    "(commit binding) separately from base-sha resolution.")
    target_branch: str = Field(
        default="",
        description="Target branch; its remote tip is used when PR base.sha is absent.")
    event_seq: int = Field(
        default=0,
        description="Optional exact event seq to backfill; takes precedence over "
                    "the issue/pr anchor lookup.")


def _scene_node_order(repo_key: str, issue_number, default_scene_id: str = "default") -> dict:
    """Issue 场景的节点推进表（repo_key 感知，角色键 alias）。

    Issue #2118：A2A 阶段推进不能直读 configs/pipelines.json——组织场景等
    仓库级自定义场景只存在于 DB/场景市场，必须经 `get_pipeline_config`
    并按 repo_key 解析，否则取不到节点导致 stage/pending_review 判断失准。

    返回 {角色键: 下一节点角色键}，角色键同时包含 id 与 tag（org 场景
    id=org_intake、tag=issue，阶段推进按 tag 记录，必须能互查）。下一节点
    角色优先取 tag（A2A agent 白名单只接受 issue/coding/qa 等 tag），
    终态统一为 "done"。
    """
    from src.api.pipeline_config import get_pipeline_config, node_role
    from src.api.session_store import get_issue_scene
    _scene_id = default_scene_id
    try:
        _sid, _ = get_issue_scene(repo_key, f"#{issue_number}")
        _scene_id = _sid or default_scene_id
    except Exception:
        _scene_id = default_scene_id
    _cfg = get_pipeline_config(_scene_id or "default", repo_key=repo_key) or {}
    _nodes = [n for n in (_cfg.get("nodes") or []) if isinstance(n, dict)]
    _by_id = {str(n.get("id") or ""): n for n in _nodes if n.get("id")}
    order = {}
    for n in _nodes:
        _nid = str(n.get("id") or "").strip()
        _nxt = str(n.get("next") or "").strip()
        _nxt_node = _by_id.get(_nxt)
        _target = "done" if (not _nxt or _nxt.lower() in ("done", "complete", "end")) else node_role(_nxt_node or {"id": _nxt})
        if _nid:
            order[_nid] = _target
        _tag = str(n.get("tag") or "").strip()
        if _tag and _tag != _nid:
            order.setdefault(_tag, _target)
    return order

def _node_id(node) -> str:
    """节点标识兜底：优先 id，兼容仅有 tag 的存量节点（Issue #2427）。"""
    if not isinstance(node, dict):
        return ""
    return str(node.get("id") or node.get("tag") or "")




def _scene_node_check(repo_key: str, issue_number, agent_name: str) -> dict:
    """目标 agent 是否在当前 Issue 场景的有效派发目标内（单一数据源）。

    Issue #568: 节点来源统一走 `get_pipeline_config`（与 `scenes detail` 同源）。
    Issue #3582: 解析收敛到 `scene_targets.resolve_scene_targets`——与
    `scenes detail` 同一解析函数、同一过滤口径（enabled + resolvable），
    保证「scenes detail 清单内的合法节点」handoff 均放行；禁用/技能不可
    解析节点不出现在有效目标集合（两处同步生效）。
    Issue #3582 复审（#202444109）：valid_targets 仅含实际可投递角色
    （id 或 tag 中落在 DISPATCHABLE_AGENTS 白名单的名字），conflict_reason
    由 resolver 直接产出（常量单一来源），此处仅投影。
    Issue #3582 QA 复审回归（#955/#2118，阻塞项修复）：组织/存量场景
    `id=org_*/tag=issue|coding|qa` 节点按 tag 产出目标——A2A 以 tag 交办
    issue/coding/qa 不再被误判 not_in_scene；同时**恢复基线兼容的
    `node` 键与 id 直达别名**（`node_matches_agent_role` 口径）：可用节点
    的 id（如 org_dispatch）仍可命中（基线 `test_scene_node_check_matches_org_tag`
    依赖该语义），展示用 tag（非白名单）依旧不可命中。
    解析优先级：issue 绑定场景（get_issue_scene，与 GRAPE_SCENE_ID 注入同源）
    → 空时回退 default。
    返回 {"scene_id", "nodes", "in_scene", "node", "valid_targets",
    "conflict_reason"}。
    """
    from src.api.scene_targets import (
        empty_scene_targets,
        node_dispatch_names,
        resolve_scene_targets,
    )
    from src.api.session_store import get_issue_scene
    _scene_id = "default"
    _operator_id = ""
    try:
        _sid, _op_uid = get_issue_scene(repo_key, f"#{issue_number}")
        _scene_id = _sid or "default"
        _operator_id = _op_uid or ""
    except Exception:
        _scene_id = "default"
        _operator_id = ""
    try:
        _res = resolve_scene_targets(_scene_id, repo_key=repo_key,
                                     operator_id=_operator_id)
    except Exception:
        # 解析异常的空集合复用 resolver 空结果（键结构单一来源，不再散落字面量）
        _res = empty_scene_targets(_scene_id)
    nodes = (_res.get("cfg") or {}).get("nodes") or []
    valid_targets = list(_res.get("valid_targets") or [])
    available_nodes = _res.get("available_nodes") or []
    target = str(agent_name or "")
    # 基线兼容（#2118）：目标命中可用节点的 id（org_* 直达别名）也算在场景内；
    # 命中谓词收敛到 scene_targets.node_dispatch_names（单一来源）。
    matched = next(
        (n for n in available_nodes
         if isinstance(n, dict) and target in node_dispatch_names(n)),
        None,
    )
    in_scene = target in valid_targets or matched is not None
    conflict_reason = ""
    if not in_scene:
        target_reasons = _res.get("target_reasons") or {}
        conflict_reason = target_reasons.get(target) or REASON_NOT_IN_SCENE
    return {
        "scene_id": _scene_id,
        "nodes": nodes,
        "in_scene": in_scene,
        "node": matched,
        "valid_targets": valid_targets,
        "conflict_reason": conflict_reason,
    }


def _handoff_target_scene_owner_uid(repo_key: str, scene_id: str) -> str | None:
    """目标场景归属人（账号 id，UUID/数字字符串）；解析不出返回 None（调用方保持 Issue 原归属人）。

    为什么需要：交办把 Issue 绑定场景切到目标场景时，原实现调 `set_issue_scene`
    不传归属人 → 写 0，把原场景时期已绑定的归属人冲成 0；此后 a2a listener 按
    Issue 场景取 task.user_id=0，scope=user 的个人引擎在 claim_by_tag 的 scope
    过滤里永远领不到（任务永久 queued，且无任何日志）。这里用场景 owned-by
    （created_by → 用户级场景 user_id）回填，取不到就传 None 让 set_issue_scene
    保留旧值，绝不写 0。

    Issue #4486：账号 id 自 D105 起是 UUID 字符串，原实现 `int(...)` 会把 UUID
    抛成 ValueError（外层吞成 None → 归属回填静默失效）；这里不做 int() 转换，
    原样透传。解析链统一走 runtime.scene_owner_uid.resolve_scene_owner_uid。
    """
    from src.kernel.config import log
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid

        _uid = resolve_scene_owner_uid(repo_key, scene_id)
        if _uid:
            return str(_uid).strip()
        log.info(f"A2A #568: target scene {scene_id} owner unresolved, "
                 f"keep issue scene_user_id unchanged (Issue #4486)")
    except Exception as _e:
        log.warning(f"A2A #568: resolve target scene owner failed (scene={scene_id}): {_e}")
    return None


def _refresh_issue_scene_after_handoff(repo_key: str, issue_number: str, target_scene_id: str) -> str:
    """Issue #568: 跨流水线移交后刷新 issue 绑定场景为目标场景有效 ID。

    校验目标场景在 `devops_pipeline_scene` 存在（is_active=1），命中时将 issue
    绑定场景刷新为 DB 行 scene_id（有效 ID 归一）；后续 agent 任务经
    `_resolve_scene_id` → `get_issue_scene` 注入的 GRAPE_SCENE_ID 即为该有效 ID，
    且可通过 `scenes detail` 查询且节点有效。

    归属人一并刷新：按目标场景 created_by 解析账号 id
    写入 Issue 的 scene_user_id；解析不出时传 None → set_issue_scene 保留旧值，
    不再把已绑定的归属人冲成 0。

    返回刷新后的有效 scene_id；目标场景 DB 行不存在（含并发删除）时返回空串，
    调用方据此拒绝整笔交办（A2A scene gate：不再回落写入仓外 scene_id）。
    """
    from src.kernel.config import log
    effective_scene_id = ""
    try:
        from src.domains.mgmt import public as _mg_pub_8c7c25
        effective_scene_id = _mg_pub_8c7c25.scene_id_exists_any(target_scene_id, repo_key)
    except Exception as _e:
        log.warning(f"A2A #568: target scene existence check failed: {_e}")
        return ""
    if not effective_scene_id:
        log.info(f"A2A #568: target scene '{target_scene_id}' has no active DB row under repo={repo_key}, skip scene refresh")
        return ""
    try:
        from src.api.session_store import set_issue_scene
        _owner_uid = _handoff_target_scene_owner_uid(repo_key, effective_scene_id)
        set_issue_scene(repo_key, f"#{issue_number}", effective_scene_id, scene_user_id=_owner_uid)
        log.info(f"A2A #568: issue scene refreshed to effective scene={effective_scene_id} "
                 f"(issue=#{issue_number}, uid={_owner_uid if _owner_uid is not None else 'preserve'})")
    except Exception as _e:
        log.warning(f"A2A #568: issue scene refresh failed: {_e}")
    return effective_scene_id


def _handoff_dispatch_retry_limit() -> int:
    """Issue #2327：跨流水线派发失败的重派次数（env 可调，默认 2）。

    默认 2 = 总尝试 3 次，与任务级自愈上限对齐：agent_tasks.attempts 的重跑
    上限为 3（docs/weekly-08/model-stream-retry-design.md；transient_retry.py
    「复用 agent_tasks.attempts 列计数，上限默认 3」）。派发层不另立更大的
    次数，避免「派发 3 次 × 任务重试 3 次」叠成 9 次执行风暴。
    """
    try:
        return max(0, int(os.environ.get("GRAPE_A2A_HANDOFF_RETRY_LIMIT", "2")))
    except (TypeError, ValueError):
        return 2


def _dispatch_handoff_a2a(repo_key: str, seq: int, target_node: str, evt: dict,
                          issue_number, repository: str, ref_seq: int = 0,
                          skill_name: str = "", skill_id: int = 0,
                          skill_path: str = "", backend: str = "",
                          guard_state: dict | None = None,
                          queue_requested: bool = False,
                          queue_explicit: bool = False) -> dict:
    """Issue #2327：handoff 建事件后统一走正常 A2A 派发实现（引擎选择 + 入队）。

    不再自行构造 `agent/handoff` 事件手搓 payload（原实现绕过 `run_a2a_dispatch`，
    `get_running_loop()` 缺席时事件写库却无人调度）。这里传的 runtime_id=0 是
    auto-select 语义，与正常 /api/a2a 派发同款——由引擎选择决定定向/广播，不是
    自行广播。

    重派覆盖面（评审 O6）：plugin/event-driven 分支 `run_a2a_dispatch` 立即返回
    ok（异步 listener 尚未执行），失败由 listener 自行 `_fail_event`
    （code=a2a_dispatch_failed），不进入本循环；本循环只兜底 legacy/direct 的
    同步失败路径。两类失败最终都由 patrol dispatch_stalled 巡检可见。
    """
    from src.domains.runtime.pipeline.event_pipeline import _fail_event

    attempts = 1 + _handoff_dispatch_retry_limit()
    last_err = ""
    for attempt in range(1, attempts + 1):
        try:
            result = run_a2a_dispatch(
                repo_key, seq, target_node, evt,
                skill_name=skill_name, skill_id=skill_id, skill_path=skill_path,
                runtime_id=0, backend=backend,
                issue_number=str(issue_number or ""),
                repository=repository, ref_seq=int(ref_seq or 0),
                guard_state=guard_state,
                allow_queue=False,
                queue_requested=bool(queue_requested),
                queue_explicit=bool(queue_explicit),
            )
        except Exception as _de:
            result = {"status": "failed", "seq": 0, "error": str(_de)}
        if isinstance(result, dict) and result.get("status") == "skipped":
            # Issue #2816 复审（判断项）：终态 guard 的 skipped 不是成功；直接返回
            # rejected，避免把「被短路」记成「已派发」。
            log.info(f"A2A #2327: handoff dispatch rejected seq={seq} "
                     f"reason={result.get('skipped') or 'skipped'}")
            return {"status": "rejected", "attempts": attempt, "dispatch": result,
                    "reason": result.get("reason") or result.get("skipped") or ""}
        if (isinstance(result, dict) and result.get("status") == "failed"
                and result.get("error_code") == A2A_TARGET_SCENE_NOT_IN_REPO):
            # A2A scene gate: deterministic config rejection, retrying cannot
            # change the outcome (the event is already terminal) - return here
            # instead of spending the remaining attempts and re-alerting.
            log.warning(f"A2A #2327: handoff dispatch rejected without retry seq={seq} "
                        f"reason={result.get('error') or ''}"[:300])
            return {"status": "failed", "attempts": attempt, "dispatch": result,
                    "reason": result.get("error") or ""}
        if isinstance(result, dict) and result.get("status") == "queued":
            # Issue #5418：queue=true 且目标引擎不可达 → 事件已原地转持久 queued，
            # 不再触发重试/终态失败，回显 queued 语义给调用方。
            log.info(f"A2A #5418: handoff dispatch queued (engine unreachable) seq={seq}")
            return {"status": "queued", "attempts": attempt, "dispatch": result}
        if isinstance(result, dict) and result.get("status") != "failed" and result.get("seq"):
            if attempt > 1:
                log.info(f"A2A #2327: handoff dispatch succeeded on attempt {attempt} seq={seq}")
            return {"status": "ok", "attempts": attempt, "dispatch": result}
        last_err = (result or {}).get("error") if isinstance(result, dict) else ""
        last_err = last_err or "dispatch returned no task"
        log.warning(f"A2A #2327: handoff dispatch failed attempt {attempt}/{attempts} seq={seq}: {str(last_err)[:200]}")
    _fail_event(
        seq,
        f"跨流水线 A2A 派发失败（target={target_node}，已重试 {attempts - 1} 次）: {str(last_err)[:200]}",
        diag={
            "code": "dispatch_failed",
            "target_node": target_node,
            "phase": "cross_pipeline_handoff",
            "attempts": attempts,
            "ref_seq": int(ref_seq or 0),
        },
    )
    return {"status": "failed", "attempts": attempts, "error": "dispatch_failed",
            "reason": str(last_err)[:200]}


def _repo_scene_options(repo_key: str) -> list[dict]:
    """本仓库已应用场景清单（id + 可读名），供交办被拒时给出可执行选项。

    A2A scene gate：错误响应必须让调用方（agent/人）能直接改对，而不是只拿到
    「not found」后去历史事件里抄一个场景名。只返回本仓库作用域内的场景，
    与 /api/scenes/with-pipeline、get_handoff_targets 同源（get_scenes）。

    不设返回条数上限：清单长度由「该仓库已应用的场景数」决定（人工可数的量级），
    截断会让调用方把「没显示」误读成「不存在」，比多几个字节的响应代价更大。
    """
    try:
        from src.domains.mgmt.pipeline_config import get_scenes
        _rows = get_scenes(repo_key=repo_key, minimal=True) or []
    except Exception as _e:  # 读取失败不阻断拒绝，退化为空清单
        log.warning(f"A2A scene-gate: list repo scenes failed repo={repo_key}: {_e}")
        return []
    return [{"id": _s.get("id") or "",
             "name": _s.get("display_name") or _s.get("name") or ""}
            for _s in _rows]


def _cross_pipeline_handoff(
    repo_key: str, issue_number: str, target_scene_id: str, target_node: str,
    carried_context: dict, target_assignee: str, engine_config, context: str,
    repository: str, account: str, source_seq: int = 0,
    guard_state: dict | None = None, degraded: dict | None = None,
    workspace_strict: str = "", queue_requested: bool = False,
    queue_explicit: bool = False,
) -> dict:
    """Issue #329: Cross-pipeline handoff — redirect A2A to target scene's vod node.

    This function:
    1. Validates that the target scene exists and contains the target_node (vod).
    2. Checks for duplicate handoff (non-terminal event chain for same Issue in target scene).
    3. Persists carried_context + target_assignee + engine_config on the issue_state.
    4. Creates a cross_scene_handoff event for audit trail.
    5. If target_assignee is provided, records assignee_changed event (old_assignee captured in step 3).
    6. Dispatches an A2A event to the target scene's target_node.
    7. The target_node (vod) receives the carried_context via the a2a context field and proceeds.

    Returns {"ok": True, "response": <response dict>} on success,
    {"ok": False, "error": "<skip reason>"} on interception.
    """
    from src.api.pipeline_config import get_pipeline_config
    from src.domains.mgmt.pipeline_config import scene_exists_in_repo
    from src.kernel.config import log

    # 1. Validate target scene resolves and contains the target_node
    target_cfg = get_pipeline_config(target_scene_id, repo_key=repo_key)
    if not target_cfg:
        # Issue #568: 目标场景不存在（DB/市场/官方兜底均未命中）→ 显式拦截，
        # 防止移交后注入 GRAPE_SCENE_ID 指向失效场景
        log.info(f"A2A #568: target scene '{target_scene_id}' not found under repo={repo_key}, handoff rejected")
        return {"ok": False, "error": "target_scene_not_found"}

    # 1.1 硬门禁：解析命中的目标场景还必须是「本仓库已应用」的场景（A2A scene gate）
    #     历史根因：get_pipeline_config 的解析链会回落到全局行/官方市场模板，
    #     于是 agent 把一个只在共享模板目录里存在的场景名当成交办目标也能通过校验；
    #     交办成功后 issue 被钉在仓外场景上，派发侧只能降级 scene_missing → 广播给
    #     任意空闲引擎，用错技能跑。
    #     顺序取舍：先解析、后查仓内副本，让「场景根本不存在」（200+skipped，
    #     Issue #568 既有口径）与「场景能解析但本仓库未应用」（409）两类错误各自可辨；
    #     本层只看 devops_pipeline_scene 里 repo_key=本仓 且 is_active=1 的行
    #     （scene_exists_in_repo 与组织下派/模板应用同口径），不复用回落语义。
    if not scene_exists_in_repo(target_scene_id, repo_key):
        _avail = _repo_scene_options(repo_key)
        log.info(
            "A2A scene-gate: target scene '%s' resolvable but not applied in repo=%s (available=%d), handoff rejected",
            target_scene_id, repo_key, len(_avail))
        return {"ok": False, "error": "target_scene_not_in_repo",
                "requested_scene_id": target_scene_id,
                "available_scenes": _avail}
    _target_scene_name = target_cfg.get("display_name", target_scene_id) if target_cfg else target_scene_id
    target_nodes = (target_cfg or {}).get("nodes") or []
    target_node_ids = [n.get("id") or n.get("tag") for n in target_nodes]
    if target_node not in target_node_ids:
        log.info(f"A2A #329: target scene '{target_scene_id}' does not contain node '{target_node}', nodes={target_node_ids}")
        return {"ok": False, "error": "target_scene_missing_node"}

    # 1.2 Issue #1753: 转交上下文携带承接流水线权威基线 target_branch。
    #     以承接场景 work_branch 覆盖源会话固化值（如源 weekly-10 → 承接 weekly-mys），
    #     承接侧 issue Agent 据此校验/纠正 Spec 头部目标分支并留痕。
    #     复审（多跳链）：承接场景无 work_branch 时必须失效历史权威标记，防止
    #     A→B（B 写入 source）后 B→C（C 未配置）时 C 把 B 的分支当权威基线。
    from src.api.session_store import (
        TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH,
        TARGET_BRANCH_SOURCE_UNCONFIRMED_NO_SCENE_WORK_BRANCH,
        get_scene_work_branch,
    )
    _target_branch_1753 = get_scene_work_branch(repo_key, scene_id=target_scene_id)
    if _target_branch_1753:
        # Issue #1841：配置的 work_branch 可能已不存在于仓库，运行时注入的是校验后的
        # 生效分支；承接基线须与运行时 GRAPE_WORK_BRANCH 同源，故同样走校验回退。
        try:
            _target_branch_1753, _wb_note_1753 = resolve_work_branch(
                repo_key, _target_branch_1753)
            if _wb_note_1753:
                log.warning(f"A2A #1753: target scene work_branch fallback: {_wb_note_1753} "
                            f"(target scene={target_scene_id}, issue=#{issue_number})")
        except (OSError, RuntimeError, TimeoutError) as _wb_err_1753:
            # 只管分支查询的预期运行期失败（网络/超时），保持原配置；
            # ImportError/AttributeError 等代码缺陷不再被吞（模块级导入已 fail-fast）。
            log.warning(f"A2A #1753: validate target scene work_branch failed, "
                        f"keep configured: {_wb_err_1753}")
    if isinstance(carried_context, dict) and not _target_branch_1753 \
            and carried_context.get("target_branch_source") == TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH:
        carried_context["target_branch_source"] = TARGET_BRANCH_SOURCE_UNCONFIRMED_NO_SCENE_WORK_BRANCH
        # 留痕口径统一：多跳失效后 target_branch 整体不可作为权威，
        # 上一跳的 replaced 标记同步清除，避免 prompt / A2A 继续宣称「已刷新」。
        _stale_replaced_1753 = carried_context.pop("target_branch_replaced", "")
        log.info(f"A2A #1753: accepting scene has no work_branch, invalidate stale authoritative "
                 f"target_branch={carried_context.get('target_branch', '')} "
                 f"(replaced={_stale_replaced_1753 or '-'}, multi-hop residue, issue=#{issue_number})")
    if _target_branch_1753 and isinstance(carried_context, dict):
        _prev_branch_1753 = str(carried_context.get("target_branch", "") or "").strip()
        carried_context["target_branch"] = _target_branch_1753
        carried_context["target_branch_source"] = TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH
        if _prev_branch_1753 and _prev_branch_1753 != _target_branch_1753:
            # 留痕：保留被覆盖的源会话分支，供承接侧说明「原文 → 纠正值」
            carried_context["target_branch_replaced"] = _prev_branch_1753
            log.info(f"A2A #1753: carried target_branch replaced {_prev_branch_1753} -> {_target_branch_1753} "
                     f"(target scene={target_scene_id}, issue=#{issue_number})")
        else:
            log.info(f"A2A #1753: carried target_branch={_target_branch_1753} "
                     f"(target scene={target_scene_id}, issue=#{issue_number})")

    # 1.5 Issue #755 方案A：跨仓单号回填——转交 payload 沿用源仓单号时（目标仓 VCS 404），
    #     解析真实落地单号（carried_context.target_issue_number / DB 反查 source_issue_number）
    #     并替换 issue_number；后续去重检查 / issue_state / 事件 / 派发 payload 全部使用真实单号，
    #     下游任务注入的 ISSUE_NUMBER 即命中目标仓真实 Issue。未命中不改写（行为不变）。
    try:
        _cc_pre = carried_context if isinstance(carried_context, dict) else {}
        _resolved_num, _resolved_via = _resolve_cross_repo_issue_number(repo_key, issue_number, _cc_pre)
        if _resolved_via in ("target_field", "db_mapping") and _resolved_num != str(issue_number).strip().lstrip("#"):
            log.info(f"A2A #755: cross-pipeline issue_number backfilled {issue_number} -> {_resolved_num} "
                     f"(via {_resolved_via}, repo={repo_key})")
            issue_number = _resolved_num
            if isinstance(carried_context, dict):
                carried_context["target_issue_number"] = native_issue_number(_resolved_num)
    except Exception as _755_e:
        log.warning(f"A2A #755: cross-pipeline issue_number backfill failed, keep original: {_755_e}")

    # Issue #6892：在 issue_state 被刷新为目标场景前确定源场景——移交时据此收口
    # 源场景在途 issue 节点。源场景以发起移交的事件所在场景为准（最精确）；
    # 事件不可解析时回退 Issue 真实绑定场景（get_issue_bound_scene 不回退仓库默认
    # 场景，避免把默认场景误当源场景而漏收/错收）。
    _source_scene_6892 = ""
    try:
        from src.api.event_store import find_event_by_seq as _find_ev_6892
        if int(source_seq or 0) > 0:
            _src_ev_6892 = _find_ev_6892(repo_key, int(source_seq))
            if _src_ev_6892:
                _source_scene_6892 = str(_src_ev_6892.get("scene_id") or "").strip()
    except Exception as _sse_6892:
        log.debug(f"A2A #6892: read source event scene failed: {_sse_6892}")
    if not _source_scene_6892:
        try:
            from src.api.session_store import get_issue_bound_scene as _get_bound_6892
            _source_scene_6892, _ = _get_bound_6892(repo_key, f"#{issue_number}")
            _source_scene_6892 = str(_source_scene_6892 or "").strip()
        except Exception as _bsse_6892:
            log.debug(f"A2A #6892: read issue bound scene failed: {_bsse_6892}")

    # 2. Duplicate handoff check: same Issue already has a non-terminal event in target scene
    #    Issue #587：去重判定键 = 事件活跃(running/dispatched)；已终态事件不阻断新交接
    _existing_seq = _has_active_a2a_event(repo_key, f"#{issue_number}", "",
                                         scene_id=target_scene_id, degraded=degraded)
    if _existing_seq:
        log.info(f"A2A #329: duplicate handoff skip — issue=#{issue_number} already has running event in scene={target_scene_id} seq={_existing_seq}")
        # Issue #729：拦截时携带原事件的任务产物引用（task_ref/result_ref），
        # 跨流水线下游凭引用可定位并续接原任务产物
        return {
            "ok": False, "error": "duplicate_handoff",
            "original_event": _duplicate_a2a_original_refs(repo_key, _existing_seq),
        }

    # 3. Persist carried_context + engine_config on issue_state
    #    Also capture old_assignee BEFORE the UPDATE so the audit trail in step 5
    #    records the original owner rather than an empty string.
    _old_assignee = ""
    # Audit read only — must never take the state writes below down with it.
    # `session_manager.db` is the process-own domain DB: in the mgmt process
    # (in-process handoff) this table does not exist, so read through the
    # runtime primitive / handle instead of raising 1146.
    try:
        from src.api.session_store import get_issue_assignee
        _old_assignee = get_issue_assignee(repo_key, f"#{issue_number}") or ""
    except Exception as _oe:  # noqa: BLE001
        log.debug(f"A2A #329: read old assignee failed (audit only): {_oe}")

    try:
        from src.api.session_store import set_issue_stage
        _issue_key = f"#{issue_number}"
        _issue_num = native_issue_number(issue_number)
        # Issue #568: 刷新 issue 绑定场景为目标场景有效 ID（校验 DB 行存在 + scene_id 归一），
        # 后续注入 GRAPE_SCENE_ID 即有效且可通过 scenes detail 查询；DB 行缺失时回落原值
        _effective_sid = _refresh_issue_scene_after_handoff(repo_key, issue_number, target_scene_id)
        if not _effective_sid:
            # A2A scene gate：仓内查不到（含并发删除）就拒绝，绝不把仓外/失效 scene_id
            # 继续写进 issue —— 历史实现这里回落 set_issue_scene(target_scene_id)，
            # 正是「只在共享模板目录里存在」的场景被写进 issue 的入口。
            log.warning(
                f"A2A scene-gate: handoff rejected — target scene '{target_scene_id}' "
                f"has no active row under repo={repo_key} (issue=#{issue_number})")
            return {"ok": False, "error": "target_scene_not_in_repo",
                    "requested_scene_id": target_scene_id,
                    "available_scenes": _repo_scene_options(repo_key)}
        # Update stage to target_node (e.g. vod) to reflect cross-pipeline continuation.
        # owner_agent uses target_node as the responsible agent tag (matches event_pipeline.py pattern).
        set_issue_stage(repo_key, _issue_key, target_node, target_node,
                        assignee=target_assignee)
        log.info(f"A2A #329: issue_state updated scene={target_scene_id} stage={target_node} old_assignee={_old_assignee}")
    except Exception as _se:
        log.warning(f"A2A #329: issue_state update failed: {_se}")

    # 4. Persist carried_context metadata (source_issue_number, spec_ref, etc.)
    _cc = carried_context if isinstance(carried_context, dict) else {}
    # Issue #755：target_issue_number 与 source_issue_number 配对持久化——
    # 后续 A2A 入口按该字段做源仓单号 → 真实落地单号映射兜底（方案B）。
    try:
        _tgt_num_755 = str(issue_number).strip().lstrip("#")
        if is_native_issue_ident(_tgt_num_755):
            _cc["target_issue_number"] = native_issue_number(_tgt_num_755)
    except Exception:
        pass
    if _cc:
        try:
            from src.api.session_store import _sync_issue_fields
            _sync_issue_fields(
                repo_key, f"#{issue_number}",
                {"carried_context": json.dumps(_cc)}, touch_updated_at=False)
        except Exception as _ce:  # noqa: BLE001
            log.warning(f"A2A #329: carried_context persist failed: {_ce}")

    # 5. Assignee change audit event (assignee already written by set_issue_stage in step 3;
    #    only record the assignee_changed event with old_assignee captured in step 3)
    if target_assignee:
        try:
            from src.api.event_store import append_event
            # Record assignee_changed event for audit trail
            # (the actual assignee UPDATE was done by set_issue_stage in step 3;
            #  we only append the audit event here to avoid a duplicate write + race window)
            append_event(
                repo_key=repo_key,
                event_type="assignee_changed",
                title=f"Assignee changed to {target_assignee}",
                issue_id=f"#{issue_number}",
                agent_type="vod",
                source="a2a",
                actor="",
                summary=f"Cross-pipeline handoff: assignee changed from {_old_assignee or '(none)'} to {target_assignee}",
                payload={
                    "repository": repository,
                    "issue_number": issue_number,
                    "old_assignee": _old_assignee,
                    "new_assignee": target_assignee,
                    "target_scene_id": target_scene_id,
                    "source_issue_number": _cc.get("source_issue_number", ""),
                },
                status="completed",
                scene_id=target_scene_id,
            )
            log.info(f"A2A #329: assignee changed from {_old_assignee or '(none)'} to {target_assignee} for issue=#{issue_number}")
        except Exception as _ae:
            log.warning(f"A2A #329: assignee change event failed: {_ae}")

    # 6. Create cross_scene_handoff audit event
    try:
        from src.api.event_store import append_event
        append_event(
            repo_key=repo_key,
            event_type="cross_scene_handoff",
            title=f"Cross-pipeline handoff → {_target_scene_name}/{target_node}",
            issue_id=f"#{issue_number}",
            agent_type=target_node,
            source="a2a",
            actor=account,
            summary=f"Handoff to scene={_target_scene_name} node={target_node}",
            payload={
                "repository": repository,
                "issue_number": issue_number,
                "target_scene_id": target_scene_id,
                "target_node": target_node,
                "carried_context": _cc,
                "target_assignee": target_assignee,
                "engine_config": engine_config,
                "context": context[:500],
                "source_seq": int(source_seq or 0),
                "ref_seq": int(source_seq or 0),
            },
            status="completed",
            scene_id=target_scene_id,
        )
    except Exception as _ce:
        log.warning(f"A2A #329: cross_scene_handoff event record failed: {_ce}")

    # 7. Dispatch A2A to target_node in target scene (normal A2A flow, but with scene override)
    # The target_node (vod) will receive the carried_context via the a2a context field.
    _handoff_context = context
    if not _handoff_context and _cc:
        # Issue #5443：空 context 兜底尾句同样随目标场景 issue 节点技能自适应，
        # 复盘/评审类场景不再预设 Spec 概念（原固定「Spec 参考: ...」）。
        from src.kernel.handoff_instruction import resolve_issue_handoff_instruction
        _instr_5443 = resolve_issue_handoff_instruction(target_nodes)
        _base_5443 = (f"跨流水线接续：来源 Issue #{_cc.get('source_issue_number', issue_number)}，"
                      f"目标场景 {target_scene_id}，评级 {_cc.get('rating', 'N/A')}。")
        if _instr_5443["mentions_spec"]:
            _base_5443 += f"Spec 参考: {_cc.get('spec_ref', 'N/A')}。"
        _handoff_context = _base_5443 + _instr_5443["instruction"]
    # Issue #1753: 显式在 A2A 上下文中声明承接基线，承接侧 issue Agent 可直接比对
    # Spec 头部目标分支；不一致时以该值为准纠正并留痕。
    # 复审：声明同样以 target_branch_source == target_scene_work_branch 为门——承接场景
    # 未配置 work_branch 时（含多跳残留的失效标记），旧分支只能标 UNCONFIRMED，
    # 不得宣称为「取自承接流水线运行时 GRAPE_WORK_BRANCH」的权威基线。
    _tb_1753 = str(_cc.get("target_branch", "") or "").strip()
    _tb_source_1753 = str(_cc.get("target_branch_source", "") or "").strip()
    if _tb_1753 and _tb_source_1753 == TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH:
        _baseline_note_1753 = (
            f"承接基线（目标分支）：{_tb_1753}"
            "（取自承接流水线运行时 GRAPE_WORK_BRANCH，Spec 头部源会话分支作废）"
        )
        if _cc.get("target_branch_replaced"):
            _baseline_note_1753 += f"；原值 {_cc['target_branch_replaced']} 已刷新"
    elif _tb_1753:
        _baseline_note_1753 = (
            f"承接基线（目标分支）：{_tb_1753}（UNCONFIRMED：未取到承接场景 work_branch，"
            "可能为源会话/上一跳残留分支，勿作为权威基线；以承接场景配置或运行时 GRAPE_WORK_BRANCH 为准）"
        )
        if _cc.get("target_branch_replaced"):
            _baseline_note_1753 += f"；历史原值 {_cc['target_branch_replaced']}（UNCONFIRMED，勿作为权威）"
    else:
        _baseline_note_1753 = ""
    if _baseline_note_1753:
        # 复审判断项：声明前置，避免长上下文整体 [:500] 截断时把基线声明整段截掉。
        _handoff_context = f"{_baseline_note_1753}\n{_handoff_context}" if _handoff_context else _baseline_note_1753

    # Issue #6233：跨流水线交办同样先解析 context 点名目标技能；未点名才用节点绑定。
    _handoff_skill = ""
    _handoff_skill_id = 0
    _handoff_skill_path = ""
    _handoff_skill_origin = ""
    try:
        from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
        (_handoff_skill, _handoff_skill_id, _handoff_skill_path,
         _handoff_skill_origin) = apply_target_skill(
            {}, _handoff_context, repo_key, _handoff_skill, _handoff_skill_id,
            _handoff_skill_path, _handoff_skill_origin)
    except Exception as _hs_e:
        # Issue #6820 A：跨流水线交办同样不得吞掉 name/skill_id 错档，交由 a2a_endpoint
        # 统一按可重试拒绝。
        from src.domains.mgmt.user.db import SkillDispatchBindingError as _SDE_HS
        if isinstance(_hs_e, _SDE_HS):
            raise
        log.warning(f"A2A #6233: cross-pipeline target skill selection failed: {_hs_e}")

    # Issue #6892：收口快照在落库事务回调内累积；派发段抛异常时据此回退收口，
    # 避免「源已收口、目标未接续」。快照与回退函数在 try 之外声明，异常路径可用。
    from src.api.event_store import reopen_handed_off_events as _reopen_6892
    _closed_snapshots_6892 = []
    seq = 0
    try:
        from src.api.event_store import append_event
        # Issue #6563：a2a_event 的 title 只承载 Issue 标题；链路语义由
        # payload.source_agent/target_agent 表达。
        _a2a_title = f"A2A: {target_node}"
        try:
            from src.api.issues_center import _get_issue_title
            _a2a_title = _get_issue_title(repo_key, native_issue_number(issue_number)) or _a2a_title
        except Exception:
            pass
        # Issue #6892：源场景收口与目标事件落库同一事务——目标事件提交时源节点
        # 已收口，派发前不再存在双节点窗口；收口失败随事务整体回滚，不半途提交。
        from src.api.event_store import (
            close_inflight_events_for_handoff_on_cursor as _close_on_cursor_6892,
        )

        def _close_source_on_insert_6892(_cc_cursor, _target_seq):
            try:
                _closed_snapshots_6892.extend(
                    _close_on_cursor_6892(
                        _cc_cursor, repo_key, f"#{issue_number}",
                        target_scene_id=target_scene_id,
                        source_scene_id=_source_scene_6892 or "",
                        target_node=target_node,
                        reason=(f"cross-pipeline handoff to "
                                f"{target_scene_id}/{target_node}"),
                        exclude_seqs=(_target_seq,)))
            except Exception as _close_err_6892:
                log.warning(f"A2A #6892: close source in-flight nodes failed "
                            f"issue=#{issue_number}, rolling back handoff: "
                            f"{_close_err_6892}")
                raise

        seq = append_event(
            repo_key=repo_key,
            event_type="a2a_event",
            title=_a2a_title,
            issue_id=f"#{issue_number}",
            source="a2a",
            agent_type=target_node,
            actor=account,
            summary=f"A2A: → {target_node} (cross-pipeline, scene={_target_scene_name})",
            payload={
                "repository": repository,
                "account": account,
                "issue_number": issue_number,
                "pr_number": "",
                "context": _handoff_context[:500],
                "handoff_baseline_note": _baseline_note_1753,
                "target_scene_id": target_scene_id,
                "carried_context": _cc,
                "engine_config": engine_config,
                # Issue #2050 / R3：跨流水线交棒同样要落结构化 source_seq，否则
                # patrol.structured_handoff_exists 匹配不到 → 合法交棒被判断链。
                "source_seq": int(source_seq or 0),
                "ref_seq": int(source_seq or 0),
                **({"skill_name": _handoff_skill} if _handoff_skill else {}),
                **({"skill_id": int(_handoff_skill_id)} if _handoff_skill_id else {}),
                **({"skill_origin": _handoff_skill_origin} if _handoff_skill_origin else {}),
                **({"workspace_strict": workspace_strict} if workspace_strict else {}),
            },
            status="running",
            scene_id=target_scene_id,
            on_insert=_close_source_on_insert_6892,
        )
        log.info(f"A2A #329: cross-pipeline a2a_event created seq={seq}")
        if not seq:
            log.error(f"A2A #2327: cross-pipeline event store failed for issue=#{issue_number}")
            return {"ok": False, "error": "event_store_failed"}
        # Issue #2327：与普通 A2A 派发收敛到同一实现（run_a2a_dispatch 内做引擎
        # 选择 + 入队/认领回写 runtime），不再自建 agent/handoff 且硬编码 runtime_id=0。
        # Issue #6233：未点名目标技能时才用节点绑定兜底。
        if not _handoff_skill:
            for _n in target_nodes:
                if (_n.get("id") or _n.get("tag")) == target_node:
                    _handoff_skill = _n.get("skill") or ""
                    if _handoff_skill:
                        _handoff_skill_origin = "bound"
                    break
        _handoff_evt = {
            "type": "a2a_event",
            "repository": repository,
            "source": "a2a",
            "actor": account,
            "account": account,
            "issue_id": str(issue_number) if issue_number else "",
            "_a2a_context": _handoff_context,
            "payload": {
                "repository": repository,
                "account": account,
                "issue_number": issue_number,
                "pr_number": None,
                "context": _handoff_context,
                "handoff_baseline_note": _baseline_note_1753,
                "carried_context": _cc,
                "engine_config": engine_config,
                "target_scene_id": target_scene_id,
                "source_seq": int(source_seq or 0),
                "ref_seq": int(source_seq or 0),
                **({"skill_name": _handoff_skill} if _handoff_skill else {}),
                **({"skill_id": int(_handoff_skill_id)} if _handoff_skill_id else {}),
                **({"skill_origin": _handoff_skill_origin} if _handoff_skill_origin else {}),
                **({"workspace_strict": workspace_strict} if workspace_strict else {}),
            },
        }
        if _handoff_skill_origin:
            _handoff_evt["_skill_origin"] = _handoff_skill_origin
            _he = _handoff_evt.get("_env_extra")
            if not isinstance(_he, dict):
                _he = {}
            _he["GRAPE_SKILL_ORIGIN"] = _handoff_skill_origin
            _handoff_evt["_env_extra"] = _he
        if workspace_strict:
            _he = _handoff_evt.get("_env_extra")
            if not isinstance(_he, dict):
                _he = {}
            _he["GRAPE_WORKSPACE_STRICT"] = workspace_strict
            _handoff_evt["_env_extra"] = _he
        _dispatch_res = _dispatch_handoff_a2a(
            repo_key, seq, target_node, _handoff_evt,
            issue_number=issue_number, repository=repository,
            ref_seq=int(source_seq or 0), skill_name=_handoff_skill,
            skill_id=_handoff_skill_id, skill_path=_handoff_skill_path,
            guard_state=guard_state, queue_requested=bool(queue_requested),
            queue_explicit=bool(queue_explicit),
        )
        # Issue #6892：源节点收口已随目标事件在同一事务内提交。派发未被接收
        # （失败/被拒）时还原源节点，保持源场景可重试——移交失败不收口。
        if str(_dispatch_res.get("status") or "") in ("ok", "queued"):
            if _closed_snapshots_6892:
                log.info(f"A2A #6892: closed source in-flight nodes "
                         f"issue=#{issue_number} "
                         f"seqs={[s['seq'] for s in _closed_snapshots_6892]} "
                         f"→ scene={target_scene_id} node={target_node}")
        elif _closed_snapshots_6892:
            _reopened_6892 = _reopen_6892(_closed_snapshots_6892)
            if _reopened_6892:
                log.info(f"A2A #6892: dispatch {_dispatch_res.get('status')} "
                         f"→ reopened source nodes issue=#{issue_number} "
                         f"seqs={_reopened_6892}")
        if _dispatch_res.get("status") == "queued":
            # Issue #5418：queue=true 且目标引擎不可达 → 事件原地持久排队，回显 queued。
            _qd = _dispatch_res.get("dispatch") or {}
            log.info(f"A2A #5418: cross-pipeline handoff queued seq={seq} "
                     f"target={target_node} scene={target_scene_id}")
            _queued_resp = {
                "status": "ok", "seq": seq, "agent": target_node,
                "scene": target_scene_id, "cross_pipeline": True,
                "skipped": "queued", "queued": True,
                "queue_seq": int(_qd.get("queue_seq") or seq or 0),
                "queued_count": int(_qd.get("queued_count") or 1),
                "reason": _qd.get("reason") or "engine_unreachable",
                "message": _qd.get("message") or "",
            }
            # Issue #6871：排队回执同样收敛进封闭枚举（queued 已登记）。
            _a2a_close_skip_enum(_queued_resp, path="cross_pipeline_queued")
            return {"ok": True, "response": {
                **_queued_resp,
                "handoff_result": HANDOFF_RESULT_OK,
                "source_seq": int(source_seq or 0),
            }}
        if _dispatch_res.get("status") == "rejected":
            # 终态 guard 短路：事件已由 run_a2a_dispatch 落 cancelled + event_skipped，
            # 按 A2A 契约回显 skipped/rejected，供调用方（页面/Agent）识别为拦截。
            _rej = _dispatch_res.get("dispatch") or {}
            log.info(f"A2A #329: cross-pipeline handoff rejected by terminal guard "
                     f"seq={seq} reason={_rej.get('skipped') or 'skipped'}")
            _rejected_resp = {
                "status": "ok", "seq": seq, "agent": target_node,
                "scene": target_scene_id, "cross_pipeline": True,
                "skipped": _rej.get("skipped") or "needs_human_terminal",
                "reason": _rej.get("reason") or "",
            }
            # Issue #6871：派发结果直传的 skipped 必须落在封闭枚举；未登记取值收口
            # 为失败并改以 HTTP 500 返回，不随回复 dict 的 200 静默外放。
            if _a2a_close_skip_enum(_rejected_resp, path="cross_pipeline_rejected"):
                return {"ok": True, "response": JSONResponse(status_code=500, content={
                    **_rejected_resp,
                    "handoff_result": HANDOFF_RESULT_FAILED,
                    "source_seq": int(source_seq or 0),
                })}
            return {"ok": True, "response": {
                **_rejected_resp,
                "handoff_result": HANDOFF_RESULT_REJECTED,
                "source_seq": int(source_seq or 0),
            }}
        if _dispatch_res.get("status") != "ok":
            # 失败已由 _dispatch_handoff_a2a 落 dispatch_failed 终态（可见、非僵尸），
            # 仍按 A2A 契约回显 seq 供调用方定位。
            return {"ok": True, "response": {
                "status": "failed", "seq": seq, "agent": target_node,
                "scene": target_scene_id, "cross_pipeline": True,
                "handoff_result": HANDOFF_RESULT_FAILED,
                "source_seq": int(source_seq or 0),
                "error": _dispatch_res.get("error") or "dispatch_failed",
                "dispatch_attempts": _dispatch_res.get("attempts", 1),
            }}
        # Issue #2050：成功路径也是 A2A 响应，按契约回显 handoff_result / source_seq。
        # Issue #5148：补齐与场内派发（_augment_a2a_dispatch_response）同口径的
        # `event`——本次刚创建的 seq 直接回显 running，调用方无需再立即查询
        # GET /api/a2a/status；避免读写最终一致窗口内未命中而被误判为
        # downstream=unknown 并重复交接。
        return {"ok": True, "response": {
            "status": "ok", "seq": seq, "agent": target_node, "scene": target_scene_id,
            "cross_pipeline": True, "handoff_result": HANDOFF_RESULT_OK,
            "source_seq": int(source_seq or 0),
            "event": _a2a_event_payload(
                seq, "running", target_node,
                f"#{issue_number}" if issue_number else ""),
        }}
    except Exception as _de:
        log.warning(f"A2A #329: dispatch failed: {_de}")
        # Issue #6892：派发段抛异常时源收口已随目标事件提交。目标事件没有接续
        # 执行，必须置 failed 终态，否则它会和随后还原的源节点一起成为两个在途
        # issue 节点。先收口目标、再还原源节点，收敛过程也不出现双在途。
        if seq:
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _fail_event(
                    seq, "跨流水线 A2A 派发异常，目标事件未接续",
                    diag={"code": "dispatch_failed",
                          "phase": "cross_pipeline_handoff",
                          "target_node": target_node,
                          "ref_seq": int(source_seq or 0)})
            except Exception as _fe_6892:
                log.warning(f"A2A #6892: fail target event seq={seq} failed: {_fe_6892}")
        # Issue #6892：还原源节点，保持源场景可重试。
        if _closed_snapshots_6892:
            _reopened_6892 = _reopen_6892(_closed_snapshots_6892)
            if _reopened_6892:
                log.info(f"A2A #6892: dispatch raised → reopened source nodes "
                         f"issue=#{issue_number} seqs={_reopened_6892}")
        return {"ok": False, "error": "dispatch_failed"}


_A2A_DISPATCH_STATE_ENUM = frozenset(
    ("absent", "pending", "running", "completed", "failed", "unknown"))


def _a2a_dispatch_state(found: bool, latest_status: str) -> str:
    """Issue #6531：把事件状态归一为派发登记状态（absent/pending/running/completed/failed/unknown）。

    Agent 只需一个字段即可判定是否已派发：pending/running/completed → 已登记，
    不要重复派发；absent/failed → 尚无有效派发（可重试）。

    契约（contracts/a2a_handoff_response.schema.json）把 dispatch_state 限定为
    _A2A_DISPATCH_STATE_ENUM；未识别的原始事件状态（如 busy/skipped）一律归为
    unknown，绝不原样透出，否则按 schema 校验的消费方会判失败。
    """
    if not found:
        return "absent"
    _s = str(latest_status or "").strip().lower()
    if _s in ("queued", "pending"):
        return "pending"
    if _s in ("running", "dispatched"):
        return "running"
    if _s in ("completed", "done"):
        return "completed"
    if _s in ("failed", "cancelled", "canceled", "timeout", "superseded"):
        return "failed"
    return _s if _s in _A2A_DISPATCH_STATE_ENUM else "unknown"


@router.get("/api/a2a/status", operation_id="a2a_status", tags=["a2a"],
            summary="Verify whether an A2A handoff event exists (Issue #544 L3)",
            description="Idempotency verification endpoint: query by event (seq), idempotency_key "
                        "(exact), or issue dimension (repository+issue_number[/agent]). `agent` may be "
                        "omitted: with an issue it lists every A2A event of that Issue. Use after a "
                        "timed-out POST /api/a2a to check whether the handoff event was already "
                        "created before retrying. Accepts JWT/session token/API key (public) "
                        "plus internal bot-token.")
def a2a_status_endpoint(request: Request,
                              repository: str = "",
                              issue_number: str = "",
                              agent: str = "",
                              idempotency_key: str = "",
                              event: str = "",
                              issue: str = "",
                              user: dict | None = Depends(get_user_or_none)):
    """A2A 交接核对接口（Issue #544 L3 / #4811 多维查询）。

    Issue #4811：支持三种查询维度，`--agent` 可省略——
    - `event`（事件 seq）→ 按 seq 精确查（含失败留痕）；
    - `idempotency_key` 非空 → 按 (repo_key, key) 精确查已有事件；
    - 否则按 Issue 维度（`issue` / `issue_number`）：带 `agent` 时限定该 agent，
      省略时列出该 Issue 全部 A2A 事件；命中即 found=true（含 seq/agent/status）。
    仓库归属校验与 POST /api/a2a 同口径。
    """
    _issue_query = str(issue or issue_number or "").strip()
    _event_seq = 0
    if str(event or "").strip():
        try:
            _event_seq = int(str(event).strip().lstrip("#"))
        except (TypeError, ValueError):
            raise _a2a_http_error(
                400, reason_code="invalid_event", retryable=True,
                message="event must be a positive integer event seq (e.g. '2048')")
        if _event_seq <= 0:
            raise _a2a_http_error(
                400, reason_code="invalid_event", retryable=True,
                message="event must be a positive integer event seq (e.g. '2048')")
    if not repository or repository.count("/") != 1:
        raise _a2a_http_error(
            400, reason_code="invalid_repository", retryable=True,
            message="repository is required in 'owner/repo' format")
    if not (_event_seq or idempotency_key or _issue_query):
        raise _a2a_http_error(
            400, reason_code="missing_query", retryable=True,
            message="provide at least one query dimension: event, idempotency_key, "
                    "or issue_number/issue")
    # Issue #4811 复审：issue 维度与 event/idempotency_key 同时给出时，非法 issue
    # 也要显式 400，不得因为其它维度存在就被静默忽略。
    if _issue_query and not _is_valid_issue_number(_issue_query):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message="issue_number must be a plain number (e.g. '1') or a platform issue "
                    "ident (alnum, no '#', no spaces, <= 32 chars)")

    # repo_key 解析：与 POST /api/a2a 同口径（Issue #544 审查修正②：
    # 无前缀时经 managed_repos 反查 provider，github 托管仓不再假阴性）
    # Issue #4091：未注册不再回落默认前缀 → 空串，按 fail-fast 回结构化错误码
    # （没有可回读的事件归属键，查也无意义；且此处不发起任何上游请求）。
    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    repo_key = _a2a_resolution.repo_key if _a2a_resolution.resolved else ""
    if not repo_key:
        _res_err = _a2a_resolution.error()
        _res_code = _res_err.code if _res_err else A2A_TARGET_NOT_MANAGED
        raise _a2a_http_error(
            400, reason_code=_res_code, error_code=_res_code, retryable=False,
            message=((_res_err.message() if _res_err else "")
                     or "目标仓库不在本平台已注册仓库内，无法查询其 A2A 交接记录；"
                        "请先在平台上托管该仓库或校正 owner/repo 拼写"),
            detail={
                "repo_key": _a2a_resolution.probe_key,
                "attempted_keys": list(_a2a_resolution.attempted_keys),
                "resolution_source": _a2a_resolution.resolution_source,
                "found": False,
            })

    # 鉴权：与 POST /api/a2a 同口径（用户级身份校验托管仓库 / 内部 bot、会话 token）
    # Issue #5193（有意限定会话通道）：JWT/API-Key 是用户级身份，仓库归属严格取
    # `get_managed_repos`（本人托管列表）。受理事件证据命中的通常是「未落
    # managed_repos 行但 handoff 已受理」的仓库——它本就不属于任何用户的托管列表，
    # 只有携带该仓库 repo 作用域会话/bot token 的执行侧通道能证明「我就在这个仓库
    # 工作」。若对 JWT/API-Key 放行事件证据仓库，任意登录用户仅凭 owner/repo 猜键
    # 即可读取未注册仓库的历史 A2A 交接（含 payload 上下文），构成跨租户信息泄露。
    # 因此「同一 repository status 可查到交办事件」仅在会话/bot 通道成立，JWT/API-Key
    # 仍走 managed_repos 归属校验（见测试 test_status_real_jwt_channel_requires_managed_repo）。
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            raise _a2a_http_error(
                403, reason_code="repo_forbidden", retryable=False,
                message="无权查询该仓库的 A2A 交接")
    else:
        _authorize_a2a(request, repo_key)

    import hashlib as _hashlib
    import json as _json
    from src.kernel.session_manager import db_lock
    # Issue #4811 复审：列清单/排序收敛为单点，避免四份 SELECT 漂移。
    _cols = ("seq, issue_id, agent_type, status, title, summary, "
             "created_at, payload, idempotency_key")
    _issue_key = f"#{_issue_query}"
    events: list = []
    try:
        with db_lock:
            c = _runtime_db().cursor()
            if _event_seq:
                # Issue #4811：按事件 seq 精确查（最强维度，可直接定位单条）。
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND seq=?"
                    " AND event_type='a2a_event' ORDER BY seq DESC LIMIT 20",
                    (repo_key, _event_seq))
                _rows = c.fetchall()
            elif idempotency_key:
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND idempotency_key=?"
                    " ORDER BY seq DESC LIMIT 20",
                    (repo_key, idempotency_key))
                _rows = c.fetchall()
            elif agent:
                # Issue #4811：Issue+Agent 维度（不再要求 fingerprint 命中）。
                # 先按 issue_id+agent_type 查，再按 fingerprint 兜底（兼容旧留痕）。
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=?"
                    " AND agent_type=? AND event_type='a2a_event'"
                    " ORDER BY seq DESC LIMIT 20",
                    (repo_key, _issue_key, agent))
                _rows = c.fetchall()
                if not _rows:
                    _fp = _hashlib.sha256(
                        f"{repo_key}|{_issue_query}|{agent}".encode()).hexdigest()[:16]
                    c.execute(
                        f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=?"
                        " AND event_type='a2a_event' AND payload LIKE ?"
                        " ORDER BY seq DESC LIMIT 20",
                        (repo_key, _issue_key, f'%"fingerprint": "{_fp}"%'))
                    _rows = c.fetchall()
            else:
                # Issue #4811：Issue 维度全量（`--agent` 可省略），契约与
                # docs/openapi/12-a2a.md 一致；Issue #7083 的
                # events(repo_key, issue_id, agent_type, status) 复合索引承担收敛。
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=?"
                    " AND event_type='a2a_event' ORDER BY seq DESC",
                    (repo_key, _issue_key))
                _rows = c.fetchall()
            for row in _rows:
                try:
                    _p = _json.loads(row[7] or "{}")
                except Exception:
                    _p = {}
                if not isinstance(_p, dict):
                    _p = {}
                _qinfo = _p.get("_a2a_queue") if isinstance(_p.get("_a2a_queue"), dict) else {}
                # Issue #6563：与 events 详情同口径透出「移交来源 → 交办目标」。
                from src.domains.runtime.a2a_event_identity import read_a2a_identity
                _source_agent, _target_agent = read_a2a_identity(_p, row[2])
                events.append({"seq": row[0], "issue_id": row[1], "agent": row[2],
                               "status": row[3], "title": row[4],
                               "summary": row[5] or row[4] or "",
                               "created_at": row[6],
                               "source_agent": _source_agent,
                               "target_agent": _target_agent,
                               "a2a_trace": bool(_p.get("a2a_trace")),
                               "fingerprint": _p.get("fingerprint", ""),
                               "idempotency_key": _p.get("idempotency_key", "") or (row[8] or ""),
                               "superseded_by_seq": int(_p.get("superseded_by_seq") or 0),
                               "queued": bool(_qinfo) and row[3] == "queued",
                               "existing_seq": int(_qinfo.get("existing_seq") or 0),
                               "queue_seq": row[0] if (_qinfo and row[3] == "queued") else 0,
                               # Issue #5418：queued → delivered 状态流转与 TTL/去重可观测。
                               "queue_state": _qinfo.get("state") or row[3],
                               "queue_kind": _qinfo.get("queue_kind") or "",
                               "queue_reason": _qinfo.get("reason") or "",
                               "dedup_key": _qinfo.get("dedup_key") or "",
                               "ttl_seconds": int(_qinfo.get("ttl_seconds") or 0),
                               "expires_at": _qinfo.get("expires_at") or "",
                               "enqueued_at": _qinfo.get("enqueued_at") or "",
                               "delivered_at": _qinfo.get("delivered_at") or "",
                               "queue_attempts": int(_qinfo.get("attempts") or 0)})
    except Exception as e:
        log.warning(f"A2A status lookup failed: {e}")
        raise _a2a_http_error(
            500, reason_code="status_lookup_failed", retryable=True,
            message="a2a status lookup failed")

    # Issue #2741：对最新一次尝试给出可否重派结论与建议键，减少 Agent 试错轮次。
    # 若最新行已 superseded，沿 superseded_by_seq 回溯到真正的最新尝试。
    _latest = events[0] if events else None
    if _latest:
        from src.api.event_store import find_event_by_seq
        _row = find_event_by_seq(repo_key, int(_latest.get("seq") or 0)) or {}
        _resolved = _a2a_resolve_replay_successor(repo_key, _row) if _row else {}
        if _resolved:
            _latest = {"seq": _resolved.get("seq"),
                       "status": _resolved.get("status") or "",
                       "idempotency_key": _resolved.get("idempotency_key") or ""}
    _latest_status = str((_latest or {}).get("status") or "")
    _replayable = _latest_status in _A2A_REPLAYABLE_STATUSES
    _suggested_key = ""
    _replay_reason = ""
    if _latest:
        if _replayable:
            from src.api.event_store import next_replay_idempotency_key
            _base_key = str(idempotency_key or _latest.get("idempotency_key") or "")
            if _base_key:
                _suggested_key = next_replay_idempotency_key(
                    repo_key, _base_key, int(_latest.get("seq") or 0))
            _replay_reason = (f"最新事件 seq={_latest.get('seq')} status={_latest_status} 为终态失败/取消，"
                              f"幂等键未占用：可直接用同键重派（默认派生新键），或带 "
                              f"force=true / queue=true 重派")
        elif _latest_status in ("running", "dispatched", "queued"):
            _replay_reason = (f"最新事件 seq={_latest.get('seq')} status={_latest_status} 仍在途，"
                              f"请等待其终态后再重派")
        else:
            _replay_reason = (f"最新事件 seq={_latest.get('seq')} status={_latest_status} 已完成，"
                              f"如需重派请带 force=true 或改用新轮次键")
    _queued = [e for e in events if e.get("queued")]
    # Issue #6531：给出单一的派发登记状态，Agent 无需读懂 events 列表即可判定
    # 「已派发、勿重试」（pending/running/completed）还是「未派发」（absent/failed）。
    _dispatch_state = _a2a_dispatch_state(bool(events), _latest_status)
    _already_dispatched = _dispatch_state in ("pending", "running", "completed")
    return {"found": bool(events), "repository": repository,
            "issue_number": _issue_query, "issue": _issue_query,
            "agent": agent or "",
            "event": int(_event_seq or 0),
            "idempotency_key": idempotency_key or "", "events": events,
            "replayable": _replayable,
            "suggested_idempotency_key": _suggested_key,
            "reason": _replay_reason,
            "dispatch_state": _dispatch_state,
            "already_dispatched": _already_dispatched,
            "retry_recommended": _dispatch_state in ("absent", "failed"),
            "queued": _queued, "queued_count": len(_queued)}


def _a2a_base_sha_latest_event(repo_key: str, issue_query: str = "",
                               pr_query: str = "", event_seq: int = 0) -> dict:
    """Issue #6609：定位需要回写 base 快照的最近 a2a 事件。"""
    from src.kernel.issue_ident import issue_id_candidates
    from src.kernel.session_manager import db_lock
    try:
        with db_lock:
            c = _runtime_db().cursor()
            if event_seq > 0:
                c.execute("SELECT seq, payload FROM events WHERE repo_key=? AND seq=?",
                          (repo_key, int(event_seq)))
                row = c.fetchone()
            elif issue_query:
                cands = issue_id_candidates(issue_query)
                if not cands:
                    return {}
                marks = ",".join(["?"] * len(cands))
                c.execute(
                    "SELECT seq, payload FROM events WHERE repo_key=? "
                    f"AND issue_id IN ({marks}) AND event_type='a2a_event' "
                    "ORDER BY seq DESC LIMIT 1",
                    (repo_key, *cands))
                row = c.fetchone()
            elif pr_query:
                # 主流 PR 订阅伪 id 为 `#pr_<n>_<scene>`，PR 锚点为 `#pr_<n>`；统一走
                # `_pr_number_from_pr_sub_issue_id` 同源口径，避免 `#pr_1_%` 误命中
                # `#pr_10_<scene>` 这类前缀相同的兄弟 PR。
                from src.domains.runtime.pipeline.event_pipeline import (
                    _pr_number_from_pr_sub_issue_id,
                )
                c.execute(
                    "SELECT seq, payload, issue_id FROM events WHERE repo_key=? "
                    "AND event_type='a2a_event' "
                    "AND (issue_id=? OR issue_id LIKE ? ESCAPE '|') "
                    "ORDER BY seq DESC",
                    (repo_key, f"#pr_{pr_query}", f"#pr|_{pr_query}|_%"))
                row = next(
                    ((_seq, _payload)
                     for _seq, _payload, _iid in c.fetchall()
                     if _pr_number_from_pr_sub_issue_id(_iid) == str(pr_query)),
                    None)
            else:
                return {}
    except Exception as e:  # noqa: BLE001 - 回写定位失败不影响解析结果返回
        log.warning(f"A2A base-sha resolve: locate event failed repo={repo_key}: {e}")
        return {}
    if not row:
        return {}
    try:
        payload = json.loads(row[1] or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {"seq": int(row[0] or 0), "payload": payload}


def _a2a_task_anchor(task_id: str) -> dict:
    """Issue #6771：执行任务卡的锚点（repo/issue/event）。

    执行任务卡没有 issue/PR 号可传时，用 task_id 反查所属需求与派发事件，使 base
    解析出口对「执行任务」形态同样可用。
    """
    tid = str(task_id or "").strip()
    if not tid:
        return {}
    from src.kernel.session_manager import db_lock
    try:
        with db_lock:
            c = _runtime_db().cursor()
            c.execute(
                "SELECT repo_key, issue_id, agent_type, event_seq FROM agent_tasks "
                "WHERE id=? LIMIT 1", (tid,))
            row = c.fetchone()
    except Exception as e:  # noqa: BLE001 - 反查失败按无锚点处理，解析仍按入参继续
        log.warning(f"A2A base-sha resolve: task anchor lookup failed task={tid}: {e}")
        return {}
    if not row:
        return {}
    return {"repo_key": str(row[0] or ""), "issue_id": str(row[1] or ""),
            "agent_type": str(row[2] or ""), "event_seq": int(row[3] or 0)}


@router.post("/api/a2a/base-sha/resolve",
             operation_id="a2a_base_sha_resolve", tags=["a2a"],
             summary="Resolve target base sha for a dispatch card (Issue #6609)",
             description="Resolves the target base sha for a build-PR dispatch card "
                         "(pr_number=0): PR base.sha -> same-Issue open PR base.sha -> "
                         "open PR base.ref tip -> target branch tip -> existing snapshot. "
                         "A hit is written back to the latest a2a_event of the issue/pr "
                         "anchor (clearing target_base_sha_unresolved); a miss returns an "
                         "explicit error code with the repo default branch as the candidate "
                         "target_base_ref, and never resolves the sha from that default. "
                         "Accepts JWT/session token/API key (public).")
def a2a_base_sha_resolve_endpoint(request: Request,
                                  body: A2ABaseShaResolveBody,
                                  user: dict | None = Depends(get_user_or_none)):
    from src.domains.runtime.engine.a2a_sha_authority import (
        normalize_pr_ref, resolve_target_base_sha,
    )
    from src.kernel.sha_snapshot import (
        SNAPSHOT_AT_FIELD, SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD,
        SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD, SNAPSHOT_UNRESOLVED_FIELD,
        target_base_ref_from_payload, target_base_sha_from_payload,
    )

    repository = str(body.repository or "").strip()
    if not repository or repository.count("/") != 1:
        raise _a2a_http_error(
            400, reason_code="invalid_repository", retryable=True,
            message="repository is required in 'owner/repo' format")
    _issue_query = str(body.issue_number or "").strip().lstrip("#")
    if _issue_query and not _is_valid_issue_number(_issue_query):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message="issue_number must be a plain number (e.g. '1') or a platform "
                    "issue ident (alnum, no '#', no spaces, <= 32 chars)")
    # Issue #6771：建 PR 卡带 pr_number=0（无现存 PR），0 不是真实 PR——
    # 归一为空后按目标分支 tip 解析，不再以 invalid_pr 拒绝这条闭环出口。
    _pr_query = normalize_pr_ref(body.pr_number)
    if _pr_query and not _pr_query.isdigit():
        raise _a2a_http_error(
            400, reason_code="invalid_pr", retryable=True,
            message="pr_number must be a positive PR number (e.g. '123')")
    try:
        _event_seq = int(body.event_seq or 0)
    except (TypeError, ValueError):
        raise _a2a_http_error(
            400, reason_code="invalid_event", retryable=True,
            message="event_seq must be a positive integer event seq")
    if _event_seq < 0:
        raise _a2a_http_error(
            400, reason_code="invalid_event", retryable=True,
            message="event_seq must be a positive integer event seq")

    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    repo_key = _a2a_resolution.repo_key if _a2a_resolution.resolved else ""
    if not repo_key:
        _res_err = _a2a_resolution.error()
        _res_code = _res_err.code if _res_err else A2A_TARGET_NOT_MANAGED
        raise _a2a_http_error(
            400, reason_code=_res_code, error_code=_res_code, retryable=False,
            message=((_res_err.message() if _res_err else "")
                     or "目标仓库不在本平台已注册仓库内，无法解析其目标 base sha；"
                        "请先在平台上托管该仓库或校正 owner/repo 拼写"),
            detail={"repo_key": _a2a_resolution.probe_key,
                    "attempted_keys": list(_a2a_resolution.attempted_keys),
                    "resolution_source": _a2a_resolution.resolution_source})
    # 与 GET /api/a2a/status 同口径的仓库归属校验（Issue #5193）。
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            raise _a2a_http_error(
                403, reason_code="repo_forbidden", retryable=False,
                message="无权解析该仓库的 A2A 目标 base sha")
    else:
        _authorize_a2a(request, repo_key)

    # Issue #6771：执行任务卡用 task_id 反查需求/派发事件；锚点仓库必须与入参一致，
    # 防止把一个仓库的任务绑定解析到另一个仓库。
    _task_id = str(body.task_id or "").strip()
    _task_anchor = _a2a_task_anchor(_task_id) if _task_id else {}
    if _task_anchor:
        _anchor_repo = str(_task_anchor.get("repo_key") or "")
        if _anchor_repo and _anchor_repo != repo_key:
            raise _a2a_http_error(
                400, reason_code="task_repo_mismatch", retryable=False,
                message="task_id 所属仓库与 repository 不一致")
        if not _issue_query:
            _issue_query = str(_task_anchor.get("issue_id") or "").strip().lstrip("#")
        if _event_seq <= 0:
            _event_seq = int(_task_anchor.get("event_seq") or 0)

    _target = _a2a_base_sha_latest_event(repo_key, _issue_query, _pr_query, _event_seq)
    _target_payload = (_target or {}).get("payload") or {}
    _existing_sha = target_base_sha_from_payload(_target_payload)
    _existing_ref = target_base_ref_from_payload(_target_payload)

    _pr_base_sha = ""
    _pr_base_ref = ""
    _pr_error = ""
    if _pr_query:
        try:
            from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
            _pr_info = resolve_pr_head_from_api(
                repo_key, _pr_query, with_base=True) or {}
            _pr_base_sha = str(_pr_info.get("base_sha") or "").strip()
            _pr_base_ref = str(_pr_info.get("base_ref") or "").strip()
            _pr_error = str(_pr_info.get("reason") or "").strip()
        except Exception as e:  # noqa: BLE001 - PR 查询失败仍可按分支 tip 解析
            _pr_error = f"pr_query_failed: {e}"

    _target_branch = str(body.target_branch or "").strip()
    if not _target_branch:
        _target_branch = _pr_base_ref
    if not _target_branch and _issue_query:
        try:
            from src.api.session_store import get_scene_work_branch
            _target_branch = str(get_scene_work_branch(
                repo_key, issue_id=f"#{_issue_query}") or "").strip()
        except Exception as e:  # noqa: BLE001 - 场景基线读取失败按未解析处理
            log.debug(f"A2A base-sha resolve: scene work branch lookup failed "
                      f"repo={repo_key}: {e}")

    # Issue #6874：与派发装配同一解析优先级——无显式 PR 时先预检同 Issue open PR，
    # 失败态用仓库默认分支作候选 target_base_ref（sha 仍为空、不静默回落）。
    try:
        from src.domains.runtime.engine.repogit import (
            resolve_issue_open_pr_base as _open_pr_base,
            resolve_repo_default_branch as _default_branch,
        )
    except Exception as _rb_e:  # noqa: BLE001 - 解析器不可用时按纯解析链返回
        log.warning(f"A2A base-sha resolve: repogit resolvers unavailable: {_rb_e}")
        _open_pr_base = None
        _default_branch = None
    resolved = resolve_target_base_sha(
        repo_key, pr_base_sha=_pr_base_sha, pr_base_ref=_pr_base_ref,
        target_branch=_target_branch, existing_base_sha=_existing_sha,
        existing_base_ref=_existing_ref, issue_number=_issue_query,
        open_pr_resolver=_open_pr_base,
        default_branch_resolver=_default_branch)
    if not resolved.get(SNAPSHOT_FIELD) and _pr_error and not resolved.get(
            SNAPSHOT_ERROR_FIELD):
        resolved[SNAPSHOT_ERROR_FIELD] = _pr_error

    _backfilled = False
    _backfill_seq = 0
    if resolved.get(SNAPSHOT_FIELD) and _target:
        _fields = {key: resolved.get(key) for key in (
            SNAPSHOT_FIELD, SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD,
            SNAPSHOT_AT_FIELD, SNAPSHOT_ERROR_FIELD, SNAPSHOT_UNRESOLVED_FIELD)}
        try:
            from src.api.event_store import merge_event_payload
            _backfilled = bool(merge_event_payload(
                int(_target.get("seq") or 0), _fields))
            _backfill_seq = int(_target.get("seq") or 0) if _backfilled else 0
        except Exception as e:  # noqa: BLE001 - 回写失败不改变解析结论
            log.warning(f"A2A base-sha resolve: backfill failed seq="
                        f"{_target.get('seq')}: {e}")

    _sha = str(resolved.get(SNAPSHOT_FIELD) or "").strip()
    _error = str(resolved.get(SNAPSHOT_ERROR_FIELD) or "").strip()
    # Issue #6771：base sha 解析成功只代表「规范/基线 ready」，不等于「运行环境
    # ready」。携 task_id 时回读 commit binding，单独给出环境就绪判定。
    _runtime = {}
    if _task_id:
        try:
            from src.domains.runtime.engine.commit_binding import commit_binding_view
            _cb = commit_binding_view(
                _task_id, repo_key=repo_key, issue_id=_issue_query,
                agent_type=str(_task_anchor.get("agent_type") or ""))
            _runtime = {
                "runtime_binding": str(_cb.get("runtime_binding") or "unverified"),
                "runtime_binding_reason": str(_cb.get("runtime_binding_reason") or ""),
                "runtime_binding_recovery": str(
                    _cb.get("runtime_binding_recovery") or ""),
                "workspace_id": str(_cb.get("workspace_id") or ""),
                "task_sha": str(_cb.get("task_sha") or ""),
            }
        except Exception as e:  # noqa: BLE001 - 读回失败按未就绪上报，不阻断 base 解析
            log.warning(f"A2A base-sha resolve: binding readback failed "
                        f"task={_task_id}: {e}")
            _runtime = {
                "runtime_binding": "unverified",
                "runtime_binding_reason": "commit_binding_read_error",
                "runtime_binding_recovery": "",
                "workspace_id": "", "task_sha": "",
            }
    out = {"ok": bool(_sha), "repository": repository, "repo_key": repo_key,
           "issue_number": _issue_query, "pr_number": _pr_query,
           "target_branch": _target_branch or _existing_ref,
           # spec_ready：目标 base 已确定；与 environment_ready 相互独立。
           "spec_ready": bool(_sha),
           SNAPSHOT_FIELD: _sha,
           SNAPSHOT_REF_FIELD: str(resolved.get(SNAPSHOT_REF_FIELD) or ""),
           SNAPSHOT_SOURCE_FIELD: str(resolved.get(SNAPSHOT_SOURCE_FIELD) or ""),
           SNAPSHOT_AT_FIELD: str(resolved.get(SNAPSHOT_AT_FIELD) or ""),
           SNAPSHOT_ERROR_FIELD: _error, "error": _error,
           SNAPSHOT_UNRESOLVED_FIELD: bool(
               resolved.get(SNAPSHOT_UNRESOLVED_FIELD)),
           "event_seq": _backfill_seq, "backfilled": _backfilled,
           "pr_base_sha_error": _pr_error}
    if _task_id:
        out.update(_runtime)
        # environment_ready 唯一依据 commit binding 的 verified 判定：调度成功 /
        # base 可解析都不足以证明任务工作区已绑定且可提交。
        out["environment_ready"] = (
            _runtime.get("runtime_binding") == "verified")
    return out


def _a2a_repo_fallback_check(repo_key: str, user_hint: dict | None = None) -> str:
    """Issue #671：A2A 归属校验回退——GitCode/GitHub 可达性校验（与 git-repo 透传端点同源口径）。

    managed_repos 未命中时调用（仅认证调用方）。token 解析与 git_repo_api._repo_token
    口径对齐：TokenResolver 策略链（会话/仓库 bot/全局 bot/host 用户）→ 会话用户 token
    （user_hint 提供 user_id/username 时按用户身份取）。

    返回 verdict：
    - "ok"            仓库存在且 token 可达（放行 + 幂等补录）
    - "not_found"     上游 404（仓库不存在/拼写错误）
    - "no_permission" 上游 403（仓库存在但无权限）
    - "unreachable"   网络/上游异常（无法判定）
    - "no_token"      无可用平台 token（无法判定）
    - "unsupported"   repo_key 前缀不支持
    """
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(repo_key)
    # 平台在册即可预检（原白名单只放 gitcode/github，gitee/gitlab 恒 "unsupported" →
    # 这些平台的仓库永远拿不到可达性判定，2026-11-14 深度检查发现）
    if not _owner or not _name:
        return "unsupported"
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card as _gpc

        if _provider and _gpc(_provider) is None:
            return "unsupported"
    except Exception:
        # 平台卡目录不可用 → 无法判定，按"不支持"处理（与无卡等价），不改用平台白名单
        return "unsupported"

    token = ""
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        token = TokenResolver(create_provider_from_repo_key(repo_key)).get_token(repo_key) or ""
    except Exception as _te:
        from src.kernel.ports._base import PortNotBound
        if isinstance(_te, PortNotBound):
            log.error(f"A2A fallback: assembly unavailable for {repo_key}: {_te}")
            return "assembly_unavailable"
        log.warning(f"A2A fallback: token resolver failed for {repo_key}: {_te}")

    if not token and user_hint:
        try:
            _uid = int(user_hint.get("id") or user_hint.get("user_id") or 0)
            _username = user_hint.get("username") or ""
            if not _username and _uid > 0:
                from src.domains.mgmt.public import get_grape_account_by_id
                _username = (get_grape_account_by_id(_uid) or {}).get("username", "")
            if _username or _uid > 0:
                from src.domains.mgmt.public import create_provider_from_repo_key
                token = create_provider_from_repo_key(repo_key).fetch_user_token(_username, _uid) or ""
        except Exception as _ue:
            log.warning(f"A2A fallback: user token fetch failed for {repo_key}: {_ue}")

    if not token:
        return "no_token"

    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _info = VcsApiClient(_provider, token, _owner, _name).get_repo_info() or {}
    except Exception as _ve:
        log.warning(f"A2A fallback: repo info probe failed for {repo_key}: {_ve}")
        return "unreachable"
    _err = str(_info.get("error", "") or "")
    if not _err:
        return "ok"
    _status = _info.get("status_code") or 0
    if _status == 404 or "404" in _err:
        return "not_found"
    if _status == 403 or "403" in _err:
        return "no_permission"
    return "unreachable"


def _a2a_issue_cancelled(repo_key: str, issue_number, degraded: dict | None = None) -> bool:
    """Issue #51：cancelled 任务的 A2A 信号一律拒绝（防止取消后流水线继续流转）。

    Issue #3865：`issue` 表属 runtime 域，改走 `cursor_for("runtime")`（三库下
    mgmt 主库必 1146）。查询失败**不阻断派发**（保留原 fail-open 语义，避免 DB
    抖动全量阻断 A2A），但必须打 `cancel_check_unavailable` 标记 + 结构化告警，
    否则「检查失败」与「未取消」在响应里不可区分。
    """
    if not is_native_issue_ident(issue_number):
        return False
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=? "
                "AND status='cancelled' LIMIT 1",
                (repo_key, native_issue_number(issue_number)))
            return bool(c.fetchone())
    except Exception as _ck_e:
        _a2a_gate_degraded("cancel_check_unavailable", repo_key=repo_key,
                           issue_id=f"#{issue_number}", exc=_ck_e, sink=degraded)
        return False


def _issue_exists_in_db(repo_key: str, issue_number) -> bool:
    """Issue #755：目标仓 issue 表存在性快查（平台已知 Issue 直接放行，避免每条 A2A 外呼 VCS）。

    Issue #3865：`issue` 属 runtime 域，改域读；失败仍返回 False（沿用「未命中 →
    VCS 外呼兜底」的原语义），但日志补齐路由/目标库/进程定位字段。
    """
    if not is_native_issue_ident(issue_number):
        return False
    _num = native_issue_number(issue_number)
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute("SELECT 1 FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                      (repo_key, _num))
            return bool(c.fetchone())
    except Exception as _e:
        try:
            from src.kernel import db_registry as _dbreg
            _route = _dbreg.route_of("runtime")
        except Exception as _re:  # noqa: BLE001 - 仅日志字段
            _route = f"unavailable:{type(_re).__name__}"
        log.warning(
            f"A2A #755: issue existence check degraded — runtime domain read failed: "
            f"repo={repo_key} route={_route} target_db=runtime "
            f"pid={os.getpid()} host={_host_label()}: {_e}")
        return False


def _resolve_cross_repo_issue_number(repo_key: str, issue_number, carried_context) -> tuple:
    """Issue #755 方案A：把跨仓 A2A 沿用的源仓单号解析/回填为目标仓真实落地单号。

    背景：跨仓转交时 payload.issue_number 可能是源仓单号（目标仓 VCS 404，下游任务
    注入 ISSUE_NUMBER 后全链路 404）。解析优先级：
    1. 目标仓 issue 表已有该编号行 → 原样返回（正常同仓 A2A，零行为变化）；
    2. carried_context.target_issue_number（转交建单后显式回填）且目标仓存在 → 采用；
    3. 目标仓 issue 表反查 carried_context.source_issue_number == 传入编号 → 命中
       （多命中取最大编号 = 最新落地单，与 _max_issue_from_issues 口径一致）；
    4. 均未命中 → 原样返回（unresolved，行为不变，交由方案 B 入口校验拦截）。

    返回 (resolved_number_str, via)，via ∈ {"kept","target_field","db_mapping","unresolved"}。
    """
    _num = str(issue_number or "").strip().lstrip("#")
    # Issue #3055：ident 同样走映射解析（原 isdigit 门槛让 IK* 映射恒 unresolved）
    if not is_native_issue_ident(_num):
        return _num, "unresolved"
    if _issue_exists_in_db(repo_key, _num):
        return _num, "kept"
    _cc = carried_context if isinstance(carried_context, dict) else {}
    _tgt = str(_cc.get("target_issue_number", "") or "").strip().lstrip("#")
    if is_native_issue_ident(_tgt) and _tgt != _num and _issue_exists_in_db(repo_key, _tgt):
        return _tgt, "target_field"
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute("SELECT issue_number, carried_context FROM issue WHERE repo_key=?",
                      (repo_key,))
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"A2A #755: source mapping scan degraded — runtime domain read failed: "
                    f"repo={repo_key} target_db=runtime pid={os.getpid()} "
                    f"host={_host_label()}: {_e}")
        rows = []
    _hits = []
    for _n, _raw in rows:
        if _n is None:
            continue
        try:
            _ctx = json.loads(_raw) if isinstance(_raw, str) and _raw.strip() else (_raw or {})
        except Exception:
            continue
        if isinstance(_ctx, dict) and str(_ctx.get("source_issue_number", "") or "").strip().lstrip("#") == _num:
            # Issue #3055：数字→int / ident→str（max 只在同型数字间取最新落地单）
            _hits.append(native_issue_number(_n))
    if _hits:
        _ints = [h for h in _hits if isinstance(h, int)]
        return str(max(_ints) if _ints else _hits[-1]), "db_mapping"
    return _num, "unresolved"


def _a2a_issue_vcs_check(repo_key: str, issue_number) -> str:
    """Issue #755 方案B：issue_number 在目标仓 VCS 的存在性校验（DB 未命中时兜底外呼）。

    token 口径与 _a2a_repo_fallback_check 对齐（TokenResolver 策略链，仅认证后调用）。
    返回 verdict：
    - "exists"    VCS 命中真实 Issue（放行）
    - "not_found" 上游 404（入口 400 拒绝）
    - "unknown"   无 token / 网络 / 其他错误（不阻断，防误杀正常链路）
    """
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(repo_key)
    # 同上：按平台卡在册判定，别用平台白名单（gitee/gitlab 的 Issue 存在性校验此前恒 unknown）
    if not _owner or not _name:
        return "unknown"
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card as _gpc2

        if _provider and _gpc2(_provider) is None:
            return "unknown"
    except Exception:
        return "unknown"
    if not is_native_issue_ident(issue_number):
        return "not_found"
    _num = native_issue_number(issue_number)
    token = ""
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        token = TokenResolver(create_provider_from_repo_key(repo_key)).get_token(repo_key) or ""
    except Exception as _te:
        from src.kernel.ports._base import PortNotBound
        if isinstance(_te, PortNotBound):
            log.error(f"A2A #755: assembly unavailable for {repo_key}: {_te}")
            return "assembly_unavailable"
        log.warning(f"A2A #755: token resolver failed for {repo_key}: {_te}")
    if not token:
        return "unknown"
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _info = VcsApiClient(_provider, token, _owner, _name).get_issue(_num)
    except Exception as _ve:
        log.warning(f"A2A #755: issue probe failed for {repo_key} #{_num}: {_ve}")
        return "unknown"
    if isinstance(_info, dict) and not _info.get("error"):
        return "exists"
    _err = str(_info.get("error", "") or "") if isinstance(_info, dict) else ""
    _status = _info.get("status_code") if isinstance(_info, dict) else 0
    if _status == 404 or "404" in _err:
        return "not_found"
    return "unknown"


def _a2a_register_repo(repo_key: str) -> bool:
    """Issue #671：回退放行后幂等补录 managed_repos（最小行，INSERT OR IGNORE，不覆盖既有配置）。"""
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(repo_key)
    # P3-5a：managed_repos 是 mgmt 基表，runtime 进程写入走 mgmt lib + 幂等意图
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_a2a
    _mg_a2a = _mgmt_lib_a2a(foreign_only=True)
    if _mg_a2a is not None:
        try:
            from src.kernel import cross_write as _xw_a2a
            _full = f"{_owner}/{_name}"
            _out_a2a: dict = {}

            def _apply_a2a() -> None:
                _out_a2a["changed"] = _mg_a2a.ensure_repo_row(repo_key, _owner, _name, _full)

            _res_a2a = _xw_a2a.submit(
                "mgmt", "repo_ensure", _xw_a2a.unique_key(f"repo-ensure:{repo_key}"),
                {"repo_key": repo_key,
                 "fields": {"repo_owner": _owner, "repo_name": _name, "full_name": _full}},
                _apply_a2a)
            if _res_a2a.get("status") == "failed":
                log.warning(f"A2A: fallback registration queued for retry for {repo_key}: "
                            f"{_res_a2a.get('error')}")
                return False
            log.info(f"A2A: fallback registered managed_repos row: {repo_key}")
            return True
        except Exception as _e:
            log.warning(f"A2A: fallback registration via lib failed, fallback to portable primitive: {_e}")
    try:
        from src.domains.mgmt import public as _mg_pub_reg
        _mg_pub_reg.ensure_repo_row_any(repo_key, _owner, _name, f"{_owner}/{_name}")
        log.info(f"A2A: fallback registered managed_repos row: {repo_key}")
        return True
    except Exception as _e:
        log.warning(f"A2A: fallback registration failed for {repo_key}: {_e}")
        return False


# Issue #4334：A2A 落库 payload 只组装固定字段，重派标记必须透传落库，
# 否则 watchdog 频次上限（读取已落库 payload 的 redispatch 标记）永远计数为 0。
_REDISPATCH_PAYLOAD_KEYS = ("redispatch_mode", "redispatch_of", "compensated_by",
                            "watchdog_redispatch", "_reissue")


def _copy_redispatch_markers(dst: dict, payload: dict) -> dict:
    """把重派来源标记从入参 payload 透传进落库 payload（有值才写，避免空键污染）。"""
    if not isinstance(payload, dict):
        return dst
    for key in _REDISPATCH_PAYLOAD_KEYS:
        value = payload.get(key)
        if value not in (None, "", [], {}):
            dst[key] = value
    return dst


def _a2a_pr_number(payload: dict) -> str:
    """A2A 交办 PR 号透传：只取显式 payload.pr_number，绝不回落 issue_number。

    Issue #1802：Issue 实体没有真实关联 PR 时应为空串，避免下游把 Issue 编号
    当作 PR 号注入 PR_NUMBER。
    """
    value = (payload or {}).get("pr_number", "")
    return "" if value in (None, "") else str(value)


def _a2a_compensation_intent(payload: dict, source_seq) -> tuple[int, str]:
    """Issue #5168：判定是否为手工补发请求，返回 (源事件 seq, compensated_by 文本)。

    触发口径**只认** ``compensated_by`` 类型为 ``manual``。patrol/watchdog 等其它
    补发者即使携带 ``source_event_seq`` 也不进入继承分支——否则其常规重派会被强制
    重解析源事件并被改写成 manual 语义（QA 二轮 Standards#1）。
    """
    cb_text = str((payload or {}).get("compensated_by") or "").strip()
    if cb_text.split(":", 1)[0].strip().lower() != "manual":
        return 0, ""
    try:
        seq = int(source_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    if seq <= 0:
        try:
            seq = int((payload or {}).get("source_event_seq") or 0)
        except (TypeError, ValueError):
            seq = 0
    return seq, cb_text


def _a2a_manual_compensation(*, payload: dict, issue_number, pr_number,
                             source_seq: int, repo_key: str, account: str) -> dict:
    """Issue #5168：手工补发（compensated_by=manual）从源事件继承上下文。

    触发条件（唯一）：payload.compensated_by 的标记类型为 ``manual``。

    行为：
    - 以源事件 seq 解析被补发事件；不存在/不可读/跨仓/跨 Issue → 400/503 显式报错，不降级；
    - 请求显式非空 ``pr_number``/``issue_number`` 优先，仅空缺继承源事件；
    - payload.source_seq / ref_seq 指向被补发源事件 seq（非 0），支持一跳追溯；
    - 写入结构化 ``compensated_by``（含补发者），保留原 context 文本；
    - 源事件缺 pr_number → payload.source_pr_number_missing=true 并由调用方提示。
    """
    explicit_seq, cb_text = _a2a_compensation_intent(payload, source_seq)
    if not cb_text:
        return {}
    if explicit_seq <= 0:
        raise _a2a_http_error(
            400, reason_code="missing_source_event_seq", retryable=False,
            message="manual compensation requires a non-zero source_event_seq "
                    "to resolve the source event",
            source_seq=explicit_seq)
    from src.domains.runtime import public as _rt_public_src
    try:
        src_row = _rt_public_src.event_routing_payload(explicit_seq)
    except Exception as _src_e:  # noqa: BLE001 - 读口故障显式报错，不降级为空值
        raise _a2a_http_error(
            503, reason_code="source_event_unavailable", retryable=True,
            message=f"source event seq={explicit_seq} unreadable: {_src_e}",
            source_seq=explicit_seq)
    if not src_row:
        raise _a2a_http_error(
            400, reason_code="source_event_not_found", retryable=False,
            message=f"source event seq={explicit_seq} not found; "
                    "refuse to compensate with empty context",
            source_seq=explicit_seq)
    src_repo = str(src_row.get("repo_key") or "")
    if src_repo and repo_key and src_repo != repo_key:
        raise _a2a_http_error(
            400, reason_code="source_event_repo_mismatch", retryable=False,
            message=f"source event seq={explicit_seq} belongs to {src_repo}, "
                    f"not {repo_key}",
            source_seq=explicit_seq)
    src_payload = src_row.get("payload")
    if not isinstance(src_payload, dict):
        raise _a2a_http_error(
            400, reason_code="source_event_payload_unreadable", retryable=False,
            message=f"source event seq={explicit_seq} has no readable payload",
            source_seq=explicit_seq)

    # Issue #5168（QA 二轮 Spec#1）：源事件必须与请求 Issue 一致——同仓跨 Issue
    # 继承会把别的 Issue 的 pr_number 写进本 Issue 的补发事件，下游按 payload
    # 定位到错误 PR。缺省（空白）时才允许从源事件继承（Spec#3）。
    from src.kernel.issue_ident import normalize_issue_ident as _norm_comp_ident
    src_issue = _norm_comp_ident(src_payload.get("issue_number")
                                 or src_row.get("issue_id") or "")
    req_issue = _norm_comp_ident(issue_number)
    if req_issue and src_issue and req_issue != src_issue:
        raise _a2a_http_error(
            400, reason_code="source_event_issue_mismatch", retryable=False,
            message=f"source event seq={explicit_seq} belongs to issue #{src_issue}, "
                    f"not #{req_issue}; refuse to inherit cross-issue PR context",
            source_seq=explicit_seq,
            detail={"source_issue": src_issue, "requested_issue": req_issue})

    new_issue = req_issue
    if not new_issue and src_issue:
        new_issue = src_issue
        payload["issue_number"] = src_issue

    src_pr = str(src_payload.get("pr_number") or "").strip()
    new_pr = str(pr_number or "").strip()
    source_pr_missing = False
    if not new_pr:
        if src_pr:
            new_pr = src_pr
            payload["pr_number"] = src_pr
        else:
            source_pr_missing = True
            payload["source_pr_number_missing"] = True

    marker = cb_text if cb_text else f"manual:{account or str(src_payload.get('account') or '')}"
    payload["compensated_by"] = marker
    payload["source_event_seq"] = explicit_seq
    payload["source_seq"] = explicit_seq
    payload["ref_seq"] = explicit_seq
    return {
        "source_event_seq": explicit_seq,
        "compensated_by": marker,
        "source_pr_number_missing": source_pr_missing,
        "issue_number": new_issue,
        "pr_number": new_pr,
    }


def _a2a_attach_compensation_notice(result, info: dict | None):
    """Issue #5168：补发结果在派发响应中显式回显补发标记与缺 PR 提示。"""
    if not info:
        return result
    _marker = info.get("compensated_by") or ""
    _seq = int(info.get("source_event_seq") or 0)
    _missing = bool(info.get("source_pr_number_missing"))
    _prompt = ("源事件未携带 pr_number，补发事件未回填 PR 号；请人工确认目标 PR 后再下游处理")
    if isinstance(result, dict):
        result.setdefault("compensated_by", _marker)
        result.setdefault("source_event_seq", _seq)
        if _missing:
            result.setdefault("source_pr_number_missing", True)
            result.setdefault("source_pr_number_prompt", _prompt)
        return result
    if isinstance(result, JSONResponse):
        try:
            _raw = result.body
            if isinstance(_raw, (bytes, bytearray, memoryview)):
                _raw = bytes(_raw).decode("utf-8")
            content = json.loads(_raw)
        except Exception as _e:  # noqa: BLE001 - 打标失败不影响已生成响应
            log.debug(f"A2A #5168: cannot attach compensation notice: {_e}")
            return result
        if not isinstance(content, dict):
            return result
        content.setdefault("compensated_by", _marker)
        content.setdefault("source_event_seq", _seq)
        if _missing:
            content.setdefault("source_pr_number_missing", True)
            content.setdefault("source_pr_number_prompt", _prompt)
        _kept = {}
        for _hk, _hv in result.raw_headers:
            _hk = _hk.decode("latin-1", "replace")
            if _hk.lower() in _ENTITY_HEADERS:
                continue
            _kept.setdefault(_hk, _hv.decode("latin-1", "replace"))
        return JSONResponse(status_code=result.status_code, content=content,
                            headers=_kept)
    return result


@router.post("/api/a2a", operation_id="a2a_handoff", tags=["a2a"], summary="Hand off to another agent (A2A)", description="Agent-to-Agent handoff: dispatches a new event to the target agent. Accepts JWT/session token/API key (public) plus internal bot-token. A status-gate rejection (issue_closed / task_cancelled / issue_closed_prematurely) returns HTTP 200 with ok=false and skipped=<reason>, the same envelope as other skipped handoffs; skipped is a closed enum documented in contracts/a2a_handoff_response.schema.json and an unregistered code is returned as a failure (HTTP 500, handoff_result=failed), never as a skipped success.")
async def a2a_endpoint(request: Request, body: A2AHandoffBody, user: dict | None = Depends(get_user_or_none)):
    """Agent-to-Agent 协议端点：对外安全路由（JWT/会话 token/API Key）+ 内部 bot-token 兼容。"""
    from src.domains.mgmt.user.db import SkillDispatchBindingError as _SkillBindingError
    agent_name = body.agent or ""
    payload = body.payload or {}
    # Issue #4429：请求级 workspace_strict（body 顶层优先，payload 兼容；非法值保持默认）。
    from src.domains.runtime.engine.repogit import (
        normalize_workspace_strict as _normalize_ws_strict,
    )
    _ws_strict = _normalize_ws_strict(
        getattr(body, "workspace_strict", "") or payload.get("workspace_strict", ""))
    if _ws_strict is not None:
        payload["workspace_strict"] = _ws_strict
    # Issue #2050：结构化 handoff 的源段 seq（body 顶层优先，payload 兼容）。
    try:
        _source_seq = int(body.source_event_seq or payload.get("source_event_seq")
                          or payload.get("source_seq") or 0)
    except (TypeError, ValueError):
        _source_seq = 0

    # Issue #5168（QA 二轮 Spec#3）：手工补发允许请求缺 issue_number，由源事件继承；
    # 其它派发仍强制必填。这里只做**意图判定**，源事件解析在鉴权之后。
    _, _comp_cb_text = _a2a_compensation_intent(payload, _source_seq)
    _is_manual_comp = bool(_comp_cb_text)

    if not agent_name:
        raise _a2a_http_error(400, reason_code="missing_agent", retryable=True,
                                 message="missing agent field")
    # Issue #6003：agent/repository 的存在性校验收敛到统一 helper，与后续
    # account/context 校验共用字段级错误信封（missing_required_fields）。
    from src.domains.runtime.engine.a2a_entry_validation import (
        field_error_message as _a2a_field_error_message,
        missing_required_fields as _a2a_missing_required_fields,
    )
    _a2a_identity_missing = _a2a_missing_required_fields(
        agent_name, payload, fields=("agent", "repository"))
    if _a2a_identity_missing:
        raise _a2a_http_error(
            400, reason_code="missing_required_fields", retryable=True,
            message=_a2a_field_error_message(_a2a_identity_missing),
            detail={"missing_fields": _a2a_identity_missing})
    # Issue #5129：锚点由 issue_number 硬性必填放宽为 issue_number / pr_number 至少其一。
    # PR 订阅场景（PR 未关联 Issue）以 pr_number 为锚点按 PR 维度建事件；两者都缺失时
    # 返回可读 4xx + 降级指引，不再裸报 missing issue_number。
    # Issue #5168：手工补发同样允许缺 issue_number（由源事件继承），已由下方宽松判定覆盖。
    if not payload.get("issue_number") and not payload.get("pr_number"):
        raise _a2a_http_error(
            400, reason_code="missing_anchor", error_code="A2A_MISSING_ANCHOR",
            retryable=False,
            message=("missing a2a anchor: payload.issue_number or payload.pr_number is required "
                     "(at least one). For a PR that has no linked Issue, pass pr_number and the "
                     "event is recorded by PR dimension without injecting ISSUE_NUMBER. If neither "
                     "anchor is available, post the conclusion as a PR comment and state the "
                     "degradation reason."),
            detail={
                "missing_fields": ["issue_number", "pr_number"],
                "hint": ("PR 无关联 Issue 时传 payload.pr_number；两者都没有则无法交办，"
                         "请在 PR 评论中承载结论并说明降级原因"),
                "example": {"agent": "coding", "payload": {"repository": "owner/repo",
                                                            "pr_number": "123",
                                                            "context": "..."}},
            })

    # ── A2A 入口有效性校验（a2a-input-validation-fix）：内容错误必须同步 400 拒绝，
    # 不做"存在性检查"式的放通——否则 agent 拿到 ok 后直接结束任务，错误在异步派发
    # 内部爆发，任务死机（2026-10-14 实际事故）。
    # Issue #382/#395: repository 必须是字符串——str() 字符串化会让 dict 绕过格式校验，
    # 下游 repository.startswith 对 dict 抛 AttributeError → 500。
    if not isinstance(payload.get("repository"), str):
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                                 message="invalid repository: must be a string in 'owner/repo' format")
    repository_early = payload.get("repository") or ""
    issue_number_early = str(payload.get("issue_number") or "")
    # 1. agent 名必须在平台白名单内（agent 写错目标名时立刻暴露）
    if agent_name not in DISPATCHABLE_AGENTS:
        raise _a2a_http_error(400, reason_code="invalid_agent", retryable=True,
                                 message=f"invalid agent '{agent_name}': must be one of {', '.join(DISPATCHABLE_AGENTS)}")
    # 2. issue_number 形态校验（Issue #3055）：判据唯一来源 = kernel.issue_ident；
    #    纯数字（GitCode/GitHub）与平台字符串 ident（gitee IK*）同为合法形态，
    #    "纯数字"文案退役（原 isdigit 把自家 DB 的合法 ident 拦成 400）。
    #    Issue #5129：PR 锚点路径 issue_number 允许缺省，不在此校验。
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))
    if not issue_number_early:
        _pr_anchor_raw = str(payload.get("pr_number") or "").strip().lstrip("#")
        if not _pr_anchor_raw.isdigit() or int(_pr_anchor_raw) <= 0:
            raise _a2a_http_error(
                400, reason_code="invalid_pr", error_code="A2A_INVALID_PR_ANCHOR",
                retryable=True,
                message=(f"invalid pr_number '{_pr_anchor_raw[:50]}': when issue_number is "
                         f"absent, pr_number must be a positive PR number (e.g. '123')"))
        payload["pr_number"] = _pr_anchor_raw
    # 3. repository 必须是 owner/repo 二段格式
    if repository_early.count("/") != 1 or not all(p.strip() for p in repository_early.split("/")):
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                                 message=f"invalid repository '{repository_early[:100]}': must be full 'owner/repo' format, bare repo name is not accepted")

    repository = repository_early  # Issue #382/#395: 已校验为 str，直接复用，不再取原始对象
    # Issue #1668：不再用 repository（仓库属主）兜底 account；解析放到 repo_key/单号回填后。
    _a2a_account_declared = "account" in payload  # Issue #6003：校验区分「未声明」与「显式空串」
    account = str(payload.get("account", "") or "").strip()
    context = payload.get("context", "")
    issue_number = payload.get("issue_number", "")
    pr_number = _a2a_pr_number(payload)

    # repo_key 解析：带前缀按前缀；无前缀查 managed_repos 反查实际 provider
    # （Issue #544 审查修正② / #4091：与 GET /api/a2a/status 统一走 _resolve_a2a_repo_scope）
    # Issue #4091：解析单点同时给出 resolution_source / attempted_keys；未注册时
    # repo_key 为空——下方 _repo_unregistered 分支必须拿正向证据才能继续，
    # 在此之前对外的键只作可达性探测（probe_key），禁止用于派发。
    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    _a2a_resolution_source = _a2a_resolution.resolution_source
    repo_key = (_a2a_resolution.repo_key if _a2a_resolution.resolved
                else _a2a_resolution.probe_key)
    log.info(f"A2A: agent={agent_name}, repo={repository}, repo_key={repo_key}, "
             f"resolution_source={_a2a_resolution_source or 'none'}")

    # ── 鉴权前置（Issue #5168 QA 二轮 Standards#2）──
    # 源事件补发解析会按任意 seq 读取事件，必须先完成 JWT/托管仓库校验或
    # `_authorize_a2a` 仓库级鉴权，避免未授权调用方探测其它事件。
    _a2a_session_info = None
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            # Issue #3427：a2a 403 与 token 类错误解耦——此处失败与凭据无关，
            # 是 user_repos 未关联（未同步/未加入该仓库），文案指向关联动作。
            raise _a2a_http_error(
                403, reason_code="repo_not_bound", error_code="REPO_NOT_BOUND_TO_USER",
                retryable=False,
                message=("当前用户未关联该仓库（user_repos 无关联记录，与凭据无关）："
                         "请先在仓库列表同步/加入该仓库，或由托管人在仓库成员中添加后再发起 A2A"))
    else:
        # 会话 token（repo 作用域）或 仓库 bot token（兼容存量 worker）
        _a2a_session_info = _authorize_a2a(request, repo_key)

    # Issue #7037 D2：写仓 Agent 派发前校验托管凭据（vod/issue/qa 只读，不拦）。
    # 只拦用户/API Key 发起的派发；执行侧 bot/session 通道由流水线节点守卫兜底，
    # 不在这里二次拦截（避免内部编排链在同一判据上互相死锁）。
    # Issue #7037 BK-2：跨域判据只经 mgmt.public，不直连 mgmt 域内部模块
    # （三库拓扑下 runtime 直读 mgmt 内部实现会吃过期 VIEW 列）。
    from src.domains.mgmt.public import (
        is_write_repo_agent as _is_write_repo_agent,
        require_repo_credentials_complete as _require_repo_creds,
    )
    if user and _is_write_repo_agent(agent_name):
        # 复审 CS5-16：凭据豁免不复用 A2A 的 force（那个开关的语义是越过
        # downstream_running / duplicate_key / active_dispatch 三类派发门禁）。
        # 只认 payload 里显式的 allow_incomplete_credentials；今天没有任何调用方传它，
        # 等于 A2A 链路默认不豁免——想跳过守卫必须自己写明意图。
        _allow_incomplete = bool(payload.get("allow_incomplete_credentials"))
        _require_repo_creds(repo_key, f"向 {agent_name} 派发任务", user,
                           allow_incomplete_credentials=_allow_incomplete)

    # ── Issue #5168：手工补发（compensated_by=manual）上下文继承 ──
    # 仅补发分支解析源事件并回填；常规派发（无 manual 标记/source_event_seq）行为不变。
    _compensation_info = _a2a_manual_compensation(
        payload=payload, issue_number=issue_number, pr_number=pr_number,
        source_seq=_source_seq, repo_key=repo_key, account=account)
    if _compensation_info:
        issue_number = _compensation_info.get("issue_number") or issue_number
        issue_number_early = str(issue_number or "")
        pr_number = _compensation_info.get("pr_number") or pr_number
        _source_seq = int(_compensation_info.get("source_event_seq") or 0)
        log.info(f"A2A #5168: manual compensation source_seq={_source_seq} "
                 f"issue=#{issue_number} pr={pr_number or '<missing>'} "
                 f"marker={_compensation_info.get('compensated_by')}")

    # Issue #5168（QA 二轮 Spec#3）：补发允许缺省 issue_number 并由源事件继承。
    # Issue #5129 并集：PR 锚点路径 issue_number 允许缺省（早置校验已保证
    # issue/pr 至少其一），此处不做缺 issue 的 fail-closed，只做形态校验。
    issue_number_early = str(issue_number or "")
    if issue_number_early and not _is_valid_issue_number(issue_number_early):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message=(f"invalid issue_number '{issue_number_early[:50]}': expected a plain "
                     f"number (e.g. '1') or a platform issue ident (alnum, no '#', "
                     f"no spaces, <= 32 chars)"))

    # ── Issue #755 方案A入口：跨仓单号回填 ──
    # 源仓单号在目标仓 issue 表不存在时，按 carried_context.target_issue_number /
    # DB 反查 source_issue_number 解析真实落地单号并回填 payload.issue_number；
    # 下游 evt / 事件 / 任务注入 ISSUE_NUMBER 全链路使用回填值（resolve_issue_id
    # 从 payload.issue_number 提取，回填后自然生效）。未命中不改写（行为不变）。
    try:
        _cc_755 = payload.get("carried_context") if isinstance(payload.get("carried_context"), dict) else {}
        _mapped_num, _mapped_via = _resolve_cross_repo_issue_number(repo_key, issue_number_early, _cc_755)
        if _mapped_via in ("target_field", "db_mapping") and _mapped_num != issue_number_early:
            payload["issue_number"] = _mapped_num
            issue_number_early = _mapped_num
            issue_number = _mapped_num
            if isinstance(payload.get("carried_context"), dict):
                payload["carried_context"]["target_issue_number"] = native_issue_number(_mapped_num)
            log.info(f"A2A #755: issue_number backfilled to {_mapped_num} (via {_mapped_via}, repo={repo_key})")
    except Exception as _755_e:
        log.warning(f"A2A #755: entry issue_number backfill failed, keep original: {_755_e}")

    # Issue #5129：PR 锚点只在缺 issue_number 时生效；值仅用于事件/anchor 维度，
    # 不写回 payload.issue_number（不伪造 Issue 号）。
    # 必须在 Issue #755 单号回填之后计算：回填会把 issue_number 换成目标仓真实单号，
    # 事件 issue_id / append_guarded_a2a_event 去重键 / 派发锚点须取回填后的值。
    _pr_anchor = f"pr_{pr_number}" if (pr_number and not issue_number) else ""
    _event_anchor = str(issue_number) if issue_number else _pr_anchor
    _event_anchor_ref = f"#{_event_anchor}" if _event_anchor else ""

    # Issue #1668：a2a_event 触发人账号解析（payload.account → 已认证调用方登录名 → Issue creator，空则告警）。
    # 禁止回退仓库属主：解析结果同步写入 payload.account / 事件 actor / 任务 ACCOUNT。
    _caller_login = ""
    if isinstance(user, dict):
        _caller_login = str(
            user.get("username") or user.get("login") or user.get("name") or ""
        ).strip()
    account = resolve_actor_account(
        {"type": "a2a_event", "actor": _caller_login, "payload": payload,
         "issue_id": f"#{issue_number}" if issue_number else "",
         "repository": repository},
        repo_key,
    )
    payload["account"] = account

    # ── Issue #4887：装配能力派发前预检 ──
    # 没有装配层（端口未绑定）或运行进程缺关键模块时，旧实现走到 provider 构造才抛
    # PortNotBound / ModuleNotFoundError，被压成无归因的 500/「Unexpected server error」。
    # 这里在派发边界按同一自检口径拒绝，返回含端口名/模块名/修复提示的结构化失败，
    # 并落事件 failed 终态（failure_info 可直接归因）。
    try:
        from src.kernel.assembly_selfcheck import check_assembly, format_report
        _assembly_report = check_assembly(
            role=(os.environ.get("GRAPE_PROCESS_ROLE") or "event"),
            required_ports=("vcs_cards", "vcs_provider"),
            required_modules=("src.api.pipeline_status",
                              "src.domains.runtime.vcs.platform_card"))
    except Exception as _asm_e:  # noqa: BLE001 - 自检自身异常不阻断正常请求
        log.warning(f"A2A #4887: assembly preflight skipped: {_asm_e}")
        _assembly_report = {"ok": True}
    if not _assembly_report.get("ok"):
        from src.domains.runtime.agents.failure_info import build_failure_info
        _missing_ports = list(_assembly_report.get("missing_ports") or [])
        _missing_modules = list(_assembly_report.get("missing_modules") or [])
        _asm_msg = format_report(_assembly_report) + "；" + (_assembly_report.get("hint") or "")
        _asm_fi = build_failure_info(
            error_type="AssemblyUnavailable", phase="dispatch",
            message=_asm_msg,
            port=_missing_ports[0] if _missing_ports else "",
            module=(_missing_modules[0].get("module") if _missing_modules else ""))
        log.error(f"A2A #4887: assembly unavailable before dispatch: {_asm_msg}")
        try:
            import hashlib as _asm_hashlib
            _asm_fp = _asm_hashlib.sha256(
                f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
            from src.api.event_store import append_event as _asm_append
            _asm_append(
                repo_key=repo_key, event_type="a2a_event",
                title=f"A2A 交接失败留痕: {agent_name}",
                issue_id=f"#{issue_number}" if issue_number else "#0",
                source="a2a", agent_type=agent_name, actor=account,
                summary=f"A2A assembly unavailable: {_asm_msg[:150]}",
                payload={"a2a_trace": True, "fingerprint": _asm_fp,
                         "repository": repository, "account": account,
                         "issue_number": issue_number, "error_code": "A2A_ASSEMBLY_UNAVAILABLE",
                         "failure_info": _asm_fi},
                status="failed",
                result=f"A2A 请求处理异常（未派发）：{_asm_msg[:200]}")
        except Exception as _asm_te:  # noqa: BLE001 - 留痕失败不改写结构化拒绝
            log.warning(f"A2A #4887: assembly failure trace write failed: {_asm_te}")
        return JSONResponse(status_code=503, content={
            "code": 503,
            "error_code": "A2A_ASSEMBLY_UNAVAILABLE",
            "message": "A2A 未派发：本进程装配能力不可用（端口未绑定或关键模块缺失）",
            "missing_ports": _missing_ports,
            "missing_modules": _missing_modules,
            "failure_info": _asm_fi,
            "hint": (_assembly_report.get("hint") or "")
                    + "；修复后重启对应进程，或改走已装配的进程入口重试",
            "handoff_result": HANDOFF_RESULT_FAILED,
            "source_seq": _source_seq,
        })

    # ── 仓库真实性校验（a2a-input-validation-fix 第4条，防假仓库）：
    # Issue #671 方案 B：注册表优先 + 平台可达性回退。
    # repo_key 在 managed_repos（本平台真实托管）→ 快路径放行；未命中 → 标记
    # _repo_unregistered，待鉴权通过后走 _a2a_repo_fallback_check
    # （可达性校验 + 幂等补录），保证同一 repo_key 与 git-repo 命令两链路判定一致。
    # Issue #4091：查表异常**不再 fail-open**（原 `except` 后保持 False 等价于
    # 「查不到也当已注册」——未注册键就此进入派发，必然上游 404 且被 defer 吞掉）。
    # 现在异常 → 按未注册处理并要求正向证据（探测 ok 才补录），错误码
    # A2A_MANAGED_LOOKUP_FAILED 落进事件终态供运维区分「读口故障」与「真的没注册」。
    # Issue #5193：受理事件证据只用于**读侧** status 认「handoff 已受理过」；写侧
    # handoff 仍必须做实时可达性探测——否则已下线/移除的仓库只要留有历史受理事件
    # 就会被继续受理新交办（blast radius）。证据新鲜度不设窗口，探测即实时判在/不在。
    _repo_unregistered = False
    _repo_registry_error = ""
    try:
        from src.domains.mgmt import public as _mg_pub_mr
        if not _mg_pub_mr.repo_registered_any(repo_key):
            _repo_unregistered = True
            log.info(f"A2A: repo not in managed_repos, require reachability evidence before dispatch: {repo_key}")
    except Exception as _mr_e:
        _repo_unregistered = True
        _repo_registry_error = A2A_TARGET_LOOKUP_FAILED
        log.warning(f"A2A #4091: managed_repos existence check failed (fail-closed, "
                    f"reachability evidence required): {repo_key}: {_mr_e}")

    # ── Issue #544 L2：幂等键（来源 task_id + 目标角色派生）──
    # 同仓同键的重复 A2A 请求直接返回已有事件（不创建新事件、不重复派发），
    # 供客户端在超时/失败后带键安全重试。键格式：1-128 位 [A-Za-z0-9_:.-]。
    # ⚠️ 审查修正①：键格式校验可前置（纯 400 不泄露数据），但幂等命中查询必须在
    # 鉴权（_authorize_a2a / 用户级托管校验）之后执行——否则未认证调用方可凭
    # 已有键探测并获取事件 seq/status/issue_id。命中查询见下方鉴权块之后。
    import re as _re_idem
    _idem_key = str(body.idempotency_key or payload.get("idempotency_key", "") or "").strip()
    if _idem_key and not _re_idem.fullmatch(r"[A-Za-z0-9_:.\-]{1,128}", _idem_key):
        raise _a2a_http_error(
            400, reason_code="invalid_idempotency_key", retryable=False,
            message=("invalid idempotency_key: 1-128 chars of [A-Za-z0-9_:.-] expected"
                     " (derive it from source task_id + target agent, e.g. 'task-42:qa')"))

    # Issue #2248：force/queue 解析前移到幂等键命中判定之前——否则终态旧事件会
    # 永久短路，force=true 无法让修复轮重派。ctx_key 仍按调用方原始键推导，
    # 保持 #1667 活跃/排队去重语义与派生重派键解耦。
    _force = bool(getattr(body, "force", False) or payload.get("force"))
    # Issue #6586：queue 可放 body 顶层或 payload.queue（顶层优先）；显式声明取值为
    # false 时保留 #5418 的即时失败语义，未声明则与 queue=true 同口径转持久排队。
    # 顶层显式性以 pydantic model_fields_set 判定，与 git_repo_api 的 auto_close 一致。
    _queue_top_explicit = "queue" in getattr(body, "model_fields_set", set())
    _queue_payload_explicit = isinstance(payload, dict) and "queue" in payload
    if _queue_top_explicit:
        _queue = bool(getattr(body, "queue", False))
    elif _queue_payload_explicit:
        _queue = bool(payload.get("queue"))
    else:
        _queue = False
    _queue_explicit = _queue_top_explicit or _queue_payload_explicit
    _a2a_ctx_key = _a2a_context_key(_idem_key, context)
    # Issue #2741：命中可重派终态时的重派上下文（0 = 非重派路径）。
    _queue_replay_old_seq = 0
    _replay_supersede_seq = 0

    # E1（宿主实测）：force 是「越过派发门禁」的开关，kit 侧已用提示语禁止，
    # 但宿主仍可直接调 CLI 带 force —— 服务端至少必须留痕，事后能追到谁在什么时候
    # 用 force 越过了哪道门禁（detail 只放标识，不放 payload 正文）。
    if _force:
        try:
            from src.domains.mgmt.public import log_audit as _audit_fn
            _audit_fn(
                "a2a_force_handoff",
                user_id=(user or {}).get("id", 0),
                operator_id=(user or {}).get("id", 0),
                detail={"repo_key": repo_key, "agent": agent_name,
                        "issue_number": issue_number_early, "idempotency_key": _idem_key},
            )
            log.warning(f"A2A force=true: repo={repo_key} agent={agent_name} "
                        f"issue={issue_number_early} idem={_idem_key} (dispatch gate bypassed)")
        except Exception as _fe:
            log.warning(f"A2A force audit failed: {_fe}")

    # ── Issue #544 L3：失败留痕 ──
    # 请求指纹（幂等键缺省时核对接口按它查询）；处理异常且尚未建事件 → 落失败留痕事件
    import hashlib as _hashlib
    _fingerprint = _hashlib.sha256(
        f"{repo_key}|{issue_number_early}|{agent_name}".encode()).hexdigest()[:16]
    # Issue #4909：派发幂等 fingerprint（repository + issue_number + agent +
    # payload 规范化摘要）。与 #4385 的 prrev 去重键完全隔离，不复用其 key。
    from src.api.a2a_dispatch_idempotency import (
        compute_dispatch_fingerprint, find_fingerprint_duplicate,
        A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY)
    _dispatch_fp = compute_dispatch_fingerprint(
        repository, issue_number_early, agent_name, payload)
    # Issue #3865：A2A 门禁（去重/取消）的降级标记袋。门禁读取失败不再等价于
    # 「无重复 / 未取消」，标记统一并入响应 detail，调用方与运维都能看到。
    _a2a_degraded: dict = {}
    # Issue #5034：coding 派发前「最新 QA verdict 与 PR head 对齐」门禁判定袋。
    _qa_dispatch_gate: dict = {}
    # Issue #5034 R2：仅 verdict_fail_dispatch 时生成幂等键维度（见 helper）。
    _qa_gate_markers: dict = {}
    # Issue #5132：qa 派发前「同 (PR, head_sha) / 下游 coding 运行中」门禁判定袋。
    _qa_review_gate: dict = {}
    try:
        # Issue #329: cross-pipeline handoff — extract carried context fields.
        # When target_scene_id is specified, redirect the A2A to the target scene's
        # target_node (default vod). This enables cross-pipeline continuation without
        # creating a duplicate Issue. The dedup guard (acd07be2) naturally prevents
        # duplicate issue_opened events for the same Issue in the target scene.
        target_scene_id = payload.get("target_scene_id", "")
        target_node = payload.get("target_node", "")
        carried_context = payload.get("carried_context") or {}
        target_assignee = payload.get("target_assignee", "")
        engine_config = payload.get("engine_config")

        # Issue #4922（架构守护 A14 整改，2026-11-28）：跨流水线交办缺
        # target_node 时保持 base 一贯的缺省 vod 语义（对外契约兼容，不用
        # 400 收紧既有调用方）；结构化日志留痕 + 响应 detail 带迁移提示，
        # 提示期至少一个发布周期，是否最终收紧由仓库所有者书面裁决。
        if str(target_scene_id or "").strip() and not str(target_node or "").strip():
            target_node = "vod"
            _a2a_degraded["cross_pipeline_default_node"] = (
                "target_node omitted; defaulting to 'vod' (deprecated since #4922). "
                "Pass an explicit target_node in payload; the default will be "
                "re-evaluated after a release cycle.")
            log.info(
                "A2A: cross-pipeline handoff without target_node, using default "
                f"vod (repo={repo_key} issue=#{issue_number})")

        # 鉴权已在 Issue #5168 补发解析之前完成（见函数开头），此处复用同一结果。

        # Issue #6003：鉴权通过后再复核 account/context 必填字段，避免未认证调用方
        # 借字段校验探测并泄露数据；缺失时同步 400、不创建半成品事件。
        _a2a_missing_fields = _a2a_missing_required_fields(
            agent_name, payload, account=account,
            account_declared=_a2a_account_declared,
            fields=("account", "context"))
        if _a2a_missing_fields:
            raise _a2a_http_error(
                400, reason_code="missing_required_fields", retryable=True,
                message=_a2a_field_error_message(_a2a_missing_fields),
                detail={"missing_fields": _a2a_missing_fields})

        # Issue #3201：接管 active 期间同一 Issue 的 A2A 派发统一拒绝（整 issue 冻结，
        # 不提供 force 旁路）。守门下沉在建 task 出口，这里只负责给出清晰的 409 文案。
        if issue_number:
            from src.domains.runtime.engine.takeover import active_takeover_for
            _tko_sess = active_takeover_for(repo_key, f"#{issue_number}")
            if _tko_sess:
                log.info(f"A2A: rejected — issue=#{issue_number} is under active takeover "
                         f"{_tko_sess.get('id')} (agent={_tko_sess.get('agent_type')})")
                try:
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(
                        repo_key, "a2a_event", "already_taken_over",
                        detail=f"takeover={_tko_sess.get('id') or ''}",
                        issue_id=f"#{issue_number}")
                except Exception as _tko_audit_e:
                    log.warning(f"A2A: takeover skip audit failed: {_tko_audit_e}")
                _tko_message = (f"Issue #{issue_number} 正被 "
                                f"{_tko_sess.get('username') or '用户'} 接管中（"
                                f"takeover={_tko_sess.get('id')}），禁止自动派发；"
                                f"请勿改用其它仓库键重试")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    "already_taken_over", agent=_tko_sess.get("agent_type") or "",
                    source_seq=_source_seq, status="error", status_code=409,
                    reason=_tko_message,
                    # Issue #4091：409 保留原始幂等键与结构化理由（不改写仓库键重派）
                    error_code=A2A_ALREADY_TAKEN_OVER,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    reason_code="already_taken_over",
                    retryable=False, queue=False,
                    details={"takeover_id": _tko_sess.get("id") or "",
                             "agent": _tko_sess.get("agent_type") or ""},
                    extra={"error": "already_taken_over",
                           "takeover_id": _tko_sess.get("id") or ""}),
                    _a2a_degraded)

        # Issue #1948 / #1973：解析调用方自身事件 seq，供派发门禁精确排除自身
        # running 事件（下游 qa 打回上游 coding 时不能把自己判成「下游 running」自锁）。
        _a2a_ref_seq = _a2a_source_event_seq(_a2a_session_info)
        # Issue #5379：显式 body/payload source_event_seq 是调用方自报的「自身事件」，
        # 会话反查失败（bot/跨仓 token 通道无身份）时必须回退用它做 self-exclusion，
        # 否则自身 running 事件仍会把 coding→qa 重审判成 qa_review_downstream_*。
        if not _a2a_ref_seq and _source_seq:
            _a2a_ref_seq = int(_source_seq)
        # Issue #5168：补发事件的 ref_seq 指向被补发源事件 seq（一跳追溯），
        # 不沿用调用方会话 seq，保证下游仅凭 payload 即可定位源事件。
        if _compensation_info:
            _a2a_ref_seq = int(_compensation_info.get("source_event_seq") or 0)
            _source_seq = _a2a_ref_seq
        # Issue #2050：结构化 handoff 必带源段 seq。显式 body/payload 优先；
        # 缺省时用会话反查到的调用方 event_seq 兜底，保证所有经 agent 会话发起的
        # A2A 都落结构化 source_seq（供巡检直接判定「已交棒」，文本仅降级）。
        if not _source_seq and _a2a_ref_seq:
            _source_seq = int(_a2a_ref_seq)

        # Issue #6072：跨段引用 seq 统一为仓库实时事件 seq（live 域）。archive
        # 档案段序号（如 380xx）与 live events 表序号（如 173xxx）分属两个域，
        # 不能混写进同一台账引用。这里在新增写入前把非 live 的引用归一为可解析
        # 的 live 序号；两侧都解析不到时保留原值但标注 scope 为空并告警，绝不
        # 静默丢弃审计线索。
        _ref_seq_scope = ""
        _source_seq_scope = ""
        try:
            from src.domains.runtime.event_store import is_live_event_seq as _is_live_seq
            _ref_live = bool(_a2a_ref_seq) and _is_live_seq(repo_key, int(_a2a_ref_seq))
            _src_live = bool(_source_seq) and _is_live_seq(repo_key, int(_source_seq))
            if not _ref_live and _src_live:
                # 归一不是静默覆盖：留日志保留原 ref 值，审计可回溯（Issue #6072 复审）。
                log.info(
                    f"A2A: normalize non-live ref_seq={_a2a_ref_seq} to live "
                    f"source_seq={_source_seq} (repo={repo_key})")
                _a2a_ref_seq = int(_source_seq)
                _ref_live = True
            if not _src_live and _ref_live:
                log.info(
                    f"A2A: normalize non-live source_seq={_source_seq} to live "
                    f"ref_seq={_a2a_ref_seq} (repo={repo_key})")
                _source_seq = int(_a2a_ref_seq)
                _src_live = True
            _ref_seq_scope = "live" if _ref_live else ""
            _source_seq_scope = "live" if _src_live else ""
            if (_a2a_ref_seq or _source_seq) and not (_ref_live or _src_live):
                log.warning(
                    f"A2A: cross-segment seq not in live events domain "
                    f"(ref={_a2a_ref_seq}, source={_source_seq}, repo={repo_key}) — "
                    f"kept for audit but marked unresolved")
        except Exception as _seq_scope_e:
            log.warning(f"A2A: seq domain resolve failed: {_seq_scope_e}")

        # Issue #4909 / #5357：Issue 生命周期派发门禁——把「任务被终止/失败」与
        # 「Issue 已关闭」拆成 task_cancelled / task_failed / issue_closed，分别回填
        # task_status / issue_state 与可执行恢复指引；禁止静默建任务（含跨流水线）。
        # Issue #5990：组合判定平台 status/stage 与 VCS state。真实关闭 = 两者均关闭；
        # 平台终态 + VCS open 属同步漂移（drift/recoverable），force=true 可重发恢复。
        _lifecycle_drift_force_recoverable = False
        _allow_cancelled_handoff = False
        # Issue #5260：closed Issue 显式后续语义放行标记（空=未放行）。
        _closed_followup = ""
        _allow_closed_followup = False
        # Issue #6521：closed Issue + 关联 PR 可复核时放行复核类交办。
        _allow_pr_review = False
        _pr_review_state = ""
        if issue_number:
            from src.api.a2a_dispatch_idempotency import (
                check_issue_lifecycle, record_dispatch_block_skip,
                should_allow_closed_dispatch, closed_issue_alternatives,
                A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY, A2A_ISSUE_CLOSED_REASON,
                record_pending_review_fallback,
                check_associated_pr_reviewable, A2A_REVIEW_AGENTS)
            import asyncio as _aio_closed
            _lifecycle = await _aio_closed.to_thread(
                check_issue_lifecycle, repo_key, issue_number)
            _block_code = str((_lifecycle or {}).get("code") or "")
            _task_status = str((_lifecycle or {}).get("task_status") or "")
            _issue_state = str((_lifecycle or {}).get("issue_state") or "")
            _state_source = str((_lifecycle or {}).get("state_source") or "")
            _state_source_detail = str(
                (_lifecycle or {}).get("state_source_detail") or "")
            if _block_code and _force and bool(_lifecycle.get("drift")) and bool(
                    _lifecycle.get("recoverable")):
                # Issue #5990：漂移场景的唯一 agent 可达恢复路径——handoff 调用方通常
                # 是会话 token，无法调用 user-only 的 issues resume/reopen。force=true
                # 只越过漂移，不越过真实关闭（下面仍按 _block_code 拦截）。
                _lifecycle_drift_force_recoverable = True
                log.info(
                    f"A2A #5990: force=true recover state drift "
                    f"issue=#{issue_number} platform_status="
                    f"{_lifecycle.get('platform_status')} vcs_state="
                    f"{_lifecycle.get('vcs_state')} code={_block_code}")
            if _block_code:
                # Issue #4933：Issue 虽被级联取消，但上游真实交付已落盘时允许下游
                # a2a 继续（自动恢复），与既有取消门禁同口径，避免被本前置门禁误杀。
                _cancelled_recoverable = False
                if _block_code == "task_cancelled":
                    try:
                        from src.domains.runtime.engine import cascade_resume as _cr
                        _cancelled_recoverable = _cr.issue_cancelled_recoverable(
                            repo_key, issue_number)
                    except Exception as _cre:  # noqa: BLE001 - 探测失败按不可恢复处理
                        log.warning(
                            f"A2A #5357: cascade resume probe failed "
                            f"issue=#{issue_number}: {_cre}")
                    if _cancelled_recoverable:
                        log.info(
                            f"A2A #5357: cancelled issue #{issue_number} has delivered "
                            f"upstream conclusion → auto-recover handoff to {agent_name} "
                            f"(Issue #4933)")
                        _allow_cancelled_handoff = True
                    elif _force and _issue_state == "open":
                        # Issue #6047：force=true 仅对「平台任务 cancelled 且 VCS 仍 open」
                        # 组合允许重发；VCS closed（check_issue_lifecycle 会升级为
                        # issue_closed）或 VCS 状态不可确认（unknown）一律不回退。
                        _allow_cancelled_handoff = True
                        log.info(
                            f"A2A #6047: force=true re-dispatch cancelled task "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} issue_state={_issue_state} "
                            f"source={_state_source_detail or _state_source}")
                # Issue #5260：Issue 已关闭但携带显式后续语义（context 标记或
                # force=true）时按口径 A 放行；否则保留拒绝并附结构化替代。
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    if _task_status in ("cancelled", "canceled"):
                        # Issue #6181/#6047：平台 cancelled + VCS closed 已被
                        # check_issue_lifecycle 升级为 issue_closed（真实关闭，
                        # consistent=True / recoverable=False），不得被 #5260 的
                        # force 显式后续语义越过——保留下方结构化 issue_closed 拒单；
                        # force 放行仅限 completed/done 等交付终态与 drift 场景。
                        log.info(
                            f"A2A #6181: cancelled issue really closed on VCS "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} gitcode_state={_issue_state} "
                            f"source={_state_source_detail or _state_source} "
                            f"— force follow-up not allowed")
                    else:
                        _allow_closed_followup, _closed_followup = (
                            should_allow_closed_dispatch(True, context, force=_force))
                        # Issue #6521：复核类交办的对象是 PR 而非 Issue。Issue 已关闭
                        # 但关联 PR 仍处于 open 时，放行复核角色派发，无需调用方另加
                        # 后续语义标记；PR 已合并/关闭或无法确认时保持原有拒绝。
                        if (not _allow_closed_followup and pr_number
                                and agent_name in A2A_REVIEW_AGENTS):
                            _pr_guard = await _aio_closed.to_thread(
                                check_associated_pr_reviewable, repo_key, pr_number)
                            _pr_review_state = str(_pr_guard.get("state") or "")
                            if _pr_guard.get("reviewable"):
                                _allow_pr_review = True
                                _closed_followup = f"pr_open:PR#{pr_number}"
                    if _allow_closed_followup or _allow_pr_review:
                        log.info(
                            f"A2A #5260/#6521: closed issue allowed "
                            f"(followup={_allow_closed_followup}, "
                            f"pr_review={_allow_pr_review}) "
                            f"issue=#{issue_number} repository={repository} "
                            f"agent={agent_name} state={_issue_state} "
                            f"pr_state={_pr_review_state or '-'} "
                            f"source={_state_source_detail or _state_source} "
                            f"followup={_closed_followup}")
                        _a2a_degraded["closed_followup_exempt"] = _closed_followup
                        if isinstance(payload, dict):
                            payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
                        # 仅显式后续语义路径把 Issue 拉回 processing；PR 可复核路径
                        # 的 Issue 已如常收口，只派发关联 PR 的复核，不再翻动 Issue。
                        if _allow_closed_followup:
                            try:
                                from src.domains.runtime.issues_center import (
                                    resume_issue_for_closed_followup)
                                await _aio_closed.to_thread(
                                    resume_issue_for_closed_followup,
                                    repo_key, issue_number, _closed_followup)
                            except Exception as _cfe:
                                log.warning(
                                    f"A2A #5260: closed-followup reflow exempt failed "
                                    f"issue=#{issue_number}: {_cfe}")
            _sre_release_handoff = False
            if _block_code == "issue_closed" and agent_name == "sre":
                # Issue #6141：PR 合入触发「合入后自动关闭」后，sre 发布任务的交办
                # 不应被结单侧提前关单拦死。仅当「合入自动关单（reason=merged）且
                # 发布尚未落盘（阶段未到 sre 且未发布）」时定向放行；人工关闭、
                # 创建阶段误提前关闭、已完成发布均不放宽（保持原有拦截语义）。
                try:
                    from src.domains.runtime.pr_issue_auto_close import (
                        was_autoclosed_on_merge)
                    from src.domains.runtime.issues_center import (
                        issue_pending_release)
                    if (was_autoclosed_on_merge(repo_key, issue_number)
                            and issue_pending_release(repo_key, issue_number)):
                        _sre_release_handoff = True
                        log.info(
                            f"A2A #6141: allow sre release handoff for "
                            f"merge-autoclosed issue #{issue_number} "
                            f"(release pending, repo={repo_key})")
                except Exception as _sre_gate_e:  # noqa: BLE001 - 探测失败不放宽
                    log.warning(
                        f"A2A #6141: sre release gate probe failed for "
                        f"issue #{issue_number}: {_sre_gate_e}")
            # sre 的输入是「合入」本身，Issue 关闭不该拦发布棒：合入证据在、
            # 该单还没跑过 sre、非人工终态时定向放行。判据集中在
            # sre_merge_exempt；放行时把平台卡复位为 processing+sre，远端不动。
            _sre_exempt_handoff = False
            if (_block_code in ("issue_closed", "issue_closed_prematurely")
                    and agent_name == "sre" and not _sre_release_handoff):
                try:
                    from src.domains.runtime.sre_merge_exempt import (
                        allow_sre_after_close, resume_card_for_sre)
                    _exempt_ok, _exempt_why = await _aio_closed.to_thread(
                        allow_sre_after_close, repo_key, issue_number)
                    if _exempt_ok:
                        _sre_exempt_handoff = True
                        await _aio_closed.to_thread(
                            resume_card_for_sre, repo_key, issue_number)
                        log.info(
                            f"A2A sre exempt-after-close: allowed handoff "
                            f"issue=#{issue_number} repository={repository}")
                    else:
                        log.info(
                            f"A2A sre exempt-after-close not applied: "
                            f"issue=#{issue_number} repository={repository} "
                            f"reason={_exempt_why}")
                except Exception as _sre_ex:
                    log.warning(
                        f"A2A sre exempt-after-close check failed "
                        f"issue=#{issue_number}: {_sre_ex}")
            if (_block_code and not _cancelled_recoverable
                    and not _lifecycle_drift_force_recoverable
                    and not _allow_cancelled_handoff
                    and not _allow_closed_followup
                    and not _allow_pr_review
                    and not _sre_release_handoff
                    and not _sre_exempt_handoff):
                _platform_status = str(
                    _lifecycle.get("platform_status") or _task_status or "unknown")
                _vcs_state = str(
                    _lifecycle.get("vcs_state") or _issue_state or "unknown")
                _state_source = str(_lifecycle.get("state_source") or "")
                _stage = str(_lifecycle.get("stage") or "")
                _drift = bool(_lifecycle.get("drift"))
                _recoverable = bool(_lifecycle.get("recoverable"))
                # Issue #6181：终态结构化字段——平台终态类型 / GitCode 侧 state /
                # 一致性 / 恢复动作 / 忽略错误码，调用方仅凭错误体即可判定。
                _terminal_type = str(_lifecycle.get("terminal_type") or "")
                _gitcode_state = str(
                    _lifecycle.get("gitcode_state") or _vcs_state or "unknown")
                _consistent = bool(_lifecycle.get("consistent"))
                _recovery_action = str(
                    _lifecycle.get("recovery_action") or "none")
                _ignorable = bool(_lifecycle.get("ignorable"))
                _ignore_code = str(_lifecycle.get("ignore_code") or "")
                _block_detail = record_dispatch_block_skip(
                    repo_key, issue_number, agent_name, _block_code,
                    task_status=_task_status, issue_state=_issue_state,
                    source=_state_source, source_detail=_state_source_detail,
                    terminal_type=_terminal_type,
                    gitcode_state=_gitcode_state,
                    consistent=_consistent,
                    recoverable=_recoverable,
                    ignorable=_ignorable)
                _block_error_code = {
                    "task_cancelled": A2A_TASK_CANCELLED,
                    "task_failed": A2A_TASK_FAILED,
                    "issue_closed": A2A_ISSUE_CLOSED,
                    "issue_status_drift": A2A_ISSUE_STATUS_DRIFT,
                    # Issue #6102：误提前关闭同属 A2A_ISSUE_CLOSED，但 reason_code 可区分
                    "issue_closed_prematurely": A2A_ISSUE_CLOSED,
                }.get(_block_code, A2A_ISSUE_CLOSED)
                _state_note = (f"platform_status={_platform_status},"
                               f"vcs_state={_vcs_state},"
                               f"terminal_type={_terminal_type or 'unknown'},"
                               f"gitcode_state={_gitcode_state},"
                               f"consistent={_consistent},"
                               f"recoverable={_recoverable}")
                if _block_code == "issue_status_drift":
                    _block_reason = _a2a_skip_reason(
                        _block_code, issue_number=issue_number,
                        platform_status=_platform_status, vcs_state=_vcs_state)
                else:
                    _block_reason = _a2a_skip_reason(
                        _block_code, issue_number=issue_number)
                # Issue #6181：可读 reason 同步渲染终态结构化字段，CLI 直接展示即可判定。
                _block_reason = f"{_block_reason}（{_state_note}）"
                # Issue #5260：closed Issue 拒绝附带结构化可执行替代。
                _closed_alternatives = []
                if _block_code in ("issue_closed", "issue_closed_prematurely"):
                    _closed_alternatives = closed_issue_alternatives(
                        repository, issue_number, agent_name, pr_number)
                    _block_hint = (
                        "Issue 已因合并 PR 自动关闭，直接重试无效：请在 "
                        "payload.context 写明后续语义（如「复审」/followup）"
                        "或 force=true 放行，或先 reopen Issue，或改用 PR 级"
                        "交办入口（见 detail.alternatives 的具体命令）。")
                    # Issue #6521：复核角色自动放行的前提是关联 PR 仍可复核；PR
                    # 已合并/关闭或无法确认时给出 PR 维度归因，调用方不必再猜。
                    if _pr_review_state:
                        _block_hint = (
                            f"{_block_hint}（关联 PR 当前 state={_pr_review_state}，"
                            "仅 PR 处于 open 时复核交办会自动放行）")
                else:
                    _block_hint = _a2a_lifecycle_hint(_block_code)
                # Issue #6386：仅对「已合入 PR」的 issue_closed 回落 pending-review；
                # issue_closed_prematurely（PR 未合入即误关）保留原拒绝语义，不掩盖
                # 提前关闭，也不吞掉 reopen 指引。
                if (_block_code == A2A_ISSUE_CLOSED_REASON
                        and pr_number
                        and _a2a_issue_has_merged_pr(repo_key, issue_number)):
                    _pending_detail = record_pending_review_fallback(
                        repo_key, issue_number, agent_name, pr_number,
                        repository, _block_code)
                    log.info(
                        f"A2A #6386: closed issue fallback → "
                        f"{HANDOFF_RESULT_PENDING_REVIEW} "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} pr={pr_number} code={_block_code} "
                        f"detail={_pending_detail}")
                    return _a2a_stamp_degraded(_a2a_closed_issue_pending_review(
                        _block_code, issue_number, agent_name, pr_number,
                        repository, _task_status, _issue_state,
                        _state_source, _source_seq), _a2a_degraded)
                if _ignorable and _ignore_code:
                    _block_hint = (
                        "该 Issue 已进入不可恢复终态，自动化调用方可读取 "
                        f"ignore_code={_ignore_code} 判定为「忽略」并跳过，无需重试；"
                        "如需继续请人工重新打开 Issue（reopen）后交办。")
                log.info(
                    f"A2A #5357: rejected — {_block_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"agent={agent_name} task_status={_task_status} "
                    f"issue_state={_issue_state} platform_status={_platform_status} "
                    f"vcs_state={_vcs_state} drift={_drift} "
                    f"recoverable={_recoverable} source={_state_source}")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _block_code, agent=agent_name, source_seq=_source_seq,
                    reason=_block_reason,
                    status="skipped", status_code=200, retryable=False,
                    queue=False, error_code=_block_error_code,
                    hint=_block_hint,
                    example=(
                        {"agent": agent_name or "qa", "force": True,
                         "payload": {
                             "repository": repository,
                             "issue_number": str(native_issue_number(issue_number)),
                             "pr_number": str(pr_number or ""),
                             "context": "后续复审：合并后仍需 QA 复审"}}
                        if _closed_alternatives else None),
                    task_status=_task_status, issue_state=_issue_state,
                    state_source=_state_source,
                    extra={"platform_status": _platform_status,
                           "vcs_state": _vcs_state,
                           "gitcode_state": _gitcode_state,
                           "terminal_type": _terminal_type,
                           "consistent": _consistent,
                           "recovery_action": _recovery_action,
                           "ignorable": _ignorable,
                           "ignore_code": _ignore_code,
                           "platform_stage": _stage,
                           "drift": _drift,
                           "recoverable": _recoverable},
                    detail={
                        "issue_number": native_issue_number(issue_number),
                        "repository": repository,
                        "task_status": _task_status,
                        "issue_state": _issue_state,
                        "platform_status": _platform_status,
                        "vcs_state": _vcs_state,
                        "gitcode_state": _gitcode_state,
                        "terminal_type": _terminal_type,
                        "consistent": _consistent,
                        "recovery_action": _recovery_action,
                        "ignorable": _ignorable,
                        "ignore_code": _ignore_code,
                        "platform_stage": _stage,
                        "drift": _drift,
                        "recoverable": _recoverable,
                        "issue_user_state": _issue_state,
                        "status": _task_status,
                        "state_source": _state_source,
                        "state_source_detail": _state_source_detail,
                        "audit": _block_detail,
                        **({"associated_pr_number": str(pr_number),
                            "associated_pr_state": _pr_review_state}
                           if _pr_review_state else {}),
                        **({"reopen_hint": (
                                "grape git-repo issues update --owner "
                                f"{str(repository).split('/', 1)[0] if '/' in str(repository) else '<owner>'} "
                                f"--repo {str(repository).split('/', 1)[1] if '/' in str(repository) else '<repo>'} "
                                f"--number {native_issue_number(issue_number)} "
                                "--json '{\"state\":\"open\"}'"),
                            "pr_level_handoff_hint": (
                                "改由 PR 级事件（PR 评论触发订阅链路）发起复审，"
                                "不受 Issue 关闭门禁约束"),
                            "alternatives": _closed_alternatives}
                           if _closed_alternatives else {}),
                    }), _a2a_degraded)

        if target_scene_id and issue_number:
            # Issue #2816 复审（判断项）：跨流水线派发的终态 guard 在 async 端点内
            # 用 executor 预判，避免 run_a2a_dispatch 在事件循环里同步读 VCS。
            import asyncio as _aio_cross
            _cross_guard = None
            if not _force:
                from src.api.a2a_terminal_guard import guard_terminal_dispatch
                _cross_guard = await _aio_cross.to_thread(
                    guard_terminal_dispatch, repo_key, issue_number,
                    target_node or "vod",
                    (payload if isinstance(payload, dict) else {}))
            # Issue #3758 R2：_cross_pipeline_handoff 内的 work_branch 校验会同步
            # fetch --prune / 远端 HTTP，必须放到线程池执行，避免阻塞事件循环。
            _redirect = await _aio_cross.to_thread(
                _cross_pipeline_handoff,
                repo_key, issue_number, target_scene_id, target_node or "vod",
                carried_context, target_assignee, engine_config, context, repository, account,
                source_seq=_source_seq, guard_state=_cross_guard,
                degraded=_a2a_degraded,
                workspace_strict=_ws_strict or "",
                queue_requested=bool(_queue),
                queue_explicit=_queue_explicit,
            )
            if _redirect.get("ok"):
                # Issue #2327 评审 O7：ok=True 只表示「redirect 分支已处理」，不代表派发成功——
                # 成功与否看 response.status / handoff_result（失败时仍是 ok=True + 真实 seq 回显）。
                log.info(f"A2A #329: cross-pipeline handoff redirected to scene={target_scene_id} node={target_node or 'vod'}")
                return _a2a_stamp_degraded(_redirect["response"], _a2a_degraded)
            if _redirect.get("error"):
                _skip_code = _redirect["error"]
                log.info(
                    f"A2A #329: cross-pipeline handoff skipped: code={_skip_code} "
                    f"issue=#{issue_number} repository={repository} "
                    f"target_node={target_node or 'vod'} "
                    f"reason={_a2a_skip_reason(_skip_code)}")
                # Issue #729：拦截响应透传 original_event（含 task_ref/result_ref）
                # Issue #2555：统一补 ok=false + reason + detail（目标码只回传 target_node，
                # 不回传 scene id / 节点清单）。
                _skip_detail = {}
                _skip_error_code, _skip_missing = _CROSS_PIPELINE_SKIP_CONTRACT.get(
                    _skip_code, ("", []))
                if _skip_code in ("target_scene_not_found", "target_scene_missing_node"):
                    _skip_detail = {"target_node": target_node or "vod"}
                # A2A scene gate：仓外场景交办 → 409，并把本仓库可用场景清单回传，
                # 调用方据此直接改对（不再去历史事件抄 target_scene_id）。
                _avail_scenes: list = []
                if _skip_code == "target_scene_not_in_repo":
                    _avail_scenes = _redirect.get("available_scenes") or []
                    _skip_detail = {
                        "requested_scene_id": (_redirect.get("requested_scene_id")
                                               or target_scene_id),
                        "available_scenes": _avail_scenes,
                        "target_node": target_node or "vod",
                    }
                # Full repo-scoped list, no text-side truncation: a shortened
                # message would read as "these are all the scenes you have".
                _avail_txt = "、".join(
                    f"{_s.get('name') or _s.get('id')}({_s.get('id')})"
                    for _s in _avail_scenes) or "本仓库当前无可用场景"
                _err_msg = _a2a_skip_reason(_skip_code, agent=target_node or "vod")
                _hint = ("请核对 payload.target_scene_id / payload.target_node 后重试；"
                         "可同时提供两个字段一次性完成跨流水线交办")
                if _skip_code == "target_scene_not_in_repo":
                    _err_msg = (f"目标场景 {target_scene_id!r} 未在仓库 {repository} 应用"
                                f"（交办只允许本仓库已应用的场景）；当前可用场景：{_avail_txt}。")
                    _hint = ("请先在场景中心把该场景应用到本仓库后重试，"
                             "或改用 available_scenes 中的场景；"
                             "禁止提交其它仓库/官方模板里的场景 ID")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    _skip_code, agent=target_node or "vod", source_seq=_source_seq,
                    status="error" if _skip_code == "target_scene_not_in_repo" else "ok",
                    detail=_skip_detail,
                    # A14: only target_scene_not_in_repo is 409 (weekly-13
                    # baseline semantics); the not_found / missing_node
                    # cross-pipeline skips keep HTTP 200.
                    status_code=409 if _skip_code == "target_scene_not_in_repo" else 200,
                    original_event=_redirect.get("original_event"),
                    # Issue #4922：跨流水线跳过同样透出结构化错误码/缺失字段/样例，
                    # 调用方可直接修正 target_scene_id / target_node 后重试。
                    error_code=_skip_error_code,
                    error_message=_err_msg,
                    missing_fields=_skip_missing,
                    hint=_hint,
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                ), _a2a_degraded)

        # Issue #2555：仓库归属校验（正向证据判定，置于取消判定之前）。
        _issue_vcs_verdict_cache = ""
        # 仅当「本仓无该单号 + 他仓存在该单号」同时成立才返回 repo_mismatch；
        # 命中即不再执行取消判定，避免目标仓同号取消单误报 task_cancelled。
        # QA 第 2 轮：归属还须本仓 VCS 复核——多仓同号是常态，新建单可能尚未同步进
        # grape DB（DB 无、VCS 有）；只有 VCS 也确认本仓 404 才可定性为仓库不匹配，
        # 否则沿用 #755 的 exists/unknown 放行口径，不误拒合法交办。
        if issue_number and repo_key:
            try:
                if not _issue_exists_in_db(repo_key, issue_number):
                    _other_repo_key = _issue_repo_mismatch(repo_key, issue_number)
                    _mismatch_verdict = (
                        _a2a_issue_vcs_check(repo_key, issue_number) if _other_repo_key else "")
                    if _mismatch_verdict:
                        # 供下方 #755 方案B 复用，避免同一请求重复外呼 VCS
                        _issue_vcs_verdict_cache = _mismatch_verdict
                    if _other_repo_key and _mismatch_verdict == "not_found":
                        _expected_repository = _repo_key_to_repository(_other_repo_key)
                        _rm_reason = _a2a_skip_reason(
                            "repo_mismatch", issue_number=issue_number,
                            expected_repository=_expected_repository,
                            actual_repository=repository)
                        log.info(
                            f"A2A #2555: repo mismatch — code=repo_mismatch "
                            f"issue=#{issue_number} "
                            f"expected={_expected_repository} actual={repository} "
                            f"agent={agent_name} reason={_rm_reason}")
                        return _a2a_stamp_degraded(_a2a_skip_response(
                            "repo_mismatch", agent=agent_name, source_seq=_source_seq,
                            reason=_rm_reason,
                            detail={
                                "issue_number": native_issue_number(issue_number),
                                "expected_repository": _expected_repository,
                                "actual_repository": repository,
                            }), _a2a_degraded)
            except Exception as _rm_e:
                log.warning(f"A2A #2555: repo mismatch check failed: {_rm_e}")

        # Issue #51: cancelled 任务的 A2A 信号一律拒绝（防止取消后流水线继续流转）
        # Issue #3865：issue 属 runtime 域，检查下沉到 _a2a_issue_cancelled（域读 +
        # 失败打 cancel_check_unavailable，不再静默 fail-open）。
        if issue_number and repo_key:
            if (_a2a_issue_cancelled(repo_key, issue_number, degraded=_a2a_degraded)
                    and not _lifecycle_drift_force_recoverable):
                # Issue #4933：Issue 虽被级联取消，但上游真实交付已落盘（report_missing
                # 已回填 / 结构化完成事件）时，允许下游 a2a 继续（自动恢复），不再一刀切
                # 返回 task_cancelled；用户主动取消且无交付证据则维持原拒绝语义。
                _recoverable = False
                try:
                    from src.domains.runtime.engine import cascade_resume as _cr
                    _recoverable = _cr.issue_cancelled_recoverable(repo_key, issue_number)
                    # Issue #5248：Issue 被级联取消，但**源节点工作已完成**
                    # （结构化产出 / 回填真实结论）→ 允许轻量交棒下游；
                    # 仅看 Issue 级上游交付会漏掉「本节点已完成、Issue 随后被补偿取消」。
                    if not _recoverable and _source_seq:
                        _recoverable = _cr.node_work_completed(_source_seq)
                except Exception as _cre:  # noqa: BLE001 - 探测失败按不可恢复处理
                    log.warning(f"A2A: cascade resume probe failed issue=#{issue_number}: {_cre}")
                if _recoverable:
                    log.info(
                        f"A2A: cancelled issue #{issue_number} has delivered upstream "
                        f"conclusion → auto-recover handoff to {agent_name} (Issue #4933)")
                elif _allow_cancelled_handoff:
                    # Issue #6047：force=true 已在生命周期门禁确认「VCS 仍 open」，
                    # 此处的历史 cancelled 门禁同样放行，避免二次拦截。
                    log.info(
                        f"A2A #6047: force=true bypass cancelled gate "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} (VCS open)")
                else:
                    _cancel_reason = _a2a_skip_reason(
                        "task_cancelled", issue_number=issue_number)
                    log.info(
                        f"A2A: rejected — task cancelled, code=task_cancelled "
                        f"issue=#{issue_number} repository={repository} "
                        f"agent={agent_name} status=cancelled "
                        f"reason={_cancel_reason}")
                    return _a2a_stamp_degraded(_a2a_skip_response(
                        "task_cancelled", agent=agent_name, source_seq=_source_seq,
                        reason=_cancel_reason, retryable=False, queue=False,
                        error_code=A2A_TASK_CANCELLED,
                        hint=_a2a_lifecycle_hint("task_cancelled"),
                        task_status="cancelled", issue_state="",
                        state_source="platform_task",
                        detail={
                            "issue_number": native_issue_number(issue_number),
                            "repository": repository,
                            "task_status": "cancelled",
                            "issue_state": "",
                            "status": "cancelled",
                            "recoverable": False,
                            "state_source": "platform_task",
                        }), _a2a_degraded)
        seq = 0

        # 鉴权：用户级身份（JWT/API Key，校验托管仓库）或内部 bot/会话 token（_authorize_a2a）

        import asyncio as _aio  # Issue #3349：本端点内同步 VCS 调用统一经它卸载到线程

        # Issue #671：注册表未命中 → 平台可达性回退（鉴权之后执行，
        # 未认证调用方不触发外呼）。
        # Issue #4091：本分支是「未注册仓库」的唯一出路，且必须拿到**正向证据**
        # （探测 ok）才继续；任何否定结论（404 / 403 / 无 token / 网络异常 / 平台不支持）
        # 都落事件终态 failed + 结构化 400——原实现只回一句 message、事件表不留终态，
        # 调用方拿不到 404 与错误码，交办就此静默丢失。
        if _repo_unregistered:
            _fb_hint = None
            if user and is_jwt_or_api_key(user):
                _fb_hint = user
            elif _a2a_session_info:
                _fb_hint = {"user_id": _a2a_session_info.get("user_id") or 0,
                            "username": _a2a_session_info.get("username") or ""}
            _verdict = ""
            if _fb_hint is not None:
                # Issue #3349：可达性回退是同步 VCS 调用（get_repo_info），卸载到线程，
                # 避免 async 端点在上游变慢时独占事件循环。
                _verdict = await _aio.to_thread(_a2a_repo_fallback_check, repo_key, _fb_hint)
            if _verdict == "ok":
                # 放行 + 幂等补录（自愈注册缺口，重复调用不产生重复行）
                _a2a_register_repo(repo_key)
                # 补录成功 = 已注册，后续出站硬校验按注册表证据处理
                _repo_unregistered = False
            else:
                # 无凭据（_verdict 为空）→ 不外呼，直接判不可达（A2A_TARGET_NOT_MANAGED）；
                # 有凭据的探测结论按 _A2A_REPO_VERDICT_CODES 映射。读口故障优先回显自己的码。
                _err_code = (_repo_registry_error
                             or _A2A_REPO_VERDICT_CODES.get(_verdict)
                             or A2A_TARGET_NOT_MANAGED)
                raise _a2a_target_failure(
                    repo_key=repo_key, repository=repository,
                    issue_number=issue_number, agent_name=agent_name, account=account,
                    error_code=_err_code,
                    resolution_source=_a2a_resolution_source,
                    attempted_keys=_a2a_resolution.attempted_keys,
                    context=context if isinstance(context, str) else "",
                    idempotency_key=_idem_key, fingerprint=_fingerprint)

        # ── Issue #4091：出站前 owner/repo 硬校验（单点，派发链路之前）──
        # 校验项：非空可拆两段 / 无空白 / owner 不含 @ / owner 不是 bot 或账号名形态。
        # 命中即终止并落事件终态：账号名不是仓库属主维度，一旦出站就是
        # grape_dev_bot/grape-skills 那条 404 事故路径（Spec「出站前 owner/repo 硬校验」）。
        from src.domains.runtime.a2a_repo_scope import outbound_target_error as _outbound_err
        # 审查 R2：provider 白名单在此**显式跳过**（原先的 ``not _repo_unregistered``
        # 恒为 True，是一条判据失效的死分支，注释还与行为不符）。本端点到达此处时，
        # 仓库必已由注册表背书：上方 ``_repo_unregistered`` 分支要么落终态拒绝，要么拿到
        # 可达性 ok 并 ``_a2a_register_repo()`` 补录。注册表/探测证据强于运行时平台卡
        # 枚举（缺 ``configs/platforms`` 的老 worker 枚举出空集，会误拒已注册的
        # gitee/github 仓）。「平台不支持该 provider」由探测结论
        # ``unsupported`` → ``A2A_TARGET_INVALID_PROVIDER``（_A2A_REPO_VERDICT_CODES）给出。
        # Issue #5466：账号名启发式同样跳过——已注册/补录完成即注册表证据，允许
        # ``managed_repos.bot_username == owner`` 的自反部署形态正常派发；该启发式
        # 仅保留给未注册/derived 键（未注册分支已在上面落终态或补录）。
        _target_err = _outbound_err(repo_key, skip_provider_check=True,
                                    skip_account_check=True)
        if _target_err:
            raise _a2a_target_failure(
                repo_key=repo_key, repository=repository,
                issue_number=issue_number, agent_name=agent_name, account=account,
                error_code=_target_err,
                resolution_source=_a2a_resolution_source,
                attempted_keys=_a2a_resolution.attempted_keys,
                context=context if isinstance(context, str) else "",
                idempotency_key=_idem_key, fingerprint=_fingerprint)

        # ── Issue #755 方案B：issue_number 目标仓存在性校验（鉴权后，未认证不外呼）──
        # 跨仓 A2A 沿用源仓单号（目标仓 VCS 404）会污染异步链路：入口同步 400 拒绝
        # 并提示转交建单状态（与 a2a-input-validation-fix 同口径，错误不流入异步派发）。
        # DB 快查命中（平台已知 Issue）→ 放行不外呼；VCS 明确 404 → 400；
        # 网络/无 token（unknown）→ 放行，不误杀正常链路。
        if issue_number and not _issue_exists_in_db(repo_key, issue_number):
            # Issue #3349：存在性校验同样是同步 VCS 调用（get_issue），卸载到线程。
            _issue_verdict = _issue_vcs_verdict_cache or await _aio.to_thread(
                _a2a_issue_vcs_check, repo_key, issue_number)
            if _issue_verdict == "not_found":
                log.info(f"A2A #755: rejected — issue #{issue_number} not found in target repo {repo_key}")
                raise _a2a_http_error(
                    400, reason_code="issue_not_found", retryable=False,
                    detail={"issue_number": str(issue_number), "repo_key": repo_key},
                    message=(f"issue_number '{issue_number}' not found in repository "
                             f"'{repository}' (repo_key={repo_key}): "
                             f"跨仓转交请先在目标仓完成建单，再用真实落地单号发起 A2A"))

        # Issue #4909：同 payload fingerprint 幂等预检（鉴权后，避免未认证探测）。
        # 与 #1770 时间窗/活跃门禁互补：时间窗只看 issue+scene+agent，本检把
        # payload 纳入键，同一 payload 重复事件直接幂等返回已有事件，不建第二个 task。
        if issue_number and not _force and not _idem_key:
            # 仅对「已完成」命中提前幂等返回；活跃态仍交给 #1667/#1770 既有
            # duplicate_a2a / active_dispatch / 排队三态处理（保持对外 reason 契约）。
            # Issue #2741：显式 idempotency_key 优先——走下方幂等命中分支返回
            # `idempotent:true` 原事件，不被 payload 指纹去重抢先判成 duplicate_key。
            _fp_dup = find_fingerprint_duplicate(
                repo_key, issue_number, agent_name, _dispatch_fp,
                exclude_seq=_a2a_ref_seq, statuses=("completed",))
            if _fp_dup and not _queue:
                return _a2a_stamp_degraded(_a2a_guard_skip_response(
                    repo_key, issue_number, agent_name, "",
                    "duplicate_key", _fp_dup), _a2a_degraded)

        # Issue #5034：QA verdict/PR head 对齐门禁（鉴权与目标仓校验之后、
        # 幂等命中之前）。qa 派发落被审 head sha 供后续比对；coding 派发读取最新
        # 一轮 verdict + 实时 PR head，命中「pass 且 head 一致」阻断，fail 同轮幂等。
        # Issue #5379：QA 复审被下游 coding 占用且显式 queue=true 时，延后到
        # 场景/技能解析完成后统一入队（阻塞前序=全部活跃 coding seq）。
        # Issue #6749：coding 即使 pr 缺失/"0"/"" 也进入守卫，由守卫统一归一并
        # 以 skipped=no_pr 留痕；issue 级派发因此不再触碰 PR 对齐门禁。
        _qa_review_delay_blockers = []
        if agent_name == "coding" or (pr_number and agent_name == "qa"):
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                evaluate_coding_dispatch, persist_review_head,
            )
            if agent_name == "qa":
                # Issue #5132：同 (PR, head_sha) 已完成复审 / 下游 coding 仍在
                # running/queued → 幂等跳过或延迟；force=true 显式复审可放行。
                from src.domains.runtime.engine.qa_review_dispatch_guard import (
                    evaluate_qa_review_dispatch,
                )
                _qa_review_gate = await _aio.to_thread(
                    evaluate_qa_review_dispatch, repo_key, pr_number,
                    issue_number, _a2a_ref_seq, _force, _idem_key, payload)
                _qa_review_action = str(_qa_review_gate.get("action") or "")
                if _qa_review_action == "dedupe" or (
                        _qa_review_action == "delay" and not _queue):
                    return _a2a_stamp_degraded(_a2a_qa_review_skip_response(
                        repo_key, issue_number, agent_name,
                        _qa_review_gate, pr_number,
                        repository=repository), _a2a_degraded)
                if _qa_review_action == "delay":
                    # queue=true：落 queued 事件，等全部阻塞 coding 终态后补派。
                    _qa_review_delay_blockers = sorted({
                        int(s) for s in (
                            _qa_review_gate.get("blocking_seqs")
                            or [_qa_review_gate.get("downstream_seq") or 0])
                        if int(s or 0) > 0})
                # 门禁已解析到实时 head，直接回填，避免 persist_review_head 再外呼一次。
                _gate_head = str(_qa_review_gate.get("head_sha") or "").strip()
                if _gate_head and isinstance(payload, dict) and not any(
                        str(payload.get(_k) or "").strip()
                        for _k in ("_review_head_sha", "review_head_sha")):
                    payload["_review_head_sha"] = _gate_head
                payload = await _aio.to_thread(
                    persist_review_head, repo_key, pr_number, payload)
            else:
                _qa_dispatch_gate = await _aio.to_thread(
                    evaluate_coding_dispatch, repo_key, pr_number, payload)
                # Issue #5270：force=true 越过 coding 派发去重门禁时，除通用
                # a2a_force_handoff 外再落一条本门禁专属审计（verdict/head 证据），
                # 让「是谁用 force 越过了 qa_verdict 去重」可追溯。审计失败不改派发。
                if _force and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                    try:
                        from src.domains.mgmt.public import log_audit as _qv_audit_fn
                        _qv_audit_fn(
                            "a2a_qa_verdict_force_bypass",
                            user_id=(user or {}).get("id", 0),
                            operator_id=(user or {}).get("id", 0),
                            detail={"repo_key": repo_key,
                                    "agent": agent_name,
                                    "issue_number": issue_number_early,
                                    "pr_number": str(pr_number or ""),
                                    "action": _qa_dispatch_gate.get("action") or "",
                                    "reason": _qa_dispatch_gate.get("reason") or "",
                                    "verdict": _qa_dispatch_gate.get("verdict") or "",
                                    "verdict_seq": int(
                                        _qa_dispatch_gate.get("verdict_seq") or 0),
                                    "verdict_head_sha": _qa_dispatch_gate.get(
                                        "verdict_head_sha") or "",
                                    "live_head_sha": _qa_dispatch_gate.get(
                                        "live_head_sha") or ""},
                        )
                        log.warning(
                            f"A2A #5270: force=true bypassed qa_verdict gate "
                            f"repo={repo_key} pr=#{pr_number} "
                            f"reason={_qa_dispatch_gate.get('reason') or '-'}")
                    except Exception as _qv_audit_e:  # noqa: BLE001 - 审计失败不阻断派发
                        log.warning(f"A2A #5270: qa verdict force audit failed: {_qv_audit_e}")
                _qa_gate_markers = _qa_verdict_dispatch_markers(_qa_dispatch_gate)
                _fresh_ctx = str(_qa_dispatch_gate.get("fresh_context") or "").strip()
                if _fresh_ctx and _fresh_ctx != str(context or "").strip():
                    context = _fresh_ctx
                    if isinstance(payload, dict):
                        payload["context"] = context
                    _a2a_ctx_key = _a2a_context_key(_idem_key, context)

        # Issue #544 审查修正①：幂等命中查询在鉴权之后——未认证调用方不得
        # 凭已有幂等键探测/获取事件信息（seq/status/issue_id）。
        if _idem_key:
            from src.api.event_store import find_event_by_idempotency_key
            _existing = find_event_by_idempotency_key(repo_key, _idem_key)
            if _existing:
                # Issue #2741：沿重派链取最新一次尝试（旧事件已 superseded 时）。
                _existing = _a2a_resolve_replay_successor(repo_key, _existing)
                _existing_status = str(_existing.get("status") or "")
                _existing_seq = int(_existing.get("seq") or 0)
                if _existing_status in _A2A_REPLAYABLE_STATUSES:
                    # Issue #2741：failed/cancelled/superseded 不再永久占用幂等键。
                    # 派生新键（唯一索引不变）并重派；queue=true 走排队重派。
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
                    if _force:
                        _replay_supersede_seq = _existing_seq
                        log.info(f"A2A #2741: force=true replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → replay key={_idem_key}")
                    elif _queue:
                        _queue_replay_old_seq = _existing_seq
                        log.info(f"A2A #2741: queue=true replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → queued replay key={_idem_key}")
                    else:
                        _replay_supersede_seq = _existing_seq
                        log.info(f"A2A #2741: default replay terminal hit "
                                 f"key={_req_idem_key} seq={_existing_seq} "
                                 f"status={_existing_status} → replay key={_idem_key}")
                elif _force and _existing_status in _A2A_TERMINAL_STATUSES:
                    # Issue #2248：force=true 且命中 completed/timeout 终态旧事件 → 允许重派。
                    # 新事件用轮次派生键落库，保持 (repo_key, idempotency_key) 唯一性。
                    _req_idem_key = _idem_key
                    _idem_key = _force_round_idempotency_key(
                        repo_key, _req_idem_key, _existing_seq)
                    log.info(f"A2A #2248: force=true bypass idempotency terminal hit "
                             f"key={_req_idem_key} seq={_existing_seq} "
                             f"status={_existing_status} → round key={_idem_key}")
                else:
                    from src.api.event_store import next_replay_idempotency_key
                    _suggested = ""
                    if _existing_status in _A2A_REPLAYABLE_STATUSES or _existing_status in _A2A_TERMINAL_STATUSES:
                        _suggested = next_replay_idempotency_key(
                            repo_key, _idem_key, _existing_seq)
                    log.info(f"A2A: idempotent hit key={_idem_key} seq={_existing_seq} "
                             f"status={_existing_status}, return existing event")
                    return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                        _existing, agent_name=agent_name, source_seq=_source_seq,
                        suggested_idempotency_key=_suggested),
                        _a2a_degraded)

        # PR 订阅模式拦截：PR 订阅触发的 QA 不允许 A2A（只做审查，不流转流水线）
        # 通过 session token 反查调用方 agent_tasks.issue_id：
        #   PR订阅QA 的 issue_id 以 "#pr_" 开头（伪 ID），流水线 QA 的 issue_id 是真实 Issue 号
        #   session token 通道（agent CLI 调用）可反查；bot token 通道（服务端 resume/redispatch）无身份，放行
        if _a2a_session_info and _a2a_session_info.get("session_key"):
            try:
                from src.kernel.session_manager import db_lock as _prsub_lock
                _caller_task_id = _a2a_session_info["session_key"]
                with _prsub_lock:
                    _prsub_c = _runtime_db().cursor()
                    _prsub_c.execute("SELECT issue_id FROM agent_tasks WHERE id=?", (_caller_task_id,))
                    _prsub_row = _prsub_c.fetchone()
                if _prsub_row and _prsub_row[0] and _prsub_row[0].startswith("#pr_"):
                    log.info(
                        f"A2A: rejected — PR subscription QA (task={_caller_task_id}, "
                        f"issue={_prsub_row[0]}), A2A disabled "
                        f"code=pr_subscription_a2a_disabled issue=#{issue_number} "
                        f"repository={repository} "
                        f"reason={_a2a_skip_reason('pr_subscription_a2a_disabled')}")
                    return _a2a_stamp_degraded(_a2a_skip_response(
                        "pr_subscription_a2a_disabled", agent=agent_name,
                        source_seq=_source_seq,
                        detail={"issue_number": native_issue_number(issue_number)} if issue_number else {}),
                        _a2a_degraded)
            except Exception as _prsub_e:
                log.warning(f"A2A: PR subscription check failed: {_prsub_e}")

        # Agent 启用检查（仓库级 enable，见 agent-enable-toggle-design.md）
        from src.api.session_store import is_agent_enabled
        if not is_agent_enabled(repo_key, agent_name):
            log.warning(f"A2A: agent '{agent_name}' disabled for repo={repo_key}, rejected")
            return _a2a_stamp_degraded(_a2a_skip_response(
                "agent_disabled", agent=agent_name, source_seq=_source_seq,
                status="skipped", status_code=403,
                reason=f"agent {agent_name} disabled",
                reason_code="agent_disabled", retryable=False, queue=False,
                details={"agent": agent_name}),
                _a2a_degraded)

        # 场景节点校验：目标 agent 不在当前场景的 pipeline nodes 里 → 拦截（不创建事件）
        # 防止 agent skill 硬编码 A2A 目标（如 coding→qa）与自定义场景 pipeline 冲突
        # （项目场景 nodes=单一事实源；空 nodes → 任何 agent 都不在场景 → 拦截；见 a2a-scene-node-check-fix-design.md）
        if issue_number:
            _scene_ck = _scene_node_check(repo_key, issue_number, agent_name)
            if not _scene_ck.get("in_scene"):
                # Issue #3582: 409 结构化——conflict_reason（not_in_scene /
                # node_disabled / skill_unresolvable）+ valid_targets（当前
                # 有效目标清单，与 scenes detail 同一解析函数产出），调用方
                # 可据此修正目标后重试；沿用 #2555 单点收口的 skip 响应。
                # QA 复审回归：`skipped` 保持稳定枚举 not_in_scene（旧消费方与
                # help 文档均按此字面判定），粒度归因放 conflict_reason；
                # 409 契约字段（ok/reason/detail/agent/handoff_result/source_seq）齐全。
                _reason = _scene_ck.get("conflict_reason") or REASON_NOT_IN_SCENE
                _valid = list(_scene_ck.get("valid_targets") or [])
                _scene_node_ids = [_node_id(n) for n in (_scene_ck.get("nodes") or [])]
                _nis_reason = _a2a_skip_reason("not_in_scene", agent=agent_name)
                _nis_message = (f"agent '{agent_name}' is not accepted by the current "
                                f"scene pipeline (scene={_scene_ck.get('scene_id')}, "
                                f"nodes={_scene_node_ids}, conflict_reason={_reason}, "
                                f"valid_targets={_valid})")
                log.info(f"A2A: agent '{agent_name}' not in scene '{_scene_ck.get('scene_id')}' for issue=#{issue_number}, skipped code=not_in_scene reason={_nis_reason} conflict_reason={_reason} valid_targets={_valid} (nodes={_scene_node_ids})")
                return _a2a_stamp_degraded(_a2a_skip_response(
                    "not_in_scene", agent=agent_name, source_seq=_source_seq,
                    status="skipped", status_code=409,
                    reason=_nis_reason, message=_nis_message,
                    detail={"agent": agent_name, "conflict_reason": _reason},
                    # Issue #4091：409 带结构化错误码 + 原幂等键 + 解析来源，
                    # 调用方据此判定「场景不匹配」而非「仓库键错了」，不改键重派。
                    error_code=A2A_AGENT_NOT_IN_SCENE,
                    repo_key=repo_key,
                    resolution_source=_a2a_resolution_source,
                    idempotency_key=_idem_key,
                    # Issue #4922：409 必须能直接读懂「缺什么、下一步怎么改」。
                    error_message=_nis_reason,
                    missing_fields=(
                        ["target_scene_id", "target_node"]
                        if _reason == REASON_NOT_IN_SCENE else []),
                    hint=("若目标 Agent 属于其它流水线，请改用 cross-pipeline 交办："
                          "在 payload 同时提供 target_scene_id 与 target_node，或调用 "
                          "POST /api/pipeline/handoff"),
                    example=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
                    # Issue #4811：409 子原因枚举（未挂 scene / 节点禁用 / 技能不可解析）
                    # + 不可直接重试（须先修正目标）+ 不可排队（queue=false）。
                    # 走同一映射表，保证 409 分支与文档/契约一致（不产出裸
                    # not_in_scene，而是稳定的 agent_not_in_scene）。
                    reason_code=_A2A_SKIP_REASON_CODES.get(_reason, _reason),
                    retryable=False,
                    queue=False,
                    details={"conflict_reason": _reason,
                             "valid_targets": _valid,
                             "agent": agent_name},
                    extra={
                        "scene": _scene_ck.get("scene_id"),
                        "conflict_reason": _reason,
                        "valid_targets": _valid,
                    }), _a2a_degraded)

        # Issue #2792（#2747 子单4，Spec 案 2）：前向跳步披露——零语义变更。
        # A2A 层仍「不干预」（agent 有权交办到任意目标含回滚），只把被越过的节点
        # 算成 skipped_nodes 落进事件 payload 并提醒用户。口径见 a2a_skip_nodes：
        # 回滚/相邻顺推/阶段不可解析/场景声明内 skip 全返回空 = 既有语义零变化。
        _skipped_nodes: list = []
        _legal_skip: bool = False
        _skip_current_stage: str = ""
        if issue_number:
            _skip_current_stage = _resolve_a2a_current_stage(repo_key, issue_number)
            # Issue #6455：按节点本轮终态复核——已完成/存在 running 产物的节点
            # 不列入 skipped，避免把刚完成（如 12 秒内完成）的节点误报为「本轮未执行」。
            _skip_terminal_nodes = _collect_node_terminal_states(
                repo_key, issue_number) or set()
            _skipped_nodes = _compute_skipped_nodes(
                _scene_ck.get("nodes") or [],
                _skip_current_stage,
                agent_name,
                terminal_nodes=_skip_terminal_nodes)
        # Issue #5183：合法跳步白名单——部署/发布类前向跳步（典型 issue→sre
        # 且 Issue 命中 deploy 标签/标题）仍照常落 `skipped_nodes` 事件链，但不再
        # 发用户可见提醒评论。deploy 证据是必要条件，单独 issue→sre 组合不豁免。
        if _skipped_nodes:
            _skip_labels: list = []
            _skip_target_is_deploy = (
                str(agent_name or "").strip() in _DEPLOY_TARGET_AGENTS)
            if _skip_target_is_deploy:
                # 仅目标为部署落点时才读标签（复用巡检路径的同一实现）。
                try:
                    from src.api.watchdog_redispatch_guard import load_issue_labels
                    _skip_labels = load_issue_labels(repo_key, issue_number) or []
                except Exception as e:
                    log.warning(f"A2A #5183: read issue labels failed "
                                f"issue=#{issue_number}: {e}")
                    _skip_labels = []
            _skip_title = ""
            if _skip_target_is_deploy and not _is_deploy_class(_skip_labels):
                # 标签未命中时才读标题兜底（零 API、读本地事件，按需触发）。
                try:
                    from src.api.issues_center import _get_issue_title
                    _skip_title = _get_issue_title(
                        repo_key, native_issue_number(issue_number)) or ""
                except Exception:
                    _skip_title = ""
            _legal_skip = _is_legal_forward_skip(
                _scene_ck.get("nodes") or [], _skip_current_stage, agent_name,
                labels=_skip_labels, issue_title=_skip_title)
            if _legal_skip:
                log.info(f"A2A #5183: legal forward skip (issue=#{issue_number} "
                         f"agent={agent_name} skipped={_skipped_nodes}) — "
                         f"annotated in payload, user notice suppressed")
        # 案 1 开关位（默认关闭）：打开后前向越站直接 422 拒绝、不建事件、不发提醒。
        # 本单不改案 1 门（Spec 明言案 1 不实现），合法跳步白名单只作用于提醒路径。
        # 回滚方向 `_skipped_nodes` 恒为空，故不受本开关影响（Spec：回滚不受限）。
        if _skipped_nodes and _REJECT_FORWARD_SKIP:
            log.info(f"A2A #2792: forward skip rejected (issue=#{issue_number} "
                     f"agent={agent_name} skipped={_skipped_nodes})")
            return _a2a_stamp_degraded(_a2a_skip_response(
                "forward_skip_rejected", agent=agent_name, source_seq=_source_seq,
                status="skipped", status_code=422,
                reason=(f"forward skip rejected (skipped_nodes={_skipped_nodes}): "
                        "A2A 前向越站被拒绝（案 1 已启用），请按场景节点顺序交办；"
                        "回滚/重派方向不受限制"),
                reason_code="forward_skip_rejected", retryable=False, queue=False,
                details={"skipped_nodes": _skipped_nodes},
                extra={"skipped_nodes": _skipped_nodes}), _a2a_degraded)

        # 启动后台执行目标 Agent（由 _execute_agent 判定产出后存储事件）
    except HTTPException:
        raise
    except _SkillBindingError as _sbe:
        # Issue #6820 A：错档在入队前拒绝，返回可重试结构化信封，不写普通 failed。
        log.warning(f"A2A: skill dispatch binding mismatch rejected: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as _a2a_e:
        # Issue #544 L3：应用层处理失败 → 事件表留可查的失败记录（含请求指纹），
        # 供核对接口/技能超时后自动核对使用；响应 500 带指纹。
        # Issue #4887：未捕获异常统一包装为可归因 failure_info（模块名/端口名/堆栈首帧），
        # 不再只留一句「a2a processing failed」。
        from src.domains.runtime.agents.failure_info import failure_info_from_exception
        _a2a_fi = failure_info_from_exception(_a2a_e, phase="dispatch")
        log.error(f"A2A: processing failed before event creation: {_a2a_e} "
                  f"module={_a2a_fi.get('module', '-')} port={_a2a_fi.get('port', '-')} "
                  f"at={_a2a_fi.get('first_frame', '-')}")
        try:
            from src.api.event_store import append_event as _append_trace
            _append_trace(
                repo_key=repo_key, event_type="a2a_event",
                title=f"A2A 交接失败留痕: {agent_name}",
                issue_id=f"#{issue_number}" if issue_number else "#0",
                source="a2a", agent_type=agent_name, actor=account,
                summary=f"A2A failed before event creation: {str(_a2a_e)[:150]}",
                payload={"a2a_trace": True, "fingerprint": _fingerprint,
                         "idempotency_key": _idem_key, "repository": repository,
                         "account": account, "issue_number": issue_number,
                         "pr_number": pr_number, "context": context[:500],
                         "error": str(_a2a_e)[:300], "failure_info": _a2a_fi},
                status="failed",
                result=f"A2A 请求处理异常（未派发）：{str(_a2a_e)[:200]}")
        except Exception as _te:
            log.warning(f"A2A: trace write failed: {_te}")
        return _a2a_stamp_degraded(_a2a_skip_response(
            "processing_failed", agent=agent_name, source_seq=_source_seq,
            status="failed", status_code=500,
            reason=f"a2a processing failed: {str(_a2a_e)[:150]}",
            # Issue #4811：500 也走统一失败信封，不再只给请求体摘要；保留
            # fingerprint 供按事件表留痕回查（不是请求体替换）。
            reason_code="processing_failed", retryable=True, queue=False,
            details={"fingerprint": _fingerprint},
            handoff_result=HANDOFF_RESULT_FAILED,
            # Issue #4887：保留 failure_info 供事件表回查定位模块/端口/首帧。
            extra={"fingerprint": _fingerprint,
                   "failure_info": _a2a_fi},
            hint="retry with the same idempotency_key, or verify via "
                 "GET /api/a2a/status"), _a2a_degraded)
    try:
        from src.domains.runtime.engine.direct_executor import _execute_agent
        from src.kernel.session_manager import db, db_lock
        backend = ""
        # payload.runtime_id 优先（接管场景：指定路由到本机 worker）
        runtime_id = int(payload.get("runtime_id", 0) or 0)
        skill_name = ""
        skill_id = 0
        skill_path = ""
        _skill_source = ""
        _skill_origin = ""
        repo_name = repository.split("/", 1)[-1] if "/" in repository else repository
        # Issue #6233：A2A context 显式点名目标技能 / 随单显式 skill 优先于场景节点绑定。
        try:
            from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
            (skill_name, skill_id, skill_path,
             _skill_origin) = apply_target_skill(
                payload, context, repo_key, skill_name, skill_id, skill_path,
                _skill_origin)
            if _skill_origin:
                log.info(f"A2A: target skill selected ({_skill_origin}) "
                         f"{agent_name}={skill_name} sid={skill_id}")
        except Exception as _ts_e:
            # Issue #6820 A：显式/点名技能 name/id 错档必须冒泡到端点拒绝，不能
            # 被这里吞掉后再走节点绑定/错包入队。
            if isinstance(_ts_e, _SkillBindingError):
                raise
            log.warning(f"A2A: target skill selection failed: {_ts_e}")
        try:
            with db_lock:
                c = _runtime_db().cursor()
                # payload 未指定 runtime_id 时，从 session 表查绑定的引擎
                if not runtime_id:
                    c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
                    row = c.fetchone()
                else:
                    # payload 指定了 runtime_id：只查 skill/skill_id
                    c.execute("SELECT 0, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (repo_key, agent_name))
                    row = c.fetchone()
                if row:
                    # payload 指定了 runtime_id 时不覆盖；否则用 session 表的值
                    if not runtime_id:
                        runtime_id = row[0] or 0
                    backend = ""
                    if row[0]:
                        c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[0],))
                        brow = c.fetchone()
                        if brow and brow[0]:
                            backend = brow[0]
                    # payload 指定 runtime_id 时查该 runtime 的 backend 名
                    if runtime_id and not backend:
                        c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                        brow = c.fetchone()
                        if brow and brow[0]:
                            backend = brow[0]
                    # Issue #6233：context 点名/显式目标技能优先，节点绑定仅在未点名时兜底。
                    if not _skill_origin:
                        skill_name = row[1] or ""
                        skill_id = row[2] or 0
                        if row[2]:
                            from src.domains.mgmt.public import get_skill_by_id  # 跨域走 owner public
                            _sk = get_skill_by_id(row[2])
                            if _sk:
                                skill_name = _sk.get("skill_name") or skill_name
                                skill_path = _sk.get("skill_path") or skill_name
        except Exception:
            pass

        # Issue 级场景优先：scene 非 default 时，用 issue scene 的 skill 覆盖 session 的 skill
        # 防止场景中心切换场景后污染已选定场景的 issue
        _a2a_issue_scene = ""
        if issue_number:
            try:
                from src.api.session_store import get_issue_scene
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                _a2a_issue_scene, _a2a_issue_uid = get_issue_scene(repo_key, f"#{issue_number}")
                _a2a_issue_scene = _a2a_issue_scene or "default"
                if is_plugin_mode() and _a2a_issue_scene and not _skill_origin:
                    # 2026-10-10：去掉 != "default" —— 与 event_pipeline 主路径口径一致，
                    # default 场景 skill 改动在 a2a 路径同样生效
                    # Issue #6233：仅在未点名目标技能时按场景节点绑定兜底。
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name, scene_id=_a2a_issue_scene, user_id=_a2a_issue_uid)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        # Issue #657/#1758: 统一 scope 判官，显式 skill_id 同样校验；
                        # 不匹配 → skill_resolve_failed 事件 + 400 结构化字段。
                        from src.domains.runtime.pipeline.event_pipeline import (
                            _fail_skill_resolve_event, resolve_scene_node_skill_id)
                        from src.api.scene_skill_scope import evaluate as _eval_scope
                        _node_sid = 0
                        try:
                            _node_sid = resolve_scene_node_skill_id(
                                repo_key, agent_name, scene_id=_a2a_issue_scene,
                                user_id=_a2a_issue_uid)
                        except Exception:
                            _node_sid = 0
                        _ev = _eval_scope(
                            {"skill": _pipe_skill, "skill_id": _node_sid,
                             "tag": agent_name, "id": agent_name},
                            repo_key, "repo",
                            scene_id=_a2a_issue_scene,
                            operator_id=_a2a_issue_uid or "")
                        if not _ev["ok"]:
                            from src.api.scene_skill_scope import (
                                should_degrade_skill_scope_mismatch)
                            if should_degrade_skill_scope_mismatch(_ev):
                                # Issue #6499：scope 不匹配按配置降级为一次性告警后放行。
                                from src.domains.runtime.pipeline.event_pipeline import (
                                    _alert_skill_scope_mismatch_once)
                                _alert_skill_scope_mismatch_once(
                                    repo_key, _pipe_skill, _a2a_issue_scene,
                                    agent_name, _ev)
                            else:
                                _reason = _ev["reason"]
                                _fr = _fail_skill_resolve_event(
                                    repo_key, _pipe_skill, _a2a_issue_scene, agent_name,
                                    _reason,
                                    issue_id=f"#{issue_number}" if issue_number else "",
                                    scope_info=_ev)
                                # Issue #6249：400 回执透出根因 + 至少一条可执行修复路径。
                                _fr_paths = list(_fr.get("repair_paths") or [])
                                _fr_msg = _reason
                                if _fr_paths:
                                    _fr_msg = f"{_reason}；修复路径：{_fr_paths[0]}"
                                return _a2a_stamp_degraded(JSONResponse(
                                    status_code=400,
                                    content={"code": 400, "status": "failed",
                                             "seq": _fr.get("seq", 0),
                                             "agent": agent_name,
                                             "skill": _pipe_skill,
                                             "skill_resolve_failed": True,
                                             "root_cause": _fr.get("root_cause") or "",
                                             "repair_paths": _fr_paths,
                                             "skill_scope": _ev.get("actual_scope") or "",
                                             "scene_scope": _ev.get("expected_scope") or "repo",
                                             "rebind_candidates": list(_ev.get("rebind_candidates") or []),
                                             "handoff_result": HANDOFF_RESULT_FAILED,
                                             "source_seq": _source_seq,
                                             "message": _fr_msg}), _a2a_degraded)
                        from src.domains.mgmt.public import resolve_skill_dispatch
                        # Issue #6499：owner 授权（随单 user id）且平台已降级放行时，
                        # 名字解析可命中 user 档技能；默认仍只认 repo→official。
                        from src.api.scene_skill_scope import scope_mismatch_policy
                        _allow_user = bool(_a2a_issue_uid) and (
                            scope_mismatch_policy() in ("warn", "allow"))
                        _res = resolve_skill_dispatch(
                            _pipe_skill, _node_sid, repo_key=repo_key,
                            user_id=_a2a_issue_uid, scene_id=_a2a_issue_scene,
                            node_tag=agent_name, agent_type=agent_name,
                            allow_user=_allow_user)
                        skill_id = _res["skill_id"]
                        skill_name = _res.get("skill_name") or _pipe_skill
                        skill_path = _res.get("skill_path") or _pipe_skill
                        # Issue #3789：降级来源可观测（skill_id 权威 / name_degraded）
                        _skill_source = _res.get("skill_source") or ""
                        log.info(f"A2A: issue scene skill override: {agent_name}={skill_name} sid={skill_id} (scene={_a2a_issue_scene})")
            except Exception as _oe:
                from src.domains.mgmt.user.db import SkillDispatchBindingError as _SDE
                if isinstance(_oe, _SDE):
                    # Issue #6820：name/skill_id 错档必须阻断派发，不能降级到错包继续入队。
                    raise
                log.warning(f"A2A: issue scene skill override failed: {_oe}")

        # Issue #5999：场景节点 Soul 解析——soul-only 节点必须清空 session/默认技能，
        # 且不再走 legacy 默认技能回退（否则会按 agent_type 静默装上官方技能）。
        _a2a_soul = ""
        _a2a_soul_name = ""
        if issue_number and _a2a_issue_scene:
            try:
                from src.domains.runtime.pipeline.event_pipeline import (
                    resolve_skill_from_pipeline as _rsp_soul,
                    resolve_soul_from_pipeline_pair as _rsoul_pair)
                _node_skill = (_rsp_soul(repo_key, agent_name, scene_id=_a2a_issue_scene,
                                         user_id=_a2a_issue_uid) or "").strip()
                _a2a_soul, _pair_name = _rsoul_pair(repo_key, agent_name,
                                                    scene_id=_a2a_issue_scene,
                                                    user_id=_a2a_issue_uid)
                if _a2a_soul and not _node_skill:
                    _a2a_soul_name = _pair_name
                    skill_name = ""
                    skill_id = 0
                    skill_path = ""
                    log.info(f"A2A: soul-only node override agent={agent_name} "
                             f"(scene={_a2a_issue_scene}, soul_len={len(_a2a_soul)})")
            except Exception as _soul_e:
                log.warning(f"A2A: scene soul override failed: {_soul_e}")

        # 回退：DB 未配置 skill 时从 pipelines.json (plugin) 或 agent-skill-mapping.json (legacy) 获取默认 skill
        if not skill_name and not _a2a_soul:
            # Plugin mode: try pipelines.json first
            try:
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode, resolve_skill_from_pipeline
                if is_plugin_mode():
                    _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_name)
                    if _pipe_skill:
                        skill_name = _pipe_skill
                        _skill_origin = "bound"
                        log.info(f"A2A (plugin): skill for {agent_name}={_pipe_skill}")
            except Exception as e:
                log.warning(f"A2A: plugin skill lookup failed: {e}")
            if not skill_name:
                # Legacy fallback: agent-skill-mapping.json
                try:
                    _defaults_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "configs", "agent-skill-mapping.json")
                    if os.path.exists(_defaults_path):
                        with open(_defaults_path, "r", encoding="utf-8") as _f:
                            _defaults = json.load(_f)
                        _scene = _defaults.get("scenes", {}).get("default", {})
                        try:
                            from src.domains.mgmt.public import get_repo_scene  # 跨域走 owner public
                            _scene_id = get_repo_scene(repo_key) or "default"
                            _scene = _defaults.get("scenes", {}).get(_scene_id, _defaults.get("scenes", {}).get("default", {}))
                        except Exception:
                            pass
                        _mapping = _scene.get("mapping", {}) if isinstance(_scene, dict) else {}
                        _default_skill = _mapping.get(agent_name, "")
                        if _default_skill:
                            skill_name = _default_skill
                            _skill_origin = "bound"
                            log.info(f"A2A: fallback skill for {agent_name}={_default_skill}")
                except Exception as e:
                    log.warning(f"A2A: fallback skill lookup failed: {e}")

        _payload = _copy_redispatch_markers({
            "repository": repository,
            "account": account,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "context": context,
            "source_seq": _source_seq,
            # Issue #329: pass through cross-pipeline fields for downstream agents
            "carried_context": carried_context if (target_scene_id or carried_context) else {},
            "engine_config": engine_config if (target_scene_id or engine_config) else None,
            # Issue #6675：派发 fingerprint 随事件下传，队列入队以它兜底 idempotency_key。
            "dispatch_fingerprint": _dispatch_fp,
            # Issue #627: production release binding context pass-through
        }, payload)
        # Issue #3789：仅在确有降级/权威来源结论时写入，避免无条件空串（与 event_pipeline 同写法）
        if _skill_source:
            _payload["skill_source"] = _skill_source
        # Issue #6233：目标技能随 a2a_event 落库（执行体可据此取正确 SKILL.md）。
        if skill_name:
            _payload["skill_name"] = skill_name
        if skill_id:
            _payload["skill_id"] = int(skill_id)
        if _skill_origin:
            _payload["skill_origin"] = _skill_origin

        evt = {
            "type": "a2a_event",
            "repository": repository,
            "source": "a2a",
            "actor": "",
            "account": account,
            # Issue #5129：PR 锚点事件按 PR 维度落库/派发（#pr_<n>），不伪造 issue_number。
            "issue_id": _event_anchor_ref,
            "_a2a_context": context,
            "_skill_path": skill_path,
            "payload": _payload,
        }
        # Issue #5999：Soul 正文随事件下传；soul-only 节点 skill 已清空，供派发侧跳过技能回退。
        if _a2a_soul:
            evt["_soul"] = _a2a_soul
            evt["_soul_name"] = _a2a_soul_name
        if _skill_origin:
            evt["_skill_origin"] = _skill_origin
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_SKILL_ORIGIN"] = _skill_origin
            evt["_env_extra"] = _evt_ext
        # Issue #4429：请求级 STRICT 覆盖随事件 env 下传（direct / worker 同源消费）。
        if _ws_strict is not None:
            _evt_ext = evt.get("_env_extra")
            if not isinstance(_evt_ext, dict):
                _evt_ext = {}
            _evt_ext["GRAPE_WORKSPACE_STRICT"] = _ws_strict
            evt["_env_extra"] = _evt_ext

        # Issue #6101：coding 派发前「目标实现仓能力」门禁（建事件之前）。
        # 场景声明了与宿主仓分离的目标实现仓时，校验目标仓是否具备 Spec 声明的
        # 语言栈 / Affected Modules；不匹配 fail-closed 阻断（或回退 issue 补配置）。
        # 无目标仓声明时零改动（不读 Spec、不探测）。
        if agent_name == "coding" and issue_number:
            try:
                import asyncio as _aio_tg
                from src.domains.runtime.engine.target_repo_dispatch import (
                    augment_and_inject_target, evaluate_coding_target_dispatch,
                    fetch_latest_spec_text, resolve_dispatch_context,
                )
                # 单点解析 scene + advanced_options（避免 resolve_scene_id /
                # resolve_target_repo / evaluate 各自重复读库）。
                _tg_ctx = await _aio_tg.to_thread(
                    resolve_dispatch_context, repo_key, issue_number)
                _tg_target = (_tg_ctx or {}).get("target") or {}
                _tg_repo = str(_tg_target.get("repo_key") or "")
                if _tg_repo and _tg_repo != repo_key:
                    _tg_spec = await _aio_tg.to_thread(
                        fetch_latest_spec_text, repo_key, issue_number)
                    _target_gate = await _aio_tg.to_thread(
                        evaluate_coding_target_dispatch, repo_key, issue_number,
                        (_tg_ctx or {}).get("scene_id") or "", _tg_spec,
                        None, _tg_ctx)
                    if _target_gate.get("action") in ("block", "fallback_issue"):
                        return _a2a_stamp_degraded(
                            _a2a_target_repo_skip_response(
                                repo_key, issue_number, agent_name, _target_gate,
                                source_seq=_source_seq), _a2a_degraded)
                    _tg_env = evt.get("_env_extra")
                    if not isinstance(_tg_env, dict):
                        _tg_env = {}
                    _tg_res = await _aio_tg.to_thread(
                        augment_and_inject_target, repo_key, issue_number,
                        agent_name, _tg_env, None, "", _tg_ctx)
                    if _tg_env:
                        evt["_env_extra"] = _tg_env
                    # 标记本事件已过门禁：下游 _enqueue_pipeline_task 重派兜底不再重复探测。
                    evt["_target_repo_gated"] = True
                    if (_tg_res or {}).get("degraded"):
                        _a2a_degraded.update(_tg_res["degraded"])
            except Exception as _tg_e:  # noqa: BLE001 - 门禁自身异常不阻断正常派发
                # QA 复审：fail-open 必须打降级标记，不能仅静默告警。
                _a2a_degraded["target_repo_gate"] = f"skipped_fail_open: {_tg_e}"
                log.warning(f"A2A #6101: target-repo gate skipped (degraded) "
                            f"repo={repo_key} issue=#{issue_number}: {_tg_e}")

        # _force / _queue / _a2a_ctx_key 已在 Issue #2248 幂等命中判定前解析并复用：
        # _a2a_ctx_key 基于调用方原始键（重派派生键不改变活跃/排队去重维度）。
        # Issue #1770（审查 P6）：普通 a2a 落库也持久化 Issue 场景维度，避免 scene_id 空值
        # 被当作通配导致场景切换后旧场景事件误拦。
        _event_scene = ""
        # Issue #1962：手动补发的源事件自排除（0 = 不过滤），预检与原子复查共用。
        _exclude_seq = 0

        # Issue #2075：折叠承载 PR 已合入的 Issue 统一短路，优先于其它门禁且不受
        # force 放宽——终结单不应再被任何路径唤醒（重放/补发/人工强制同口径）。
        if issue_number:
            try:
                from src.domains.runtime.pr_issue_auto_close import (
                    check_fold_terminal, fold_terminal_skip_result)
                _fold = check_fold_terminal(repo_key, issue_number, agent_name,
                                            detail_prefix="webhook_a2a")
                if _fold:
                    _fold_pr = str(_fold.get("carrier_pr") or "")
                    try:
                        from src.api.a2a_dispatch_guard import detect_dispatch_storm
                        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
                    except Exception as _fse:  # noqa: BLE001 - 观测失败不阻断短路
                        log.warning(f"A2A #2075: storm detection failed: {_fse}")
                    log.info(f"A2A #2075: folded-terminal skip issue=#{issue_number} "
                             f"agent={agent_name} carrier_pr={_fold_pr}")
                    _fold_body = fold_terminal_skip_result(
                        _fold, agent_name, status="ok", extra={
                            "handoff_result": HANDOFF_RESULT_REJECTED,
                            "message": "issue is folded-terminal (carrier PR merged); "
                                       "A2A dispatch is suppressed",
                        })
                    # Issue #6871：折叠短路同样是直接构造的 a2a 出口，收敛 skipped
                    # 枚举并按契约回显 source_seq。
                    _fold_failed = _a2a_close_skip_enum(_fold_body, path="fold_terminal")
                    return _a2a_stamp_degraded(
                        JSONResponse(status_code=500 if _fold_failed else 200, content={
                            **_fold_body,
                            "handoff_result": (HANDOFF_RESULT_FAILED if _fold_failed
                                               else HANDOFF_RESULT_REJECTED),
                            "source_seq": int(_source_seq or 0),
                        }), _a2a_degraded)
            except Exception as _fold_e:  # noqa: BLE001 - 守卫失败按未命中放行
                _a2a_degraded["fold_terminal_guard"] = f"skipped_fail_open: {_fold_e}"
                log.warning(f"A2A #2075: folded-terminal guard failed "
                            f"repo={repo_key} issue=#{issue_number}: {_fold_e}")


        # Issue #1770：A2A 派发门禁——下游 running 时不再派发上游 + 时间窗去重
        # + 短窗活跃重复拦截 + 短窗告警。
        # 必须早于 issue_state 阶段推进：被跳过的派发不应改写 Issue 阶段归属。
        # force=true 保持原有语义：人工强制派发可越过门禁。
        if issue_number and not _force:
            from src.api.a2a_dispatch_guard import (
                find_running_downstream, find_window_duplicate,
                find_active_duplicate, resolve_scene)
            _guard_scene, _guard_nodes = resolve_scene(repo_key, issue_number)
            _event_scene = _guard_scene
            # Issue #2816：折叠进已终态载体 PR 的单不再重派 coding。命中
            # needs-human 标签或载体 PR 的 needs-human-terminal 标记行即短路，
            # 并把 Issue 置人工态（awaiting_input），巡检据此不再补偿派发。
            import asyncio as _aio
            from src.api.a2a_terminal_guard import guard_terminal_dispatch
            _terminal = await _aio.to_thread(
                guard_terminal_dispatch, repo_key, issue_number, agent_name,
                (payload if isinstance(payload, dict) else {}))
            # Issue #4334：重派守卫可能把原事件 context 回填进 payload，同步到
            # 已组装的 evt payload，避免空 context 覆盖既有产物。
            if isinstance(payload, dict):
                _backfilled_ctx = str(payload.get("context") or "").strip()
                if _backfilled_ctx and _backfilled_ctx != context:
                    context = _backfilled_ctx
                    _payload["context"] = _backfilled_ctx
                    evt["_a2a_context"] = _backfilled_ctx
            if _terminal:
                from src.api.terminal_disposition import available_actions
                _terminal_reason = _terminal.get("reason") or "needs_human_terminal"
                _terminal_content = {
                    "status": "ok", "seq": 0, "agent": agent_name,
                    "skipped": _terminal_reason, "queued": False,
                    "scene": _guard_scene,
                    "reason": f"{_terminal_reason}:{_terminal.get('detail') or ''}",
                    "triggers": _terminal.get("triggers") or [],
                    "carrier_pr": _terminal.get("carrier_pr") or 0,
                    "folded": bool(_terminal.get("folded")),
                    "conflict_scope": _terminal.get("conflict_scope") or "",
                    "manual_status": _terminal.get("manual_status") or "",
                    "manual_applied": bool(_terminal.get("manual_applied")),
                    "manual_actions": available_actions(_terminal),
                    "message": ("issue is folded into a terminal carrier PR "
                                "(needs-human/needs-human-terminal); coding dispatch skipped "
                                "and the issue moved to a manual state. Use the terminal "
                                "disposition entry (new_carrier/reassign/close) or force=true "
                                "to override manually."),
                }
                log.info(f"A2A terminal guard: skip coding dispatch issue=#{issue_number} "
                         f"triggers={_terminal.get('triggers')}")
                # Issue #6871：终态短路的 skipped 直接来自 guard 的 reason（含 watchdog
                # 重派码），必须收口进封闭枚举；未登记取值改以 HTTP 500 失败信封返回。
                _terminal_resp = {**_terminal_content,
                                  "handoff_result": HANDOFF_RESULT_REJECTED,
                                  "source_seq": int(_source_seq or 0)}
                _terminal_failed = _a2a_close_skip_enum(
                    _terminal_resp, path="terminal_guard")
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                try:
                    detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
                except Exception as _tse:
                    log.warning(f"A2A #2816: storm detection failed: {_tse}")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(JSONResponse(
                    status_code=500 if _terminal_failed else 200,
                    content={**_terminal_resp,
                             "handoff_result": (HANDOFF_RESULT_FAILED if _terminal_failed
                                                else HANDOFF_RESULT_REJECTED),
                             "source_seq": int(_source_seq or 0)}), _compensation_info),
                    _a2a_degraded)
            # Issue #5034：最新 QA verdict 已通过且 head 未变 / 同轮 verdict 已派发
            # → 阻断本次 coding 派发，event_skipped 留痕（禁止静默丢弃）。
            if agent_name == "coding" and _qa_dispatch_gate.get("action") in ("block", "dedupe"):
                return _a2a_stamp_degraded(_a2a_qa_verdict_skip_response(
                    repo_key, issue_number, agent_name,
                    _qa_dispatch_gate, pr_number, source_seq=_source_seq), _a2a_degraded)
            if _qa_review_delay_blockers:
                # Issue #5379：显式 queue=true 的 QA 复审不硬拒，落 queued 事件，
                # 阻塞前序为全部活跃 coding seq；coding 终态后由 drain 自动补派。
                _qr_markers = qa_review_gate_markers(_qa_review_gate)
                _qr_existing = min(_qa_review_delay_blockers)
                # 响应里的 downstream_event 必须与 downstream_status 指向同一条
                # primary 事件：existing_seq 取最早阻塞用于等待，而状态取自门禁
                # 判定的 primary（最新）事件，不能用 existing_seq 配 primary 状态。
                _qr_primary_seq = int(_qa_review_gate.get("downstream_seq") or 0)
                if _qr_primary_seq <= 0:
                    _qr_primary_seq = _qr_existing
                _qr_qseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_qr_existing,
                    reason="qa_review_downstream_coding_active",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=(f"A2A: → {agent_name} "
                             "(queued: qa_review_downstream_coding_active)"),
                    blocking_seqs=_qa_review_delay_blockers,
                    qa_verdict_markers=_qr_markers)
                if _qr_qseq == 0:
                    log.error(f"A2A #5379: qa review queue store failed "
                              f"agent={agent_name} issue=#{issue_number}")
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                _qr_idem = _qr_qseq < 0
                if _qr_idem:
                    _qr_qseq = -_qr_qseq
                _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                         context=(context or ""))
                try:
                    from src.domains.runtime.pipeline.event_pipeline import (
                        reconcile_queued_a2a,
                    )
                    reconcile_queued_a2a(repo_key)
                except Exception as _qrr:
                    log.warning(f"A2A #5379: qa review queue reconcile failed: {_qrr}")
                log.info(f"A2A #5379: qa review queued behind active coding "
                         f"(issue=#{issue_number} agent={agent_name} "
                         f"queue_seq={_qr_qseq} blocking={_qa_review_delay_blockers})")
                return _a2a_stamp_degraded(_queued_a2a_response(
                    agent_name, issue_number,
                    reason="qa_review_downstream_coding_active",
                    scene_id=_guard_scene, existing_seq=_qr_existing,
                    blocking_seqs=_qa_review_delay_blockers,
                    queue_seq=_qr_qseq,
                    downstream_event={"seq": _qr_primary_seq,
                                      "status": _qa_review_gate.get("downstream_status")
                                      or "", "agent": "coding"},
                    idempotent=_qr_idem, source_seq=_source_seq,
                    message=("downstream coding is still running/queued; this QA "
                             "re-review is queued and will be dispatched automatically "
                             "after all blocking coding events are terminal")),
                    _a2a_degraded)
            _down = find_running_downstream(
                repo_key, issue_number, agent_name, _guard_scene, _guard_nodes,
                exclude_seq=_a2a_ref_seq)
            if _down:
                # Issue #1948 / #1973（方案 C）：声明排队的派发不再「跳过即丢弃」，
                # 落一条 status=queued 事件行，关联真正阻塞的下游事件；下游完成后
                # 由 drain 钩子自动补派。
                if _queue:
                    # 阻塞集合 = 全部下游活跃事件（含已排队下游）+ 目标 agent 自身
                    # 活跃事件。目标 agent 正在 running/queued 时若只等下游，下游终态
                    # 后会补派出第二份同 agent 任务（#1973 复审 b/残留 2）。
                    _dq_blocking = list(_down.get("blocking_seqs") or [_down["seq"]])
                    # 不按 context_key 收窄：同 Issue 下目标 agent 已有任意活跃任务时，
                    # 补派第二份会造成同 agent 并发双跑。按场景收窄避免异场景过度阻塞，
                    # 并取全部活跃 seq 避免多活跃漏判（#1973 复审残留 2）。
                    _target_active_scene = target_scene_id or _guard_scene
                    for _target_active_seq in _active_a2a_event_seqs(
                            repo_key, f"#{issue_number}", agent_name,
                            scene_id=_target_active_scene, degraded=_a2a_degraded):
                        if _target_active_seq not in _dq_blocking:
                            _dq_blocking.append(_target_active_seq)
                    _dq_blocking.sort()
                    _dq_qseq = _enqueue_a2a_queued(
                        repo_key, issue_number, agent_name,
                        repository=repository, account=account,
                        pr_number=pr_number, context=context,
                        carried_context=carried_context,
                        target_scene_id=target_scene_id,
                        engine_config=engine_config,
                        ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                        fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                        existing_seq=_down["seq"], reason="downstream_running",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path, evt=evt,
                        summary=f"A2A: → {agent_name} (queued: downstream_running)",
                        blocking_seqs=_dq_blocking,
                        qa_verdict_markers=_qa_gate_markers,
                        compensation_info=_compensation_info)
                    if _dq_qseq < 0:
                        _reused_seq = -_dq_qseq
                        # 幂等复用行不得把自身计入阻塞（目标活跃事件查询会看到它）。
                        _reuse_blocking = [s for s in _dq_blocking if s != _reused_seq]
                        # 排队成功即把 Issue 归属推进到目标 agent（补派后不残留阻塞下游）。
                        _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")
                        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                            _queued_a2a_response(
                                agent_name, issue_number,
                                reason="downstream_running", scene_id=_guard_scene,
                                existing_seq=_down["seq"], blocking_seqs=_reuse_blocking,
                                queue_seq=_reused_seq, downstream_event=_down,
                                idempotent=True, source_seq=_source_seq,
                                message="same context already queued; existing queued event returned"),
                            _compensation_info), _a2a_degraded)
                    if not _dq_qseq:
                        log.error(f"A2A: downstream queue event store failed agent={agent_name} issue=#{issue_number}")
                        return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                            _source_seq, agent=agent_name,
                            detail=({"issue_number": native_issue_number(issue_number)}
                                    if issue_number else {})), _a2a_degraded)
                    _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")
                    try:
                        from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                        reconcile_queued_a2a(repo_key)
                    except Exception as _dqr:
                        log.warning(f"A2A: downstream queue reconcile failed: {_dqr}")
                    log.info(f"A2A: queued behind downstream_running "
                             f"(issue=#{issue_number} agent={agent_name} "
                             f"queue_seq={_dq_qseq} downstream_seq={_down['seq']} "
                             f"blocking={_dq_blocking})")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number,
                            reason="downstream_running", scene_id=_guard_scene,
                            existing_seq=_down["seq"], blocking_seqs=_dq_blocking,
                            queue_seq=_dq_qseq, downstream_event=_down,
                            source_seq=_source_seq,
                            message="a downstream event is still running; this handoff is "
                                    "queued and will be dispatched automatically after that "
                                    "event reaches a terminal state"),
                        _compensation_info), _a2a_degraded)
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "downstream_running", _down), _compensation_info),
                    _a2a_degraded)
            # Issue #1962：手动补发（a2a-redo）显式排除源事件自身，避免同 Issue
            # 同 agent 的 completed 源事件在 120s 窗内把补发再次拦成 duplicate_key。
            # 仅作用于时间窗/活跃去重，find_running_downstream 下游保护不受影响。
            try:
                _exclude_seq = int(payload.get("exclude_event_seq") or 0)
            except (TypeError, ValueError):
                _exclude_seq = 0
            _dup = find_window_duplicate(
                repo_key, issue_number, agent_name, _guard_scene,
                exclude_seq=_exclude_seq, idempotency_key=_idem_key)
            if _dup:
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, issue_number, agent_name, _guard_scene,
                        "duplicate_key", _dup), _compensation_info), _a2a_degraded)
            # Issue #1770（审查 P3）：同 issue+scene+agent 短窗活跃事件即使 context
            # 不同也拦截，避免 coding 已 running 时再次派发空跑（force 仍可越过；
            # queue=true 走 #1667 排队语义，不在此拦截）。
            if not _queue:
                _active = find_active_duplicate(
                    repo_key, issue_number, agent_name, _guard_scene,
                    _a2a_ctx_key, exclude_seq=_exclude_seq)
                if _active:
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _a2a_guard_skip_response(
                            repo_key, issue_number, agent_name, _guard_scene,
                            "active_dispatch", _active), _compensation_info),
                        _a2a_degraded)

        if issue_number and not _event_scene:
            _event_scene = _a2a_issue_scene or ""

        # Issue 生命周期阶段推进（D9/D10，见 vod-skill-upgrade-plan.md §3.0.2）
        # A2A 交办 → issue_state 归属转移到目标 agent（允许回退，如 qa 回 coding）
        # 不做跳步修正、不做回退取消：stage-owner 机制保证最新归属的 agent 负责处理
        #（issue-comment-stage-owner-routing-design.md）；旧的 A2A 发起方早已完成其交办。
        if issue_number:
            _advance_a2a_issue_stage(repo_key, issue_number, agent_name,
                                                 context=(context or "") if 'context' in dir() else "")

        # 订阅感知 A2A 去重（event-routing-subscription-design.md §2.6）：
        # SRE 已配置订阅 → PR 合并事件触发的 A2A 交办视为重复，只推进 stage、不创建任务。
        # 但无 pr_number 的直接部署请求（Issue A2A 交办、非 PR 场景）不跳过，需正常创建任务。
        if agent_name == "sre" and issue_number and pr_number:
            try:
                with db_lock:
                    c = _runtime_db().cursor()
                    c.execute(
                        "SELECT subscribe_events FROM devops_agent_session WHERE repo_key=? AND agent_type='sre'",
                        (repo_key,))
                    row = c.fetchone()
                    if row:
                        _raw = (row[0] or "").strip()
                        if _raw and _raw != "[]" and _raw != "null":
                            log.info(
                                f"A2A: sre subscribed + pr_number={pr_number}, skip task "
                                f"creation (stage=sre, code=sre_subscribed "
                                f"issue=#{issue_number} repository={repository} "
                                f"reason={_a2a_skip_reason('sre_subscribed')})")
                            return _a2a_stamp_degraded(_a2a_skip_response(
                                "sre_subscribed", agent=agent_name,
                                source_seq=_source_seq,
                                detail={"issue_number": native_issue_number(issue_number)}),
                                _a2a_degraded)
            except Exception:
                pass

        # Issue #5129：PR 锚点路径复用同一活跃事件防回声（去重键 = #pr_<n> + agent + context）。
        if _pr_anchor and not _force:
            _pr_existing_seq = _has_active_a2a_event(
                repo_key, _event_anchor_ref, agent_name,
                context_key=_a2a_ctx_key, degraded=_a2a_degraded)
            if _pr_existing_seq:
                log.info(f"A2A: duplicate skip — PR anchor {_event_anchor_ref} "
                         f"agent={agent_name} already has running event "
                         f"seq={_pr_existing_seq}")
                return _a2a_stamp_degraded(_duplicate_a2a_skip_response(
                    agent_name, repo_key, _pr_existing_seq,
                    source_seq=_source_seq), _a2a_degraded)

        # 同 issue + 同 agent_type 的未完成 A2A 去重：
        # PR 合并后 QA 和 Issue Agent 可能同时触发 A2A → sre，导致重复创建部署任务。
        # 检查是否已有 running/dispatched 状态的同 agent A2A 事件，有则跳过。
        # Issue #587：去重判定键 = 事件活跃(running/dispatched)；已终态事件不阻断新交接
        # Issue #1667：去重键增加 context/idempotency_key 维度；命中活跃事件时支持
        #   queue=true（排队，前序终态后自动派发）/ force=true（立即新建事件）。
        # _force / _queue / _a2a_ctx_key 已在 #1770 派发门禁前解析。
        if issue_number:
            # Issue #2741：queue=true 命中 failed/cancelled/superseded 幂等键 → 入队重派。
            # 以旧终态事件为阻塞前序，旧事件置 superseded 后由终态钩子自动补派。
            if _queue_replay_old_seq:
                _rqseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_queue_replay_old_seq, reason="terminal_replay",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=f"A2A: → {agent_name} (queued: terminal_replay)",
                    blocking_seqs=[_queue_replay_old_seq],
                    qa_verdict_markers=_qa_gate_markers,
                    compensation_info=_compensation_info)
                if _rqseq < 0:
                    _reused_seq = -_rqseq
                    log.info(f"A2A #2741: terminal replay queue idempotent hit "
                             f"queue_seq={_reused_seq} old_seq={_queue_replay_old_seq}")
                    _a2a_supersede_old_event(
                        repo_key, _queue_replay_old_seq, _reused_seq,
                        "terminal idempotency replay (queued)")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="terminal_replay",
                            existing_seq=_queue_replay_old_seq, queue_seq=_reused_seq,
                            idempotent=True, source_seq=_source_seq,
                            message="terminal idempotency key replay already queued; "
                                    "existing queued event returned"),
                        _compensation_info), _a2a_degraded)
                if not _rqseq:
                    log.error(f"A2A #2741: terminal replay queue store failed "
                              f"agent={agent_name} issue=#{issue_number}")
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                _advance_a2a_issue_stage(repo_key, issue_number, agent_name)
                _a2a_supersede_old_event(
                    repo_key, _queue_replay_old_seq, _rqseq,
                    "terminal idempotency replay (queued)")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    reconcile_queued_a2a(repo_key)
                except Exception as _rqr:
                    log.warning(f"A2A #2741: terminal replay queue reconcile failed: {_rqr}")
                log.info(f"A2A #2741: queued terminal replay (issue=#{issue_number} "
                         f"agent={agent_name} queue_seq={_rqseq} "
                         f"old_seq={_queue_replay_old_seq})")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _queued_a2a_response(
                        agent_name, issue_number, reason="terminal_replay",
                        existing_seq=_queue_replay_old_seq, queue_seq=_rqseq,
                        source_seq=_source_seq,
                        message="terminal idempotency key hit; replay is queued and will be "
                                "dispatched automatically after the old event is superseded"),
                    _compensation_info), _a2a_degraded)
            _existing_seq = _has_active_a2a_event(
                repo_key, f"#{issue_number}", agent_name, context_key=_a2a_ctx_key,
                degraded=_a2a_degraded)
            if _existing_seq and _force:
                log.info(f"A2A: force=true — bypass active-event dedup (issue=#{issue_number} "
                         f"agent={agent_name} existing_seq={_existing_seq})")
                _cancel_superseded_queued_a2a(
                    repo_key, f"#{issue_number}", agent_name, _a2a_ctx_key, "force=true",
                    degraded=_a2a_degraded)
            elif _existing_seq and _queue:
                # 审查修复②：排队落库改为「查重 + 插入」同一 db_lock/事务内原子完成，
                # 无 idempotency_key 的并发同上下文请求不会再产生多条排队行。
                # Issue #1948 / #1973：复用门禁前已解析的 _a2a_ref_seq，不再二次解析。
                _qseq = _enqueue_a2a_queued(
                    repo_key, issue_number, agent_name,
                    repository=repository, account=account,
                    pr_number=pr_number, context=context,
                    carried_context=carried_context,
                    target_scene_id=target_scene_id,
                    engine_config=engine_config,
                    ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                    fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                    existing_seq=_existing_seq, reason="active_a2a_event",
                    runtime_id=runtime_id, backend=backend,
                    skill_name=skill_name, skill_id=skill_id,
                    skill_path=skill_path, evt=evt,
                    summary=f"A2A: → {agent_name} (queued)",
                    blocking_seqs=[_existing_seq],
                    qa_verdict_markers=_qa_gate_markers,
                    compensation_info=_compensation_info)
                if _qseq < 0:
                    _reused_seq = -_qseq
                    log.info(f"A2A: queue idempotent hit — reuse queued seq={_reused_seq}")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="active_a2a_event",
                            existing_seq=_existing_seq, queue_seq=_reused_seq,
                            idempotent=True, source_seq=_source_seq,
                            message="same context already queued; existing queued event returned"),
                        _compensation_info), _a2a_degraded)
                if not _qseq:
                    log.error(f"A2A: queue event store failed for agent={agent_name}, issue=#{issue_number}")
                    return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                        _source_seq, agent=agent_name,
                        detail=({"issue_number": native_issue_number(issue_number)}
                                if issue_number else {})), _a2a_degraded)
                # 审查修复①：覆盖「活跃判定 → 排队落库」竞态窗口——若前序在间隙内已终态，
                # 终态钩子已在本次写入前执行完，排队行将无人派发；此处立即对账兜底。
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    reconcile_queued_a2a(repo_key)
                except Exception as _re:
                    log.warning(f"A2A: queue reconcile after enqueue failed: {_re}")
                log.info(f"A2A: queued (issue=#{issue_number} agent={agent_name} "
                         f"queue_seq={_qseq} existing_seq={_existing_seq})")
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _queued_a2a_response(
                        agent_name, issue_number, reason="active_a2a_event",
                        existing_seq=_existing_seq, queue_seq=_qseq,
                        source_seq=_source_seq,
                        message="same issue+agent already has an active a2a event (existing_seq); "
                                "this handoff is queued and will be dispatched automatically "
                                "after that event reaches a terminal state"),
                    _compensation_info), _a2a_degraded)
            elif _existing_seq:
                log.info(f"A2A: duplicate skip — issue=#{issue_number} agent={agent_name} already has running event seq={_existing_seq}")
                # Issue #729：拦截响应携带原任务产物引用（task_ref/result_ref），
                # 下游凭引用可续接原任务产物，无需重新定位
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _duplicate_a2a_skip_response(
                        agent_name, repo_key, _existing_seq, source_seq=_source_seq),
                    _compensation_info), _a2a_degraded)

        # 多任务模式：VOD A2A 交办时携带 is_subtask_mode → 持久化
        _is_subtask_mode = payload.get("is_subtask_mode", False)
        if _is_subtask_mode and issue_number:
            try:
                from src.api.session_store import set_subtask_mode
                set_subtask_mode(repo_key, f"#{issue_number}", True)
                log.info(f"A2A: subtask_mode enabled for issue=#{issue_number}")
            except Exception as _stm:
                log.warning(f"A2A: set_subtask_mode failed: {_stm}")

        # 子任务快速通道：A2A 携带 parent_issue → 持久化
        _parent_issue = payload.get("parent_issue", "")
        if _parent_issue and issue_number:
            try:
                from src.api.session_store import set_parent_issue
                set_parent_issue(repo_key, f"#{issue_number}", _parent_issue)
                log.info(f"A2A: parent_issue={_parent_issue} set for issue=#{issue_number}")
            except Exception as _pi:
                log.warning(f"A2A: set_parent_issue failed: {_pi}")

        # 立即创建 event（status=running），Agent 执行完再更新
        from src.api.event_store import append_event
        # 从 tasks 表获取 Issue 真实标题（A2A 标题不能用 "A2A: agent" — Pipeline 列表需要显示 Issue 标题）
        _a2a_title = ""
        if issue_number:
            try:
                from src.api.issues_center import _get_issue_title
                _a2a_title = _get_issue_title(repo_key, native_issue_number(issue_number)) or ""
            except Exception:
                pass
        if not _a2a_title:
            _a2a_title = (f"A2A: {agent_name} (PR #{pr_number})"
                          if _pr_anchor else f"A2A: {agent_name}")
        # Issue #476：源事件 seq（触发本次交办的调用方事件；无 session 时为 0）。
# Issue #1948 / #1973：已在派发门禁前解析，复用同一值，保证门禁排除与落库引用一致。
        _a2a_payload = _attach_skipped_nodes(_copy_redispatch_markers({"repository": repository, "account": account, "issue_number": issue_number, "pr_number": pr_number, "context": context[:500], "source_seq": _source_seq, "is_subtask_mode": _is_subtask_mode, "parent_issue": _parent_issue, "carried_context": carried_context if (target_scene_id or carried_context) else {}, "engine_config": engine_config if (target_scene_id or engine_config) else None, "ref_seq": _a2a_ref_seq, "ref_seq_scope": _ref_seq_scope, "source_seq_scope": _source_seq_scope, "idempotency_key": _idem_key, "fingerprint": _fingerprint, "dispatch_fingerprint": _dispatch_fp}, payload), _skipped_nodes)
        # Issue #6104 复审：qa 复审分流信号（platform_skill / diff 文件清单）此前被
        # 白名单丢弃 → A2A 触发路径恒判 unknown。仅透传显式字段，不落任意 payload 键。
        _sig_ps = payload.get("platform_skill")
        if _sig_ps is not None:
            _a2a_payload["platform_skill"] = _sig_ps
        _sig_files = payload.get("_pr_diff_files")
        if isinstance(_sig_files, list) and _sig_files:
            _a2a_payload["_pr_diff_files"] = [str(_f) for _f in _sig_files if _f]
        # Issue #5168：补发事件的结构化标记/缺 PR 标识必须随事件落库
        # （context 文本仅保留，下游不再依赖其解析）。
        if _compensation_info:
            _a2a_payload["compensated_by"] = _compensation_info.get("compensated_by")
            _a2a_payload["source_event_seq"] = int(_compensation_info.get("source_event_seq") or 0)
            if _compensation_info.get("source_pr_number_missing"):
                _a2a_payload["source_pr_number_missing"] = True
        # Issue #5260：显式后续语义放行标记落库——排队 drain / 派发入口据此
        # 跳过终态守卫，保证 closed Issue 的合法后续交办不被二次短路。
        if _closed_followup:
            _a2a_payload[A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY] = _closed_followup
        # Issue #4429：请求级 STRICT 覆盖落库（重派/接管读快照时仍可还原）。
        if _ws_strict is not None:
            _a2a_payload["workspace_strict"] = _ws_strict
        # Issue #5034：qa 派发落被审 head sha（门禁侧据此与 PR 当前 head 对齐；
        # 只写显式字段，`_copy_redispatch_markers` 不会透传任意 payload 键）。
        if agent_name == "qa":
            _rhead = str(payload.get("_review_head_sha") or "").strip()
            if _rhead:
                _a2a_payload["_review_head_sha"] = _rhead
            # Issue #5132：qa 事件落门禁判定标记（allow 也可查，便于追溯
            # 「本轮为何未被幂等跳过」）。
            if _qa_review_gate:
                _a2a_payload.update(qa_review_gate_markers(_qa_review_gate))
        # Issue #5034 R2：coding 派发落本轮 verdict 维度，供幂等键
        # (repo, pr, head_sha, verdict) 在后续重复触发时精确命中。仅在
        # verdict_fail_dispatch（本轮派发依据）时写；head_mismatch 等 fail-open
        # 分支的 verdict 不是本次派发依据，不得污染幂等键。
        if agent_name == "coding" and _qa_gate_markers:
            _a2a_payload.update(_qa_gate_markers)
        if _event_anchor and not _force:
            # Issue #1770（审查 P4）：门禁复查 + 事件落库在同一 db_lock 内原子完成，
            # 消除并发同键「查询都未命中 → 双落库」的 TOCTOU。
            # Issue #5129：PR 锚点同样走该原子门禁（去重键落地为 #pr_<n>）。
            from src.api.a2a_dispatch_guard import (
                append_guarded_a2a_event, ISSUE_NODE_INFLIGHT_REASON)
            _guard_kind, _guard_result = append_guarded_a2a_event(
                repo_key, _event_anchor, agent_name, _event_scene,
                title=_a2a_title, summary=f"A2A: → {agent_name}",
                payload=_a2a_payload, actor=account, status="running",
                context_key=_a2a_ctx_key, idempotency_key=_idem_key,
                exclude_seq=_exclude_seq, fingerprint=_dispatch_fp,
                entity_type=("pull_request" if _pr_anchor else ""))
            # Issue #6892：Issue 级在途互斥命中时，queue=true 不得入队——入队会再落
            # 一个 queued issue 节点，同单在途数变 2（原双节点缺陷在排队下重现）。
            # 直接走下方拒绝分支，待旧节点终态后由调用方重派。
            # Issue #6892 回归：append_guarded_a2a_event 的返回契约是 (kind, value)
            # —— kind=ok 时 value 是事件 seq（int），只有拒绝类 kind 才是 dict。
            # 此处一律按 dict 取 mutex_reason 会在正常落库路径抛 AttributeError，
            # 使每个走门禁落库的 /api/a2a 请求必崩，且事件停在 running 僵尸。
            # 先回收 seq：后续排队/派发段若再抛异常，兜底也能把事件置 failed。
            if isinstance(_guard_result, int):
                seq = _guard_result
            _guard_mutex_reason = (
                str(_guard_result.get("mutex_reason") or "")
                if isinstance(_guard_result, dict) else "")
            if (_guard_kind == "cross_channel_active" and _queue
                    and _guard_mutex_reason != ISSUE_NODE_INFLIGHT_REASON):
                # Issue #5119 P2：显式 queue=true 时不硬拒跨通道冲突，落 queued 行，
                # 等持守卫的前序终态后由 drain 补派（避免合法 handoff 断链）。
                _holder_seq = int((_guard_result or {}).get("seq") or 0)
                if _holder_seq > 0:
                    # Issue #6540：qa 复审排队时须随队列 payload 透传复审门禁标记，
                    # 否则 drain 补派后丢失 rectification_source 审计留痕。
                    _qa_queue_markers = dict(_qa_gate_markers)
                    if agent_name == "qa" and _qa_review_gate:
                        _qa_queue_markers.update(
                            qa_review_gate_markers(_qa_review_gate))
                    _qseq = _enqueue_a2a_queued(
                        repo_key, issue_number, agent_name,
                        repository=repository, account=account,
                        pr_number=pr_number, context=context,
                        carried_context=carried_context,
                        target_scene_id=target_scene_id,
                        engine_config=engine_config,
                        ref_seq=_a2a_ref_seq, idem_key=_idem_key,
                        fingerprint=_fingerprint, context_key=_a2a_ctx_key,
                        existing_seq=_holder_seq, reason="cross_channel_active",
                        runtime_id=runtime_id, backend=backend,
                        skill_name=skill_name, skill_id=skill_id,
                        skill_path=skill_path, evt=evt,
                        summary=f"A2A: → {agent_name} (queued: cross_channel_active)",
                        blocking_seqs=[_holder_seq],
                        qa_verdict_markers=_qa_queue_markers,
                        compensation_info=_compensation_info)
                    if _qseq < 0:
                        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                            _queued_a2a_response(
                                agent_name, issue_number, reason="cross_channel_active",
                                scene_id=_event_scene, existing_seq=_holder_seq,
                                queue_seq=-_qseq, idempotent=True,
                                source_seq=_source_seq,
                                message="same context already queued; existing queued "
                                        "event returned"),
                            _compensation_info), _a2a_degraded)
                    if not _qseq:
                        return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                            _source_seq, agent=agent_name,
                            detail=({"issue_number": native_issue_number(issue_number)}
                                    if issue_number else {})), _a2a_degraded)
                    log.info(f"A2A: queued behind cross_channel_active "
                             f"(issue=#{issue_number} agent={agent_name} "
                             f"queue_seq={_qseq} holder_seq={_holder_seq})")
                    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                        _queued_a2a_response(
                            agent_name, issue_number, reason="cross_channel_active",
                            scene_id=_event_scene, existing_seq=_holder_seq,
                            blocking_seqs=[_holder_seq], queue_seq=_qseq,
                            source_seq=_source_seq,
                            message="same issue+agent stage is running from another trigger "
                                    "channel; this handoff is queued and will be dispatched "
                                    "automatically after that event reaches a terminal state"),
                        _compensation_info), _a2a_degraded)
            if _guard_kind in ("duplicate_key", "active_dispatch",
                               "duplicate_fingerprint", "cross_channel_active"):
                return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
                    _a2a_guard_skip_response(
                        repo_key, _event_anchor, agent_name, _event_scene,
                        _guard_kind, _guard_result), _compensation_info),
                    _a2a_degraded)
            seq = _guard_result
        else:
            _force_guard_claimed = False
            if issue_number and _force:
                # Issue #5119 P1：force 允许越过门禁，但不能静默复现双通道重叠。
                # 仍尝试抢占阶段守卫：抢到则落库后回填 seq（后续非 force 派发可见）；
                # 抢不到（已有 issue_updated/a2a 在跑）显式落豁免审计后照常强制派发。
                from src.api.a2a_dispatch_guard import (
                    claim_stage_guard_or_record_override)
                from src.api.event_store import (
                    update_event_guard_seq, release_event_guard)
                _force_guard_claimed, _ = \
                    claim_stage_guard_or_record_override(
                        repo_key, issue_number, agent_name)
            seq = append_event(
                repo_key=repo_key,
                event_type="a2a_event",
                title=_a2a_title,
                issue_id=_event_anchor_ref or "#0",
                source="a2a",
                agent_type=agent_name,
                actor=account,
                summary=f"A2A: → {agent_name}",
                payload=_a2a_payload,
                status="running",
                scene_id=_event_scene,
                entity_type=("pull_request" if _pr_anchor else ""),
                idempotency_key=_idem_key,
            )
            if _force_guard_claimed:
                if int(seq or 0) > 0:
                    update_event_guard_seq(
                        repo_key, f"#{issue_number}", agent_name, int(seq))
                else:
                    release_event_guard(
                        repo_key, f"#{issue_number}", agent_name, 0)
        if seq < 0:
            # Issue #544 L2：并发窗口内撞唯一索引 → 返回已有事件（与前置查询同语义）
            _dup = find_event_by_idempotency_key(repo_key, _idem_key) or {
                "seq": -seq,
                "status": "",
                "agent_type": agent_name,
                "issue_id": _event_anchor_ref,
            }
            log.info(f"A2A: idempotent race hit key={_idem_key} seq={-seq}, return existing event")
            return _a2a_stamp_degraded(_a2a_idempotent_hit_response(
                _dup, agent_name=agent_name, source_seq=_source_seq), _a2a_degraded)
        if not seq:
            log.error(f"A2A: append_event returned 0, cannot create event for agent={agent_name}, issue=#{issue_number}")
            return _a2a_stamp_degraded(_a2a_event_store_failed_response(
                _source_seq, agent=agent_name,
                detail=({"issue_number": native_issue_number(issue_number)}
                        if issue_number else {})), _a2a_degraded)
        log.info(f"A2A: event created, seq={seq}")

        # Issue #2741：重派成功 → 旧终态事件标记 superseded 留痕（含 superseded_by_seq）。
        if _replay_supersede_seq and seq > 0:
            _a2a_supersede_old_event(
                repo_key, _replay_supersede_seq, seq,
                "force replay terminal idempotency key" if _force
                else "default replay terminal idempotency key")

        # Issue #2792：跳步事件已落库 → 在 Issue 上向用户显式提醒（失败不阻断交办）。
        # Issue #5183：合法跳步白名单（部署/发布类）只落事件链，不发用户提醒。
        if _skipped_nodes and not _legal_skip:
            await _notify_skipped_nodes(
                repo_key, repository, issue_number, agent_name,
                _skipped_nodes, scene_id=_event_scene, source_seq=seq)

        # Issue #1770：短时间窗内同 Issue/PR 锚点同目标 agent 多次派发 → 告警日志。
        if _event_anchor:
            try:
                from src.api.a2a_dispatch_guard import detect_dispatch_storm
                detect_dispatch_storm(repo_key, _event_anchor, agent_name, upcoming=0)
            except Exception as _storm_e:
                log.warning(f"A2A #1770: storm detection failed: {_storm_e}")

        # 请求级三态：显式 false 必须保留（覆盖 env=1），未传才交给环境变量。
        from src.domains.runtime.engine.takeover_window import request_allow_queue
        _allow_queue_req = request_allow_queue(body.allow_queue, body.payload)
        _dispatch_result = run_a2a_dispatch(
            repo_key, seq, agent_name, evt,
            skill_name=skill_name, skill_id=skill_id, skill_path=skill_path,
            runtime_id=runtime_id or 0, backend=backend,
            # Issue #5129：PR 锚点按 #pr_<n> 维度派发；issue_number 语义保持真实 Issue 号。
            issue_number=issue_number, repository=repository,
            ref_seq=_a2a_ref_seq,
            # Issue #2816 复审：入口已按 _force 做过终态短路；派发入口的同款
            # 复查必须继承 force 语义，否则人工强制派发会在第二道门被拦回。
            # 同时透传入口已算好的 guard 结果，避免在事件循环内二次同步读 VCS。
            force=bool(_force),
            guard_state=(_terminal if (issue_number and not _force) else None),
            allow_queue=_allow_queue_req,
            queue_requested=bool(_queue),
            queue_explicit=_queue_explicit,
        )
        return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
            _augment_a2a_dispatch_response(
                _dispatch_result, agent_name, _event_anchor, source_seq=_source_seq,
                skipped_nodes=_skipped_nodes), _compensation_info), _a2a_degraded)
    except _SkillBindingError as _sbe:
        # Issue #6820 A：错档在任务入队前拒绝，返回可重试结构化信封，不落普通 failed。
        log.warning(f"A2A: skill dispatch binding mismatch rejected before enqueue: {_sbe}")
        return _a2a_stamp_degraded(_a2a_skip_binding_mismatch(
            _sbe, agent=agent_name, source_seq=_source_seq), _a2a_degraded)
    except Exception as e:
        log.warning(f"A2A: failed to start agent execution: {e}")
        # 事件已创建（running）但执行启动失败 → 立即置 failed，防卡 running 僵尸
        # Issue #418：try 兜底早退统一走 _fail_event（原裸 update_event_status 无诊断字段）
        if seq:
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                from src.domains.runtime.engine.a2a_dispatch_compensate import (
                    manual_redispatch_hint)
                _fail_event(
                    seq, f"A2A 派发启动异常: {str(e)[:150]}",
                    diag={"phase": "dispatch", "code": "a2a_dispatch_exception",
                          # Issue #6003：入口启动异常未经过补偿，只标人工重派，
                          # compensation_attempted=False 避免谎称「自动补偿已用尽」。
                          "manual_redispatch_required": True,
                          "compensation_attempted": False,
                          "compensation_exhausted": False,
                          "suggested_command": manual_redispatch_hint(seq)})
            except Exception:
                pass
        seq = 0

    return _a2a_stamp_degraded(_a2a_attach_compensation_notice(
        {"status": "ok", "seq": seq, "agent": agent_name,
         "source_seq": _source_seq,
         "handoff_seq": int(seq or 0),
         "handoff_result": _handoff_result_of("ok", seq)}, _compensation_info),
        _a2a_degraded)


# ── 跨流水线移交开放接口（开放契约 / CLI `grape pipeline handoff`）──
# 语义化别名：把 /api/a2a 的 target_scene_id 移交路径暴露成独立 operation，
# 让 CLI 按 operation_id 前缀渲染成 `grape pipeline handoff`（契约→CLI 约定
# <tag>_<动词>，见 docs/weekly-03/operation-id-explicit-naming-design.md）。
# 注：路由级 tags=["webhook"] 会和端点 tags 合并（与 /api/a2a 的
# ['webhook','a2a'] 同形），CLI 分组取 operation_id 前缀而非 tags[0]，故无影响。
# 与 /api/a2a 的差异只有一处：必须携带 payload.target_scene_id，缺则同步 400，
# 避免命令名承诺「跨流水线」却静默退化成普通场内派发。
@router.post(
    "/api/pipeline/handoff", operation_id="pipeline_handoff", tags=["pipeline"],
    summary="Hand off an issue to another pipeline scene",
    description=(
        "Cross-pipeline handoff: same contract as POST /api/a2a, but both "
        "payload.target_scene_id and payload.target_node are required. Redirects "
        "the event to the target scene's target_node without creating a duplicate "
        "issue. Missing either field returns 400 with error_code="
        "A2A_MISSING_CROSS_PIPELINE_FIELDS, missing_fields and a copyable example. "
        "Accepts JWT/session token/API key (public) plus internal bot-token."
    ),
)
async def pipeline_handoff_endpoint(request: Request, body: A2AHandoffBody,
                                    user: dict | None = Depends(get_user_or_none)):
    """跨流水线移交：target_scene_id 必填；target_node 缺省 vod（A14 兼容口径），其余语义委托 a2a_endpoint。"""
    payload = body.payload or {}
    target_scene_id = str(payload.get("target_scene_id") or "").strip()
    if not target_scene_id:
        # Issue #4811：统一失败信封；Issue #4922：保留 error_code/missing_fields/hint/example。
        raise _a2a_http_error(
            400, reason_code="missing_target_scene", retryable=False,
            message=("missing payload.target_scene_id: pipeline handoff must name the target scene"
                     " (use POST /api/a2a for in-scene dispatch)"),
            detail=_cross_pipeline_missing_fields_detail(["target_scene_id"]))
    return await a2a_endpoint(request, body, user)


# ==== arch-only port (kept from arch-weekly-11; absent in weekly-mys) ====

def _is_valid_issue_number(v) -> bool:
    """A2A 入口 issue_number 合法形态（Issue #3055：判据唯一来源 = 内核）。

    一行转发 `src.kernel.issue_ident.is_valid_issue_number_input`：纯数字与
    平台字符串 ident（gitee IK*）合法；`#` 前缀 / 空白 / 分隔符文本 / 超长仍拒绝。
    """
    from src.kernel.issue_ident import is_valid_issue_number_input
    return is_valid_issue_number_input(v)

@router.post("/webhook/{provider}")
async def generic_vcs_webhook(provider: str, request: Request):
    """平台卡驱动 webhook：验签策略按卡（hmac / token_compare），事件经方言模板归一。"""
    from src.domains.runtime.vcs.adapter import get_backend, resolve_source_by_path
    from src.domains.runtime.vcs.platform_card import get_platform_card

    path = f"/webhook/{provider}"
    # 未知/未配卡平台 → 404（不静默回退 gitcode 处理）
    if get_platform_card(provider) is None or provider in ("gitcode", "github"):
        return JSONResponse(status_code=404, content={"code": 404, "message": "unknown webhook provider"})
    backend = get_backend(provider)
    if backend is None:
        return JSONResponse(status_code=404, content={"code": 404, "message": "no backend for provider"})

    body = await request.body()
    # Issue #3580 复审：webhook 载荷上限（与 GitLab 侧实务一致），防超大 body 打爆
    # 入库与消费端内存；超限直接 413，不落库。
    if len(body) > _WEBHOOK_MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={
            "code": 413, "message": "webhook body too large"})
    headers = {k.lower(): v for k, v in request.headers.items()}
    event_header = headers.get(backend.event_header_key.lower(),
                               headers.get("x-gitcode-event", "unknown"))

    # 解析事件体获取 repo 名（方言归一）
    try:
        evt = backend.normalize(body, event_header)
        repo = evt.get("repository", "")
    except Exception as e:
        log.warning(f"generic webhook: normalize failed provider={provider}: {e}")
        return JSONResponse(status_code=400, content={"code": 400, "message": "invalid body"})
    if not repo:
        return JSONResponse(status_code=400, content={"code": 400, "message": "missing repository"})
    # Issue #3580/PR#1854 对齐：仓库全路径来自外部 payload，随后进 repo_key、托管查表
    # 与工作目录 —— 段级校验（拒 `..`/空段/控制字符/各平台禁用字符），挡路径穿越。
    from src.kernel.repo_path import RepoPathError, validate_repo_path
    try:
        repo = validate_repo_path(repo)
    except RepoPathError as e:
        log.warning(f"generic webhook rejected: invalid repository path provider={provider}: {e}")
        return JSONResponse(status_code=400, content={
            "code": 400, "message": "invalid repository path"})

    # 未托管仓库拒绝（与 gitcode 端点同语义：防幽灵 webhook）
    # 扫雷⑦（中危④）：显式传 provider——跨平台同名仓不互串预期 token
    # Issue #699 四进程：经 GSB 读 mgmt 域
    # Issue #3906 复审：一次读拿 token + hook id（拒绝分支不再二次读）
    _wh_cfg = _webhook_config(repo, str(provider or "").lower())
    expected = str(_wh_cfg.get("webhook_token") or "")
    _webhook_metrics.record_delivery(str(provider or "").lower())
    if not expected:
        # Issue #3750：unmanaged 拒绝补齐 event/来源 IP（与专用端点同口径）
        # Issue #3906：再带 hook id（请求头/payload，缺失=absent）。
        _gip = request.client.host if request.client else "unknown"
        log.warning(f"generic webhook rejected: unmanaged repo={repo} provider={provider} "
                    f"event={event_header} ip={_gip} "
                    f"hook={_webhook_hook_id(headers)}")
        _webhook_metrics.record_reject(str(provider or "").lower(), "unmanaged")
        return JSONResponse(status_code=404, content={"code": 404, "message": "repository not managed"})

    # 验签策略分派（D12/S16）：hmac / token_compare
    # D32/S52：全量头透传——方言 verify 只认各自头名，路由层的三头白名单是
    # 多余的封闭点（第 5 平台新头名被它截断）；透传不改变方言行为（特征测试锁）。
    ok, reason = backend.verify(headers, body, expected)
    if not ok:
        # Issue #3906 复审 Required：reason 由平台卡 `webhook_verify` 决定——
        # Gitee/GitLab 是明文 token 比对（卡 token_compare），方言失败文案也叫
        # "signature mismatch"，旧写法一律记 signature_mismatch，值班被派去查 HMAC。
        _reject_reason = _verify_reject_reason(str(provider or "").lower(), reason, headers)
        log.warning(f"generic webhook rejected: {reason} provider={provider} repo={repo} "
                    f"hook={_webhook_hook_id(headers)} "
                    f"managed_hook={_hook_id_label(_wh_cfg)} reason={_reject_reason}")
        _webhook_metrics.record_reject(str(provider or "").lower(), _reject_reason)
        code = 401 if "missing" in reason else 403
        return JSONResponse(status_code=code, content={"code": code, "message": f"invalid webhook signature: {reason}"})

    _repo_key = f"{provider}:{repo}"

    # Issue #340 触发路径三（P1-11）：平台卡通用端点的仓库删除级联——验签通过后处理，
    # 与 gitcode/github 专用端点同语义（此前通用端点只调度流水线，删仓后托管记录残留）。
    try:
        import json as _json
        _raw_payload = _json.loads(body.decode() or "{}")
    except Exception:
        _raw_payload = {}
    if _is_repo_delete_event(event_header, _raw_payload if isinstance(_raw_payload, dict) else {}):
        _del_result = _handle_repo_deleted(repo, provider, f"event={event_header}")
        _code = 200 if _del_result.get("status") == "repo_deleted" else 500
        log.info(f"generic webhook: provider={provider} repo={repo} repo-deleted handled: {_del_result.get('status')}")
        return JSONResponse(status_code=_code, content=_del_result)

    # Issue #5407：通用端点同口径的仓库改名刷新（卡驱动平台 arm 一视同仁）
    if _is_repo_rename_event(event_header, _raw_payload if isinstance(_raw_payload, dict) else {}):
        _rn_result = _handle_repo_renamed(_raw_payload, provider)
        log.info(f"generic webhook: provider={provider} repo={repo} repo-renamed handled: "
                 f"{_rn_result.get('status')}")
        return JSONResponse(status_code=200, content=_rn_result)

    # Issue #3580/R10：实例隔离——payload web_url 必须属于该卡实例
    if _webhook_instance_mismatch(str(provider or "").lower(),
                                  _raw_payload if isinstance(_raw_payload, dict) else {}):
        log.warning(f"generic webhook rejected: web_url instance mismatch provider={provider} repo={repo}")
        return JSONResponse(status_code=403, content={
            "code": 403, "message": "web_url does not belong to this platform instance"})

    # Issue #6715：trigger_pipeline=false 的建单回声在接入侧直接跳过
    if _skip_no_dispatch_issue_opened(_repo_key, str(provider or "").lower(),
                                      event_header, body):
        return _no_dispatch_skip_response(event_header, _repo_key)
    # Issue #3580/P3：验签通过后先持久化再 200；Event 进程 worker 幂等消费/重放
    try:
        _enq = persist_webhook_event(_repo_key, str(provider or "").lower(),
                                     event_header, body, headers)
    except Exception as _e:
        log.warning(f"generic webhook enqueue failed provider={provider} repo={repo}: {_e}")
        return JSONResponse(status_code=500, content={
            "code": 500, "message": "event store failed, retry webhook"})
    log.info(f"generic webhook: provider={provider} repo={repo} event={event_header} "
             f"persisted id={_enq.get('id')} duplicate={_enq.get('duplicate')}")
    # Issue #3580 复审：对外契约保持既有 `status="ok"`（消费方/gate 依赖它），
    # 入队信息以新增字段表达；重复投递只多 duplicate 标记。
    return {"status": "ok", "seq": 0, "inbox_id": _enq.get("id"),
            "duplicate": bool(_enq.get("duplicate")),
            "event_type": event_header, "message": "event persisted"}


async def _on_handoff_dispatch(event):
    """Event-driven A2A dispatch listener (Phase 4).

    Listens on 'agent/handoff' events emitted by the A2A endpoint.
    Uses pipeline_executor.dispatch_node to route through the configured event mode.
    """
    import asyncio
    from src.api.pipeline_executor import dispatch_node
    from src.kernel.config import log

    payload = event.payload or {}
    target_agent = payload.get("target_agent", event.agent_type)
    skill_name = payload.get("skill", "")
    skill_id = payload.get("skill_id", 0)
    skill_path = payload.get("skill_path", "")
    runtime_id = payload.get("runtime_id", 0)
    scene_id = payload.get("scene_id", "default")
    scene_user_id = payload.get("scene_user_id", 0)
    node_id = payload.get("node_id", target_agent)
    evt = payload.get("evt", {})

    log.info(f"agent/handoff listener: dispatching {target_agent} (node={node_id}, scene={scene_id}, uid={scene_user_id})")

    try:
        result = await dispatch_node(
            scene_id=scene_id,
            node_id=node_id,
            repo_key=event.repo_key,
            issue_id=event.issue_id,
            event_seq=event.seq,
            evt=evt,
            skill_name=skill_name,
            skill_id=skill_id,
            skill_path=skill_path,
            runtime_id=runtime_id,
            pool_tag=target_agent,
            user_id=scene_user_id,
        )
        log.info(f"agent/handoff listener: result={result}")
        if result.get("status") == "failed":
            # Issue #476：listener 失败统一走 _fail_event（原裸 update_event_status 无诊断字段）
            _err = result.get("error") or result.get("errors") or "dispatch_node 返回 failed"
            if isinstance(_err, list):
                _err = "; ".join(str(x) for x in _err)
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _ref_seq = (payload.get("evt") or {}).get("ref_seq") or payload.get("ref_seq") or 0
                _fail_event(
                    event.seq,
                    f"A2A 交办派发失败（target={target_agent}, node={node_id}）：{str(_err)[:200]}",
                    diag={
                        "code": "a2a_dispatch_failed",
                        "target_stage": target_agent,
                        "target_node": node_id,
                        "phase": "dispatch",
                        "ref_seq": _ref_seq,
                    },
                )
            except Exception as _fe:
                log.warning(f"agent/handoff listener _fail_event failed: {_fe}")
                try:
                    from src.api.event_store import update_event_status
                    update_event_status(event.seq, "failed")
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"agent/handoff listener failed: {e}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _ref_seq = (payload.get("evt") or {}).get("ref_seq") or payload.get("ref_seq") or 0
            _fail_event(
                event.seq,
                f"A2A 交办派发异常（target={target_agent}, node={node_id}）：{str(e)[:200]}",
                diag={
                    "code": "a2a_dispatch_exception",
                    "target_stage": target_agent,
                    "target_node": node_id,
                    "phase": "exception",
                    "ref_seq": _ref_seq,
                },
            )
        except Exception as _fe2:
            log.warning(f"agent/handoff listener _fail_event failed (exception path): {_fe2}")
            try:
                from src.api.event_store import update_event_status
                update_event_status(event.seq, "failed")
            except Exception:
                pass


