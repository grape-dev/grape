"""Issue #4362：场景节点 `artifacts` 声明解析 + finish 闸门校验。

设计定稿（Issue #4362 Spec 评论 203703829）：

- 节点声明采用**分组 schema**：
  ``{"enforce": true, "required": [{"key","source","desc"}...], "optional": [...]}``
  - 允许字符串简写：``"required": ["branch", "commit"]`` → 归一为 ``{"key": ...}``；
  - **未声明 / 空声明 → 不校验**（老节点零回归的基石）；
  - 未知键**忽略**（向前兼容），未知 `source` 只记 warning 不拒绝；
  - `enforce` 缺省视为 True；显式 `false` → 校验只降级为 warnings。
- 校验只在 **finish 闸门**（POST /tasks/complete）；claim/takeover 只做前置提示
  （bundle 携带 expected_artifacts），不拦截。
- fail-open：场景/节点解析失败（fallback 场景、节点未匹配角色）→ 跳过校验记 warning。
- run_id 贯穿：commit trailer（`Grape-Run-Id:` / `Grape-Generation:`）与 PR body
  ``<!-- grape:run ... -->`` 块由客户端写入；服务端只**回读校验**，缺失键用
  ``commit.trailer`` / ``pr.marker`` 精确回指，不代改 commit/PR。

本模块保持**纯函数**（无 DB / 无网络），便于单测；VCS 回读在路由层组装
（`evaluate_finish_gate` 的 `readback` 入参）。
"""
from __future__ import annotations

import re

__all__ = [
    "ARTIFACTS_FIELD",
    "parse_declaration",
    "strict_check_nodes",
    "resolve_current_node",
    "validate",
    "extract_run_marker",
    "check_commit_trailer",
    "check_pr_marker",
    "extract_pr_numbers",
    "extract_commit_refs",
    "evaluate_finish_gate",
    "gate_version_floor",
    "client_version_ok",
]

#: 节点 dict 里的声明字段名（mgmt 保存端 SceneNodeInput 同名字段透传）。
ARTIFACTS_FIELD = "artifacts"

#: 已知 source 值域；未知 source 只记 warning（不 400，向前兼容）。
KNOWN_SOURCES = ("git", "vcs", "deploy_evidence")

# 客户端产物串中的标识提取（best-effort，只做键存在性判定，不做身份校验）
_PR_RE = re.compile(r"(?:PR|pull request|merge request|合并请求)\s*#?\s*(\d{1,8})", re.IGNORECASE)
# commit 只认「显式 commit/sha/提交 语义 + hex」或「完整 sha（SHA-1=40 / SHA-256=64）」——
# 避免把 branch 名里的数字/短 hex（如 release/20261125）误判成 commit（QA S5）。
_COMMIT_KW_RE = re.compile(r"(?:commit|sha|提交)\s*[:：#=]?\s*([0-9a-f]{7,64})\b", re.IGNORECASE)
_SHA_FULL_RE = re.compile(r"\b([0-9a-f]{40}(?:[0-9a-f]{24})?)\b", re.IGNORECASE)
# branch 认「显式 branch/分支 关键字」或「裸的含 `/` 名字」（feat/issue-4362、release/20261125）。
_BRANCH_KW_RE = re.compile(r"(?:branch|分支)\s*[:：=]?\s*([A-Za-z0-9._\-/]+)", re.IGNORECASE)
_BRANCH_BARE_RE = re.compile(
    r"(?<![\w/:.-])([A-Za-z0-9._-]+/[A-Za-z0-9._\-/]+)(?![\w/])")

# run 标记解析（双路兼容）：
# ① grape 前缀写法（commit trailer）：`Grape-Run-Id: <id>` / `Grape-Generation: <n>`；
# ② PR body 标记块（`<!-- grape:run ... -->`）内的裸 `run_id:` / `generation:` 行——
#    GitCode 剥离 HTML 注释后残余的纯文本行同样命中（行锚定防误配正文其它键）。
_RUN_ID_RE = re.compile(r"grape[-_]run[-_]id\s*[:=]\s*(\S+)", re.IGNORECASE)
_GEN_RE = re.compile(r"grape[-_]generation\s*[:=]\s*([0-9]+)", re.IGNORECASE)
_RUN_ID_BARE_RE = re.compile(r"(?m)^\s*run[-_]id\s*[:=]\s*(\S+)\s*$", re.IGNORECASE)
_GEN_BARE_RE = re.compile(r"(?m)^\s*generation\s*[:=]\s*([0-9]+)\s*$", re.IGNORECASE)

# 产物字符串键归类（简写产物 → 声明 key 的启发式映射；命中即视为该 key 已产出）。
# 顺序：pr → branch → commit —— branch 先于 commit，避免分支名里的数字/短 hex
# 被 commit 规则抢占（QA S5）；commit 规则本身也已收紧为显式语义/完整 sha。
_KEY_HINTS = (
    ("pr", _PR_RE),
    ("branch", _BRANCH_KW_RE),
    ("branch", _BRANCH_BARE_RE),
    ("commit", _COMMIT_KW_RE),
    ("commit", _SHA_FULL_RE),
    ("decision", re.compile(r"decision|结论|审查意见|decision\s*=", re.IGNORECASE)),
    ("deploy_evidence", re.compile(r"deploy|部署|发布|evidence", re.IGNORECASE)),
)


# --------------------------------------------------------------------- 声明解析

def _normalize_entry(entry, warnings: list, where: str):
    """归一一条 required/optional 声明项：字符串简写 / dict（未知键忽略）。

    返回 ``{"key","source","desc"}``；非法项返回 None（只记 warning，不阻断）。
    """
    if isinstance(entry, str):
        key = entry.strip()
        if not key:
            return None
        return {"key": key, "source": "", "desc": ""}
    if isinstance(entry, dict):
        key = str(entry.get("key") or "").strip()
        if not key:
            warnings.append(f"{where}: artifacts 声明项缺少 key（已忽略: {entry}）")
            return None
        source = str(entry.get("source") or "").strip()
        if source and source not in KNOWN_SOURCES:
            warnings.append(f"{where}: artifacts 声明项 '{key}' 使用未知 source "
                            f"'{source}'（只记告警，不影响校验）")
        return {"key": key, "source": source, "desc": str(entry.get("desc") or "").strip()}
    warnings.append(f"{where}: artifacts 声明项类型非法（已忽略: {entry!r}）")
    return None


def parse_declaration(node, warnings: list | None = None) -> dict | None:
    """解析节点 artifacts 声明（分组 schema + 字符串简写）。

    返回归一后的声明 ``{"enforce": bool, "required": [...], "optional": [...],
    "warnings": [...]}``；**未声明 / 空声明 / 声明非法 → None（不校验）**。
    """
    warns = warnings if warnings is not None else []
    if not isinstance(node, dict):
        return None
    raw = node.get(ARTIFACTS_FIELD)
    if raw is None or raw == {} or raw == []:
        return None
    if not isinstance(raw, dict):
        warns.append(f"node '{node.get('id') or node.get('tag') or '?'}': artifacts "
                     f"声明非 dict（不校验，按未声明处理）")
        return None
    enforce = raw.get("enforce")
    enforce = True if enforce is None else bool(enforce)
    decl = {"enforce": enforce, "required": [], "optional": []}
    for group in ("required", "optional"):
        items = raw.get(group)
        if items is None:
            continue
        if not isinstance(items, list):
            warns.append(f"artifacts.{group} 非列表（忽略该组）")
            continue
        seen: set[str] = set()
        for entry in items:
            norm = _normalize_entry(entry, warns, f"artifacts.{group}")
            if not norm:
                continue
            if norm["key"] in seen:
                warns.append(f"artifacts.{group} 内重复 key '{norm['key']}'（保留首个）")
                continue
            seen.add(norm["key"])
            decl[group].append(norm)
    # 空声明（required/optional 均空）→ 等价未声明，不校验
    if not decl["required"] and not decl["optional"]:
        return None
    return decl


def strict_check_nodes(nodes) -> None:
    """场景保存端严格校验（admin 写入口）：同组重复 key → ValueError（路由层映射 400）。

    与运行侧 parse_declaration 的宽松口径（重复 key 只记 warning、保留首个）分开：
    保存端拦截脏声明入库，运行侧对存量脏数据 fail-open。
    """
    if not isinstance(nodes, list):
        return
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        raw = node.get(ARTIFACTS_FIELD)
        if not isinstance(raw, dict):
            continue
        _role = (node.get("id") or node.get("tag") or f"#{idx}").strip() or f"#{idx}"
        for group in ("required", "optional"):
            items = raw.get(group)
            if not isinstance(items, list):
                continue
            keys: list[str] = []
            for entry in items:
                key = entry.strip() if isinstance(entry, str) else (
                    str((entry or {}).get("key") or "").strip() if isinstance(entry, dict) else "")
                if key:
                    keys.append(key)
            dup = sorted({k for k in keys if keys.count(k) > 1})
            if dup:
                raise ValueError(
                    f"节点 '{_role}' 的 artifacts.{group} 内重复 key：{', '.join(dup)}")


# --------------------------------------------------------------------- 节点解析

def resolve_current_node(task: dict, scene_cfg: dict | None):
    """按执行实例的 agent_type 解析当前场景节点（id 优先、tag 兜底）。

    返回 (node, warning)：node 为 None 时 warning 说明原因（fail-open）。
    """
    from src.domains.runtime.engine.engine_select import node_matches_agent_role
    role = str((task or {}).get("agent_type") or "").strip()
    nodes = ((scene_cfg or {}).get("nodes")) or []
    if not role:
        return None, "任务无 agent_type，无法解析节点（跳过 artifacts 校验）"
    for n in nodes:
        if not isinstance(n, dict):
            continue
        if node_matches_agent_role(n, role):
            return n, ""
    return None, f"节点未匹配到角色 '{role}'（跳过 artifacts 校验，fail-open）"


# --------------------------------------------------------------------- 产物提取

def _presence_from_entry(entry) -> tuple[str, dict]:
    """单条产物 → (声明 key 猜测, 标识详情)；猜不到 key 返回空串。"""
    if isinstance(entry, dict):
        key = str(entry.get("key") or "").strip()
        detail = {k: entry.get(k) for k in ("sha", "number", "branch", "url", "message", "body")}
        if key:
            return key, detail
        text = " ".join(str(entry.get(k) or "") for k in entry.values()
                        if isinstance(entry.get(k), (str, int, float)))
        return _guess_from_text(text, detail)
    if isinstance(entry, str):
        return _guess_from_text(entry, {})
    return "", {}


def _guess_from_text(text: str, detail: dict) -> tuple[str, dict]:
    for key, pattern in _KEY_HINTS:
        m = pattern.search(text or "")
        if not m:
            continue
        detail = dict(detail)
        # 部分归类规则（decision/deploy_evidence）没有捕获组，用整段命中兜底。
        _val = m.group(1) if m.groups() else m.group(0)
        detail.setdefault("value", _val)
        return key, detail
    return "", detail


def extract_pr_numbers(artifacts) -> list[int]:
    """从产物清单提取 PR 编号（dict number 字段 / 文本 `PR #N`）。"""
    nums: list[int] = []
    for entry in artifacts or []:
        if isinstance(entry, dict):
            try:
                n = int(entry.get("number") or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                nums.append(n)
                continue
        if isinstance(entry, (str, dict)):
            text = entry if isinstance(entry, str) else " ".join(
                str(v) for v in entry.values() if isinstance(v, (str, int, float)))
            for m in _PR_RE.finditer(text or ""):
                n = int(m.group(1))
                if n > 0:
                    nums.append(n)
    return sorted(set(nums))


def _refs_from_text(text: str) -> list[str]:
    """从一段产物文本提取 commit sha / 分支名（best-effort，sha 优先但不丢分支）。"""
    refs: list[str] = []
    for pattern in (_COMMIT_KW_RE, _SHA_FULL_RE, _BRANCH_KW_RE, _BRANCH_BARE_RE):
        for m in pattern.finditer(text or ""):
            v = str(m.group(1) or "").strip()
            if v and v not in refs:
                refs.append(v)
    return refs


def extract_commit_refs(artifacts) -> list[str]:
    """从产物清单提取 commit sha / 分支名（VCS 回读用，best-effort）。"""
    refs: list[str] = []
    for entry in artifacts or []:
        if isinstance(entry, dict):
            for k in ("sha", "branch"):
                v = str(entry.get(k) or "").strip()
                if v:
                    refs.append(v)
            continue
        if isinstance(entry, str):
            refs.extend(_refs_from_text(entry))
    # sha（7-64 位 hex，兼容 SHA-1/SHA-256）优先于分支名，但不丢分支名
    #（/commits?sha=<branch> 同样可回读）
    shas = [r for r in refs if re.fullmatch(r"[0-9a-f]{7,64}", r, re.IGNORECASE)]
    ordered = shas + [r for r in refs if r not in shas]
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for r in ordered:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


# --------------------------------------------------------------------- run 标记

def extract_run_marker(text: str) -> dict:
    """从 commit message / PR body 原始文本解析 run 标记（双路兼容）。

    返回 ``{"run_id": str, "generation": int|None}``；未命中返回空串/None。
    - commit trailer：``Grape-Run-Id: <run_id>`` / ``Grape-Generation: <n>``；
    - PR body 标记块：``<!-- grape:run ... run_id: <id> generation: <n> -->``；
      GitCode 渲染层剥离 HTML 注释后，残余纯文本行同样命中（键名大小写不敏感、
      ``[-_]`` 两写法兼容），不依赖平台 API 差异。
    """
    if not text:
        return {"run_id": "", "generation": None}
    run_id = ""
    m = _RUN_ID_RE.search(text) or _RUN_ID_BARE_RE.search(text)
    if m:
        run_id = m.group(1).strip().rstrip("-")
    gen = None
    m = _GEN_RE.search(text) or _GEN_BARE_RE.search(text)
    if m:
        try:
            gen = int(m.group(1))
        except ValueError:
            gen = None
    return {"run_id": run_id, "generation": gen}


def _check_run_marker(text: str, run_id: str, generation: int, subkey: str) -> list:
    """通用回读校验：text 内 run_id/generation 与期望一致，否则回指 subkey。

    commit trailer 与 PR body marker 共用同一口径（QA Standards #4：去重复代码）。
    task 无 run_id（未生成，如老任务）时跳过一致性比对（返回空），由调用方决定是否记 warning。
    """
    if not run_id:
        return []
    parsed = extract_run_marker(text or "")
    if parsed.get("run_id") != str(run_id):
        return [subkey]
    if generation and parsed.get("generation") != int(generation):
        return [subkey]
    return []


def check_commit_trailer(commit_message: str, run_id: str, generation: int) -> list:
    """服务端回读 commit message：验 Grape-Run-Id / Grape-Generation 一致。"""
    return _check_run_marker(commit_message, run_id, generation, "commit.trailer")


def check_pr_marker(pr_body: str, run_id: str, generation: int) -> list:
    """服务端回读 PR body：验 `<!-- grape:run -->` 块 run_id/generation 一致。"""
    return _check_run_marker(pr_body, run_id, generation, "pr.marker")


# --------------------------------------------------------------------- 校验主体

def _artifact_keys_present(artifacts) -> set:
    keys: set = set()
    for entry in artifacts or []:
        key, _ = _presence_from_entry(entry)
        if key:
            keys.add(key)
    return keys


def validate(decl: dict | None, artifacts, task: dict | None = None,
             readback: dict | None = None) -> dict:
    """finish 闸门校验主体。

    - `decl` 为 None（未声明）→ 直接通过（``{"missing": [], "warnings": []}``）；
    - required 逐项判在产物 presence 集内；缺失项进 ``missing[]``；
    - `readback`（可选）：``{"run_id","generation","commit_message","pr_body"}``
      —— 服务端回读文本；`commit` / `pr` 类产物还需 trailer/marker 一致，
      缺失子键回指为 ``commit.trailer`` / ``pr.marker`` 追加进 missing；
    - `source=deploy_evidence` 项复用 deploy_evidence 校验器（不再按 skill 名判定）；
      未声明该 source 的节点行为不变（check_deploy_evidence 收口侧不受影响）。

    返回 ``{"missing": [...], "warnings": [...], "required": [...]}``。
    """
    result = {"missing": [], "warnings": [], "required": []}
    if not decl:
        return result
    # readback 可传 dict 或零参可调用（惰性）：仅当声明 required 含 commit/pr
    # 且产物在场时才解析/发起外部 VCS 回读（架构闸 Critical-1——未声明/未命中
    # 的节点不再为闸门付两次同步上游 HTTP 的代价）。
    if callable(readback):
        need_rb = any((e.get("key") in ("commit", "pr", "pull_request"))
                      for e in (decl.get("required") or []))
        rb = readback() if need_rb else {}
    else:
        rb = readback or {}
    present = _artifact_keys_present(artifacts)
    for entry in decl.get("required") or []:
        key = entry["key"]
        result["required"].append(key)
        if key in present:
            continue
        result["missing"].append(key)
    # 服务端回读（commit trailer / PR body marker）
    run_id = str(rb.get("run_id") or "")
    generation = int(rb.get("generation") or 0)
    for entry in decl.get("required") or []:
        key, source = entry["key"], entry.get("source") or ""
        if key not in present:
            continue  # key 已按缺失记过，不再叠加回读子键
        if key == "commit":
            msg = str(rb.get("commit_message") or "")
            if not msg:
                if run_id:
                    result["warnings"].append("commit 产物未回读到 commit message（跳过 trailer 校验）")
                continue
            for sub in check_commit_trailer(msg, run_id, generation):
                if sub not in result["missing"]:
                    result["missing"].append(sub)
        if key in ("pr", "pull_request"):
            body = str(rb.get("pr_body") or "")
            if not body:
                if run_id:
                    result["warnings"].append("pr 产物未回读到 PR body（跳过 marker 校验）")
                continue
            for sub in check_pr_marker(body, run_id, generation):
                if sub not in result["missing"]:
                    result["missing"].append(sub)
        if source == "deploy_evidence" and task:
            from src.domains.runtime.engine.deploy_evidence import check_deploy_evidence
            # by_source=True：节点声明 source=deploy_evidence 即视为要校验证据，
            # 不再走 is_deploy_task(skill/prompt) 角色硬编码判定（QA S1）。
            ev = check_deploy_evidence(task, by_source=True) or {}
            if not ev.get("passed", True):
                marker = f"{key}.evidence"
                if marker not in result["missing"]:
                    result["missing"].append(marker)
                result["warnings"].append(
                    f"deploy_evidence 校验未通过：{ev.get('reason') or ''}")
    return result


# --------------------------------------------------------------------- 灰度门槛

def gate_version_floor() -> tuple | None:
    """闸门生效版本门槛（复用 `src.kernel.cli_version` 的 #4362 功能门，单源）。

    环境变量 `GRAPE_ARTIFACT_GATE_VERSION` 可覆盖/关闭，机制与 `intercept_floor` 一致
    （QA S6：不另起第二套版本门/解析实现）。
    """
    from src.kernel.cli_version import artifact_gate_floor
    return artifact_gate_floor()


def client_version_ok(client_version: str) -> bool:
    """客户端版本 ≥ 门槛才允许 409；未上报/不可解析 → 视为旧客户端（只警告）。"""
    floor = gate_version_floor()
    if not floor:
        return False
    from src.kernel.cli_version import parse_version, version_below
    cur = parse_version(str(client_version or ""))
    if not cur:
        return False
    return not version_below(cur, floor)


# --------------------------------------------------------------------- 闸门评估

def evaluate_finish_gate(*, task: dict, scene_cfg: dict | None, artifacts,
                         client_version: str = "", readback: dict | None = None) -> dict:
    """finish 闸门统一评估（路由层薄封装用；纯函数，可单测）。

    返回 ``{"active": bool, "node": str, "missing": [...], "required": [...],
    "warnings": [...]}``：

    - ``active=False``（未声明 / enforce=false / 版本低于门槛 / 场景解析失败）
      → 调用方**不得 409**，missing/warnings 以 ``artifacts_warnings`` 附加；
    - ``active=True`` 且 missing 非空 → 调用方返回 409 ``artifact_required``。
    """
    warnings: list[str] = []
    inactive = {"active": False, "node": "", "missing": [], "required": [], "warnings": []}
    if not scene_cfg:
        inactive["warnings"] = ["场景解析失败（跳过 artifacts 校验，fail-open）"]
        return inactive
    if scene_cfg.get("fallback"):
        inactive["warnings"] = ["场景 fallback=true（跳过 artifacts 校验，fail-open）"]
        return inactive
    node, warn = resolve_current_node(task, scene_cfg)
    if warn:
        inactive["warnings"] = [warn]
    if not node:
        return inactive
    decl = parse_declaration(node, warnings)
    if not decl:
        inactive["warnings"] = warnings or ["节点未声明 artifacts（不校验）"]
        return inactive
    node_name = str(node.get("id") or node.get("tag") or task.get("agent_type") or "")
    outcome = validate(decl, artifacts, task=task, readback=readback)
    outcome["warnings"] = (warnings + outcome["warnings"]) or []
    outcome["node"] = node_name
    outcome["active"] = bool(decl.get("enforce", True)) and client_version_ok(client_version)
    if not decl.get("enforce", True):
        outcome["warnings"].append("节点声明 enforce=false（只提示不拦截）")
    return outcome
