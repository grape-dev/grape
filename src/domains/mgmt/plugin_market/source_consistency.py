from __future__ import annotations

import hashlib
import io
import json
import os
import re
import urllib.parse
import zipfile

from src.kernel.config import log

HASH_EXCLUDE_DIRS = ("__pycache__", ".git")
HASH_EXCLUDE_SUFFIXES = (".pyc",)
ROOT_MANIFEST_NAMES = ("manifest.json", "plugin.json")
SOFT_DOC_FILES = ("README.md", "CHANGELOG.md")
MANIFEST_DIFF_FIELDS = ("name", "version", "display_name", "description",
                        "author", "category", "entry")
A1_DIFF_FIELDS = ("name", "version", "description", "compat", "adapters",
                  "commands", "credentials", "permissions", "bundled_skills")

_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")



_GITCODE_API_TIMEOUT_SEC = 30
_GITHUB_API_TIMEOUT_SEC = 30
_ARCHIVE_TIMEOUT_SEC = 60
_MIN_ARCHIVE_BYTES = 100

def is_commit_sha40(value: str) -> bool:
    return bool(_SHA40_RE.match((value or "").strip()))


def _is_hash_junk(name: str) -> bool:
    if name.startswith("."):
        return True
    if name in HASH_EXCLUDE_DIRS:
        return True
    return name.endswith(HASH_EXCLUDE_SUFFIXES)


def _is_path_junk(rel_path: str) -> bool:
    parts = rel_path.split("/")
    return any(_is_hash_junk(p) for p in parts)


def collect_tree_files(root_dir: str) -> dict:
    files: dict[str, bytes] = {}
    if not root_dir or not os.path.isdir(root_dir):
        return files
    for _root, _dirs, _files in os.walk(root_dir):
        _dirs[:] = [d for d in _dirs if not _is_hash_junk(d)]
        for _fn in _files:
            if _is_hash_junk(_fn):
                continue
            rel = os.path.relpath(os.path.join(_root, _fn), root_dir).replace(os.sep, "/")
            if _is_path_junk(rel):
                continue
            with open(os.path.join(_root, _fn), "rb") as f:
                files[rel] = f.read()
    return files


def canonical_tree_hash(files: dict) -> str:
    lines = []
    for path in sorted(files):
        entry = hashlib.sha256(f"{path}\0".encode("utf-8") +
                               (files[path] or b"")).hexdigest()
        lines.append(f"{path}:{entry}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def diff_manifests(package_manifest: dict, head_manifest: dict,
                   fields: tuple = MANIFEST_DIFF_FIELDS) -> list:
    diffs = []
    pkg = package_manifest if isinstance(package_manifest, dict) else {}
    head = head_manifest if isinstance(head_manifest, dict) else {}
    for field in fields:
        actual = pkg.get(field)
        expected = head.get(field)
        if _canonical_value(actual) != _canonical_value(expected):
            diffs.append({"field": field, "expected": expected, "actual": actual})
    return diffs


def _canonical_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    return value


def _load_package_plugin_json(plugin_dir: str) -> dict:
    path = os.path.join(plugin_dir, "plugin.json")
    with open(path, "rb") as f:
        raw = f.read()
    manifest = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(manifest, dict):
        raise ValueError("plugin.json 必须是 JSON 对象")
    return manifest


def fetch_source_repo_snapshot(source_repo: str, branch: str = "",
                               use_platform_credentials: bool = False) -> dict:
    from src.kernel.repo_key import to_repo_key, parse_repo_key
    repo_key = to_repo_key((source_repo or "").strip())
    provider, owner, repo = parse_repo_key(repo_key)
    if not owner or not repo or "/" in repo:
        return {"ok": False, "error": f"无效的来源仓库标识: {source_repo!r}"}
    from src.domains.mgmt.vcs import capabilities as _vcs_caps
    try:
        if not _vcs_caps.can_fetch_archive(provider):
            return {"ok": False, "unsupported": True,
                    "error": _vcs_caps.unsupported_message(provider)}
        token = _platform_repo_token(repo_key) if use_platform_credentials else ""
        declared_branch = (branch or "").strip()
        snapshot = _vcs_caps.fetch_archive(provider, owner, repo, declared_branch, token)
        if not snapshot.get("ok"):
            if snapshot.get("unsupported"):
                return {"ok": False, "unsupported": True,
                        "error": snapshot.get("error")
                        or _vcs_caps.unsupported_message(provider)}
            raise RuntimeError(snapshot.get("error") or "来源仓归档读取失败")
        files = _archive_tree(snapshot.get("archive") or b"")
        return {"ok": True, "head_sha": snapshot.get("head_sha", ""),
                "default_branch": snapshot.get("branch", ""), "files": files}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _platform_repo_token(repo_key: str) -> str:
    try:
        from src.domains.mgmt.user.db import get_repo_bot_token
        return (get_repo_bot_token(repo_key) or "").strip()
    except Exception:
        return ""


def _gitcode_snapshot(owner: str, repo: str, branch: str, token: str,
                      attempts: int = 2) -> tuple:
    _repo_path = (f"/repos/{urllib.parse.quote(owner, safe='')}"
                  f"/{urllib.parse.quote(repo, safe='')}")
    if branch:
        branch_used = branch
    else:
        info = _gitcode_v5_get(_repo_path, token)
        branch_used = str(info.get("default_branch") or "").strip() or "main"
    for _ in range(max(1, attempts)):
        sha_a = _gitcode_branch_tip(_repo_path, branch_used, token)
        archive = _download_gitcode_archive(owner, repo, branch_used, token)
        sha_b = _gitcode_branch_tip(_repo_path, branch_used, token)
        if sha_a == sha_b:
            return branch_used, sha_a, archive
    raise RuntimeError(
        f"来源仓分支 {branch_used} 在快照读取期间持续发生推进（TOCTOU 防护），"
        f"请稍后重试")


def _gitcode_branch_tip(repo_path: str, branch: str, token: str) -> str:
    br = _gitcode_v5_get(
        f"{repo_path}/branches/{urllib.parse.quote(branch, safe='')}", token)
    head_sha = str(((br.get("commit") or {}).get("sha")) or "").strip()
    if not head_sha:
        raise RuntimeError(f"读取来源仓 HEAD sha 失败（分支 {branch}）")
    return head_sha


def _gitcode_v5_get(path: str, token: str) -> dict:
    import requests
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    log.debug(f"gitcode v5 GET {path} (timeout={_GITCODE_API_TIMEOUT_SEC}s)")
    resp = requests.get(f"https://gitcode.com/api/v5{path}",
                        headers=headers, timeout=_GITCODE_API_TIMEOUT_SEC)
    if resp.status_code >= 400:
        log.warning(f"gitcode v5 GET {path} 失败: HTTP {resp.status_code}")
        raise RuntimeError(f"GitCode API GET {path} 失败（{resp.status_code}）")
    return resp.json() if resp.text.strip() else {}


def _download_gitcode_archive(owner: str, repo: str, branch: str, token: str) -> bytes:
    import requests
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = (f"https://raw.gitcode.com/{urllib.parse.quote(owner, safe='')}"
           f"/{urllib.parse.quote(repo, safe='')}"
           f"/archive/refs/heads/{urllib.parse.quote(branch, safe='')}.zip")
    log.info(f"gitcode archive download: {url} (timeout={_ARCHIVE_TIMEOUT_SEC}s)")
    resp = requests.get(url, headers=headers, timeout=_ARCHIVE_TIMEOUT_SEC, allow_redirects=True)
    if resp.status_code >= 400:
        log.warning(f"gitcode archive download failed: HTTP {resp.status_code} {url}")
        raise RuntimeError(f"下载来源仓归档失败（{resp.status_code}）: {url}")
    if len(resp.content or b"") < _MIN_ARCHIVE_BYTES:
        log.warning(f"gitcode archive suspiciously small: {len(resp.content or b'')} bytes {url}")
        raise RuntimeError("来源仓归档为空或过小")
    return resp.content


def _github_head(owner: str, repo: str, token: str, branch: str = "") -> tuple:
    import requests
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = (f"https://api.github.com/repos/{urllib.parse.quote(owner, safe='')}"
            f"/{urllib.parse.quote(repo, safe='')}")
    if branch:
        _branch = branch
    else:
        log.debug(f"github repo meta GET {base} (timeout={_GITHUB_API_TIMEOUT_SEC}s)")
        resp = requests.get(base, headers=headers, timeout=_GITHUB_API_TIMEOUT_SEC)
        if resp.status_code >= 400:
            log.warning(f"github repo meta 读取失败: HTTP {resp.status_code} {base}")
            raise RuntimeError(f"GitHub API 读取仓库信息失败（{resp.status_code}）")
        _branch = str(resp.json().get("default_branch") or "").strip() or "main"
    log.debug(f"github head sha GET {base}/commits/{_branch} (timeout={_GITHUB_API_TIMEOUT_SEC}s)")
    resp = requests.get(f"{base}/commits/{urllib.parse.quote(_branch, safe='')}",
                        headers=headers, timeout=_GITHUB_API_TIMEOUT_SEC)
    if resp.status_code >= 400:
        log.warning(f"github head sha 读取失败: HTTP {resp.status_code} branch={_branch}")
        raise RuntimeError(f"GitHub API 读取 HEAD sha 失败（{resp.status_code}）")
    head_sha = str((resp.json().get("sha")) or "").strip()
    if not head_sha:
        raise RuntimeError(f"读取来源仓 HEAD sha 失败（分支 {_branch}）")
    return _branch, head_sha


def _download_github_archive(owner: str, repo: str, ref: str, token: str) -> bytes:
    import requests
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = (f"https://api.github.com/repos/{urllib.parse.quote(owner, safe='')}"
           f"/{urllib.parse.quote(repo, safe='')}"
           f"/zipball/{urllib.parse.quote(ref, safe='')}")
    log.info(f"github archive download: {url} (timeout={_ARCHIVE_TIMEOUT_SEC}s)")
    resp = requests.get(url, headers=headers, timeout=_ARCHIVE_TIMEOUT_SEC, allow_redirects=True)
    if resp.status_code >= 400:
        log.warning(f"github archive download failed: HTTP {resp.status_code} {url}")
        raise RuntimeError(f"下载来源仓归档失败（{resp.status_code}）: {url}")
    if len(resp.content or b"") < _MIN_ARCHIVE_BYTES:
        log.warning(f"github archive suspiciously small: {len(resp.content or b'')} bytes")
        raise RuntimeError("来源仓归档为空或过小")
    return resp.content


def _archive_tree(archive: bytes) -> dict:
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(archive), "r") as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise RuntimeError("来源仓归档中无文件")
        prefix = ""
        firsts = {n.split("/", 1)[0] for n in names if "/" in n}
        if len(firsts) == 1 and all("/" in n for n in names):
            prefix = firsts.pop() + "/"
        for name in names:
            rel = name[len(prefix):] if prefix and name.startswith(prefix) else name
            if not rel or _is_path_junk(rel):
                continue
            files[rel] = zf.read(name)
    return files


def evaluate_source_consistency(plugin_dir: str, manifest: dict,
                                 source_repo: str, source_ref: str,
                                 branch: str = "",
                                 use_platform_credentials: bool = False,
                                 manifest_derived: bool = False) -> dict:
    base = {"source_repo": (source_repo or "").strip(),
            "source_ref": (source_ref or "").strip(),
            "source_branch": (branch or "").strip(),
            "head_sha": "", "default_branch": "",
            "reasons": [], "manifest_diff": [],
            "manifest_compared": "plugin.json" if manifest_derived else "manifest.json",
            "canonical_hash": {}, "hash_files": {}, "files_compared": [],
            "warnings": []}
    snapshot = fetch_source_repo_snapshot(base["source_repo"],
                                         branch=base["source_branch"],
                                         use_platform_credentials=use_platform_credentials)
    if not snapshot.get("ok"):
        if snapshot.get("unsupported"):
            base["warnings"].append(
                f"{snapshot.get('error', '该平台暂不支持来源校验')} —— 来源一致性未验证"
                f"（unverified 降级，显式告警，不静默按通过处理）")
            base["unsupported"] = True
        else:
            base["warnings"].append(
                f"无法读取来源仓 {base['source_repo']} HEAD（平台凭据不可用或仓库不可达）："
                f"{snapshot.get('error', '')} —— 来源一致性未验证（unverified 降级，显式告警，"
                f"不静默按通过处理）")
        return {**base, "status": "unverified"}
    base["head_sha"] = str(snapshot.get("head_sha") or "").strip()
    base["default_branch"] = str(snapshot.get("default_branch") or "")

    if base["source_ref"].lower() != base["head_sha"].lower():
        base["reasons"].append({
            "code": "SOURCE_REF_NOT_HEAD",
            "message": (f"声明的 source_ref 不是来源仓 HEAD："
                        f"期望 {base['head_sha']}（{base['default_branch']} tip），"
                        f"实际 {base['source_ref']}"),
            "expected": base["head_sha"], "actual": base["source_ref"]})

    if not _SHA40_RE.match(base["source_ref"]):
        base["reasons"].append({
            "code": "SOURCE_REF_NOT_HEAD",
            "message": f"source_ref 必须为 40 位完整 commit sha: {base['source_ref']!r}",
            "expected": base["head_sha"], "actual": base["source_ref"]})

    head_files = snapshot.get("files") or {}

    m_source = (manifest or {}).get("source") if isinstance(manifest, dict) else None
    m_source_ref = str((m_source or {}).get("ref") or "").strip() if isinstance(m_source, dict) else ""
    if m_source_ref and m_source_ref.lower() != base["source_ref"].lower():
        base["reasons"].append({
            "code": "MANIFEST_SOURCE_REF_CONFLICT",
            "message": (f"manifest.source.ref 与声明的 source_ref 不一致："
                        f"manifest 声明 {m_source_ref}，上传声明 {base['source_ref']}"),
            "expected": base["source_ref"], "actual": m_source_ref})

    head_manifest_text = head_files.get("plugin.json")
    if head_manifest_text is None:
        base["reasons"].append({
            "code": "HEAD_PLUGIN_JSON_MISSING",
            "message": (f"来源仓 HEAD（{base['default_branch']} @ {base['head_sha'][:12]}）"
                        f"缺少必备文件 plugin.json，无法核验来源 manifest")})
        return {**base, "status": "mismatch"}

    try:
        head_manifest = json.loads(
            head_manifest_text.decode("utf-8-sig") if isinstance(head_manifest_text, bytes)
            else head_manifest_text)
        if not isinstance(head_manifest, dict):
            raise ValueError("plugin.json 必须是 JSON 对象")
    except Exception as e:
        base["reasons"].append({
            "code": "HEAD_PLUGIN_JSON_INVALID",
            "message": f"来源仓 HEAD plugin.json 不是合法 JSON: {e}"})
        return {**base, "status": "mismatch"}

    if manifest_derived:
        try:
            package_a1 = _load_package_plugin_json(plugin_dir)
        except Exception as e:
            base["reasons"].append({
                "code": "PLUGIN_JSON_INVALID",
                "message": f"包内 plugin.json（派生源清单）不是合法 JSON: {e}"})
            return {**base, "status": "mismatch"}
        base["manifest_diff"] = diff_manifests(
            package_a1, head_manifest, A1_DIFF_FIELDS)
        compared_label = "包内原始 plugin.json（A1）"
    else:
        base["manifest_diff"] = diff_manifests(manifest, head_manifest)
        compared_label = "包内 manifest.json"
    if base["manifest_diff"]:
        fields = ", ".join(d["field"] for d in base["manifest_diff"])
        base["reasons"].append({
            "code": "MANIFEST_FIELD_MISMATCH",
            "message": (f"{compared_label} 与来源仓 HEAD plugin.json "
                        f"逐字段比对不一致：{fields}"),
            "diff": base["manifest_diff"]})

    pkg_files = collect_tree_files(plugin_dir)
    pkg_map, head_map, soft_warnings, hash_detail = _gate_hash_maps(pkg_files, head_files)
    base["warnings"].extend(soft_warnings)
    base["files_compared"] = sorted(set(pkg_map) | set(head_map))
    pkg_hash = canonical_tree_hash(pkg_map)
    head_hash = canonical_tree_hash(head_map)
    base["canonical_hash"] = {"package": pkg_hash, "head": head_hash}
    base["hash_files"] = hash_detail
    if (not manifest_derived and "plugin.json" in pkg_files
            and pkg_files["plugin.json"] != head_files.get("plugin.json")):
        base["reasons"].append({
            "code": "PLUGIN_JSON_CONTENT_MISMATCH",
            "message": "包内 plugin.json 与来源仓 HEAD plugin.json 内容不一致（逐字节比对）"})
    if pkg_hash != head_hash:
        base["reasons"].append({
            "code": "CANONICAL_HASH_MISMATCH",
            "message": (f"canonical_content_hash 不一致：包 {pkg_hash[:12]}… ≠ "
                        f"HEAD {head_hash[:12]}…（参与比对文件 {len(base['files_compared'])} 个）"),
            "hash": base["canonical_hash"], "hash_files": hash_detail,
            "files_compared": base["files_compared"]})

    if base["reasons"]:
        return {**base, "status": "mismatch"}
    return {**base, "status": "pass"}


def _gate_hash_maps(package_files: dict, head_files: dict) -> tuple:
    pkg_map = {k: v for k, v in package_files.items() if k not in ROOT_MANIFEST_NAMES}
    head_map = {k: v for k, v in head_files.items() if k not in ROOT_MANIFEST_NAMES}
    warnings = []
    for doc in SOFT_DOC_FILES:
        in_pkg, in_head = doc in pkg_map, doc in head_map
        if in_pkg != in_head:
            where = "来源仓 HEAD" if in_head else "包内"
            warnings.append(
                f"缺失 HEAD 必备文件告警：{doc} 仅存在于{where}（软文档缺失告警不拦截，"
                f"Spec：CHANGELOG/README 缺失不阻塞存量包，请补齐后再发布）")
            pkg_map.pop(doc, None)
            head_map.pop(doc, None)
    hash_detail = {
        "missing_in_package": sorted(set(head_map) - set(pkg_map)),
        "extra_in_package": sorted(set(pkg_map) - set(head_map)),
        "content_mismatch": sorted(
            k for k in set(pkg_map) & set(head_map) if pkg_map[k] != head_map[k]),
    }
    return pkg_map, head_map, warnings, hash_detail
