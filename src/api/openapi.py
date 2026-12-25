"""OpenAPI 定制渲染（Issue-45，M1）。

- 注入三通道 securitySchemes（Bearer / PRIVATE-TOKEN / access_token）。
- **只呈现对外安全路由**（依赖链含 `get_current_user_or_api_key`）：
  管理类/会话认证（`get_current_user`）与无认证路由不进契约，
  避免内部端点经 `/docs` / `/openapi.json` 暴露（issue-45-openapi-api-design.md §3.3/§六）。
- 对外 operation 的 `operation_id` 由 routes 侧显式声明（契约友好，CLI 按 tag+动词命名）。
- 版本号由 FastAPI `app.version` 承载（2.1.0），bump 触发 CLI 自动拉新。
"""
import copy
from datetime import datetime, timezone
import json
import logging
import os
import re
import weakref

from fastapi.openapi.utils import get_openapi

# Issue #2237（#1302 移植）：契约侧本地命令清单单一事实源——经 /openapi.json
# info["x-grape-local-cli-commands"] 发布，供 grape-cli 反向消费渲染 [local]。
from src.kernel.help_docs_sync import KNOWN_LOCAL_CLI_COMMANDS
from fastapi.routing import APIRoute

from src.api.contract_versioning import build_changelog, load_contract_baseline

_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})

log = logging.getLogger(__name__)

# FastAPI 路由模板 `/contents/{path:path}` → OpenAPI 路径 `/contents/{path}`
_PATH_PARAM_CONV = re.compile(r"\{(\w+):\w+\}")


def is_http_method(method: str) -> bool:
    """HTTP 方法白名单判定（openapi 渲染 / 登记清单校验 / 回归测试共用口径）。

    QA 复审判断项(d)：_METHODS（7 种，含 head/options）与测试侧 5 种白名单口径曾
    不一致——共用本判定，防 method 合法性口径漂移。
    """
    return str(method or "").lower() in _METHODS

# FastAPI 路由模板 `/contents/{path:path}` → OpenAPI 路径 `/contents/{path}`
_PATH_PARAM_CONV = re.compile(r"\{(\w+):\w+\}")



def _openapi_path(path: str) -> str:
    return _PATH_PARAM_CONV.sub(lambda m: "{" + m.group(1) + "}", path)

_SECURITY_SCHEMES = {
    "apiKey":      {"type": "http", "scheme": "bearer"},
    "privateKey":  {"type": "apiKey", "in": "header", "name": "PRIVATE-TOKEN"},
    "accessToken": {"type": "apiKey", "in": "query", "name": "access_token"},
}


def _iter_deps(dependant):
    for dep in getattr(dependant, "dependencies", []) or []:
        yield dep
        yield from _iter_deps(dep)


class _PrefixedRoute:
    """`_iter_routes` 展开时的前缀视图（MR 3138 F1）。

    惰性 `_IncludedRouter` 展开出的子路由 `.path` 是相对路径（`/file/...`），
    契约渲染需要叠加 include 前缀后的全量路径。原 APIRoute 是与真实路由表共享的
    对象，不能改写 `.path`（会污染运行时路由匹配），故只覆写 path、其余属性透传。
    """
    __slots__ = ("_route", "path")

    def __init__(self, route, prefix):
        object.__setattr__(self, "_route", route)
        object.__setattr__(self, "path", prefix + (getattr(route, "path", "") or ""))

    def __getattr__(self, name):
        return getattr(self._route, name)


def _iter_routes(route, _prefix=""):
    """递归产出 APIRoute（兼容 fastapi>=0.140 的惰性 `_IncludedRouter` 包装：

    新版 fastapi `include_router` 以 `original_router.routes` 惰性挂载，
    `app.routes` 里是 `_IncludedRouter` 而非 APIRoute，需展开后做对外判定。

    MR 3138 F1：嵌套 include（如 chat_files 挂进 prefix='/api/chat' 的 chat
    router）在惰性挂载下子路由 `.path` 不带父级前缀——契约 public 面 path 与
    schema paths 对不上，`/api/chat/file` 整条从渲染中漏掉。展开时读取
    `_IncludedRouter.include_context.prefix`（d109 `_iter_route_paths` 同一实证
    口径）逐级叠加，产出覆写 path 的 `_PrefixedRoute` 视图。
    """
    if isinstance(route, APIRoute):
        yield _PrefixedRoute(route, _prefix) if _prefix else route
        return
    orig = getattr(route, "original_router", None)
    if orig is not None:
        ctx = getattr(route, "include_context", None)
        inc_prefix = (getattr(ctx, "prefix", "") or "") if ctx is not None else ""
        for r in getattr(orig, "routes", []) or []:
            yield from _iter_routes(r, _prefix + inc_prefix)


# 视为「对外安全路由」的认证依赖名（契约收录范围）
_PUBLIC_AUTH_DEPS = frozenset({
    "get_current_user_or_api_key",
    # Issue #3855：官方技能改名/详情同时服务普通用户与管理台 JWT（admin_accounts）。
    "get_current_user_or_api_key_or_admin",
    "get_user_or_none",  # a2a 软认证（JWT/session/api key 任一；None 交给内部 bot 鉴权）
    # Issue #3396：角色标签写权限依赖（平台管理员 JWT / 用户认证二选一，
    # session_token 体内拒绝）——挂载端点对外（PUT /runtimes/{id}/tags）。
    # Issue #4422：凭据创建端点的「组织成员 + 管理台」联合依赖（体内经
    # get_current_user_or_api_key_or_admin 解析身份；admin 身份 global-only）。
    "require_org_member_or_admin",
    # 2026-11-24 裁定：本机直连（cred=0）任意登录用户可改，凭据引擎仍走归属矩阵；
    # 依赖名与 token_scope 不变。
    "_resolve_user_or_platform_admin",
    # Issue #4917：读侧「组织成员 + 平台管理员」身份解析（保留 session token 回退 → dual）。
    "require_org_member_or_platform_admin",
})

# session 强制但依赖链不可见（体内 `_repo_token`/`_repo_platform_token` 判 auth_type）的 operation_id。
# 新增此类端点须在此登记（或纳入顺带路径规则），`x-token-scope` 才不会被误标为 dual（见
# docs/weekly-03/openapi-x-token-scope-design.md §3.2 强制机制）。
_SESSION_ONLY_OPERATIONS = frozenset({
    # git-repo 传输层（git_repo_api.py，体内 _repo_token 强制 session）
    "gitrepo_repo", "gitrepo_branches", "gitrepo_commits", "gitrepo_tree",
    "gitrepo_contents", "gitrepo_contents_root", "gitrepo_labels_list", "gitrepo_labels_create",
    "gitrepo_milestones", "gitrepo_issues_list", "gitrepo_issues_create",
    "gitrepo_issues_get", "gitrepo_issues_update", "gitrepo_issues_comments_list",
    "gitrepo_issues_comments_create", "gitrepo_pulls_list", "gitrepo_pulls_create",
    "gitrepo_pulls_get", "gitrepo_pulls_update", "gitrepo_pulls_merge",
    "gitrepo_pulls_refresh", "gitrepo_pulls_materialize",
    "gitrepo_pulls_comments_list", "gitrepo_pulls_comments_create", "gitrepo_pulls_files",
    "gitrepo_pulls_comments_update", "gitrepo_pulls_comments_delete",
    # CLI 本地 git 凭据/工作区（repos.py，体内 _repo_platform_token 强制 session；
    # Issue #5980 例外：repos_git_credential 对「受控判据仓 + 用户级 API Key」放行，
    # 仍按 session_only 标注——用户通道是名单内窄例外，不构成 dual 的整类放行）
    "repos_git_credential", "repos_workspace",
    # Agent 执行期动作（tasks.py / issues.py，体内 _require_session_repo_token / auth_type 强制 session）
    "tasks_current", "tasks_notify",
    # awaiting-input / pending-review 归属 issues（等用户双态），session_only 显式登记
    # review-pass / review-reject（Issue #4359）：session 族 = tk_ ∪ 接管 tko_（仅本仓+本 issue、
    # 仅 pass/reject），与 git-repo 传输端点同口径（#3620 先例）；用户级 grape_/JWT 仍 403。
    "issues_awaiting-input", "issues_pending-review", "issues_review-pass", "issues_review-reject",
    # Issue #6905：中转/失败态回迁（awaiting_input/pending_review/failed → processing），
    # 体内仅放行仓库作用域 worker 会话（tk_，AGENT_SELF），tko_/grape_/JWT 403。
    "issues_reactivate",
    # QA 结论重登记/解除（Issue #6530）：体内 _session_devops_issue 强制 session（qa/sre），
    # 用户级 grape_/JWT 403——与 review-pass/reject 同口径，未登记会被 token_scope 误标 dual。
    "issues_qa-conclusion",
})

# session_only 的路径前缀规则（覆盖表补充；新增 git-repo 端点只要进此命名空间即自动标注）
_SESSION_ONLY_PATH_PREFIXES = ("/api/git-repo/",)


def route_is_public(route) -> bool:
    """路由是否对外：依赖链中含对外认证依赖即收录进契约。

    MR 3138 F1：`_iter_routes` 在惰性挂载下产出的 `_PrefixedRoute` 视图不是
    `APIRoute` 实例，isinstance 守卫会把它误杀（契约漏端点）；改为按 `dependant`
    存在性做鸭子判定，真实 APIRoute 行为不变。
    """
    if getattr(route, "dependant", None) is None:
        return False
    names = {getattr(d.call, "__name__", "") for d in _iter_deps(route.dependant)}
    return bool(names & _PUBLIC_AUTH_DEPS)


def token_scope(route) -> str | None:
    """推导对外路由的 token 作用域（`x-token-scope`）：

    - 依赖链命中 `require_no_session_token_or_admin` → user_or_admin
      （D 类管理端点 + 管理台 JWT；session token 仍拒绝，Issue #3855）
    - 依赖链命中 `require_no_session_token` → user_only
    - operation_id 在 `_SESSION_ONLY_OPERATIONS` 或路径前缀命中
      `_SESSION_ONLY_PATH_PREFIXES`                          → session_only（git-repo 传输/凭据）
    - 依赖链命中 `get_current_user_or_api_key` / `get_current_user_or_api_key_or_admin`
      / `get_user_or_none`                                   → dual
    - 其余（依赖链无对外认证）                               → None（不进契约或未知）
    """
    if getattr(route, "dependant", None) is None:  # 鸭子判定（同 route_is_public，MR 3138 F1）
        return None
    names = {getattr(d.call, "__name__", "") for d in _iter_deps(route.dependant)}
    op_id = getattr(route, "operation_id", "") or ""
    path = getattr(route, "path", "") or ""
    if op_id in _SESSION_ONLY_OPERATIONS or path.startswith(_SESSION_ONLY_PATH_PREFIXES):
        return "session_only"
    if "require_no_session_token_or_admin" in names:
        return "user_or_admin"
    if "require_no_session_token" in names:
        return "user_only"
    # Issue #3396：写权限收紧依赖同样体内拒绝 session_token（账户/平台管理语义）→ user_only
    if "_resolve_user_or_platform_admin" in names:
        return "user_only"
    if names & _PUBLIC_AUTH_DEPS:
        return "dual"
    return None


def _event_only_openapi_paths(prefixes=("/api/a2a",)) -> dict:
    """把只注册在 Event 进程的路由并入契约（仅 schema，不注册真实路由）。

    Issue #9427（flask-blog 流水线停在 issue 节点）根因：/api/a2a 在 #699 Phase 4
    四进程拆分后只挂在 Event 进程（:38082，nginx 也把 /api/a2a 路由到 Event），
    而 CLI 是按 Mgmt 的 /openapi.json 生成命令的 —— 契约里没有 /api/a2a，
    `grape a2a handoff` 命令就不存在，agent 无法交办下一个节点，流水线直接停住
    （agent 结构化产出里写着「契约 2.2.0 无 a2a/tasks 命令」）。

    这里用同一个 router 在一个临时 app 上生成 schema，按前缀挑出 a2a 条目补进契约。
    只影响 /openapi.json 内容，Mgmt 进程不会因此新增真实端点。
    """
    try:
        from fastapi import FastAPI

        from src.domains.runtime.routes import webhook
    except Exception:  # pragma: no cover - 契约合并失败不应影响 /openapi.json
        return {}

    sub = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    sub.include_router(webhook.router)
    sub_schema = get_openapi(title=sub.title, version=sub.version, routes=sub.routes)

    merged: dict = {}
    for path, methods in (sub_schema.get("paths") or {}).items():
        if not any(path.startswith(p) for p in prefixes):
            continue
        ops = {m: op for m, op in methods.items() if m in _METHODS and isinstance(op, dict)}
        if not ops:
            continue
        for op in ops.values():
            op["security"] = [
                {"apiKey": []},
                {"privateKey": []},
                {"accessToken": []},
            ]
            # a2a 走 get_user_or_none 软认证 → dual（JWT/session/api key 任一）
            op.setdefault("x-token-scope", "dual")
        merged[path] = ops
    return merged


def _side_process_openapi_paths(router, prefixes) -> tuple[dict, dict]:
    """把只注册在其它进程（Event / Worker / Insight）的路由并入契约（仅 schema）。

    四进程拆分后，a2a 只在 Event、runtime 全量路由只在 Worker、/api/obs 只在 Insight，
    而 CLI 是按 Mgmt 的 /openapi.json 生成命令的 —— 不合并就会出现「端点在跑但命令
    不存在」（Issue #9427：agent 拿不到 a2a 命令，流水线停在 issue 节点）。

    这里只在临时 app 上生成 schema，按前缀挑出条目补进契约；Mgmt 进程不会因此
    新增真实端点，管理面「不被业务面 HTTP 调用」的约定不受影响。

    Args:
        router: 目标进程的 APIRouter
        prefixes: 需要并入的路径前缀
    """
    try:
        from fastapi import FastAPI
    except Exception:  # pragma: no cover
        return {}, {}

    scopes: dict = {}
    for r in getattr(router, "routes", []) or []:
        if not isinstance(r, APIRoute):
            continue
        if not getattr(r, "include_in_schema", True):
            continue
        sc = token_scope(r)
        for m in (getattr(r, "methods", None) or set()):
            if m.lower() in _METHODS:
                scopes[(_openapi_path(getattr(r, "path", "")), m.lower())] = sc

    sub = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    try:
        sub.include_router(router)
        sub_schema = get_openapi(title=sub.title, version=sub.version, routes=sub.routes)
    except Exception:  # pragma: no cover - 契约合并失败不应影响 /openapi.json
        return {}, {}

    merged: dict = {}
    for path, methods in (sub_schema.get("paths") or {}).items():
        if not any(path.startswith(p) for p in prefixes):
            continue
        ops = {}
        for m, op in methods.items():
            if m not in _METHODS or not isinstance(op, dict):
                continue
            scope = scopes.get((path, m))
            if not scope:
                continue  # 非对外认证路由（内部/工具端点）不并入
            op["security"] = [
                {"apiKey": []},
                {"privateKey": []},
                {"accessToken": []},
            ]
            op.setdefault("x-token-scope", scope)
            ops[m] = op
        if ops:
            merged[path] = ops
    # 子 app 的 components.schemas 必须一起并入，否则 $ref 悬空（CLI/agent 解析不到 body 结构）
    sub_schemas = dict((sub_schema.get("components", {}) or {}).get("schemas") or {})
    return merged, sub_schemas


# Issue #4326：只在 legacy 单进程入口（src/api/main.py）注册的路由族。
# 四进程 mgmt 不挂这些 router，但 `contracts/openapi_baseline.json` 的组集合包含
# plugin / plugins / sandbox 三组（基线由 legacy 全量渲染生成）——契约 owner 合并时
# 必须一并补齐，否则合并结果永远缺这三组、门禁恒红。
_LEGACY_ONLY_ROUTERS = (
    ("src.domains.mgmt.routes.plugin_exec", "/api/plugins"),
    ("src.domains.mgmt.routes.plugins", "/api/plugins"),
    ("src.domains.mgmt.routes.plugins_agent", "/api/plugins"),
    ("src.domains.mgmt.routes.plugin_market", "/api/plugin-market"),
    ("src.domains.mgmt.routes.sandbox_admin", "/admin/sandbox"),
)


_LEGACY_SPEC_CACHE: dict | None = None


def legacy_only_contract_spec() -> dict:
    """legacy 单进程入口专属端点的契约片段（Issue #4326：plugin/plugins/sandbox 三组）。

    与 `_side_process_openapi_paths` 同口径：临时 app 渲染 router schema，按前缀挑出
    对外（`token_scope` 非 None）条目并注入 security / `x-token-scope`；
    **只并 schema，不注册真实路由**（mgmt 进程不因此新增端点）。

    返回 `{"paths": {...}, "components": {"schemas": {...}}}`；单个 router 缺失只 WARNING
    跳过（契约聚合失败不应阻断启动，缺失组由合并后门禁标注），且**不缓存残缺结果**
    （后台重试时仍可补齐）。
    """
    global _LEGACY_SPEC_CACHE
    if _LEGACY_SPEC_CACHE is not None:
        return json.loads(json.dumps(_LEGACY_SPEC_CACHE))

    from importlib import import_module

    paths: dict = {}
    schemas: dict = {}
    complete = True
    for module, prefix in _LEGACY_ONLY_ROUTERS:
        try:
            router = getattr(import_module(module), "router")
        except Exception as e:  # pragma: no cover - 半套代码/可选依赖
            log.warning("openapi legacy-only merge skipped %s: %s", module, e)
            complete = False
            continue
        _paths, _schemas = _side_process_openapi_paths(router, (prefix,))
        for _p, _ops in _paths.items():
            bucket = paths.setdefault(_p, {})
            for _m, _op in _ops.items():
                bucket.setdefault(_m, _op)
        for _name, _sch in _schemas.items():
            schemas.setdefault(_name, _sch)
    spec = {"paths": paths, "components": {"schemas": schemas}}
    if complete:
        _LEGACY_SPEC_CACHE = spec
    return json.loads(json.dumps(spec))


import pathlib as _pl
import subprocess  # x-source-commit git fallback (PR #1847 review M1)
_REPO_ROOT = str(_pl.Path(__file__).resolve().parents[2])
CONTRACT_BASELINE_PATH = os.path.join(_REPO_ROOT, "contracts", "openapi_baseline.json")


# ===================== Issue #1863：契约元信息 + 完整性基线 =====================

# 与 grape-cli registry.GROUP_ALIAS 对齐：命令组名 = operation_id 首段（gitrepo → git-repo）
_GROUP_ALIAS = {"gitrepo": "git-repo"}

_source_commit_cache: str | None = None


def _build_commit_file() -> str:
    """包根 BUILD_COMMIT：出包时写入的基线 sha；源码检出无此文件。"""
    try:
        return _pl.Path(_REPO_ROOT, "BUILD_COMMIT").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _source_commit() -> str:
    """契约产物来源 commit：环境注入优先，包内 BUILD_COMMIT 次之，git rev-parse 兜底，未知则 'unknown'。

    git 兜底仅在「HEAD 钉在分支上」时采信：rebase 中途（HEAD detached 于
    注定被改写的中间 commit）生成契约会把悬空 sha 写进 x-source-commit
    （issue #5326 实测：2ae0e33b6a 生成后即被 rebase 改写，任何可达历史查无此
    commit，来源声明不可验证）。此时宁可 'unknown' 也不发假 sha，由 rebaseline
    收尾步骤补真 footer。

    覆盖边界：本兜底只拦 rebase/cherry-pick 类 detached 形态；`git commit
    --amend` 保持 HEAD attached，amend 后旧 tip 同样悬空——该场景不在此守卫
    范围内，靠生成前显式注入 GRAPE_SOURCE_COMMIT、或 footer 漂移 lint
    （tests/contracts/test_issue_5326_openapi_footer_drift.py）兜住。
    """
    global _source_commit_cache
    if _source_commit_cache is None:
        v = (os.environ.get("GRAPE_SOURCE_COMMIT") or os.environ.get("GIT_COMMIT")
             or _build_commit_file())
        if not v:
            try:
                # 未完成 rebase/拣选中 HEAD detached：symbolic-ref 失败即放弃兜底
                on_branch = subprocess.run(
                    ["git", "-C", _REPO_ROOT, "symbolic-ref", "-q", "HEAD"],
                    capture_output=True, text=True, timeout=5)
                out = subprocess.run(
                    ["git", "-C", _REPO_ROOT, "rev-parse", "--short", "HEAD"],
                    capture_output=True, text=True, timeout=5)
                if on_branch.returncode == 0 and out.returncode == 0:
                    v = out.stdout.strip()
            except Exception:
                v = ""
        _source_commit_cache = v or "unknown"
    return _source_commit_cache


def contract_command_groups(schema: dict) -> set[str]:
    """契约命令组集合：按 grape-cli 命令树推导口径（operation_id 首段 + gitrepo 别名）。

    CLI 侧（registry.parse_operations）把含 "api_" 的自动生成丑名过滤出命令树，
    服务端基线校验沿用同一口径，保证「命令组」与用户可见命令一一对应。
    """
    groups: set[str] = set()
    for methods in (schema.get("paths") or {}).values():
        if not isinstance(methods, dict):
            continue
        for op in methods.values():
            if not isinstance(op, dict):
                continue
            oid = op.get("operationId") or ""
            if not oid or "api_" in oid:
                continue
            head = oid.split("_")[0]
            groups.add(_GROUP_ALIAS.get(head, head))
    return groups


def attach_contract_meta(schema: dict) -> dict:
    """契约透出元信息（Issue #1863 ③）：x-endpoint-count / x-groups / x-source-commit / x-generated-at。

    - 一律走 OpenAPI 扩展位 x- 前缀（docs/weekly-03/openapi-x-token-scope-design.md 仓库口径，
      与 x-token-scope 同一先例）——严格校验器不忽略非 x- 根字段
    - x-endpoint-count = paths 数（与客户端 `grape refresh` 展示口径一致）
    - x-groups = 命令组清单（CLI 命令树口径，见 contract_command_groups）
    """
    schema["x-endpoint-count"] = len(schema.get("paths") or {})
    schema["x-groups"] = sorted(contract_command_groups(schema))
    schema["x-source-commit"] = _source_commit()
    schema["x-generated-at"] = datetime.now(timezone.utc).isoformat()
    return schema


class ContractDegradedError(RuntimeError):
    """契约降级（Issue #1863 ② / #2080 B）：命令组集合不一致或端点数偏离基线，fail-fast 拒绝出契约。

    `.report` 为 `contract_integrity()` 完整性报告（missing_groups / extra_groups /
    endpoint_count / baseline_endpoint_count 等）。
    """

    def __init__(self, report: dict):
        self.report = report
        parts = []
        missing = ", ".join(report["missing_groups"])
        if missing:
            parts.append(f"missing command groups [{missing}]")
        extra = ", ".join(report.get("extra_groups") or [])
        if extra:
            parts.append(f"unexpected command groups [{extra}]")
        # Issue #2081：登记操作缺失明细可定位（AC2：operationId + method + path）
        missing_ops = report.get("missing_operations") or []
        if missing_ops:
            parts.append("missing required operations [" + ", ".join(
                fmt_operation(m["operationId"], m["path"], m["method"])
                for m in missing_ops) + "]")
        parts.append(
            f"endpoint_count={report['endpoint_count']} "
            f"(baseline exact={report.get('baseline_endpoint_count')}, "
            f"baseline groups={len(report['baseline_groups'])})"
        )
        super().__init__(
            "OpenAPI contract degraded: " + "; ".join(parts) + ". "
            "Refusing to serve a contract that deviates from the baseline "
            "(see contracts/openapi_baseline.json and "
            "contracts/required_operations.json). For intentional changes, "
            "re-baseline: python scripts/regenerate_openapi.py "
            "--update-baseline --reason '<contract change note>'"
        )


_baseline_cache: dict | None = None


def load_contract_baseline() -> dict:
    """加载契约基线（Issue #1863 ①）：contracts/openapi_baseline.json，版本化入库。

    基线文件缺失/损坏均显式报错（fail-closed）——基线是完整性校验的前提，
    宁可显式失败也不能静默跳过校验后对外出降级契约。
    """
    global _baseline_cache
    if _baseline_cache is not None:
        return _baseline_cache
    try:
        with open(CONTRACT_BASELINE_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            f"contract baseline missing: {CONTRACT_BASELINE_PATH} — restore the "
            "versioned baseline, or regenerate after intentional endpoint changes: "
            "python scripts/regenerate_openapi.py --update-baseline "
            "--reason '<contract change note>'")
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(f"contract baseline corrupt: {CONTRACT_BASELINE_PATH}: {e}")
    if (not isinstance(data.get("groups"), list) or not data["groups"]
            or not all(isinstance(g, str) and g for g in data["groups"])
            or not isinstance(data.get("endpoint_count"), int)
            or not isinstance(data.get("min_endpoint_count"), int)):
        raise RuntimeError(
            f"contract baseline malformed (groups/endpoint_count/min_endpoint_count): "
            f"{CONTRACT_BASELINE_PATH}")
    _baseline_cache = data
    return data




# ===================== Issue #2081：必需操作登记清单（单一事实源） =====================

# contracts/required_operations.json：runbook/skill 引用面全量操作登记（含 #1173
# 的 5 条与 #897 的 runtime 2 条）。门禁脚本（scripts/check-openapi-endpoints.py）、
# 渲染层完整性校验（contract_integrity）与回归测试（tests/test_contract_command_groups_
# 1934.py）共用本清单——三处常量口径收敛为一处，任一登记操作被删即红。
REQUIRED_OPERATIONS_PATH = os.path.join(_REPO_ROOT, "contracts", "required_operations.json")

# QA 复审遗留2（PR 评论 200396669）：登记清单自我缩水防线——最小条数下限
# （对称 #1151 端点基线下限口径）。直接从清单删条目（数据面缩水）在旧口径下
# 门禁不拦（43/43 仍绿，评审漏看即静默降级）；下限落在代码常量，合法缩水须同 PR
# 显式改本常量（代码 diff 即评审面）。现网 44 条，下限留 4 条合法调整余量。
MIN_REQUIRED_OPERATIONS = 40

_required_operations_cache: dict | None = None


def load_required_operations() -> dict[str, tuple[str, str]]:
    """加载必需操作登记清单（Issue #2081 单一事实源），返回 {operationId: (path, method)}。

    清单缺失/损坏/条目非法/重复定义均显式报错（fail-closed）——清单是三类门禁的
    共同前提，宁可显式失败也不能静默跳过校验。删除登记项属契约变更，须
    `--update-baseline --change-note` + PR 评审说明，禁止静默下调。
    """
    global _required_operations_cache
    if _required_operations_cache is not None:
        return _required_operations_cache
    try:
        with open(REQUIRED_OPERATIONS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            f"required operations registry missing: {REQUIRED_OPERATIONS_PATH} — "
            "restore the versioned registry (Issue #2081 single source of truth)")
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(
            f"required operations registry corrupt: {REQUIRED_OPERATIONS_PATH}: {e}")
    ops_raw = data.get("operations")
    if not isinstance(ops_raw, list) or not ops_raw:
        raise RuntimeError(
            f"required operations registry malformed (operations): "
            f"{REQUIRED_OPERATIONS_PATH}")
    result: dict[str, tuple[str, str]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for entry in ops_raw:
        if not isinstance(entry, dict):
            raise RuntimeError(f"required operations registry malformed entry: {entry!r}")
        oid = entry.get("operationId")
        method = str(entry.get("method") or "").lower()
        path = entry.get("path")
        if (not isinstance(oid, str) or not oid or "api_" in oid
                or not isinstance(path, str) or not path.startswith("/")
                or not is_http_method(method)):
            raise RuntimeError(
                f"required operations registry malformed entry: {entry!r} "
                "(need operationId/method/path)")
        if oid in result or (method, path) in seen_pairs:
            raise RuntimeError(
                f"required operations registry duplicate entry: {oid} ({method} {path})")
        result[oid] = (path, method)
        seen_pairs.add((method, path))
    if len(result) < MIN_REQUIRED_OPERATIONS:
        # QA 复审遗留2：数据面缩水 fail-closed——渲染层/门禁/测试三处同步拦截
        raise RuntimeError(
            f"required operations registry shrank below floor: {len(result)} < "
            f"{MIN_REQUIRED_OPERATIONS} ({REQUIRED_OPERATIONS_PATH}) — intentional "
            "shrinkage must lower MIN_REQUIRED_OPERATIONS in the same reviewed "
            "change (silent registry shrinkage is a contract regression, "
            "QA review item 200396669)")
    _required_operations_cache = result
    return result


def operations_of(paths: dict) -> dict[str, tuple[str, str]]:
    """从契约 paths 提取 {operationId: (path, method)}（跳过无 operationId 条目）。

    QA 复审判断项(a)：渲染层 contract_integrity 与门禁脚本（scripts/check-openapi-
    endpoints.py）原本逐字双实现本映射——上移共享，与「单一事实源」目标对齐。
    """
    ops: dict[str, tuple[str, str]] = {}
    for path, methods in (paths or {}).items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if isinstance(op, dict) and op.get("operationId"):
                ops[op["operationId"]] = (path, method)
    return ops


# ===== 能力位（Issue #4081：调用侧「先查后调」，确定性降级）=====

# 插件代理两端点的登记 operationId（单一事实源 = contracts/required_operations.json，
# 这里只列需要对外announce 的子集；清单里没有对应条目时按「未实现」处理）。
PLUGIN_AGENT_OPERATIONS = ("plugins_agent_installed", "plugins_agent_report_missing")

_CAPABILITY_CACHE_TTL = 30.0
# id(app) -> (expires_at, weakref(app), payload)。带 weakref 是为了防 id() 复用：
# 旧 app 被回收后 id 可能落到新 app 上，若不核对对象身份就会把旧能力位当成新 app 的。
_capability_cache: dict = {}

# 命名空间兜底路由（Issue #4081）的 endpoint 名与展开后路径，用于定位它在路由表中的
# 位置；两者任一命中即视为兜底（改名/改前缀时守卫仍生效，不会静默退化为「只看存在性」）。
_PLUGIN_AGENT_FALLBACK_ENDPOINT = "unimplemented_plugin_agent_operation"
_PLUGIN_AGENT_FALLBACK_PATH = "/api/plugins/agent/{rest:path}"


def _route_index(app) -> tuple[dict, int | None]:
    """app.routes → ({（path, METHOD）: 首个注册下标}, 兜底路由下标)。

    fastapi>=0.140 的 `include_router` 是惰性 `_IncludedRouter` 包装，必须经
    `_iter_routes` 展开才能看到 APIRoute（与契约渲染同一套取路由逻辑）。
    """
    index: dict = {}
    fallback = None
    i = 0
    for route in getattr(app, "routes", None) or []:
        for r in _iter_routes(route):
            path = getattr(r, "path", "") or ""
            endpoint = getattr(r, "endpoint", None)
            if fallback is None and (
                    getattr(endpoint, "__name__", "") == _PLUGIN_AGENT_FALLBACK_ENDPOINT
                    or path == _PLUGIN_AGENT_FALLBACK_PATH):
                fallback = i
            for method in (getattr(r, "methods", None) or set()):
                index.setdefault((path, str(method).upper()), i)
            i += 1
    return index, fallback


def _registered_pairs(app) -> set:
    """app.routes → {(path, "METHOD")}：方法级注册面（含 include_in_schema=False 的路由）。"""
    return set(_route_index(app)[0])


def plugin_agent_capabilities(app) -> dict:
    """插件代理能力位：两端点在本实例是否可被真实命中（operationId + method 匹配）。

    数据源 = `load_required_operations()`（#2081 单一事实源）+ app.routes 实际注册面。
    与 `contract_integrity()` 的差异：后者用渲染后的 schema（`custom_openapi` 按
    `_PUBLIC_AUTH_DEPS` 过滤），这里用全量路由表——探针不能依赖渲染（降级态会抛
    `ContractDegradedError`）。两端点依赖都在白名单内，当前结论一致。对外经
    `GET /api/plugins/agent/capabilities` 暴露（`/api/ping` 由 worker 进程承载、
    没有本 router，见 deploy/nginx-grape-cluster.conf）：调用侧先查后调，缺端点时
    确定性降级，而不是靠试错拿 404/405。

    30s TTL 缓存：路由表在进程生命周期内不变，避免每次探针都遍历 routes。
    """
    import time as _t

    now = _t.time()
    cached = _capability_cache.get(id(app))
    if cached and now < cached[0]:
        ref = cached[1]
        if ref is None or ref() is app:
            return copy.deepcopy(cached[2])
    result = _build_plugin_agent_capabilities(app)
    try:
        ref = weakref.ref(app)
    except TypeError:  # 不支持弱引用的对象（测试替身）：退化为不做身份核对
        ref = None
    _capability_cache[id(app)] = (now + _CAPABILITY_CACHE_TTL, ref, result)
    return copy.deepcopy(result)


def _build_plugin_agent_capabilities(app) -> dict:
    try:
        required = load_required_operations()
    except Exception as exc:  # 清单缺失/损坏：fail-closed 报告为不可用，不抛给探针
        return {"available": False, "installed": False, "report_missing": False,
                "missing_operations": [],
                "error": f"required_operations_unavailable: {exc}"}
    index, fallback = _route_index(app)
    missing, flags = [], {}
    for oid in PLUGIN_AGENT_OPERATIONS:
        pair = required.get(oid)
        if pair is None:
            missing.append({"operationId": oid, "method": "", "path": ""})
            flags[oid] = False
            continue
        path, method = pair
        idx = index.get((path, str(method).upper()))
        # 首个命中必须早于命名空间兜底：兜底若排在前面会先匹配并返 501，此时报
        # available=true 就是「能力位说谎 + 端点被吞」（跨文件 include 顺序漂移）。
        ok = idx is not None and (fallback is None or idx < fallback)
        if not ok:
            missing.append({"operationId": oid, "method": method, "path": path})
        flags[oid] = ok
    return {
        "available": not missing,
        "installed": flags.get("plugins_agent_installed", False),
        "report_missing": flags.get("plugins_agent_report_missing", False),
        "missing_operations": missing,
    }


def fmt_operation(oid: str, path: str, method: str) -> str:
    """操作三元组可定位格式（门禁失败信息 / 降级错误信息共用）："oid (METHOD path)"。

    QA 复审判断项(b)：该格式串曾在 openapi.py 与门禁脚本 5 处重复——提取共享。
    """
    return f"{oid} ({str(method).upper()} {path})"


def write_contract_integrity_baseline(schema: dict, change_reason: str,
                                      path: str | None = None) -> dict:
    """受控重定基通道：按当前渲染结果重写组级完整性基线（contracts/openapi_baseline.json）。

    QA G-5 补口：该基线此前无生成器覆盖，端点有意增删后只能手改 JSON，门禁长期红。
    纪律与原 `help/api/openapi-baseline.json` 一致——`change_reason` 必填留痕，
    只允许由 `scripts/regenerate_openapi.py --update-baseline --reason '<说明>'` 触发。
    """
    global _baseline_cache
    reason = " ".join((change_reason or "").split())
    if not reason:
        raise RuntimeError(
            "contract integrity baseline re-baseline requires a non-empty change reason "
            "(contracts/openapi_baseline.json is the completeness gate's reference; "
            "silent re-baseline turns the gate into decoration)")
    target = path or CONTRACT_BASELINE_PATH
    endpoint_count = len(schema.get("paths") or {})
    data = {
        "contract_version": ((schema.get("info") or {}).get("version") or ""),
        "endpoint_count": endpoint_count,
        "min_endpoint_count": int(endpoint_count * _BASELINE_FLOOR_RATIO),
        "groups": sorted(contract_command_groups(schema)),
        "change_reason": reason,
        "source_commit": _source_commit(),
    }
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    _baseline_cache = None
    return data


def contract_integrity(schema: dict) -> dict:
    """完整性校验（Issue #1863 ① / #2080 B + #2081 清单接入）：命令组集合一致 + 端点数与基线精确相等 + 登记清单全量在场。

    - 命令组集合双向钉死：整组缺失（baseline - 当前）或新增（当前 - baseline）均判不完整
    - 端点数精确相等：任何方向偏离（含组内零散增删端点）均判不完整——
      有意增删端点走 `scripts/regenerate_openapi.py --update-baseline --reason`
      受控重定基通道（#2080：防同号不同容契约静默漏过下限式校验）
    - Issue #2081：登记清单（contracts/required_operations.json）内任一操作缺失
      （operationId 消失或 method/path 漂移）→ 判不完整——runbook/skill 引用面全量，
      缺项即红（S15 删 7 端点全部漏检的补口）。
    - `min_endpoint_count` 仅作报告字段保留（旧下限口径的观测值，不再参与判定）
    """
    baseline = load_contract_baseline()
    required = load_required_operations()
    groups = contract_command_groups(schema)
    endpoint_count = len(schema.get("paths") or {})
    baseline_endpoint_count = int(baseline["endpoint_count"])
    min_endpoint_count = int(baseline["min_endpoint_count"])
    baseline_groups = set(baseline["groups"])
    missing_groups = sorted(baseline_groups - groups)
    extra_groups = sorted(groups - baseline_groups)
    seen = operations_of(schema.get("paths") or {})
    missing_operations = sorted(
        ({"operationId": oid, "method": method, "path": path}
         for oid, (path, method) in required.items()
         if seen.get(oid) != (path, method)),
        key=lambda m: m["operationId"])
    complete = (not missing_groups and not extra_groups
                and not missing_operations
                and endpoint_count == baseline_endpoint_count)
    return {
        "complete": complete,
        "endpoint_count": endpoint_count,
        "baseline_endpoint_count": baseline_endpoint_count,
        "min_endpoint_count": min_endpoint_count,
        "groups": sorted(groups),
        "baseline_groups": sorted(baseline_groups),
        "missing_groups": missing_groups,
        "extra_groups": extra_groups,
        "missing_operations": missing_operations,
    }


# min_endpoint_count = 观测值 × 该比例：仅作报告字段保留（旧下限口径的观测值，
# #2080 B 起不参与判定——判定口径为 endpoint_count 与基线精确相等，任何方向偏离均判
# 降级；有意增删端点须走 --update-baseline --reason 受控重定基）
_BASELINE_FLOOR_RATIO = 0.9


def enforce_contract_integrity(schema: dict) -> dict:
    """合并后契约完整性门禁（Issue #4326：作用域从「逐进程、合并前」上移到「合并后」）。

    - 严格口径：`contract_integrity` 的 `complete`（组集合双向钉死 + 端点数精确相等 +
      登记清单全量在场）任一不满足 → `ContractDegradedError(report)`；
    - 门禁错误透传 `ContractDegradedError`，基线缺失/损坏等基础设施错误转
      `RuntimeError`（与 `custom_openapi` 既有口径一致，不静默吞掉）；
    - 返回完整性报告，供 fail-open 落盘路径标注 `x-contract-missing-groups`。
    """
    try:
        report = contract_integrity(schema)
    except ContractDegradedError:
        raise
    except Exception as e:
        raise RuntimeError(f"contract integrity check error: {e}")
    if not report.get("complete"):
        raise ContractDegradedError(report)
    return report


def own_process_contract_gate(schema: dict) -> None:
    """逐进程/legacy 渲染门禁（Issue #4326：宽松口径，仅拒缺失组与缺失操作）。

    严格口径（额外组 / 端点数精确相等）只适用于合并后的对外契约，由
    `enforce_contract_integrity` 在 `openapi_merge.build_contract` / `dump_contract`
    执行。legacy 单进程 `src/api/main.py` 的 `/openapi.json` 直接渲染本进程 spec，
    基线含 tasks 等其它进程组、且可能有额外组（如 engines），按合并口径校验会 500。
    """
    try:
        report = contract_integrity(schema)
        if report.get("missing_groups") or report.get("missing_operations"):
            raise ContractDegradedError(report)
    except ContractDegradedError:
        raise
    except Exception as e:
        raise RuntimeError(f"contract integrity check error: {e}")


# Issue #5182（QA 复审 M-1 / A8）：侧进程「契约前缀 → 属主进程 → 路由模块」的
# **单一事实源**。两处消费本常量：
#   · 本文件 `custom_openapi` 的合并（只补 schema，Mgmt 进程不新增真实端点）；
#   · `src.api.openapi_merge._prune_unmounted_whitelisted_paths` 的挂载面剔除
#     （属主 peer 路由表里一条都没有 → 该前缀下 path 整组剔除 → 端点数偏离基线 →
#     `enforce_contract_integrity` 拦下）。
# 新增侧进程路由族只改这一处。两处各自再抄一份清单必然漂移：合并侧补了 schema、剔除侧
# 不认识该前缀，属主进程漏挂载时端点数仍等于基线，回到 Issue #5182 的「CI 绿、部署降级」。
# 一致性守卫：tests/api/test_contract_groups_cover_baseline.py。
SIDE_PROCESS_CONTRACT_GROUPS: tuple[tuple[str, str, str], ...] = (
    # webhook(/api/a2a，Issue #9427)：交办命令缺失，流水线停在 issue 节点
    ("/api/a2a", "event", "src.domains.runtime.routes.webhook"),
    # 跨流水线交接(/api/pipeline/handoff，Issue #6438)：POST 只挂 event 的 webhook 路由，
    # mgmt 只有 GET 展示路由。不并入会让 live /openapi.json 缺 `grape pipeline handoff`
    # 命令（静态落盘契约有、live 契约没有，CLI 刷新口径不一致）。
    ("/api/pipeline", "event", "src.domains.runtime.routes.webhook"),
    # runtime 全量（标签/别名/接管等用户态操作）
    ("/api/runtime", "worker", "src.domains.runtime.routes.runtime"),
    # 可观测性 L1 视图
    ("/api/obs", "insight", "src.domains.insight.routes.observability"),
    # runs 只读反查（Issue #5182：仅挂 legacy 时四进程合并契约缺 runs 组、恒降级）
    ("/api/runs", "worker", "src.domains.runtime.routes.runs"),
)

# 本进程（mgmt）自己挂载、但需要并入契约的路由组：只补 schema，**不**参与
# 「侧进程挂载面剔除」。把这类组塞进 SIDE_PROCESS_CONTRACT_GROUPS 会把属主写成
# mgmt，而剔除逻辑按「侧进程真实路由表」比对，mgmt 永远拿不到 → 该前缀静默绕过
# 挂载面门禁（Issue #5182 A2 的侧进程白名单不变量）。单列一份，语义才干净。
SELF_PROCESS_CONTRACT_GROUPS: tuple[tuple[str, str], ...] = (
    # DevBox 个人沙箱凭据链（第四卡）：devbox router 只挂 grape_server（mgmt），
    # 单进程渲染/CLI 契约面缺这组则「端点在跑但命令不存在」。
    ("/api/devbox", "src.domains.mgmt.routes.devbox"),
)

# 合并时消费的完整清单（侧进程组 + 本进程补组）。
CONTRACT_MERGE_GROUPS: tuple[tuple[str, str, str], ...] = (
    SIDE_PROCESS_CONTRACT_GROUPS
    + tuple((_p, "mgmt", _m) for _p, _m in SELF_PROCESS_CONTRACT_GROUPS)
)


_TOKEN_SCOPE_RANK = {"session_only": 0, "user_only": 1, "user_or_admin": 2, "dual": 3}


def _collapse_token_scopes(ops) -> dict:
    """把 `(path, method, scope)` 收敛成 `(path, method) -> scope` 映射（确定性）。

    同一 OpenAPI path+method 可能对应多条路由（如 `/api/repos/{owner}/{repo}/...`
    与 `/api/repos/{owner:path}/{repo}/...` 经 `_openapi_path` 归一后同路径）。
    调用方以集合遍历时 `scopes` 会被随机后写覆盖，x-token-scope 随 PYTHONHASHSEED
    在 session_only 与 dual 间抖动（Issue #7889 契约制品重生成把 workspace 写成
    dual）。这里统一按「最严档」收敛，与遍历顺序无关；scope 为 None/未知的条目
    不参与、不覆盖已有值。
    """
    scopes: dict = {}
    for path, method, scope in ops:
        rank = _TOKEN_SCOPE_RANK.get(scope or "")
        if rank is None:
            continue
        prev = scopes.get((path, method))
        if prev is None or rank < _TOKEN_SCOPE_RANK.get(prev, len(_TOKEN_SCOPE_RANK)):
            scopes[(path, method)] = scope
    return scopes


def custom_openapi(app, check_baseline: bool = True):
    """定制 /openapi.json 渲染：注入 securitySchemes + 只保留对外安全路由 + 逐操作 security。"""
    if app.openapi_schema:
        # Issue #4326：缓存 schema 可能来自 `check_baseline=False` 的局部渲染——此时再以
        # True 调用不能被缓存静默放行，须按本进程口径补过门禁后打标记。
        if check_baseline and not getattr(app, "_contract_baseline_ok", False):
            own_process_contract_gate(app.openapi_schema)
            app._contract_baseline_ok = True
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    schema.setdefault("components", {})["securitySchemes"] = _SECURITY_SCHEMES
    # 契约 info 扩展（Issue #2237 #1302 条件 A）：发布 CLI 本地命令清单，值直接取自
    # KNOWN_LOCAL_CLI_COMMANDS（单一事实源）——禁止在此硬编码第二份清单。
    schema.setdefault("info", {})["x-grape-local-cli-commands"] = list(KNOWN_LOCAL_CLI_COMMANDS)

    public_ops = {
        (_openapi_path(r.path), m.lower(), token_scope(r))
        for route in app.routes for r in _iter_routes(route)
        if route_is_public(r) and getattr(r, "include_in_schema", True)
        for m in (getattr(r, "methods", None) or set())
        if m.lower() in _METHODS
    }
    public_paths = {(path, m) for path, m, _ in public_ops}
    scopes = _collapse_token_scopes(public_ops)
    paths = {}
    for path, methods in (schema.get("paths") or {}).items():
        ops = {
            m: op for m, op in methods.items()
            if m in _METHODS and isinstance(op, dict) and (path, m) in public_paths
        }
        if not ops:
            continue
        for m, op in ops.items():
            op["security"] = [
                {"apiKey": []},
                {"privateKey": []},
                {"accessToken": []},
            ]
            scope = scopes.get((path, m))
            if scope:
                op["x-token-scope"] = scope
        paths[path] = ops

    # 契约完整性（四进程模式）：下列路由只注册在各自进程，但 CLI/agent 按 Mgmt 的
    # /openapi.json 生成命令 —— 不并入就会出现「端点在跑但命令不存在」。
    # 前缀/属主/模块清单取自 CONTRACT_MERGE_GROUPS：它 = 侧进程组
    # （SIDE_PROCESS_CONTRACT_GROUPS）+ 本进程补组（SELF_PROCESS_CONTRACT_GROUPS，如 DevBox）。
    # 只改其中一份清单会静默丢掉一族端点。
    # 仅合并 schema，Mgmt 进程不新增真实端点。
    def _merge_router(router, prefixes):
        _paths, _schemas = _side_process_openapi_paths(router, prefixes)
        for _name, _sch in _schemas.items():
            schema.setdefault("components", {}).setdefault("schemas", {}).setdefault(_name, _sch)
        for _p, _ops in _paths.items():
            existing = paths.get(_p) or {}
            for _m, _op in _ops.items():
                existing.setdefault(_m, _op)
            if existing:
                paths[_p] = existing

    from importlib import import_module

    for _prefix, _role, _module in CONTRACT_MERGE_GROUPS:
        try:
            _merge_router(import_module(_module).router, (_prefix,))
        except Exception:
            # 半套代码/模块缺失时跳过该族（既有 fail-open 口径）：缺组由合并后门禁兜底。
            pass

    schema["paths"] = paths
    # Issue #2784：契约根透出 x-changelog（版本 -> 新增/删除/弃用端点清单），
    # 供 CLI `refresh --diff` 直接读取变更摘要。
    # Issue #6445：added/removed 的基准取**已发布快照**（contracts/released/ 里
    # release_index 最大的冻结快照）而不是 checked-in 基线——基线随每次重定基被
    # 当前端点覆盖，以上一次基线自比会把本发布期的新增记录抹成空清单，下游再也
    # 查不到「本版本新增了什么」。发布快照不可得（部署副本不带 contracts/、快照
    # 损坏）时才退回 checked-in 基线；两者都缺则保持 baseline_available=False。
    try:
        import json as _json
        _snap = _json.loads(open(os.path.join(_REPO_ROOT, "help/api/openapi-baseline.json"), encoding="utf-8").read())
        _baseline_paths = _snap.get("paths")
        try:
            from src.domains.contracts.deprecation import latest_released_snapshot
            _released = latest_released_snapshot()
        except (OSError, RuntimeError):
            # 变更通知不是启动的硬依赖：快照目录缺失/损坏只影响基准选择，不阻断契约。
            _released = None
        if _released is not None:
            _baseline_paths = _released.get("paths") or {}
        elif _baseline_paths is not None:
            # 兜底必须可见：checked-in 顶替发布快照基准时若无信号，added 口径漂移无人可察。
            log.warning(
                "x-changelog diff baseline falls back to checked-in "
                "(released snapshot unavailable)")
        schema["x-changelog"] = build_changelog(
            paths, _baseline_paths, version=app.version, meta=_snap.get("info") or {})
    except Exception as _ce:
        # 基线不可读（损坏/半截写盘）仍按 build_changelog 的「不知道」口径降级：契约根
        # 必须保持 version/added/removed 的形态（CLI `refresh --diff` 直接消费），而
        # `--update-baseline` 会把渲染结果落成审计基线——把 unreadable 写进基线后，
        # 下一次渲染读它照样成功，错误对象就此固化，新增清单永久丢失且无从自愈。
        log.warning("x-changelog diff baseline unreadable: %s", _ce)
        schema["x-changelog"] = build_changelog(paths, None, version=app.version)
    # Issue #2837（等价 #2783）：挂牌登记表 → deprecated / x-deprecated-since /
    # x-deprecated-replacement（挂牌态随契约发布，可从冻结发布快照机器读取；
    # 登记漂移在契约域 fail-fast）。空登记表时本调用是 no-op。
    # Issue #3756：登记表**缺失/不可读**时，读接口不应整体 500——本步单独降级，
    # 根级打 x-degraded 并 WARNING。只捕获 RegistryUnavailable：登记表损坏、
    # 条目非法、挂牌位置漂移仍是数据面错误，继续 fail-fast（#2837 挂牌承诺）。
    # import 也放在 try 之外：半套代码（模块缺失）不得被误吞成 200。
    from src.domains.contracts.deprecation import (
        RegistryUnavailable,
        apply_deprecation_markup,
    )
    try:
        apply_deprecation_markup(schema)
    except RegistryUnavailable as _de:
        schema.setdefault("x-degraded", "deprecation-registry-missing")
        log.warning(
            "openapi deprecation markup degraded (registry missing/unreadable): %s", _de)
    attach_contract_meta(schema)  # Issue #1863 ③：元信息透出（x-endpoint-count/x-groups/x-source-commit/x-generated-at）
    # Issue #1863/#2080/#2081：契约完整性 fail-fast——必需操作缺失即拒出契约。
    # 合并后契约的额外组/端点数严格口径由 enforce_contract_integrity 在聚合器执行。
    # check_baseline=False 供测试/局部渲染上下文跳过（weekly 口径）；生产默认 True。
    if not check_baseline:
        app.openapi_schema = schema
        return schema
    own_process_contract_gate(schema)
    app._contract_baseline_ok = True
    app.openapi_schema = schema
    return schema
