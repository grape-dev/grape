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

ARTIFACTS_FIELD = "artifacts"

KNOWN_SOURCES = ("git", "vcs", "deploy_evidence")

_PR_RE = re.compile(r"(?:PR|pull request|merge request|合并请求)\s*#?\s*(\d{1,8})", re.IGNORECASE)
# commit 只认「显式 commit/sha/提交 语义 + hex」或「完整 sha（SHA-1=40 / SHA-256=64）」——
# 避免把 branch 名里的数字/短 hex（如 release/20261125）误判成 commit（QA S5）。
_COMMIT_KW_RE = re.compile(r"(?:commit|sha|提交)\s*[:：#=]?\s*([0-9a-f]{7,64})\b", re.IGNORECASE)
_SHA_FULL_RE = re.compile(r"\b([0-9a-f]{40}(?:[0-9a-f]{24})?)\b", re.IGNORECASE)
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

_KEY_HINTS = (
    ("pr", _PR_RE),
    ("branch", _BRANCH_KW_RE),
    ("branch", _BRANCH_BARE_RE),
    ("commit", _COMMIT_KW_RE),
    ("commit", _SHA_FULL_RE),
    ("decision", re.compile(r"decision|结论|审查意见|decision\s*=", re.IGNORECASE)),
    ("deploy_evidence", re.compile(r"deploy|部署|发布|evidence", re.IGNORECASE)),
)



def _normalize_entry(entry, warnings: list, where: str):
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
    if not decl["required"] and not decl["optional"]:
        return None
    return decl


def strict_check_nodes(nodes) -> None:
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



def resolve_current_node(task: dict, scene_cfg: dict | None):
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



def _presence_from_entry(entry) -> tuple[str, dict]:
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
    refs: list[str] = []
    for pattern in (_COMMIT_KW_RE, _SHA_FULL_RE, _BRANCH_KW_RE, _BRANCH_BARE_RE):
        for m in pattern.finditer(text or ""):
            v = str(m.group(1) or "").strip()
            if v and v not in refs:
                refs.append(v)
    return refs


def extract_commit_refs(artifacts) -> list[str]:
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
    seen: set[str] = set()
    out: list[str] = []
    for r in ordered:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out



def extract_run_marker(text: str) -> dict:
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
    if not run_id:
        return []
    parsed = extract_run_marker(text or "")
    if parsed.get("run_id") != str(run_id):
        return [subkey]
    if generation and parsed.get("generation") != int(generation):
        return [subkey]
    return []


def check_commit_trailer(commit_message: str, run_id: str, generation: int) -> list:
    return _check_run_marker(commit_message, run_id, generation, "commit.trailer")


def check_pr_marker(pr_body: str, run_id: str, generation: int) -> list:
    return _check_run_marker(pr_body, run_id, generation, "pr.marker")



def _artifact_keys_present(artifacts) -> set:
    keys: set = set()
    for entry in artifacts or []:
        key, _ = _presence_from_entry(entry)
        if key:
            keys.add(key)
    return keys


def validate(decl: dict | None, artifacts, task: dict | None = None,
             readback: dict | None = None) -> dict:
    result = {"missing": [], "warnings": [], "required": []}
    if not decl:
        return result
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
    run_id = str(rb.get("run_id") or "")
    generation = int(rb.get("generation") or 0)
    for entry in decl.get("required") or []:
        key, source = entry["key"], entry.get("source") or ""
        if key not in present:
            continue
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
            ev = check_deploy_evidence(task, by_source=True) or {}
            if not ev.get("passed", True):
                marker = f"{key}.evidence"
                if marker not in result["missing"]:
                    result["missing"].append(marker)
                result["warnings"].append(
                    f"deploy_evidence 校验未通过：{ev.get('reason') or ''}")
    return result



def gate_version_floor() -> tuple | None:
    from src.kernel.cli_version import artifact_gate_floor
    return artifact_gate_floor()


def client_version_ok(client_version: str) -> bool:
    floor = gate_version_floor()
    if not floor:
        return False
    from src.kernel.cli_version import parse_version, version_below
    cur = parse_version(str(client_version or ""))
    if not cur:
        return False
    return not version_below(cur, floor)



def evaluate_finish_gate(*, task: dict, scene_cfg: dict | None, artifacts,
                         client_version: str = "", readback: dict | None = None) -> dict:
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
