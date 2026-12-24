
from __future__ import annotations

import base64

import fnmatch

import re

from src.kernel.config import log

from src.kernel.repo_key import parse_repo_key

GUARD_DIRS = ("scripts", "tests")

GUARD_PATTERNS = ("check-*.sh", "check-*.py")

# 一次读取守卫文件的大小上限（防止超大脚本拖垮内存）
_MAX_SCRIPT_BYTES = 1024 * 1024

_MAX_PAGES = 10

_MAX_DIR_DEPTH = 5

def is_guard_script(path: str) -> bool:
    p = (path or "").replace("\\", "/").removeprefix("./")
    parts = [part for part in p.split("/") if part]
    if len(parts) < 2:
        return False
    if parts[0] not in GUARD_DIRS:
        return False
    name = parts[-1]
    return any(fnmatch.fnmatch(name, pat) for pat in GUARD_PATTERNS)

def _reference_needles(target_paths) -> list[str]:
    needles = []
    for raw in target_paths or []:
        path = str(raw or "").replace("\\", "/").removeprefix("./")
        if not path:
            continue
        if path not in needles:
            needles.append(path)
        # 目录引用（docs/issue-996/ 或 docs/issue-996）覆盖整目录删除
        if "/" in path:
            parent = path.rsplit("/", 1)[0]
            for cand in (parent + "/", parent, parent + "/*"):
                if cand not in needles:
                    needles.append(cand)
    return needles

def _path_pattern(needle: str):
    escaped = re.escape(needle)
    prefix = r"(?<![A-Za-z0-9_.-])"
    suffix = "" if needle.endswith(("/", "*")) else r"(?![A-Za-z0-9_.-])"
    return re.compile(prefix + escaped + suffix)

def scripts_referencing(target_paths, scripts: dict) -> list[str]:
    needles = _reference_needles(target_paths)
    if not needles:
        return []
    patterns = [_path_pattern(n) for n in needles]
    hits = []
    for path, text in (scripts or {}).items():
        if not is_guard_script(path):
            continue
        body = (text or "").replace("\\", "/")
        if any(pat.search(body) for pat in patterns):
            hits.append(path)
    return sorted(set(hits))

def scan_guard_impact(target_paths, scripts: dict) -> dict:
    needles = _reference_needles(target_paths)
    if not needles:
        return {"scripts": [], "breaking": False}
    combined = re.compile("|".join(_path_pattern(n).pattern for n in needles))
    hits = []
    for path, text in (scripts or {}).items():
        if not is_guard_script(path):
            continue
        body = (text or "").replace("\\", "/")
        if not any(n in body for n in needles):
            continue
        if combined.search(body):
            hits.append(path)
    return {"scripts": sorted(set(hits)), "breaking": bool(hits)}

def _decode_content(item: dict, path: str = "") -> str:
    content = item.get("content")
    if not isinstance(content, str) or not content:
        return ""
    try:
        raw = base64.b64decode(content)
    except Exception as e:
        log.warning(f"guard impact: decode content failed path={path}: {e}")
        return ""
    if len(raw) > _MAX_SCRIPT_BYTES:
        raw = raw[:_MAX_SCRIPT_BYTES]
    return raw.decode("utf-8", errors="replace")

def fetch_guard_scripts(repo_key: str, ref: str, token: str = "",
                        provider: str = "") -> dict:
    from src.domains.runtime.vcs.git_repo_support import _vcs_req
    from src.domains.runtime.vcs.git_repo_support import _vcs_url

    p, owner, repo = parse_repo_key(repo_key)
    p = provider or p
    if get_platform_card(p) is None:
        return {}
    if not owner or not repo:
        return {}

    scripts: dict = {}

    def _fetch_content(path: str) -> str:
        try:
            detail = _vcs_req(
                p, "GET",
                _vcs_url(owner, repo, f"/contents/{path}", {"ref": ref}, p),
                token)
        except Exception as e:
            log.warning(f"guard impact: fetch content failed path={path} "
                        f"repo={repo_key} ref={ref}: {e}")
            return ""
        if not isinstance(detail, dict):
            return ""
        return _decode_content(detail, path)

    def _walk(directory: str, depth: int) -> None:
        if depth > _MAX_DIR_DEPTH:
            return
        for page in range(1, _MAX_PAGES + 1):
            try:
                items = _vcs_req(p, "GET",
                                 _vcs_url(owner, repo, f"/contents/{directory}",
                                          {"ref": ref, "per_page": 100, "page": page}, p),
                                 token)
            except Exception as e:
                log.warning(f"guard impact: list {directory} failed repo={repo_key} ref={ref}: {e}")
                break
            if not isinstance(items, list) or not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                path = item.get("path") or ""
                if item.get("type") == "dir":
                    if path:
                        _walk(path, depth + 1)
                    continue
                if not is_guard_script(path):
                    continue
                text = _decode_content(item, path) or _fetch_content(path)
                if text:
                    scripts[path] = text
            if len(items) < 100:
                break

    for directory in GUARD_DIRS:
        _walk(directory, 0)
    return scripts

def delete_issue_artifacts(repo_key: str, ref: str, entries, token: str = "",
                           provider: str = "", message: str = "") -> dict:
    from src.domains.runtime.vcs.git_repo_support import _vcs_req
    from src.domains.runtime.vcs.git_repo_support import _vcs_url

    p, owner, repo = parse_repo_key(repo_key)
    p = provider or p
    out: dict = {"deleted": [], "failed": []}
    if get_platform_card(p) is None or not owner or not repo:
        out["failed"].append({"path": "", "error": f"unsupported provider: {p}"})
        return out

    for raw in entries or []:
        raw_path = raw.get("path") if isinstance(raw, dict) else raw
        path = str(raw_path or "").strip()
        if not path:
            continue
        sha = raw.get("sha") if isinstance(raw, dict) else ""
        body = {"message": message or f"chore: remove issue artifact {path}"}
        if sha:
            body["sha"] = sha
        try:
            _vcs_req(p, "DELETE", _vcs_url(owner, repo, f"/contents/{path}", None, p),
                     token, body)
        except Exception as e:
            log.warning(f"guard impact: delete artifact failed path={path} repo={repo_key}: {e}")
            out["failed"].append({"path": path, "error": str(e)[:200]})
            continue
        out["deleted"].append(path)
    return out

def assess_guard_impact(repo_key: str, ref: str, target_paths,
                        token: str = "", provider: str = "",
                        scripts: dict | None = None) -> dict:
    if scripts is None:
        try:
            scripts = fetch_guard_scripts(repo_key, ref, token=token, provider=provider)
        except Exception as e:
            log.warning(f"guard impact: fetch failed repo={repo_key} ref={ref}: {e}")
            scripts = {}
    return scan_guard_impact(target_paths, scripts)

def list_issue_artifacts(repo_key: str, ref: str, issue_number, token: str = "",
                         provider: str = "") -> list[dict]:
    from src.domains.runtime.vcs.git_repo_support import _vcs_req
    from src.domains.runtime.vcs.git_repo_support import _vcs_url

    p, owner, repo = parse_repo_key(repo_key)
    p = provider or p
    if get_platform_card(p) is None or not owner or not repo:
        return []
    directory = f"docs/issue-{str(issue_number).lstrip('#')}"
    try:
        items = _vcs_req(p, "GET",
                         _vcs_url(owner, repo, f"/contents/{directory}",
                                  {"ref": ref, "per_page": 100}, p),
                         token)
    except Exception as e:
        log.warning(f"guard impact: list artifacts failed repo={repo_key} dir={directory}: {e}")
        return []
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "file":
            path = item.get("path") or ""
            if path:
                entry = {"path": path}
                if item.get("sha"):
                    entry["sha"] = item["sha"]
                out.append(entry)
    return out

from src.domains.runtime.vcs.platform_card import get_platform_card
