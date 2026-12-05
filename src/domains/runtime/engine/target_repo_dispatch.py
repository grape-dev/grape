"""Issue #6101：场景「实现仓声明 + coding 派发前目标仓校验」单一实现。

背景：Issue 宿主仓是反馈/文档仓，需求真正要改的前端模块在另一个仓库，
旧链路只按宿主仓派发 coding，导致在错误工作区空跑、零 PR、回退人工。
本模块在**配置层**声明目标实现仓（含基础分支），在**派发层**校验目标仓
是否具备 Spec 声明的语言栈 / Affected Modules，不匹配则阻断（fail-closed）
或回退 issue 阶段补配置，避免「已派发但不可交付」。

设计约束（对齐仓内既有口径，避免双实现漂移）：
- 场景配置统一读 ``advanced_options``（``get_scene_advanced_options``），
  不新增 DB 列、不写迁移；旧场景无声明时回退宿主仓（向后兼容）。
- 目标仓声明支持三种写法：
  1. ``target_repo`` 字符串（``owner/repo`` / ``gitcode:owner/repo``，
     可带 ``:branch`` 后缀），分支取 ``target_branch`` / ``work_branch``；
  2. ``target_repo`` 对象 ``{repo_key|full_name, branch}``；
  3. ``linked_repos`` 中 ``role`` 为 ``target`` / ``implementation`` 的条目；
     否则回退宿主仓。
- 能力探测默认走 ``VcsApiClient.get_file``（marker 文件判定语言栈、
  候选文件判定模块路径），可注入 ``probe`` 便于单测，不依赖网络。
"""
from __future__ import annotations

import re

from src.kernel.config import log
from src.kernel.repo_key import from_repo_key, to_repo_key

# 场景显式声明 / Spec 文本共用的 requirement 字段名。
_TARGET_ROLE_VALUES = ("target", "implementation", "impl", "实现")
_SOURCE_SCENE = "scene_target_repo"
_SOURCE_LINKED = "linked_repos"
_SOURCE_HOST = "host"

# 语言栈 → 仓库根 marker 文件。命中任一即认为该语言存在。
LANGUAGE_MARKERS = {
    "python": ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"),
    "javascript": ("package.json",),
    "typescript": ("package.json", "tsconfig.json"),
    "node": ("package.json",),
    "vue": ("package.json",),
    "react": ("package.json",),
    "go": ("go.mod",),
    "golang": ("go.mod",),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts"),
    "kotlin": ("build.gradle.kts", "build.gradle"),
    "rust": ("Cargo.toml",),
    "php": ("composer.json",),
    "ruby": ("Gemfile",),
    "dotnet": ("global.json",),
    "csharp": ("global.json",),
}

# Spec 文本里可识别的语言别名（小写匹配）。
_LANGUAGE_ALIASES = {
    "python": "python", "py": "python",
    "javascript": "javascript", "js": "javascript", "node": "javascript",
    "typescript": "typescript", "ts": "typescript",
    "vue": "vue", "vue3": "vue", "react": "react",
    "go": "go", "golang": "go",
    "java": "java", "kotlin": "kotlin",
    "rust": "rust", "php": "php", "ruby": "ruby",
    "c#": "csharp", "csharp": "csharp", ".net": "dotnet", "dotnet": "dotnet",
}

# 模块路径候选：只把「看起来是仓库内路径」的 token 当作强校验对象，
# 中文描述性模块名（如「前端渲染」）不参与路径存在性判定，避免误阻断。
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{2,}")
_SOURCE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".go", ".java",
                ".kt", ".rs", ".php", ".rb", ".css", ".scss", ".html", ".md")
_MODULE_ROOTS = ("src/", "app/", "apps/", "lib/", "libs/", "packages/",
                 "pkg/", "tests/", "test/", "scripts/", "configs/", "config/")
# 模块路径可能是目录，探测常见入口文件判断存在性。
_MODULE_PROBE_SUFFIXES = (
    "", "/__init__.py", "/index.ts", "/index.tsx", "/index.js", "/index.jsx",
    "/index.vue", "/main.py", "/mod.rs", "/README.md", "/package.json",
)


def _norm_lang(value) -> str:
    key = str(value or "").strip().lower()
    return _LANGUAGE_ALIASES.get(key, key)


def _normalize_repo(value: str) -> str:
    """``owner/repo`` / ``gitcode:owner/repo`` / ``gitcode:owner/repo:branch`` → repo_key。

    最后一个冒号后缀若不像 provider（含 ``/`` 或空白之外的分支名）时按分支剥离，
    由调用方单独接收；此处仅归一 repo 本体。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if ":" in raw and "/" not in raw.split(":", 1)[-1]:
        # 形如 owner/repo:branch 或 gitcode:owner/repo:branch 的分支后缀
        raw = raw.rsplit(":", 1)[0]
    return to_repo_key(raw)


def _split_branch(value: str) -> tuple[str, str]:
    """拆分 ``<repo>[:branch]``（provider 前缀保留在 repo 内）。"""
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    # provider:owner/repo[:branch]；只在最后一个冒号后是「像分支」时拆分。
    _tail = raw.rsplit(":", 1)
    if len(_tail) == 2 and "/" not in _tail[1] and _tail[1] and ":" in raw:
        # 排除裸 owner/repo:branch 之外的 provider:owner/repo（tail 含 / 已过滤）
        return _tail[0], _tail[1]
    return raw, ""


def _target_from_options(opts: dict) -> dict | None:
    raw = opts.get("target_repo")
    branch = str(opts.get("target_branch") or opts.get("work_branch") or "").strip()
    if isinstance(raw, dict):
        repo = raw.get("repo_key") or raw.get("full_name") or raw.get("repository") or ""
        repo, _inline_branch = _split_branch(str(repo))
        return {"repo_key": _normalize_repo(repo),
                "branch": str(raw.get("branch") or branch).strip(),
                "source": _SOURCE_SCENE}
    if isinstance(raw, str) and raw.strip():
        repo, inline_branch = _split_branch(raw)
        return {"repo_key": _normalize_repo(repo),
                "branch": inline_branch or branch,
                "source": _SOURCE_SCENE}
    return None


def resolve_target_repo(repo_key: str, scene_id: str = "") -> dict:
    """解析场景目标实现仓：显式 target_repo > 标注 role 的 linked_repos > 宿主仓。"""
    host = str(repo_key or "").strip()
    opts: dict = {}
    if scene_id:
        try:
            from src.api.session_store import get_scene_advanced_options
            opts = get_scene_advanced_options(host, scene_id) or {}
        except Exception as exc:  # noqa: BLE001 - 配置读取失败回退宿主仓
            log.warning(f"target_repo: read scene advanced_options failed "
                        f"repo={host} scene={scene_id}: {exc}")
            opts = {}
    target = _target_from_options(opts) if opts else None
    if target and target.get("repo_key"):
        return target
    for lr in (opts.get("linked_repos") or []):
        if not isinstance(lr, dict):
            continue
        role = str(lr.get("role") or lr.get("purpose") or "").strip().lower()
        if role in _TARGET_ROLE_VALUES and lr.get("repo_key"):
            return {"repo_key": _normalize_repo(lr["repo_key"]),
                    "branch": str(lr.get("branch") or "").strip(),
                    "source": _SOURCE_LINKED}
    return {"repo_key": host, "branch": "", "source": _SOURCE_HOST}


def extract_spec_requirements(spec_text: str) -> dict:
    """从 Spec 文本提取语言栈与仓库内模块路径声明（best-effort，容忍解析缺失）。

    - 语言：只在「语言栈/技术栈/框架/Tech Stack/Language」相关行内匹配已知语言，
      避免正文普通英文词（如 "go"）被误判为语言要求；再由模块扩展名补充。
    - 模块：仅提取形如 ``src/...`` / 带源码扩展名的路径 token，中文描述忽略。
    """
    text = str(spec_text or "")
    languages: list[str] = []
    modules: list[str] = []
    if not text:
        return {"languages": languages, "modules": modules}

    def _add_lang(lang: str) -> None:
        lang = _norm_lang(lang)
        if lang and lang not in languages:
            languages.append(lang)

    _lang_line_re = re.compile(r"语言|language|tech\s*stack|技术栈|框架|stack", re.IGNORECASE)
    for line in text.splitlines():
        if not _lang_line_re.search(line):
            continue
        lower = line.lower()
        for alias, lang in _LANGUAGE_ALIASES.items():
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])", lower):
                _add_lang(lang)

    for tok in _PATH_TOKEN_RE.findall(text):
        tok = tok.strip().strip(".:/-")
        if not tok:
            continue
        looks_path = tok.startswith(_MODULE_ROOTS) or tok.endswith(_SOURCE_EXTS)
        if not looks_path:
            continue
        # 过滤纯版本号/文件名（无 / 且无源码扩展名）与 URL 片段
        if "/" not in tok and not tok.endswith(_SOURCE_EXTS):
            continue
        if tok not in modules:
            modules.append(tok)
        # 由模块扩展名补充语言声明（.vue/.ts/.py 等）。
        _ext = "." + tok.rsplit(".", 1)[-1].lower() if "." in tok.rsplit("/", 1)[-1] else ""
        _ext_lang = {".py": "python", ".ts": "typescript", ".tsx": "typescript",
                     ".js": "javascript", ".jsx": "javascript", ".vue": "vue",
                     ".go": "go", ".java": "java", ".kt": "kotlin", ".rs": "rust",
                     ".php": "php", ".rb": "ruby"}.get(_ext)
        if _ext_lang:
            _add_lang(_ext_lang)
    return {"languages": languages, "modules": modules}


def merge_requirements(scene_reqs: dict | None, spec_reqs: dict | None) -> dict:
    """合并场景显式声明与 Spec 文本声明（场景显式优先、去重）。"""
    languages: list[str] = []
    modules: list[str] = []
    for src in (scene_reqs or {}, spec_reqs or {}):
        for lang in (src.get("languages") or []):
            norm = _norm_lang(lang)
            if norm and norm not in languages:
                languages.append(norm)
        for mod in (src.get("modules") or []):
            clean = str(mod or "").strip().strip("/")
            if clean and clean not in modules:
                modules.append(clean)
    return {"languages": languages, "modules": modules}


def _scene_requirements(opts: dict) -> dict:
    langs = opts.get("required_languages") or opts.get("target_languages") or []
    mods = opts.get("required_modules") or opts.get("target_modules") or []
    if isinstance(langs, str):
        langs = [langs]
    if isinstance(mods, str):
        mods = [mods]
    return {"languages": [_norm_lang(x) for x in langs if str(x or "").strip()],
            "modules": [str(x).strip() for x in mods if str(x or "").strip()]}


def _default_probe():
    """默认能力探测：按 test_file(repo_key, ref, path)->bool 判定存在性。"""
    def test_file(repo_key: str, ref: str, path: str) -> bool:
        try:
            from src.domains.runtime.vcs.api_client import create_client
            client = create_client(repo_key)
            return bool((client.get_file(path, ref=ref or "") or {}).get("content"))
        except Exception as exc:  # noqa: BLE001 - 单文件探测失败视为不存在
            log.debug(f"target_repo probe {repo_key}:{ref}:{path} failed: {exc}")
            return False
    return test_file


def _probe_language(test_file, repo_key: str, ref: str, lang: str) -> bool:
    for marker in LANGUAGE_MARKERS.get(lang, ()):
        if test_file(repo_key, ref, marker):
            return True
    return False


def _probe_module(test_file, repo_key: str, ref: str, module: str) -> bool:
    base = module.rstrip("/")
    for suffix in _MODULE_PROBE_SUFFIXES:
        if test_file(repo_key, ref, base + suffix):
            return True
    return False


def evaluate_coding_target_dispatch(repo_key: str, issue_number="", scene_id: str = "",
                                    spec_text: str = "",
                                    probe=None) -> dict:
    """coding 派发前判定目标实现仓是否具备 Spec 声明的能力。

    返回 dict：
      action: ``allow`` | ``block`` | ``fallback_issue``
      reason: 机读原因码
      target_repo / target_branch / source
      missing_languages / missing_modules / requirements

    语义：
    - 未声明目标实现仓（回退宿主仓）→ allow（旧场景零改动）；
    - 声明目标仓但无任何 requirement → allow（无从校验，不空阻断）；
    - requirement 全部存在 → allow；
    - 任一缺失 / 探测失败 → fail-closed：默认 block，配置
      ``mismatch_action=fallback_issue`` 时回退 issue 补配置。
    """
    opts: dict = {}
    _sid = scene_id
    if not _sid:
        try:
            from src.api.session_store import resolve_scene_id
            _sid = resolve_scene_id(repo_key, issue_number)
        except Exception:  # noqa: BLE001
            _sid = ""
    if _sid:
        try:
            from src.api.session_store import get_scene_advanced_options
            opts = get_scene_advanced_options(repo_key, _sid) or {}
        except Exception as exc:  # noqa: BLE001
            log.warning(f"target_repo gate: scene options unavailable "
                        f"repo={repo_key} scene={_sid}: {exc}")
            opts = {}
    target = resolve_target_repo(repo_key, _sid)
    host = str(repo_key or "").strip()
    action_allow = {
        "action": "allow", "reason": "no_target_repo",
        "target_repo": target.get("repo_key") or host,
        "target_branch": target.get("branch") or "",
        "source": target.get("source") or _SOURCE_HOST,
        "missing_languages": [], "missing_modules": [],
        "requirements": {"languages": [], "modules": []},
    }
    if not target.get("repo_key") or target.get("repo_key") == host:
        return action_allow

    reqs = merge_requirements(_scene_requirements(opts),
                              extract_spec_requirements(spec_text))
    if not reqs["languages"] and not reqs["modules"]:
        return {**action_allow, "reason": "no_requirements",
                "requirements": reqs}

    test_file = probe or _default_probe()
    ref = target.get("branch") or ""
    missing_langs = [lang for lang in reqs["languages"]
                     if not _probe_language(test_file, target["repo_key"], ref, lang)]
    missing_mods = [mod for mod in reqs["modules"]
                    if not _probe_module(test_file, target["repo_key"], ref, mod)]

    base = {
        "target_repo": target["repo_key"],
        "target_branch": ref,
        "source": target.get("source") or _SOURCE_SCENE,
        "missing_languages": missing_langs,
        "missing_modules": missing_mods,
        "requirements": reqs,
    }
    if not missing_langs and not missing_mods:
        return {**base, "action": "allow", "reason": "target_repo_capability_ok"}

    mismatch_action = str(opts.get("mismatch_action") or "block").strip().lower()
    action = "fallback_issue" if mismatch_action in ("fallback", "fallback_issue", "reissue") else "block"
    reason = ("target_repo_fallback_issue" if action == "fallback_issue"
              else "target_repo_capability_mismatch")
    return {**base, "action": action, "reason": reason}


def augment_linked_repos_with_target(linked_repos, target: dict | None,
                                     host_repo_key: str) -> list:
    """把目标实现仓并入 linked_repos（供既有 worktree 初始化链路复用）。"""
    items = [dict(x) for x in (linked_repos or []) if isinstance(x, dict)]
    repo = str((target or {}).get("repo_key") or "").strip()
    if not repo or repo == str(host_repo_key or "").strip():
        return items
    for item in items:
        if str(item.get("repo_key") or "").strip() == repo:
            item.setdefault("role", "target")
            if not item.get("branch") and (target or {}).get("branch"):
                item["branch"] = target["branch"]
            return items
    entry = {"repo_key": repo, "branch": str((target or {}).get("branch") or ""),
             "role": "target"}
    items.append(entry)
    return items


def inject_target_repo_env(env: dict, repo_key: str, target: dict | None) -> None:
    """注入目标实现仓 / 基础分支环境变量（宿主仓即实现仓时不注入）。"""
    if not isinstance(env, dict) or not target:
        return
    repo = str(target.get("repo_key") or "").strip()
    if not repo or repo == str(repo_key or "").strip():
        return
    env["GRAPE_TARGET_REPO"] = repo
    env["GRAPE_TARGET_REPO_BRANCH"] = str(target.get("branch") or "")
    env["GRAPE_TARGET_REPO_FULL_NAME"] = from_repo_key(repo)


def fetch_latest_spec_text(repo_key: str, issue_number) -> str:
    """读取 Issue 最新 Spec 文本（含 ``## Affected Modules`` 的最新评论）。

    best-effort：读取失败/无 Spec 返回空串（调用方据此只依赖场景显式声明）。
    """
    num = str(issue_number or "").lstrip("#").strip()
    if not num or not str(repo_key or "").strip():
        return ""
    try:
        from src.domains.runtime.vcs.api_client import create_client
        comments = create_client(repo_key).list_issue_comments(int(num)) or []
    except Exception as exc:  # noqa: BLE001
        log.warning(f"target_repo gate: read issue comments failed "
                    f"repo={repo_key} issue=#{num}: {exc}")
        return ""
    best = ""
    for c in comments:
        body = str((c or {}).get("body") or "")
        if "## Affected Modules" in body or "Affected Modules" in body:
            best = body
    return best