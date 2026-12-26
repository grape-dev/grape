import json, os, re, shutil, subprocess, hashlib, time
from src.kernel.config import log, WORKSPACE_DIR
from src.kernel.localfs import write_text as _atomic_write
from src.kernel.repo_key import split_owner_repo, BASELINE_NAME_MAP, BASELINE_DESC_MAP, BASELINE_NAME_FALLBACK, BASELINE_DESC_FALLBACK, knowledge_obs_prefix
from src.kernel.markdown_truncate import truncate_markdown

_ANALYSIS_SUBDIR = "codegraph-repo"
_GRAPH_FILE = "project-graph.md"
_CAP_FILE = "project-capabilities.md"
_META_FILE = ".metadata.json"

# Issue #7590: project_info API 超时与截断阈值 — env 驱动，未设=None=禁用+INFO 日志（同 1221-2 B2 终极配方）
# 登记 docs/issue-7590/pending-values.md — 生产部署必须设置以下 env 变量
_PROJECT_INFO_API_TIMEOUT = int(os.environ.get("GRAPE_PROJECT_INFO_API_TIMEOUT") or 0) or None
_B64_DETECT_MIN_LEN = int(os.environ.get("GRAPE_PROJECT_INFO_B64_MIN_LEN") or 0) or None
_TITLE_MAX_LEN = int(os.environ.get("GRAPE_PROJECT_INFO_TITLE_MAX") or 0) or None
_FEATURE_MAX_LEN = int(os.environ.get("GRAPE_PROJECT_INFO_FEATURE_MAX") or 0) or None
_DIR_DESC_MAX_LEN = int(os.environ.get("GRAPE_PROJECT_INFO_DIR_DESC_MAX") or 0) or None
if _PROJECT_INFO_API_TIMEOUT is None:
    log.info("builder: _PROJECT_INFO_API_TIMEOUT disabled (env GRAPE_PROJECT_INFO_API_TIMEOUT not set); "
             "see docs/issue-7590/pending-values.md")
if _B64_DETECT_MIN_LEN is None:
    log.info("builder: _B64_DETECT_MIN_LEN disabled (env GRAPE_PROJECT_INFO_B64_MIN_LEN not set); "
             "see docs/issue-7590/pending-values.md")
if _TITLE_MAX_LEN is None:
    log.info("builder: _TITLE_MAX_LEN disabled (env GRAPE_PROJECT_INFO_TITLE_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _FEATURE_MAX_LEN is None:
    log.info("builder: _FEATURE_MAX_LEN disabled (env GRAPE_PROJECT_INFO_FEATURE_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _DIR_DESC_MAX_LEN is None:
    log.info("builder: _DIR_DESC_MAX_LEN disabled (env GRAPE_PROJECT_INFO_DIR_DESC_MAX not set); "
             "see docs/issue-7590/pending-values.md")
# Issue #7590: README 截断上限 — env 驱动，未设=None=禁用（不截断）+INFO 日志（同 1221-2 B2 终极配方）
# 登记 docs/issue-7590/pending-values.md — 生产部署必须设置以下 env 变量
_FALLBACK_LINES_MAX = int(os.environ.get("GRAPE_PROJECT_INFO_FALLBACK_LINES_MAX") or 0) or None
_FALLBACK_DESC_MAX = int(os.environ.get("GRAPE_PROJECT_INFO_FALLBACK_DESC_MAX") or 0) or None
_DIR_NOTES_MAX = int(os.environ.get("GRAPE_PROJECT_INFO_DIR_NOTES_MAX") or 0) or None
_TECH_MAX = int(os.environ.get("GRAPE_PROJECT_INFO_TECH_MAX") or 0) or None
_FEATURES_MAX = int(os.environ.get("GRAPE_PROJECT_INFO_FEATURES_MAX") or 0) or None
_API_MAX = int(os.environ.get("GRAPE_PROJECT_INFO_API_MAX") or 0) or None
_FEATURE_MIN_LINES = int(os.environ.get("GRAPE_PROJECT_INFO_FEATURE_MIN_LINES") or 0) or None
_PROJECT_INFO_LOCAL_README_TIMEOUT = int(os.environ.get("GRAPE_PROJECT_INFO_LOCAL_README_TIMEOUT") or 0) or None
if _FALLBACK_LINES_MAX is None:
    log.info("builder: _FALLBACK_LINES_MAX disabled (env GRAPE_PROJECT_INFO_FALLBACK_LINES_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _FALLBACK_DESC_MAX is None:
    log.info("builder: _FALLBACK_DESC_MAX disabled (env GRAPE_PROJECT_INFO_FALLBACK_DESC_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _DIR_NOTES_MAX is None:
    log.info("builder: _DIR_NOTES_MAX disabled (env GRAPE_PROJECT_INFO_DIR_NOTES_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _TECH_MAX is None:
    log.info("builder: _TECH_MAX disabled (env GRAPE_PROJECT_INFO_TECH_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _FEATURES_MAX is None:
    log.info("builder: _FEATURES_MAX disabled (env GRAPE_PROJECT_INFO_FEATURES_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _API_MAX is None:
    log.info("builder: _API_MAX disabled (env GRAPE_PROJECT_INFO_API_MAX not set); "
             "see docs/issue-7590/pending-values.md")
if _FEATURE_MIN_LINES is None:
    log.info("builder: _FEATURE_MIN_LINES disabled (env GRAPE_PROJECT_INFO_FEATURE_MIN_LINES not set); "
             "see docs/issue-7590/pending-values.md")
if _PROJECT_INFO_LOCAL_README_TIMEOUT is None:
    log.info("builder: _PROJECT_INFO_LOCAL_README_TIMEOUT disabled (env GRAPE_PROJECT_INFO_LOCAL_README_TIMEOUT not set); "
             "see docs/issue-7590/pending-values.md")

DEGRADED_REASON_NO_SOURCE = "no_source"
DEGRADED_REASON_WORKTREE_PREPARE_FAILED = "worktree_prepare_failed"
DEGRADED_REASON_CODEGRAPH_UNAVAILABLE = "codegraph_unavailable"
DEGRADED_REASON_ANALYSIS_ERROR = "analysis_error"
DEGRADED_REASON_UNKNOWN = "unknown"
DEGRADED_REASON_BRANCHES_ANALYZED_EMPTY = "branches_analyzed_empty"
_DEGRADED_REASON_CODES = (
    DEGRADED_REASON_NO_SOURCE,
    DEGRADED_REASON_WORKTREE_PREPARE_FAILED,
    DEGRADED_REASON_CODEGRAPH_UNAVAILABLE,
    DEGRADED_REASON_ANALYSIS_ERROR,
    DEGRADED_REASON_UNKNOWN,
    DEGRADED_REASON_BRANCHES_ANALYZED_EMPTY,
)

ENGINE_ERROR_MISSING = "engine_missing"
ENGINE_ERROR_INDEX_MISSING = "engine_index_missing"
ENGINE_ERROR_PROBE_FAILED = "engine_probe_failed"
ENGINE_ERROR_HINTS = {
    ENGINE_ERROR_MISSING: (
        "codegraph 未安装：请安装 codegraph（见 scripts/install-codegraph.sh 或 "
        "npm 包 @colbymchenry/codegraph），安装后下次刷新会重建完整基线。"
    ),
    ENGINE_ERROR_INDEX_MISSING: (
        "codegraph 已安装但仓库未建立索引：请在仓库执行 `codegraph init` 后刷新基线。"
    ),
    ENGINE_ERROR_PROBE_FAILED: (
        "codegraph 引擎探测失败：请检查运行环境中的 codegraph 可执行文件与 --version 输出。"
    ),
}


def _degraded_reason_entry(code: str, stage: str, message: str) -> dict:
    code = (code or "").strip()
    if code in _DEGRADED_REASON_CODES:
        return {"code": code, "stage": stage or "", "message": message or code}
    detail = message or "unknown degradation"
    if code:
        detail = f"{detail}（原始 code: {code}）"
    return {"code": DEGRADED_REASON_UNKNOWN, "stage": stage or "", "message": detail}


def _set_degraded_reasons(meta: dict, reasons: list):
    if reasons:
        codes = []
        for r in reasons:
            if isinstance(r, str):
                codes.append(r)
            else:
                codes.append(str(r.get("code") or r.get("message") or "unknown"))
        meta["degraded_reasons"] = codes
        meta["degraded_reason_text"] = "；".join(codes)
    else:
        meta["degraded_reasons"] = []
        meta["degraded_reason_text"] = ""

_SECTION_CAP = int(os.environ.get("PROJECT_INFO_SECTION_CAP", "3000"))
_KEY_FILES_CAP = int(os.environ.get("PROJECT_INFO_KEY_FILES_CAP", "8000"))
_KEY_FILES_MAX_DEPTH = int(os.environ.get("PROJECT_INFO_FILES_MAX_DEPTH", "5"))
_DOCS_CAP_DEFAULT = 4000
_DOCS_MAX_SKILL_FILES_DEFAULT = 20
_DOCS_HEADING_BODY_LINES = 6
_TRUNC_MARKER = "\n...(已截断，完整内容用 `grape knowledge detail` 获取)"
_GRAPH_VERSION = 2
_CODEGRAPH_INDEX_MISSING_MARKERS = (
    "no files indexed", "run codegraph index",
    "codegraph isn't available", "no .codegraph/ index exists", "codegraph not initialized",
)
_CODEGRAPH_UNINDEXED_MARKERS = (
    "no files indexed",
    "run codegraph index",
    "no relevant code found",
    "isn't available",
    "is not available",
    "no .codegraph index",
    "no .codegraph/ index",
    "no .codegraph/index",
    ".codegraph index not found",
    "not initialized",
    "codegraph index missing",
)
# 纯 env：未设=None（禁用上限，读全文）；五源注释：1.来源=README 截断阈值
# 2.约束=避免大文件全读入内存 3.影响=project_info 返回的 README 长度
# 4.回退=None 不限制 5.已定案：代码默认 None（禁用）+ env 覆盖
import os as _os_for_readme_limit
_readme_max_raw = _os_for_readme_limit.environ.get("GRAPE_README_MAX_BYTES")
_README_MAX_BYTES = int(_readme_max_raw) if _readme_max_raw else None  # None=禁用上限

_DOC_FILE_EXTS = frozenset({".md", ".markdown", ".mdx"})
_ASSET_FILE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp", ".tif",
    ".tiff", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".webm", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".ogg", ".flac",
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".jar", ".whl",
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx",
    ".class", ".pyc", ".pyo", ".o", ".obj", ".so", ".dll", ".dylib", ".a",
    ".lib", ".exe", ".bin", ".dat", ".csv", ".tsv", ".txt", ".log",
})
_NON_CODE_BASENAMES = frozenset({
    ".git", ".hg", ".svn",
    ".gitignore", ".gitattributes", ".gitmodules", ".gitkeep", ".editorconfig",
    ".mailmap", ".dockerignore", ".npmignore", ".prettierignore", ".eslintignore",
    "codeowners", "license", "licence", "notice", "authors", "contributors",
})
_MD_SCAN_SKIP_DIRS = frozenset({
    ".git", ".codegraph", ".codegraph-repo", "node_modules", "__pycache__",
    ".venv", "venv", "env", "dist", "build", "target", ".next", ".cache",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "vendor",
})
_DOCS_MAX_FILES_DEFAULT = 200
_DOCS_MAX_FILE_BYTES_DEFAULT = 262144
_DOCS_MAX_HEADINGS_DEFAULT = 80

_CODEGRAPH_FIX_GUIDANCE = (
    "FIX: `scripts/install-codegraph.sh` (offline, in package) or `npm install -g "
    "@colbymchenry/codegraph` (version baseline: deploy/Dockerfile `CODEGRAPH_VERSION`); next refresh "
    "auto-rebuilds."
)
_WORKTREE_FAILED_NOTE = (
    "analysis worktree prepare failed. "
    "FIX: check the worker host -- the analysis mirror/worktree (workspace codebase + "
    "project-info/codegraph-repo) could not be prepared (clone/fetch/worktree add failed); "
    "verify git availability and credentials, then retry; the next refresh rebuilds "
    "automatically (degraded meta triggers should_refresh)."
)
_LOCK_LOST_NOTE = (
    "build aborted: distributed lock lost. "
    "FIX: no environment change needed -- the build lock expired mid-build; the next refresh "
    "rebuilds automatically (degraded meta triggers should_refresh)."
)
_INDEX_MISSING_FIX_GUIDANCE = (
    "FIX: run `codegraph init` in the analysis worktree (project-info/codegraph-repo), "
    "then `codegraph sync`; next refresh rebuilds automatically."
)
_BANNER_REASON = {
    "unavailable_candidates": "codegraph 不可用，本文件由降级路径生成",
    "unavailable_no_source": "codegraph 不可用，且 git tree 与 API 均未取到路径",
    "index_missing": "codegraph 已安装但本仓库未建索引，本文件各节为引擎占位文案",
}
_BANNER_SCOPE_GRAPH = {
    "unavailable_candidates": (
        "> 可信范围：Architecture/Modules/Key Files 为 inferred 目录级候选（仅结构线索，不可推断职责/调用链）；\n"
        "> Branch Structure 为本次构建的 API 分支列表（API 无返回时 N/A），其余各节 N/A；"
        "结论须用 `grape git-repo contents` 或 worktree 核对。\n"
    ),
    "unavailable_no_source": (
        "> 可信范围：无目录级候选——Architecture Overview 仅为占位文案，Modules/Key Files 为空；\n"
        "> Branch Structure 为本次构建的 API 分支列表（API 无返回时 N/A），其余各节 N/A；"
        "结论须用 `grape git-repo contents` 核对。\n"
    ),
    "index_missing": (
        "> 可信范围：无目录级候选，不可作为分析依据；\n"
        "> Branch Structure 为本次构建的 API 分支列表；禁止把 N/A 当「仓库无该能力」，结论须用 `grape git-repo contents` 核对。\n"
    ),
    "unknown": "> 可信范围：无目录级候选，各节不可作为分析依据；结论须用 `grape git-repo contents` 核对。\n",
}
_BANNER_SCOPE_CAPS = (
    "> 可信范围：各节为 N/A 或占位文案，无目录级候选，不可作为分析依据；\n"
    "> 禁止把 N/A 当「仓库无该能力」下结论；技术栈/能力/API 结论须用 `grape git-repo contents` 核对。\n"
)
_GRAPH_TEMPLATE = """# Project Graph: {owner}/{repo}

> Last updated: {updated} | Branches: {branches_list} | Commit: {sha}

## Architecture Overview
{architecture}

## Module Dependency Graph
{modules}

## Core Call Chains
{chains}

## Key Function Return Structures
{key_functions}

## Background Work & Scheduling
{background_jobs}

## Error Handling & Observability
{error_handling}

## Auth & Security
{auth_security}

## Deployment & CI-CD
{deployment}

## Branch Structure
{branches_desc}

## Key Files
{key_files}
"""

_CAP_TEMPLATE = """# Project Capabilities: {owner}/{repo}

> Last updated: {updated}

## Tech Stack
{tech_stack}

## Supported Features
{features}

## API Endpoints
{api}

## External Integrations
{integrations}

## Skills & Agents
{skills_agents}

## Data Model
{data_model}

## Configuration
{config}

## 功能与业务规则摘要
{docs_digest}
"""


def _pi_dir(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "project-info")


def _analysis_dir(repo_key: str) -> str:
    return os.path.join(_pi_dir(repo_key), _ANALYSIS_SUBDIR)


def _repo_base_dir(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "codebase")


def _codegraph_available() -> bool:
    return shutil.which("codegraph") is not None


_codegraph_warned = False


def _warn_codegraph_missing(repo_key: str):
    global _codegraph_warned
    if _codegraph_warned:
        log.warning(f"project-info: codegraph unavailable for {repo_key}, degraded (candidates from git tree/API)")
        return
    _codegraph_warned = True
    log.warning(
        f"project-info: codegraph NOT INSTALLED (repo={repo_key}) -- degraded generation. "
        "Impact: project-graph/capabilities fall back to module-level candidates inferred from "
        "git tree + API paths (marked as inferred, not full analysis); downstream Spec "
        "Affected Modules will rely on these candidates. "
        "Recovery: install codegraph (see scripts/install-codegraph.sh, "
        "npm package @colbymchenry/codegraph), then the next refresh rebuilds full baseline "
        "(degraded meta triggers should_refresh automatically)."
    )


_DEGRADED_TREE_MAX_ENTRIES_DEFAULT = 200
_DEGRADED_TREE_KEY_DIRS = ("src", "app", "lib", "packages", "server", "worker", "scripts", "tests")


def _degraded_tree_max_entries() -> int:
    try:
        return int(os.environ.get("PROJECT_INFO_DEGRADED_TREE_ENTRIES",
                                  _DEGRADED_TREE_MAX_ENTRIES_DEFAULT))
    except (TypeError, ValueError):
        log.warning(
            f"project-info: invalid PROJECT_INFO_DEGRADED_TREE_ENTRIES "
            f"{os.environ.get('PROJECT_INFO_DEGRADED_TREE_ENTRIES')!r}, "
            f"falling back to default {_DEGRADED_TREE_MAX_ENTRIES_DEFAULT}")
        return _DEGRADED_TREE_MAX_ENTRIES_DEFAULT


def _git_tree_paths(repo_key: str) -> list[str]:
    base = _repo_base_dir(repo_key)
    if not os.path.isdir(base):
        return []
    ref = ""
    for _ref in ("origin/HEAD", "origin/main", "origin/master"):
        c, out, _e = _run(["git", "-c", "core.quotePath=false", "--git-dir", base, "ls-tree", "--name-only", _ref], timeout=60)
        if c == 0 and (out or "").strip():
            ref = _ref
            top = [l.strip().rstrip("/") for l in out.splitlines() if l.strip()]
            break
    else:
        return []
    entries = list(top)
    max_entries = _degraded_tree_max_entries()
    for d in top:
        if d in _DEGRADED_TREE_KEY_DIRS and len(entries) < max_entries:
            c, out, _e = _run(["git", "-c", "core.quotePath=false", "--git-dir", base, "ls-tree", "--name-only", ref, d], timeout=60)
            if c == 0:
                for l in (out or "").splitlines():
                    p = l.strip()
                    if p and len(entries) < max_entries:
                        entries.append(p)
    return entries


def _git_tree_paths_full(repo_key: str) -> list[str]:
    base = _repo_base_dir(repo_key)
    if not os.path.isdir(base):
        return []
    for ref in ("origin/HEAD", "origin/main", "origin/master"):
        code, out, _e = _run(
            ["git", "-c", "core.quotePath=false", "--git-dir", base, "ls-tree", "-r", "--name-only", ref], timeout=120)
        if code == 0 and (out or "").strip():
            return [l.strip() for l in out.splitlines() if l.strip()]
    return []


def _classify_file(path: str) -> str:
    name = os.path.basename(str(path))
    ext = os.path.splitext(name)[1].lower()
    if ext in _DOC_FILE_EXTS:
        return "doc"
    if ext in _ASSET_FILE_EXTS:
        return "asset"
    if not ext and name.lower() in _NON_CODE_BASENAMES:
        return "asset"
    return "code"


def _api_tree_paths(repo_key: str, owner: str, rname: str, token: str = "") -> list[str]:
    paths = []
    try:
        from src.kernel.repo import Repo
        _repo = Repo(repo_key)
        tok = token or _repo.bot_token
        if not tok:
            return []
        import urllib.parse, urllib.request, json as _json
        _api = _repo.api_base
        _headers = {"Authorization": "Bearer " + tok, "User-Agent": "Mozilla/5.0"}
        max_entries = _degraded_tree_max_entries()
        for _p in ("", "src"):
            req = urllib.request.Request(
                f"{_api}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(rname, safe='')}/contents/{_p}",
                headers=_headers)
            data = _json.load(urllib.request.urlopen(req, timeout=_PROJECT_INFO_API_TIMEOUT))
            if isinstance(data, dict):
                data = data.get("tree") or data.get("entries") or []
            for it in data or []:
                if isinstance(it, dict) and it.get("path"):
                    paths.append(it["path"])
                elif isinstance(it, str) and it:
                    paths.append(it)
            if len(paths) >= max_entries:
                break
    except Exception as e:
        log.warning(f"project-info: api tree paths failed for {repo_key}: {e}")
        return []
    return paths[:_degraded_tree_max_entries()]


_DEPENDENCY_FILE_TECH = {
    "requirements.txt": "Python (requirements.txt)",
    "pyproject.toml": "Python (pyproject.toml)",
    "setup.py": "Python (setup.py)",
    "package.json": "Node.js (package.json)",
    "tsconfig.json": "TypeScript (tsconfig.json)",
    "go.mod": "Go (go.mod)",
    "Cargo.toml": "Rust (Cargo.toml)",
    "pom.xml": "Java/Maven (pom.xml)",
    "build.gradle": "Java/Gradle (build.gradle)",
    "Gemfile": "Ruby (Gemfile)",
    "composer.json": "PHP (composer.json)",
    "Dockerfile": "Docker (Dockerfile)",
    "docker-compose.yml": "Docker Compose (docker-compose.yml)",
    "compose.yaml": "Docker Compose (compose.yaml)",
    "compose.yml": "Docker Compose (compose.yml)",
}

_README_TECH_PATTERNS = (
    ("Python", r"\bpython\b"),
    ("TypeScript", r"\btypescript\b"),
    ("JavaScript", r"\bjavascript\b|\bnode(?:\.js)?\b"),
    ("Go", r"\bgolang\b|\bgo\s+module\b"),
    ("Rust", r"\brust\b|\bcargo\b"),
    ("Java", r"\bjava\b|\bspring\s*boot\b|\bmaven\b|\bgradle\b"),
    ("Kotlin", r"\bkotlin\b"),
    ("Ruby", r"\bruby\b|\brails\b"),
    ("PHP", r"\bphp\b|\blaravel\b"),
    ("C#/.NET", r"\.net\b|\bc#\b|\bdotnet\b"),
    ("React", r"\breact\b"),
    ("Vue", r"\bvue(?:\.js)?\b"),
    ("Angular", r"\bangular\b"),
    ("FastAPI", r"\bfastapi\b"),
    ("Flask", r"\bflask\b"),
    ("Django", r"\bdjango\b"),
    ("Express", r"\bexpress(?:\.js)?\b"),
    ("Docker", r"\bdocker\b|\bdockerfile\b"),
    ("Kubernetes", r"\bkubernetes\b|\bk8s\b"),
    ("PostgreSQL", r"\bpostgres(?:ql)?\b"),
    ("MySQL", r"\bmysql\b"),
    ("SQLite", r"\bsqlite\b"),
    ("Redis", r"\bredis\b"),
    ("MongoDB", r"\bmongo(?:db)?\b"),
    ("GraphQL", r"\bgraphql\b"),
    ("gRPC", r"\bgrpc\b"),
)

_GENERIC_README_HEADINGS = (
    "install", "安装", "license", "许可", "contribut", "贡献", "requirement", "依赖",
    "testing", "测试", "setup", "quick start", "快速开始", "getting started", "开始",
    "changelog", "更新日志", "contact", "联系", "acknowledg", "致谢", "sponsor", "赞助",
    "table of contents", "目录",
)
_README_DIR_SECTION_HINTS = ("目录", "项目结构", "结构", "structure", "layout", "directory", "architecture")
_README_FEATURE_SECTION_HINTS = ("feature", "功能", "highlight", "亮点", "capabilit")
_README_API_SECTION_HINTS = ("api", "接口", "endpoint")
_README_CANDIDATE_NAMES = (
    "README.md", "readme.md", "README.MD", "README.rst", "README.txt",
    "README", "README.markdown", "README.zh.md", "README.zh-CN.md",
)


def _is_readme_name(name: str) -> bool:
    base = os.path.basename(str(name or "")).strip()
    low = base.lower()
    return low == "readme" or low.startswith("readme.")


def _degraded_paths(repo_key: str, owner: str, rname: str, token: str = "") -> tuple[list[str], str]:
    paths = _git_tree_paths(repo_key)
    source = "git tree" if paths else ""
    if not paths:
        paths = _api_tree_paths(repo_key, owner, rname, token)
        source = "GitCode API" if paths else ""
    if not paths:
        paths = _local_worktree_paths(repo_key)
        source = "local worktree" if paths else ""
    return paths, source


def _local_worktree_paths(repo_key: str) -> list[str]:
    work = _analysis_dir(repo_key)
    if not os.path.isdir(work):
        return []
    max_entries = _degraded_tree_max_entries()
    paths = []
    for root, dirs, files in os.walk(work):
        dirs[:] = sorted(d for d in dirs if d not in _MD_SCAN_SKIP_DIRS)
        rel_root = os.path.relpath(root, work).replace(os.sep, "/")
        for d in dirs:
            if len(paths) >= max_entries:
                return paths
            paths.append(d if rel_root == "." else f"{rel_root}/{d}")
        for fn in sorted(files):
            if len(paths) >= max_entries:
                return paths
            paths.append(fn if rel_root == "." else f"{rel_root}/{fn}")
    return paths


def _local_readme_text(repo_key: str) -> str:
    work = _analysis_dir(repo_key)
    if os.path.isdir(work):
        try:
            names = sorted(os.listdir(work))
        except Exception:
            names = []
        for name in names:
            if _is_readme_name(name):
                p = os.path.join(work, name)
                if os.path.isfile(p):
                    try:
                        with open(p, "r", encoding="utf-8", errors="replace") as f:
                            raw = f.read(_README_MAX_BYTES)
                        if raw.strip():
                            return raw
                    except Exception as e:
                        log.warning(f"project-info: local worktree README read failed {repo_key}/{name}: {e}")
    base = _repo_base_dir(repo_key)
    if os.path.isdir(base):
        for ref in ("origin/HEAD", "origin/main", "origin/master", "HEAD"):
            code, out, _e = _run(["git", "--git-dir", base, "ls-tree", "--name-only", ref], timeout=_PROJECT_INFO_LOCAL_README_TIMEOUT)
            if code != 0:
                continue
            for line in (out or "").splitlines():
                name = line.strip()
                if "/" in name or not _is_readme_name(name):
                    continue
                c2, out2, _e2 = _run(["git", "--git-dir", base, "show", f"{ref}:{name}"], timeout=_PROJECT_INFO_LOCAL_README_TIMEOUT)
                if c2 == 0 and (out2 or "").strip():
                    return out2[:_README_MAX_BYTES]
    return ""


def _decode_api_content(payload) -> str:
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return ""
    content = payload.get("content")
    if content is None:
        return ""
    if isinstance(content, list):
        return "\n".join(str(x) for x in content)
    if not isinstance(content, str):
        return ""
    encoding = str(payload.get("encoding") or "").lower()
    looks_b64 = _B64_DETECT_MIN_LEN is not None and bool(re.fullmatch(r"[A-Za-z0-9+/=\s]+", content)) and len(content) > _B64_DETECT_MIN_LEN
    if encoding == "base64" or (encoding == "" and looks_b64):
        try:
            import base64
            return base64.b64decode(content).decode("utf-8", errors="replace")
        except Exception:
            return ""
    return content


def _api_readme(repo_key: str, owner: str, rname: str, token: str = "") -> str:
    try:
        import urllib.parse, urllib.request, json as _json
        from src.kernel.repo import Repo
        _repo = Repo(repo_key)
        tok = token or _repo.bot_token
        if not tok:
            return ""
        _api = _repo.api_base
        headers = {"Authorization": "Bearer " + tok, "User-Agent": "Mozilla/5.0"}
        base_url = (
            f"{_api}/repos/{urllib.parse.quote(owner, safe='')}/"
            f"{urllib.parse.quote(rname, safe='')}/contents"
        )
        candidates = []
        _t0 = time.time()
        try:
            req = urllib.request.Request(base_url + "/", headers=headers)
            log.info("project-info: api readme list %s", base_url + "/")
            data = _json.load(urllib.request.urlopen(req, timeout=_PROJECT_INFO_API_TIMEOUT))
            log.info("project-info: api readme list ok (%dms)", int((time.time() - _t0) * 1000))
            items = data if isinstance(data, list) else (
                (data.get("tree") or data.get("entries") or []) if isinstance(data, dict) else []
            )
            for it in items or []:
                p = it.get("path") if isinstance(it, dict) else (it if isinstance(it, str) else "")
                if p and "/" not in p.strip("/") and _is_readme_name(p):
                    candidates.append(p)
                    break
        except Exception as e:
            log.warning("project-info: api readme list failed: %s", e)
        if not candidates:
            candidates = list(_README_CANDIDATE_NAMES)
        for path in candidates:
            _t0 = time.time()
            try:
                req = urllib.request.Request(
                    f"{base_url}/{urllib.parse.quote(path, safe='/')}", headers=headers)
                log.info("project-info: api readme fetch %s", path)
                data = _json.load(urllib.request.urlopen(req, timeout=_PROJECT_INFO_API_TIMEOUT))
                log.info("project-info: api readme fetch ok %s (%dms)", path, int((time.time() - _t0) * 1000))
                text = _decode_api_content(data)
                if text and text.strip():
                    return text[:_README_MAX_BYTES]
            except Exception as e:
                log.warning("project-info: api readme fetch failed %s: %s", path, e)
                continue
        return ""
    except Exception as e:
        log.warning(f"project-info: api README failed for {repo_key}: {e}")
        return ""


def _fetch_readme(repo_key: str, token: str = "") -> tuple[str, str]:
    text = _local_readme_text(repo_key)
    if text:
        return text, "local git worktree"
    owner, rname = split_owner_repo(repo_key)
    text = _api_readme(repo_key, owner, rname, token)
    if text:
        return text, "GitCode API"
    return "", ""


def _parse_readme_text(text: str) -> dict:
    out = {"title": "", "tech": [], "features": [], "api": [], "dir_notes": []}
    if not text or not text.strip():
        return out
    lowered = text.lower()
    for label, pat in _README_TECH_PATTERNS:
        if re.search(pat, lowered):
            out["tech"].append(label)

    headings = []
    features = []
    api = []
    dir_notes = []
    fallback_lines = []
    section = ""
    in_fence = False
    fence = ""
    api_endpoint_re = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+`?(/[^\s`),;]+)")
    dir_line_re = re.compile(r"^\s*[-*+]\s+`?([A-Za-z0-9_.\-/]+/?)[`]?\s*[:：\-—]\s*(.+?)\s*$")
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence, fence = True, marker
            elif marker == fence:
                in_fence = False
            continue
        if in_fence:
            continue
        hm = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if hm:
            headings.append((len(hm.group(1)), hm.group(2).strip()))
            section = hm.group(2).strip().lower()
            continue
        if not stripped:
            continue
        if ((_FALLBACK_DESC_MAX is None or len(fallback_lines) < _FALLBACK_DESC_MAX) and not stripped.startswith(("#", "|", "```", "~~~"))
                and not stripped.startswith(("-", "*", "+"))
                and not re.match(r"^\d+\.\s", stripped)):
            fallback_lines.append(stripped)
        for am in api_endpoint_re.finditer(line):
            entry = f"- {am.group(1).upper()} {am.group(2)}"
            if entry not in api:
                api.append(entry)
        if any(h in section for h in _README_API_SECTION_HINTS):
            if stripped.startswith(("-", "*", "+")) or re.match(r"^\d+\.\s", stripped):
                entry = stripped.lstrip("-*+ ").strip()
                if entry and entry not in api and (_FEATURE_MAX_LEN is None or len(entry) < _FEATURE_MAX_LEN):
                    api.append(f"- {entry}")
        if any(h in section for h in _README_FEATURE_SECTION_HINTS):
            if stripped.startswith(("-", "*", "+")) or re.match(r"^\d+\.\s", stripped):
                feat = stripped.lstrip("-*+ ").strip()
                if feat and f"- {feat}" not in features and (_FEATURE_MAX_LEN is None or len(feat) < _FEATURE_MAX_LEN):
                    features.append(f"- {feat}")
        if _DIR_NOTES_MAX is None or len(dir_notes) < _DIR_NOTES_MAX:
            dm = dir_line_re.match(line)
            if dm:
                target, desc = dm.group(1).strip(), dm.group(2).strip()
                if target and desc and (_DIR_DESC_MAX_LEN is None or len(desc) < _DIR_DESC_MAX_LEN) and (
                        target.endswith("/") or "/" in target
                        or any(h in section for h in _README_DIR_SECTION_HINTS)):
                    note = f"- `{target}`：{desc}"
                    if note not in dir_notes:
                        dir_notes.append(note)

    title = ""
    for lvl, htxt in headings:
        if lvl == 1:
            title = htxt
            break
    if not title and headings:
        title = headings[0][1]
    if not title and fallback_lines:
        title = fallback_lines[0][:_TITLE_MAX_LEN]
    if not features:
        for lvl, htxt in headings:
            if lvl in (2, 3):
                norm = re.sub(r"[^\w\u4e00-\u9fff]+", " ", htxt.lower()).strip()
                if norm and not any(g in norm for g in _GENERIC_README_HEADINGS):
                    features.append(f"- {htxt}")
        if not features and fallback_lines:
            features = [f"- {ln[:_FEATURE_MAX_LEN]}" for ln in fallback_lines[:_FALLBACK_LINES_MAX]]
    out["title"] = title
    out["tech"] = out["tech"][:_TECH_MAX]
    out["features"] = features[:_FEATURES_MAX]
    out["api"] = api[:_API_MAX]
    out["dir_notes"] = dir_notes[:_DIR_NOTES_MAX]
    return out


def _tech_stack_from_paths(paths: list[str]) -> list[str]:
    found = []
    for p in paths or []:
        base = os.path.basename(str(p).rstrip("/")).lower()
        for fname, label in _DEPENDENCY_FILE_TECH.items():
            if base == fname.lower() and label not in found:
                found.append(label)
    return found


def _degraded_capabilities_md(repo_key: str, token: str = "", paths: list | None = None,
                              source: str = "", readme: tuple[str, str] | None = None) -> tuple[str, str, str]:
    owner, rname = split_owner_repo(repo_key)
    if paths is None:
        paths, source = _degraded_paths(repo_key, owner, rname, token)
    if readme is None:
        readme = _fetch_readme(repo_key, token)
    readme_text, readme_source = readme
    parsed = _parse_readme_text(readme_text)
    path_tech = _tech_stack_from_paths(paths)
    tech_labels = list(parsed["tech"])
    for label in path_tech:
        if label not in tech_labels:
            tech_labels.append(label)

    tech_lines = []
    if readme_source:
        tech_lines.append(f"（降级：技术栈线索来自 {readme_source} README 与目录依赖文件，inferred）")
    else:
        tech_lines.append("未获取到 README：无法从 README 提取技术栈线索（降级，inferred）。")
    if tech_labels:
        tech_lines += [f"- {t}" for t in tech_labels]
    elif readme_source:
        tech_lines.append("- README 未出现明确技术栈关键词，需结合依赖清单确认")
    if source:
        tech_lines.append(f"- 目录候选来源：{source}")
    tech = "\n".join(tech_lines)

    feature_lines = []
    if readme_source:
        feature_lines.append(f"（降级：功能说明来自 {readme_source} README，inferred）")
        if parsed.get("title"):
            feature_lines.append(f"- 项目标题：{parsed['title']}")
        feature_lines += parsed.get("features", [])
        if _FEATURE_MIN_LINES is not None and len(feature_lines) <= _FEATURE_MIN_LINES:
            feature_lines.append("- README 未列出明确功能章节")
    else:
        feature_lines.append("未获取到 README：无法从 README 提取功能说明（降级）。")
    features = "\n".join(feature_lines)

    api_lines = []
    if readme_source:
        api_lines.append(f"（降级：API 线索来自 {readme_source} README，inferred）")
        if parsed.get("api"):
            api_lines += parsed["api"]
        else:
            api_lines.append("- README 未声明 API 端点；可用 `grape git-repo contents` 查看路由文件")
    else:
        api_lines.append("未获取到 README：无法从 README 提取 API 端点信息（降级）。")
    api = "\n".join(api_lines)
    return tech, features, api


def _degraded_note(cand_source: str, readme_source: str) -> str:
    origins = [f"README 来自 {readme_source}" if readme_source else "未获取到 README"]
    origins.append(f"目录候选来自 {cand_source}" if cand_source else "目录候选未获取")
    return (
        "codegraph 不可用（codegraph unavailable），降级基线；来源："
        + "、".join(origins) + "；建议安装 codegraph 获取完整图谱"
    )


def _degraded_candidates_md(repo_key: str, token: str = "") -> tuple[str, str, str, str]:
    owner, rname = split_owner_repo(repo_key)
    paths, source = _degraded_paths(repo_key, owner, rname, token)
    if not paths:
        return "", "", "", ""
    max_entries = _degraded_tree_max_entries()
    top_dirs = sorted({p.split("/")[0] for p in paths if "/" in p})
    top_files = sorted(p for p in paths if "/" not in p)
    modules_md = "\n".join(
        f"- `{d}/` (module candidate, inferred from {source}; responsibility to be confirmed)"
        for d in top_dirs)
    arch_md = (
        "codegraph 不可用，降级生成——基于 {src} 的目录结构推断模块划分（inferred，非全量分析）：\n"
        + "\n".join(f"- 顶层目录（模块候选）：{d}/" for d in top_dirs)
    ).format(src=source)
    kf_lines = [f"- {p}" for p in top_files[:max_entries]]
    kf_lines += [f"- {p}" for p in paths if "/" in p][:max(0, max_entries - len(kf_lines))]
    key_files_md = f"（降级：来自 {source} 的路径候选，inferred）\n" + "\n".join(kf_lines)
    return arch_md, modules_md, key_files_md, source


def _read_meta(repo_key: str) -> dict:
    try:
        p = os.path.join(_pi_dir(repo_key), _META_FILE)
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _write_meta(repo_key: str, meta: dict):
    try:
        p = os.path.join(_pi_dir(repo_key), _META_FILE)
        _atomic_write(p, json.dumps(meta, ensure_ascii=False, indent=2))
        _write_to_obs(repo_key, _META_FILE, json.dumps(meta, ensure_ascii=False))
    except Exception as e:
        log.warning(f"project-info meta write failed {repo_key}: {e}")


def _write_local_meta(repo_key: str, meta: dict):
    try:
        p = os.path.join(_pi_dir(repo_key), _META_FILE)
        _atomic_write(p, json.dumps(meta, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _read_project_files(repo_key: str) -> dict:
    out = {}
    pi = _pi_dir(repo_key)
    for name in (_GRAPH_FILE, _CAP_FILE):
        p = os.path.join(pi, name)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    out[name] = f.read()
            except Exception as e:
                log.warning(f"project-info baseline read failed {repo_key}/{name}: {e}")
    return out


def _write_file(repo_key: str, name: str, content: str):
    try:
        p = os.path.join(_pi_dir(repo_key), name)
        _atomic_write(p, content)
        _write_to_obs(repo_key, name, content)
    except Exception as e:
        log.warning(f"project-info write failed {repo_key}/{name}: {e}")


def _write_to_obs(repo_key: str, name: str, content: str):
    import hashlib
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:64]
        file_path = os.path.relpath(os.path.join(_pi_dir(repo_key), name), WORKSPACE_DIR)
        display_name = BASELINE_NAME_MAP.get(name, BASELINE_NAME_FALLBACK)
        storage_key = ""
        if storage:
            storage_key = f"{knowledge_obs_prefix(repo_key)}/project-info/{name}"
            storage.save_bytes(storage_key, content.encode("utf-8"))
        if _write_baseline_db_via_lib(repo_key, display_name, name, file_path,
                                      storage_key, content_hash):
            return
        from src.domains.mgmt import public as _mgmt_public_kb
        _desc = BASELINE_DESC_MAP.get(name, BASELINE_DESC_FALLBACK)
        _ups = _mgmt_public_kb.upsert_baseline_knowledge_any(
            repo_key, display_name, _desc, file_path, storage_key, content_hash)
        kid = int(_ups.get("id") or 0)
        if kid:
            try:
                _mgmt_public_kb.ensure_baseline_knowledge_ref_any(kid)
            except Exception as e:
                log.debug(f"baseline knowledge ref ensure failed {repo_key}/{name}: {e}")
    except Exception as e:
        log.warning(f"project-info OBS write failed {repo_key}/{name}: {e}")


def _write_baseline_db_via_lib(repo_key: str, display_name: str, name: str, file_path: str,
                               storage_key: str, content_hash: str) -> bool:
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_kb
    _mg = _mgmt_lib_kb(foreign_only=True)
    if _mg is None:
        return False
    try:
        from src.kernel import cross_write as _xw
        _desc = BASELINE_DESC_MAP.get(name, BASELINE_DESC_FALLBACK)
        _out: dict = {}

        def _apply_upsert() -> None:
            _out.update(_mg.upsert_baseline_knowledge(
                repo_key, display_name, _desc, file_path, storage_key, content_hash))

        _res = _xw.submit(
            "mgmt", "knowledge_baseline_upsert",
            _xw.unique_key(f"knowledge-baseline:{repo_key}:{display_name}:{(content_hash or '')[:12]}"),
            {"repo_key": repo_key, "display_name": display_name, "description": _desc,
             "file_path": file_path, "obs_key": storage_key, "content_hash": content_hash},
            _apply_upsert)
        if _res.get("status") == "failed":
            log.warning(f"knowledge baseline upsert queued for retry ({repo_key}/{name}): "
                        f"{_res.get('error')}")
            return False
        kid = int(_out.get("id") or 0)
        if kid:
            _xw.submit("mgmt", "knowledge_ref_ensure", _xw.unique_key(f"knowledge-ref:{kid}"),
                       {"knowledge_id": kid},
                       lambda: _mg.ensure_scene_knowledge_ref(kid))
        return True
    except Exception as e:
        log.warning(f"knowledge baseline lib path failed, fallback to local SQL: {e}")
        return False


def _run(cmd: list, cwd: str = None, timeout: int | None = 300) -> tuple[int, str, str]:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or ""), (r.stderr or "")
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"
    except Exception as e:
        return -1, "", str(e)


def _ensure_analysis_worktree(repo_key: str, token: str = "", default_branch: str = "") -> str | None:
    base = _repo_base_dir(repo_key)
    try:
        from src.domains.runtime.engine.repogit import ensure_repo_base
        base = ensure_repo_base(repo_key, token or "") or base
    except Exception as e:
        log.warning(f"project-info ensure_repo_base failed {repo_key}: {e}")
    if not base or not os.path.isdir(base):
        return None
    work = _analysis_dir(repo_key)
    from src.domains.runtime.engine.repogit import _run_git
    _cand = []
    if default_branch:
        _cand.append(f"origin/{default_branch}")
    for _b in ("origin/HEAD", "origin/main", "origin/master"):
        if _b not in _cand:
            _cand.append(_b)
    try:
        _git_marker = os.path.join(work, ".git")
        if not (os.path.isfile(_git_marker) or os.path.isdir(_git_marker)):
            os.makedirs(work, exist_ok=True)
            if default_branch:
                _r = _run_git(["--git-dir", base, "fetch", "origin", default_branch],
                              token=token, timeout=300, repo_key=repo_key)
            add_code = 1
            for br in _cand:
                add_code, out, err = _run(["git", "--git-dir", base, "worktree", "add", "--force", work, br], timeout=900)
                if add_code == 0:
                    break
            if add_code != 0:
                log.warning(f"project-info analysis worktree add failed {repo_key}: {err[:200]}")
                return None

        def _rev(ref: str) -> str:
            c, out, err = _run(["git", "-C", work, "rev-parse", "--verify", "--quiet", ref], timeout=60)
            return (out or "").strip() if c == 0 else ""

        target = ""
        for br in _cand:
            if _rev(f"refs/remotes/{br}"):
                if br == "origin/HEAD":
                    c, out, _e = _run(["git", "-C", work, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], timeout=60)
                    _sym = (out or "").strip()
                    target = _sym[len("refs/remotes/"):] if _sym.startswith("refs/remotes/") else br
                else:
                    target = br
                break
        if target:
            name = target[len("origin/"):] if target.startswith("origin/") else target
            _r = _run_git(["-C", work, "fetch", "origin", name], token=token, timeout=300,
                          repo_key=repo_key)
            if _r and _r.returncode != 0:
                log.warning(f"project-info worktree fetch {name} failed {repo_key}: {(_r.stderr or '')[:200]}")
            prev = _rev("HEAD")
            cur = _rev(f"refs/remotes/{target}")
            if cur and cur != prev:
                code, out, err = _run(["git", "-C", work, "reset", "--hard", target], timeout=120)
                if code == 0:
                    log.info(f"project-info worktree updated for {repo_key} {prev[:12]}..{cur[:12]}")
        if not os.path.isdir(os.path.join(work, ".codegraph")):
            code, out, err = _run(["codegraph", "init"], cwd=work, timeout=600)
            if code != 0:
                log.warning(f"project-info codegraph init failed {repo_key}: {err[:200]}")
                if _is_docs_only(_scan_markdown(work, parse=False)):
                    return work
                return None
        else:
            code, out, err = _run(["codegraph", "sync"], cwd=work, timeout=120)
            if code != 0:
                log.warning(f"project-info codegraph sync failed {repo_key}: {err[:200]}")
        return work
    except Exception as e:
        log.warning(f"project-info analysis worktree failed {repo_key}: {e}")
        return None


def _cap(text: str, limit: int, missing_reason: str = "") -> str:
    text = (text or "").strip()
    if not text:
        if missing_reason:
            return f"本节未生成：{missing_reason}"
        return "N/A（无对应内容）"
    return truncate_markdown(text, limit, _TRUNC_MARKER)


def _docs_cap() -> int:
    try:
        return int(os.environ.get("PROJECT_INFO_DOCS_CAP", str(_DOCS_CAP_DEFAULT)))
    except (TypeError, ValueError):
        log.warning(
            f"project-info: invalid PROJECT_INFO_DOCS_CAP "
            f"{os.environ.get('PROJECT_INFO_DOCS_CAP')!r}, falling back to default {_DOCS_CAP_DEFAULT}")
        return _DOCS_CAP_DEFAULT


def _docs_max_skill_files() -> int:
    try:
        return int(os.environ.get("PROJECT_INFO_DOCS_MAX_SKILL_FILES",
                                  str(_DOCS_MAX_SKILL_FILES_DEFAULT)))
    except (TypeError, ValueError):
        log.warning(
            f"project-info: invalid PROJECT_INFO_DOCS_MAX_SKILL_FILES "
            f"{os.environ.get('PROJECT_INFO_DOCS_MAX_SKILL_FILES')!r}, "
            f"falling back to default {_DOCS_MAX_SKILL_FILES_DEFAULT}")
        return _DOCS_MAX_SKILL_FILES_DEFAULT


def _codegraph_explore(work: str, query: str, max_files: int = 10) -> str:
    code, out, err = _run(["codegraph", "explore", "--max-files", str(max_files), query], cwd=work, timeout=120)
    return out or err or ""


def _codegraph_files(work: str) -> str:
    code, out, err = _run(
        ["codegraph", "files", "--format", "tree", "--max-depth", str(_KEY_FILES_MAX_DEPTH)],
        cwd=work, timeout=120)
    return out or err or ""


def _codegraph_unindexed(texts: list) -> bool:
    if not texts:
        return False
    for text in texts:
        stripped = (text or "").strip()
        if not stripped:
            return True
        lowered = stripped.lower()
        if any(marker in lowered for marker in _CODEGRAPH_UNINDEXED_MARKERS):
            return True
    return False


def _codegraph_index_missing(work: str) -> bool:
    if not work or not os.path.isdir(work):
        return False
    git_marker = os.path.join(work, ".git")
    if not (os.path.isfile(git_marker) or os.path.isdir(git_marker)):
        return False
    return not os.path.isdir(os.path.join(work, ".codegraph"))


def _codegraph_degraded_reasons(work: str, texts: list) -> list:
    if _codegraph_index_missing(work):
        return ["no_codegraph_index"]
    lowered = [(t or "").strip().lower() for t in (texts or [])]
    if not lowered or not lowered[0]:
        return ["no_codegraph_index"]
    if any(marker in text for text in lowered for marker in _CODEGRAPH_INDEX_MISSING_MARKERS):
        return ["no_codegraph_index"]
    return ["missing_sections"]


def _codegraph_files_section(work: str, directory: str, max_depth: int = 3) -> str:
    if not os.path.isdir(work):
        return ""
    code, out, err = _run(
        ["codegraph", "files", "--format", "tree", "--filter", directory, "--max-depth", str(max_depth)],
        cwd=work, timeout=120)
    return (out or "").strip() if code == 0 and (out or "").strip() else ""


_VERSION_TOKEN_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)*)\b")


def _sanitize_engine_version(raw: str) -> str:
    first = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    m = _VERSION_TOKEN_RE.search(first)
    return m.group(1) if m else ""


def _probe_codegraph_version() -> tuple[str, str]:
    code, out, err = _run(["codegraph", "--version"], timeout=30)
    if code != 0:
        return "", (err or out or "").strip() or f"codegraph --version exited with code {code}"
    return _sanitize_engine_version(out), ""


def _engine_error_from_probe(version: str) -> str:
    if version:
        return ""
    if not _codegraph_available():
        return ENGINE_ERROR_MISSING
    return ENGINE_ERROR_PROBE_FAILED


_ENGINE_EXCEPTION_MARKERS = ("errno", "no such file or directory", "filenotfounderror", "traceback")


def _clean_engine_detail(detail: str, code: str) -> str:
    text = str(detail or "").strip()
    low = text.lower()
    if code == ENGINE_ERROR_MISSING or any(m in low for m in _ENGINE_EXCEPTION_MARKERS):
        return "codegraph executable not found on PATH (install: scripts/install-codegraph.sh)"
    if code == ENGINE_ERROR_PROBE_FAILED and not text:
        return "codegraph --version probe failed"
    return text


def _apply_engine_error(meta: dict, code: str) -> None:
    meta["engine_error_code"] = code or ""
    meta["engine_error_hint"] = ENGINE_ERROR_HINTS.get(code or "", "")


def _derive_engine_error_code(meta: dict, version: str) -> str:
    reason = meta.get("degraded_reason")
    if isinstance(reason, dict):
        code = str(reason.get("code") or "").strip()
        detail = str(reason.get("detail") or "")
    else:
        code = str(reason or "").strip()
        detail = ""
    if code not in ("codegraph_unavailable", "codegraph_index_missing"):
        derived = _derive_degraded_reason(meta) if meta.get("degraded") else {}
        code = str(derived.get("code") or code)
        detail = f"{detail} {derived.get('detail') or ''}".strip()
        if code not in ("codegraph_unavailable", "codegraph_index_missing"):
            return ""
    if version:
        return ENGINE_ERROR_INDEX_MISSING
    text = f"{detail} {meta.get('note') or ''}".lower()
    if any(m in text for m in ("timeout", "exited with code", "traceback", "probe failed")):
        return ENGINE_ERROR_PROBE_FAILED
    return ENGINE_ERROR_MISSING


def _project_info_files_unindexed(files) -> bool:
    if not isinstance(files, dict) or not files:
        return False
    texts = []
    for name in (_GRAPH_FILE, _CAP_FILE):
        if name in files:
            texts.append(_content_text(files.get(name)))
    if not texts:
        return False
    return _codegraph_unindexed(texts)


def normalize_project_info_meta(meta: dict, files: dict | None = None) -> dict:
    if not isinstance(meta, dict) or not meta:
        return meta
    meta = dict(meta)
    version = _sanitize_engine_version(str(meta.get("engine_version") or ""))
    meta["engine_version"] = version
    code = str(meta.get("engine_error_code") or "").strip()
    legacy_unindexed = (
        not bool(meta.get("degraded"))
        and not code
        and _project_info_files_unindexed(files)
    )
    if legacy_unindexed:
        existing_note = str(meta.get("note") or "").strip()
        if not existing_note or any(m in existing_note.lower() for m in _ENGINE_EXCEPTION_MARKERS):
            existing_note = "codegraph index missing (no files listed)"
        meta["degraded"] = True
        meta["note"] = existing_note
        meta["degraded_reason"] = {
            "code": "codegraph_index_missing",
            "detail": "codegraph listed no indexed files",
            "stage": "index",
        }
        meta["fallback"] = _degraded_fallback()
    if not code and bool(meta.get("degraded")):
        if legacy_unindexed:
            code = ENGINE_ERROR_INDEX_MISSING if version else ENGINE_ERROR_PROBE_FAILED
        else:
            code = _derive_engine_error_code(meta, version)
    meta["engine_error_code"] = code
    meta["engine_error_hint"] = ENGINE_ERROR_HINTS.get(code, "") if code else ""
    reason = meta.get("degraded_reason")
    if isinstance(reason, dict) and reason.get("detail"):
        cleaned = _clean_engine_detail(str(reason.get("detail") or ""), code)
        if cleaned != reason.get("detail"):
            reason = dict(reason)
            reason["detail"] = cleaned
            meta["degraded_reason"] = reason
    note = str(meta.get("note") or "").strip()
    if note and any(m in note.lower() for m in _ENGINE_EXCEPTION_MARKERS):
        meta["note"] = _clean_engine_detail(note, code)
    return meta


_DEGRADED_FALLBACK_COMMANDS = [
    {"source": "git-tree",
     "command": "grape git-repo tree --owner <owner> --repo <repo> --ref <branch> --depth single"},
    {"source": "readme",
     "command": "grape git-repo contents --owner <owner> --repo <repo> --path README.md --ref <branch>"},
]

_GRAPH_SECTION_TITLES = {
    "Architecture Overview": "architecture",
    "Module Dependency Graph": "modules",
    "Core Call Chains": "chains",
    "Key Function Return Structures": "key_functions",
    "Background Work & Scheduling": "background_jobs",
    "Error Handling & Observability": "error_handling",
    "Auth & Security": "auth_security",
    "Deployment & CI-CD": "deployment",
    "Key Files": "key_files",
}
_CAP_SECTION_TITLES = {
    "Tech Stack": "tech_stack",
    "Supported Features": "features",
    "API Endpoints": "api",
    "External Integrations": "integrations",
    "Skills & Agents": "skills_agents",
    "Data Model": "data_model",
    "Configuration": "config",
}
_GRAPH_SECTION_KEYS = tuple(_GRAPH_SECTION_TITLES.values())
_CAP_SECTION_KEYS = tuple(_CAP_SECTION_TITLES.values())

_SECTION_UNAVAILABLE_PREFIXES = (
    "n/a",
    "codegraph 不可用，降级生成",
    "无文件间 markdown 链接",
    "未发现 skill.md / skills/ 文档",
    "文档型仓库，无",
    "文档型仓库：无",
    "（降级：",
)
_SECTION_UNAVAILABLE_MARKERS = (
    "module candidate, inferred",
)


def _section_available(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    lowered = t.lower()
    if any(lowered.startswith(p) for p in _SECTION_UNAVAILABLE_PREFIXES):
        return False
    return not any(m in lowered for m in _SECTION_UNAVAILABLE_MARKERS)


def _sections_available(graph: dict, caps: dict) -> dict:
    out = {}
    for k in _GRAPH_SECTION_KEYS:
        out[f"graph.{k}"] = _section_available(graph.get(k))
    for k in _CAP_SECTION_KEYS:
        out[f"caps.{k}"] = _section_available(caps.get(k))
    return out


def _degraded_fallback() -> list[dict]:
    return [dict(item) for item in _DEGRADED_FALLBACK_COMMANDS]


def _content_text(content) -> str:
    if isinstance(content, dict):
        content = content.get("content", "")
    return content if isinstance(content, str) else ""


def _clear_doc_digest_meta(meta: dict) -> None:
    meta.pop("doc_sources", None)
    counts = meta.get("sections_char_counts")
    if isinstance(counts, dict):
        counts.pop("caps_docs", None)


def _mark_degraded(meta: dict, code: str, detail: str, stage: str,
                   *, note: str | None = None,
                   sections_available: dict | None = None) -> None:
    meta["degraded"] = True
    meta["note"] = detail if note is None else note
    meta["degraded_reason"] = {"code": code, "detail": detail, "stage": stage}
    meta["degraded_reasons"] = [code]
    meta["fallback"] = _degraded_fallback()
    meta["sections_available"] = (
        _sections_available({}, {}) if sections_available is None else sections_available)


def build_files_index(files: dict, meta: dict | None = None) -> list[dict]:
    meta = meta or {}
    degraded = bool(meta.get("degraded"))
    index = []
    for path in sorted(files or {}):
        text = _content_text(files[path])
        available = bool(text.strip())
        if available:
            reason = ""
        elif degraded:
            reason = "degraded_baseline"
        else:
            reason = "empty"
        index.append({
            "path": path,
            "bytes": len(text.encode("utf-8")),
            "available": available,
            "reason_code": reason,
        })
    return index


def _file_text(files: dict, path: str) -> str:
    return _content_text((files or {}).get(path, ""))


def _section_texts(content: str) -> dict:
    out: dict = {}
    current: str | None = None
    body: list[str] = []
    for line in (content or "").splitlines():
        m = re.match(r"^##\s+(.+?)\s*#*\s*$", line)
        if m:
            if current is not None:
                out[current] = "\n".join(body)
            current = m.group(1).strip()
            body = []
        elif current is not None:
            body.append(line)
    if current is not None:
        out[current] = "\n".join(body)
    return out


def _sections_available_from_files(files: dict) -> dict:
    graph = _section_texts(_file_text(files, _GRAPH_FILE))
    caps = _section_texts(_file_text(files, _CAP_FILE))
    return _sections_available(
        {key: graph.get(title, "") for title, key in _GRAPH_SECTION_TITLES.items()},
        {key: caps.get(title, "") for title, key in _CAP_SECTION_TITLES.items()},
    )


def _derive_degraded_reason(meta: dict) -> dict:
    note = (meta.get("note") or "").strip()
    low = note.lower()
    if "lock lost" in low:
        return {"code": "lock_lost", "detail": note, "stage": "build"}
    if "worktree" in low:
        return {"code": "analysis_worktree_failed", "detail": note, "stage": "worktree"}
    if "index missing" in low:
        return {"code": "codegraph_index_missing", "detail": note, "stage": "index"}
    if "codegraph" in low or meta.get("baseline_kind") == "none":
        return {"code": "codegraph_unavailable", "detail": note, "stage": "index"}
    return {"code": "baseline_degraded", "detail": note, "stage": "analysis"}


def normalize_project_info_response(files: dict, meta: dict) -> tuple[dict, dict]:
    files = dict(files or {})
    meta = dict(meta or {})
    if not files and not meta:
        return files, {
            "degraded": False,
            "degraded_reason": {},
            "fallback": [],
            "sections_available": _sections_available({}, {}),
        }
    meta["degraded"] = bool(meta.get("degraded"))
    if meta["degraded"]:
        reason = meta.get("degraded_reason")
        if not isinstance(reason, dict) or not reason.get("code"):
            reason = _derive_degraded_reason(meta)
        else:
            reason = dict(reason)
        if not reason.get("detail"):
            reason["detail"] = (meta.get("note") or "").strip()
        reason.setdefault("stage", "")
        meta["degraded_reason"] = reason
        if not isinstance(meta.get("fallback"), list) or not meta["fallback"]:
            meta["fallback"] = _degraded_fallback()
    else:
        meta["degraded_reason"] = {}
        meta["fallback"] = []
    stored = meta.get("sections_available")
    has_content = bool(_file_text(files, _GRAPH_FILE).strip()
                       or _file_text(files, _CAP_FILE).strip())
    if (not isinstance(stored, dict) or not stored
            or (has_content and not any(stored.values()))):
        meta["sections_available"] = _sections_available_from_files(files)
    meta = normalize_project_info_meta(meta, files)
    if ".metadata.json" in files:
        files[".metadata.json"] = json.dumps(meta, ensure_ascii=False)
    return files, meta


def _docs_scan_limits() -> tuple[int, int, int]:
    def _int(name: str, default: int) -> int:
        raw = os.environ.get(name)
        if raw is None:
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            log.warning(f"project-info: invalid {name} {raw!r}, falling back to default {default}")
            return default
    return (_int("PROJECT_INFO_DOCS_MAX_FILES", _DOCS_MAX_FILES_DEFAULT),
            _int("PROJECT_INFO_DOCS_MAX_FILE_BYTES", _DOCS_MAX_FILE_BYTES_DEFAULT),
            _int("PROJECT_INFO_DOCS_MAX_HEADINGS", _DOCS_MAX_HEADINGS_DEFAULT))


def _md_anchor(text: str) -> str:
    s = re.sub(r"[`*~]", "", text or "")
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"\s+", "-", s.strip().lower())
    return s.strip("-")


def _md_parse(text: str, max_headings: int) -> tuple[list, list]:
    headings: list = []
    links: list = []
    seen_anchors: dict = {}
    in_fence = False
    fence_marker = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m:
            level = len(m.group(1))
            htext = m.group(2).strip()
            anchor = _md_anchor(htext)
            base = anchor or "section"
            n = seen_anchors.get(base, 0)
            seen_anchors[base] = n + 1
            if n:
                anchor = f"{base}-{n}"
            if len(headings) < max_headings:
                headings.append({"level": level, "text": htext, "anchor": anchor})
        for lm in re.finditer(r"\[([^\]]*)\]\(([^)\s]+)(?:\s+[^)]*)?\)", line):
            target = (lm.group(2) or "").strip()
            if not target or target.startswith(("#", "http://", "https://", "mailto:", "tel:")):
                continue
            path, _, anchor = target.partition("#")
            if not path:
                continue
            if os.path.splitext(path)[1].lower() not in _DOC_FILE_EXTS:
                continue
            links.append({"target": target, "path": path, "anchor": anchor})
    return headings, links


def _scan_markdown(work: str, parse: bool = True) -> dict:
    result = {"docs": [], "doc_count": 0, "code_count": 0}
    if not work or not os.path.isdir(work):
        return result
    max_files, max_bytes, max_headings = _docs_scan_limits()
    for root, dirs, files in os.walk(work):
        dirs[:] = sorted(d for d in dirs if d not in _MD_SCAN_SKIP_DIRS)
        for fn in sorted(files):
            kind = _classify_file(fn)
            if kind == "code":
                result["code_count"] += 1
                return result
            if kind != "doc":
                continue
            result["doc_count"] += 1
            if not parse or len(result["docs"]) >= max_files:
                continue
            path = os.path.relpath(os.path.join(root, fn), work).replace(os.sep, "/")
            try:
                with open(os.path.join(root, fn), "r", encoding="utf-8", errors="replace") as f:
                    raw = f.read(max_bytes)
            except Exception as e:
                log.warning(f"project-info: markdown read failed {path}: {e}")
                continue
            headings, links = _md_parse(raw, max_headings)
            title = ""
            for h in headings:
                if h["level"] == 1:
                    title = h["text"]
                    break
            if not title:
                title = headings[0]["text"] if headings else os.path.splitext(fn)[0]
            resolved_links = []
            for lk in links:
                tgt = lk["path"]
                if tgt.startswith("/"):
                    resolved = os.path.normpath(tgt.lstrip("/"))
                else:
                    resolved = os.path.normpath(os.path.join(os.path.dirname(path), tgt))
                resolved = resolved.replace(os.sep, "/")
                resolved_links.append({
                    "target": lk["target"], "path": resolved,
                    "anchor": lk["anchor"], "resolved": resolved,
                })
            result["docs"].append({
                "path": path, "title": title, "headings": headings,
                "links": resolved_links,
            })
    result["docs"].sort(key=lambda d: d["path"])
    return result


def _is_docs_only(doc_index: dict | None = None, paths: list | None = None) -> bool:
    if doc_index is not None:
        return (bool(doc_index) and doc_index.get("doc_count", 0) > 0
                and doc_index.get("code_count", 0) == 0)
    docs = 0
    for p in paths or []:
        kind = _classify_file(p)
        if kind == "code":
            return False
        if kind == "doc":
            docs += 1
    return docs > 0


def _docs_note(doc_index: dict | None = None) -> str:
    prefix = "无代码文件，仅文档结构"
    if doc_index:
        docs = doc_index.get("docs", [])
        total_headings = sum(len(d.get("headings", [])) for d in docs)
        total_links = sum(len(d.get("links", [])) for d in docs)
        body = (
            f"{prefix}（baseline_kind=docs）：已索引 {doc_index.get('doc_count', 0)} 个 Markdown 文件、"
            f"{total_headings} 个章节、{total_links} 条文件间链接。"
        )
        alt = (
            "如需源码级分析请执行 "
            "`grape git-repo tree --owner <owner> --repo <repo> --ref <branch> --depth single` 或 "
            "`grape git-repo contents --owner <owner> --repo <repo> --path <path> --ref <branch>`；"
            "文档全文由 contents 返回的 content 字段（base64）解码获取。"
        )
    else:
        body = (
            f"{prefix}：codegraph 不可用，未能生成 Markdown 基线；"
            "建议安装 codegraph 获取完整图谱；"
        )
        alt = (
            "替代命令 "
            "`grape git-repo tree --owner <owner> --repo <repo> --ref <branch> --depth single` 或 "
            "`grape git-repo contents --owner <owner> --repo <repo> --path <path> --ref <branch>`。"
        )
    return body + alt


def _docs_graph_sections(doc_index: dict) -> tuple[str, str, str, str]:
    docs = doc_index.get("docs", [])
    total_headings = sum(len(d.get("headings", [])) for d in docs)
    arch_lines = [
        f"文档型仓库（无代码文件）：轻量 Markdown 索引，共 {doc_index.get('doc_count', 0)} 个文档文件、"
        f"{total_headings} 个章节。"
    ]
    for d in docs[:30]:
        arch_lines.append(f"- `{d['path']}` — {d['title']}（{len(d.get('headings', []))} 个章节）")
    architecture = "\n".join(arch_lines)

    mod_lines = ["文档文件清单与章节层级（Markdown heading tree）："]
    for d in docs:
        mod_lines.append(f"- `{d['path']}`（{len(d.get('headings', []))} 章节）")
        for h in d.get("headings", [])[:12]:
            indent = "  " * max(0, h["level"] - 1)
            mod_lines.append(f"{indent}- {'#' * h['level']} {h['text']} {{#{h['anchor']}}}")
    modules = "\n".join(mod_lines)

    chain_lines = []
    for d in docs:
        for lk in d.get("links", [])[:12]:
            anchor = f"#{lk['anchor']}" if lk.get("anchor") else ""
            chain_lines.append(f"- `{d['path']}` → `{lk['resolved']}{anchor}`")
    chains = "\n".join(chain_lines) if chain_lines else "无文件间 Markdown 链接（仅章节锚点导航）"

    key_files = "\n".join(f"- {d['path']} — {d['title']}" for d in docs)
    return architecture, modules, chains, key_files


def _docs_capability_sections(doc_index: dict) -> tuple[str, str, str, str]:
    docs = doc_index.get("docs", [])
    tech = "文档型仓库：无源代码文件，技术栈不适用（baseline_kind=docs）"
    features_lines = []
    seen = set()
    for d in docs:
        for h in d.get("headings", []):
            if h["level"] == 2 and h["text"] not in seen:
                seen.add(h["text"])
                features_lines.append(f"- {h['text']}（`{d['path']}`）")
    if not features_lines:
        features_lines = [f"- {d['title']}（`{d['path']}`）" for d in docs]
    features = "\n".join(features_lines[:60])
    api = "N/A（文档型仓库，无 API 端点定义）"
    skill_docs = [
        d for d in docs
        if d["path"].endswith("SKILL.md") or d["path"].startswith("skills/")
        or "/skills/" in d["path"]
    ]
    if skill_docs:
        skills_agents = "\n".join(f"- `{d['path']}` — {d['title']}" for d in skill_docs)
    else:
        skills_agents = "未发现 SKILL.md / skills/ 文档"
    return tech, features, api, skills_agents


def _fetch_branches(repo_key: str, owner: str, rname: str, token: str = "") -> tuple[list | None, str]:
    try:
        from src.kernel.repo import Repo
        _repo = Repo(repo_key)
        tok = token or _repo.bot_token
        if not tok:
            return None, ""
        import urllib.request, json as _json
        _api = _repo.api_base
        _headers = {"Authorization": "Bearer " + tok, "User-Agent": "Mozilla/5.0"}
        per_page = 100
        max_pages = 100
        branches = []
        for page in range(1, max_pages + 1):
            _t0 = time.time()
            req = urllib.request.Request(
                f"{_api}/repos/{owner}/{rname}/branches?per_page={per_page}&page={page}",
                headers=_headers)
            log.info("project-info: api branches page=%d %s/%s", page, owner, rname)
            data = _json.load(urllib.request.urlopen(req, timeout=_PROJECT_INFO_API_TIMEOUT))
            log.info("project-info: api branches ok page=%d (%dms)", page, int((time.time() - _t0) * 1000))
            if isinstance(data, dict):
                data = data.get("branches") or []
            for b in data or []:
                if isinstance(b, dict) and b.get("name"):
                    branches.append(b["name"])
                elif isinstance(b, str) and b:
                    branches.append(b)
            if len(data or []) < per_page:
                break
        else:
            return None, ""
        default_branch = ""
        try:
            _t0 = time.time()
            req2 = urllib.request.Request(f"{_api}/repos/{owner}/{rname}", headers=_headers)
            log.info("project-info: api repo info %s/%s", owner, rname)
            info = _json.load(urllib.request.urlopen(req2, timeout=_PROJECT_INFO_API_TIMEOUT))
            log.info("project-info: api repo info ok (%dms)", int((time.time() - _t0) * 1000))
            if isinstance(info, dict):
                default_branch = info.get("default_branch") or ""
        except Exception as e:
            log.warning("project-info: api repo info failed %s/%s: %s", owner, rname, e)
        return branches, default_branch
    except Exception:
        return None, ""


def _fetch_latest_commit(repo_key: str, owner: str, rname: str, token: str = "") -> str | None:
    try:
        import urllib.request
        from src.kernel.repo import Repo
        _repo = Repo(repo_key)
        tok = token or _repo.bot_token
        if not tok:
            return None
        import json as _json
        _api = _repo.api_base
        _t0 = time.time()
        req = urllib.request.Request(
            f"{_api}/repos/{owner}/{rname}/commits?per_page=1",
            headers={"Authorization": "Bearer " + tok, "User-Agent": "Mozilla/5.0"})
        log.info("project-info: api latest commit %s/%s", owner, rname)
        commits = _json.load(urllib.request.urlopen(req, timeout=_PROJECT_INFO_API_TIMEOUT))
        log.info("project-info: api latest commit ok (%dms)", int((time.time() - _t0) * 1000))
        if commits:
            first = commits[0]
            return first.get("sha", "") if isinstance(first, dict) else ""
        return ""
    except Exception:
        return None


def _is_empty_repo(branches: list | None, default_branch: str, latest_commit: str | None) -> bool:
    if branches == []:
        return True
    if branches is not None and default_branch and default_branch not in branches:
        return True
    if latest_commit == "":
        return True
    return False


def _missing_reason(meta: dict) -> str:
    if meta.get("degraded"):
        return meta.get("degraded_reason_text") or meta.get("note") or "生成失败降级"
    return ""




def _degraded_banner(meta: dict, for_graph: bool) -> str:
    """降级产物头部可信度标注；口径由 meta.degraded_kind 决定（未知 kind 按「无候选」保守兜底）。

    降级路径的正文内容不同，banner 的「可信范围」随之不同：声称正文里不存在的候选会让下游
    按 banner 信任不存在的线索；索引缺失的修复动作是 init/sync，不是重装 codegraph。
    """
    kind = meta.get("degraded_kind") or "unknown"
    reason = _BANNER_REASON.get(kind, "降级路径生成的产物")
    scope = _BANNER_SCOPE_GRAPH.get(kind, _BANNER_SCOPE_GRAPH["unknown"]) if for_graph else _BANNER_SCOPE_CAPS
    fix = _INDEX_MISSING_FIX_GUIDANCE if kind == "index_missing" else _CODEGRAPH_FIX_GUIDANCE
    return (f"> ⚠️ **降级产物（meta.degraded=true）**：{reason}。\n"
            + scope + "> " + fix + "\n\n")


def _build_graph_md(repo_key: str, meta: dict, arch: str, modules: str, chains: str, key_files: str,
                    extra: dict | None = None) -> str:
    owner, rname = split_owner_repo(repo_key)
    extra = extra or {}
    _miss = _missing_reason(meta)
    _brs = meta.get("branches_analyzed", []) or []
    branches_desc = "\n".join(f"- {b}" for b in _brs[:30]) if _brs else _cap("", _SECTION_CAP, _miss)
    if len(_brs) > 30:
        branches_desc += f"\n- ...（共 {len(_brs)} 个分支，仅列前 30）"
    content = _GRAPH_TEMPLATE.format(
        owner=owner, repo=rname,
        updated=meta.get("last_updated", ""),
        branches_list=", ".join(_brs),
        sha=meta.get("last_commit_sha", ""),
        architecture=_cap(arch, _SECTION_CAP, _miss),
        modules=_cap(modules, _SECTION_CAP, _miss),
        chains=_cap(chains, _SECTION_CAP, _miss),
        key_functions=_cap(extra.get("key_functions"), _SECTION_CAP, _miss),
        background_jobs=_cap(extra.get("background_jobs"), _SECTION_CAP, _miss),
        error_handling=_cap(extra.get("error_handling"), _SECTION_CAP, _miss),
        auth_security=_cap(extra.get("auth_security"), _SECTION_CAP, _miss),
        deployment=_cap(extra.get("deployment"), _SECTION_CAP, _miss),
        branches_desc=branches_desc,
        key_files=_cap(key_files, _KEY_FILES_CAP, _miss),
    )
    return _degraded_banner(meta, True) + content if meta.get("degraded") else content


def _split_docs_file(text: str) -> list:
    lines_in = [l.rstrip() for l in (text or "").splitlines()]
    body_n = _DOCS_HEADING_BODY_LINES
    heads = [(i, l) for i, l in enumerate(lines_in)
             if l.startswith("# ") or l.startswith("## ")]
    if not heads:
        body = [l for l in lines_in if l.strip()]
        out = ["（无标题，取首段，inferred）"] + body[:body_n]
        if len(body) > body_n:
            out.append("...（该节后续内容省略）")
        return out
    out = []
    for idx, (i, h) in enumerate(heads):
        if h.startswith("# "):
            out.append("#### " + h[2:])
        else:
            out.append("##### " + h[3:])
        end = heads[idx + 1][0] if idx + 1 < len(heads) else len(lines_in)
        body = [l for l in lines_in[i + 1:end] if l.strip()]
        out.extend(body[:body_n])
        if len(body) > body_n:
            out.append("...（该节后续内容省略）")
    return out


def _doc_digests(work: str) -> tuple[str, dict]:
    sources: list[str] = []
    skipped: list[str] = []
    bits: list[str] = []
    truncated = False
    cap = _docs_cap()
    if work and os.path.isdir(work):
        readme = os.path.join(work, "README.md")
        if not os.path.isfile(readme):
            try:
                for n in sorted(os.listdir(work)):
                    if n.upper().startswith("README"):
                        cand = os.path.join(work, n)
                        if os.path.isfile(cand):
                            readme = cand
                            break
            except Exception:
                pass
        docs = [readme] if os.path.isfile(readme) else []
        skill_files: list[str] = []
        try:
            import glob as _glob
            skill_files = sorted(_glob.glob(os.path.join(work, "skills", "**", "SKILL.md"), recursive=True))
        except Exception:
            skill_files = []
        max_skill = _docs_max_skill_files()
        docs += skill_files[:max_skill]
        if len(skill_files) > max_skill:
            truncated = True
        budget = cap
        for path in docs:
            if budget <= 0:
                truncated = True
                break
            rel = os.path.relpath(path, work)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception as e:
                skipped.append(rel)
                log.warning(f"project-info: docs digest skip unreadable file {rel}: {e}")
                continue
            lines = _split_docs_file(text)
            block = f"### {rel}\n" + "\n".join(lines)
            if len(block) > budget:
                keep = budget - len(_TRUNC_MARKER)
                block = (block[:keep].rstrip() + _TRUNC_MARKER) if keep > 0 else block[:budget]
                truncated = True
            budget -= len(block)
            sources.append(rel)
            bits.append(block)
    digest = "\n\n".join(bits)
    if digest and len(digest) > cap:
        keep = cap - len(_TRUNC_MARKER)
        digest = (digest[:keep].rstrip() + _TRUNC_MARKER) if keep > 0 else digest[:cap]
        truncated = True
    doc_sources = {
        "files": sources,
        "truncated": truncated,
        "skipped": skipped,
        "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(),
    }
    return digest, doc_sources


def _build_capabilities_md(repo_key: str, meta: dict, tech: str, features: str, api: str,
                           extra: dict | None = None) -> str:
    owner, rname = split_owner_repo(repo_key)
    extra = extra or {}
    _miss = _missing_reason(meta)
    docs_raw = extra.get("docs_digest")
    if docs_raw is None:
        docs_digest = "N/A"
    elif not (docs_raw or "").strip():
        docs_digest = "未生成文档摘要：无可读的 README.md 或 skills/**/SKILL.md 文档"
    else:
        docs_digest = _cap(docs_raw, _docs_cap(), _miss)
    content = _CAP_TEMPLATE.format(
        owner=owner, repo=rname,
        updated=meta.get("last_updated", ""),
        tech_stack=_cap(tech, _SECTION_CAP, _miss),
        features=_cap(features, _SECTION_CAP, _miss),
        api=_cap(api, _SECTION_CAP, _miss),
        integrations=_cap(extra.get("integrations"), _SECTION_CAP, _miss),
        skills_agents=_cap(extra.get("skills_agents"), _SECTION_CAP, _miss),
        data_model=_cap(extra.get("data_model"), _SECTION_CAP, _miss),
        config=_cap(extra.get("config"), _SECTION_CAP, _miss),
        docs_digest=docs_digest,
    )
    if meta.get("degraded"):
        return _degraded_banner(meta, False) + content
    return content


def build_project_info(repo_key: str, token: str = "", lock_key: str = "", renew_fn=None) -> dict:
    owner, rname = split_owner_repo(repo_key)
    meta = _read_meta(repo_key)
    _clear_doc_digest_meta(meta)
    now = __import__("datetime").datetime.now().astimezone().isoformat()
    meta["last_updated"] = now
    _build_start = time.perf_counter()
    meta["graph_version"] = _GRAPH_VERSION
    _engine_version, _engine_detail = _probe_codegraph_version()
    _engine_error = _engine_error_from_probe(_engine_version)
    _engine_detail = _clean_engine_detail(_engine_detail, _engine_error)
    meta["engine_version"] = _engine_version
    _apply_engine_error(meta, _engine_error)

    _latest = _fetch_latest_commit(repo_key, owner, rname, token)
    if _latest:
        meta["last_commit_sha"] = _latest

    branches, default_branch = _fetch_branches(repo_key, owner, rname, token)

    if _is_empty_repo(branches, default_branch, _latest):
        log.info(f"project-info: empty repo detected for {repo_key} (no source), skipping analysis worktree")
        meta["degraded"] = True
        meta["degraded_reason"] = DEGRADED_REASON_NO_SOURCE
        note = "仓库为空（无分支/无提交），无可分析源码"
        if default_branch:
            note = f"仓库为空（默认分支 {default_branch} 无内容/无提交），无可分析源码"
        meta["note"] = note
        _set_degraded_reasons(meta, [_degraded_reason_entry(
            DEGRADED_REASON_NO_SOURCE, "source", note)])
        meta["branches_analyzed"] = branches or ([default_branch] if default_branch else [])
        if default_branch:
            meta["default_branch"] = default_branch
        _apply_engine_error(meta, "")
        meta["build_ms"] = int((time.perf_counter() - _build_start) * 1000)
        _write_meta(repo_key, meta)
        _write_file(repo_key, _GRAPH_FILE,
                    _build_graph_md(repo_key, meta, "仓库为空，无架构信息", "", "", ""))
        _write_file(repo_key, _CAP_FILE, _build_capabilities_md(repo_key, meta, "", "", ""))
        return {"ok": True, "degraded": True, "reason": "no source (empty repo)"}

    if not _codegraph_available():
        _warn_codegraph_missing(repo_key)
        arch_md, modules_md, key_files_md, cand_source = _degraded_candidates_md(repo_key, token)
        paths, path_source = _degraded_paths(repo_key, owner, rname, token)
        if not cand_source:
            cand_source = path_source
        readme_text, readme_source = _fetch_readme(repo_key, token)
        readme_parsed = _parse_readme_text(readme_text)
        if readme_source:
            title = readme_parsed.get("title") or ""
            if title:
                arch_md = (arch_md + f"\n- README 标题：{title}") if arch_md else (
                    f"codegraph 不可用，降级生成；README 标题：{title}")
            dir_notes = readme_parsed.get("dir_notes") or []
            if dir_notes:
                note_block = f"README 目录说明（降级，来自 {readme_source}）：\n" + "\n".join(dir_notes)
                modules_md = (modules_md + "\n\n" + note_block) if modules_md else note_block
        if not cand_source and not readme_source:
            arch_md = "codegraph 不可用，降级生成"
        note = "codegraph unavailable, generated from README + GitCode API"
        meta["degraded_kind"] = "unavailable_candidates" if cand_source else "unavailable_no_source"
        note = "codegraph unavailable, generated from README + GitCode API. " + _CODEGRAPH_FIX_GUIDANCE
        if cand_source:
            note += f"; module candidates from {cand_source} (inferred)"
            if _is_docs_only(paths=_git_tree_paths_full(repo_key)):
                note = _docs_note() + " " + _CODEGRAPH_FIX_GUIDANCE
        meta["branches_analyzed"] = branches or ([default_branch] if default_branch else [])
        _mark_degraded(
            meta, "codegraph_unavailable",
            _engine_detail or "codegraph executable not found on PATH "
                              "(install: scripts/install-codegraph.sh)",
            "index",
            note=note,
            sections_available=_sections_available(
                {"architecture": arch_md, "modules": modules_md, "key_files": key_files_md},
                {"tech_stack": "N/A", "features": "N/A", "api": "N/A"}))
        meta["baseline_kind"] = "none"
        _apply_engine_error(meta, _engine_error or ENGINE_ERROR_MISSING)
        _set_degraded_reasons(meta, [_degraded_reason_entry(
            DEGRADED_REASON_CODEGRAPH_UNAVAILABLE, "codegraph",
            "codegraph 不可用（未安装或不在 PATH），降级生成：基于 README + GitCode API"
            + (f" + {cand_source} 候选（inferred）" if cand_source else ""))])
        _write_meta(repo_key, meta)
        _write_file(repo_key, _GRAPH_FILE,
                    _build_graph_md(repo_key, meta, arch_md, modules_md, "", key_files_md))
        _write_file(repo_key, _CAP_FILE, _build_capabilities_md(repo_key, meta, "", "", ""))
        meta["degraded"] = True
        note = _degraded_note(cand_source, readme_source)
        if cand_source and _is_docs_only(paths=_git_tree_paths_full(repo_key)):
            note = _docs_note()
        meta["note"] = note
        meta["baseline_kind"] = "none"
        tech_md, features_md, api_md = _degraded_capabilities_md(
            repo_key, token, paths=paths, source=cand_source,
            readme=(readme_text, readme_source))
        _write_meta(repo_key, meta)
        _write_file(repo_key, _GRAPH_FILE,
                    _build_graph_md(repo_key, meta, arch_md, modules_md, "N/A", key_files_md))
        _write_file(repo_key, _CAP_FILE, _build_capabilities_md(repo_key, meta, tech_md, features_md, api_md))
        return {"ok": True, "degraded": True, "reason": "codegraph unavailable"}

    work = _ensure_analysis_worktree(repo_key, token, default_branch=default_branch)
    if not work:
        existing = _read_project_files(repo_key)
        meta["degraded_kind"] = "worktree_failed"
        _mark_degraded(
            meta, "analysis_worktree_failed",
            "analysis worktree prepare failed", "worktree",
            note=_WORKTREE_FAILED_NOTE,
            sections_available=(_sections_available_from_files(existing)
                                if existing else None))
        _write_meta(repo_key, meta)
        return {"ok": False, "degraded": True, "reason": "analysis worktree failed"}

    arch = _codegraph_explore(work, "main entry point application startup", 10)
    modules = _codegraph_explore(work, "module import dependency", 15)
    if renew_fn and not renew_fn():
        log.warning(f"project-info: lock lost during build for {repo_key}, aborting")
        meta["degraded_kind"] = "lock_lost"
        _mark_degraded(meta, "build_interrupted", "build aborted: distributed lock lost", "build", note=_LOCK_LOST_NOTE)
        _write_local_meta(repo_key, meta)
        return {"ok": False, "degraded": True, "reason": "lock lost during build"}
    chains = _codegraph_explore(work, "API routes endpoints handlers", 10)
    key_functions = _codegraph_explore(work, "key function signatures return types return structures", 10)
    files = _codegraph_files(work)
    if renew_fn and not renew_fn():
        log.warning(f"project-info: lock lost during build for {repo_key}, aborting")
        meta["degraded_kind"] = "lock_lost"
        _mark_degraded(meta, "build_interrupted", "build aborted: distributed lock lost", "build", note=_LOCK_LOST_NOTE)
        _write_local_meta(repo_key, meta)
        return {"ok": False, "degraded": True, "reason": "lock lost during build"}
    bg = _codegraph_explore(work, "background jobs scheduled tasks cron workers queue", 8)
    errh = _codegraph_explore(work, "error handling logging observability middleware", 8)
    if renew_fn and not renew_fn():
        log.warning(f"project-info: lock lost during build for {repo_key}, aborting")
        meta["degraded_kind"] = "lock_lost"
        _mark_degraded(meta, "build_interrupted", "build aborted: distributed lock lost", "build", note=_LOCK_LOST_NOTE)
        _write_local_meta(repo_key, meta)
        return {"ok": False, "degraded": True, "reason": "lock lost during build"}
    auth = _codegraph_explore(work, "authentication authorization security guard middleware", 8)
    deploy = _codegraph_explore(work, "deployment build ci cd dockerfile container k8s", 6)
    if renew_fn and not renew_fn():
        log.warning(f"project-info: lock lost during build for {repo_key}, aborting")
        meta["degraded_kind"] = "lock_lost"
        _mark_degraded(meta, "build_interrupted", "build aborted: distributed lock lost", "build", note=_LOCK_LOST_NOTE)
        _write_local_meta(repo_key, meta)
        return {"ok": False, "degraded": True, "reason": "lock lost during build"}
    tech = _codegraph_explore(work, "tech stack dependencies", 8)
    features = _codegraph_explore(work, "features capabilities", 8)
    if renew_fn and not renew_fn():
        log.warning(f"project-info: lock lost during build for {repo_key}, aborting")
        meta["degraded_kind"] = "lock_lost"
        _mark_degraded(meta, "build_interrupted", "build aborted: distributed lock lost", "build", note=_LOCK_LOST_NOTE)
        _write_local_meta(repo_key, meta)
        return {"ok": False, "degraded": True, "reason": "lock lost during build"}
    api = _codegraph_explore(work, "API endpoints", 8)
    integ = _codegraph_explore(work, "external integrations third-party sdk api webhook oauth sso", 8)
    dmodel = _codegraph_explore(work, "data model entities database tables orm schema migration models", 8)
    cfg = _codegraph_explore(work, "configuration settings env vars feature flags config", 8)

    sk_bits = []
    for _d in ("skills/", "agents/", "workflows/"):
        _sub = _codegraph_files_section(work, _d)
        if _sub:
            sk_bits.append(f"### {_d}\n{_sub}")
    skagents = "\n\n".join(sk_bits)

    doc_index = _scan_markdown(work, parse=True)
    docs_only = _is_docs_only(doc_index)
    unindexed = _codegraph_unindexed([files, arch, modules, chains]) or _codegraph_index_missing(work)

    meta["branches_analyzed"] = branches or ["main", "master"]
    if default_branch:
        meta["default_branch"] = default_branch

    doc_index = _scan_markdown(work)
    docs_only = _is_docs_only(doc_index)
    unindexed = _codegraph_unindexed([files, arch, modules, chains, tech, features, api])
    if docs_only:
        meta["baseline_kind"] = "docs"
        meta["degraded"] = False
        meta["degraded_kind"] = ""
        meta["degraded_reasons"] = []
        meta["note"] = _docs_note(doc_index)
        meta["degraded_reason"] = {}
        meta["fallback"] = []
        _apply_engine_error(meta, "")
        meta["doc_files_indexed"] = doc_index.get("doc_count", 0)
        meta["doc_headings_indexed"] = sum(len(d.get("headings", [])) for d in doc_index.get("docs", []))
        log.info(f"project-info: docs baseline for {repo_key} "
                 f"({doc_index.get('doc_count', 0)} markdown files)")
    elif unindexed:
        reasons = _codegraph_degraded_reasons(work, [files, arch, modules, chains])
        index_missing = "no_codegraph_index" in reasons
        log.warning(f"project-info: codegraph baseline degraded for {repo_key} ({','.join(reasons)})")
        meta["degraded"] = True
        meta["degraded_kind"] = "index_missing"
        meta["note"] = "codegraph index missing (no files listed). " + _INDEX_MISSING_FIX_GUIDANCE
        meta["baseline_kind"] = "placeholder" if index_missing else "code"
        meta["degraded_reasons"] = reasons
        meta["degraded_reason_text"] = "；".join(reasons)
        meta["degraded_reason"] = {
            "code": reasons[0] if reasons else "codegraph_index_missing",
            "detail": "codegraph listed no indexed files" if index_missing else "index present but sections missing",
            "stage": "index",
        }
        meta["fallback"] = _degraded_fallback()
        meta["note"] = (
            "codegraph 索引缺失（codegraph index missing，未索引到有效章节），降级基线；"
            "建议安装并初始化 codegraph（codegraph init）获取完整图谱"
        )
        meta["baseline_kind"] = "code"
    else:
        meta["degraded"] = False
        meta["degraded_kind"] = ""
        meta["note"] = ""
        meta["baseline_kind"] = "code"
        meta["degraded_reason"] = {}
        meta["degraded_reasons"] = []
        meta["degraded_reason_text"] = ""
        meta["fallback"] = []
        _apply_engine_error(meta, "")
    if docs_only or not unindexed:
        docs_digest, doc_sources = _doc_digests(work)
        meta["doc_sources"] = doc_sources
    else:
        docs_digest = None
    meta["sections_available"] = _sections_available(
        {"architecture": arch, "modules": modules, "chains": chains,
         "key_functions": key_functions,
         "background_jobs": bg, "error_handling": errh, "auth_security": auth,
         "deployment": deploy, "key_files": files},
        {"tech_stack": tech, "features": features, "api": api, "integrations": integ,
         "skills_agents": skagents, "data_model": dmodel, "config": cfg})
    meta["build_ms"] = int((time.perf_counter() - _build_start) * 1000)
    meta["sections_char_counts"] = {
        "graph_arch": len(arch), "graph_modules": len(modules), "graph_chains": len(chains),
        "graph_key_functions": len(key_functions),
        "graph_bg": len(bg), "graph_err": len(errh), "graph_auth": len(auth), "graph_deploy": len(deploy),
        "graph_files": len(files),
        "caps_tech": len(tech), "caps_features": len(features), "caps_api": len(api),
        "caps_integ": len(integ), "caps_dmodel": len(dmodel), "caps_cfg": len(cfg),
    }
    if docs_digest is not None:
        meta["sections_char_counts"]["caps_docs"] = len(docs_digest)
    _write_meta(repo_key, meta)
    graph_extra = {"key_functions": key_functions, "background_jobs": bg, "error_handling": errh,
                   "auth_security": auth, "deployment": deploy}
    caps_extra = {"integrations": integ, "skills_agents": skagents, "data_model": dmodel,
                  "config": cfg, "docs_digest": docs_digest}
    _write_file(repo_key, _GRAPH_FILE, _build_graph_md(repo_key, meta, arch, modules, chains, files, graph_extra))
    _write_file(repo_key, _CAP_FILE, _build_capabilities_md(repo_key, meta, tech, features, api, caps_extra))
    if docs_only:
        log.info(f"project-info regenerated for {repo_key} (docs baseline)")
        return {"ok": True, "degraded": False, "reason": "docs"}
    if unindexed:
        return {"ok": True, "degraded": True, "reason": "codegraph index missing"}
    log.info(f"project-info regenerated for {repo_key} (codegraph)")
    return {"ok": True, "degraded": False, "reason": "codegraph"}


def should_refresh(repo_key: str) -> bool:
    meta = _read_meta(repo_key)
    pi = _pi_dir(repo_key)
    if not os.path.isfile(os.path.join(pi, _GRAPH_FILE)) or not os.path.isfile(os.path.join(pi, _CAP_FILE)):
        return True
    if meta.get("degraded") and _codegraph_available():
        return True
    last_sha = meta.get("last_commit_sha", "")
    if last_sha:
        try:
            from src.kernel.repo_key import split_owner_repo
            from src.kernel.repo import Repo
            _repo = Repo(repo_key)
            tok = _repo.bot_token
            if tok:
                owner, rname = split_owner_repo(repo_key)
                latest = _fetch_latest_commit(repo_key, owner, rname, tok)
                if latest and latest != last_sha:
                    return True
        except Exception:
            pass
    last = meta.get("last_updated", "")
    if last:
        try:
            import datetime
            lu = datetime.datetime.fromisoformat(last)
            if (datetime.datetime.now(lu.tzinfo if lu.tzinfo else None) - lu).days > 7:
                return True
        except Exception:
            pass
    return False


def maybe_refresh_project_info(repo_key: str, token: str = ""):
    if not repo_key:
        return
    from src.kernel.lock import acquire_lock, release_lock, renew_lock
    lock_key = f"project_info_build:{hashlib.md5(repo_key.encode()).hexdigest()[:16]}"
    if not acquire_lock(lock_key, ttl=300):
        log.info(f"project-info: lock contention for {repo_key}, skipped")
        return
    try:
        if should_refresh(repo_key):
            log.info(f"project-info refresh triggered for {repo_key}")
            build_project_info(repo_key, token, lock_key=lock_key, renew_fn=lambda: renew_lock(lock_key, ttl=300))
    except Exception as e:
        log.warning(f"project-info refresh failed {repo_key}: {e}")
    finally:
        release_lock(lock_key)
