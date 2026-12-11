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

Spec 提取口径（Issue #6101 QA 复审）：
- 真实 Spec 的 Affected Modules 常为**中文表格/章节**描述（如「前端渲染 /
  Markdown 渲染器 / CSS / 测试」），不能只认英文源码路径；本模块按章节解析
  表格首列/bullet，中文技术词映射到可探测的语言栈（``web`` 等），并对
  「无法转成可探测要求」的描述性模块走 ``requirements_unverified``（fail-closed
  或回退 issue 提示显式配置 ``required_modules``），不再静默 ``allow``。
- 正文 URL / markdown 链接 / 普通文件名不得被当成硬模块要求（避免误阻断）。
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
    # Issue #6101 QA：前端/渲染/CSS/Markdown 等中文描述映射到可探测的 web 栈，
    # 避免「package.json 是唯一 marker 导致 vue/react/ts 语义失真」。
    "web": ("package.json", "index.html", "vite.config.ts", "vite.config.js",
            "vue.config.js", "next.config.js", "nuxt.config.ts", "webpack.config.js"),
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

# 中文/技术描述 → 可探测语言栈（只在技术栈章节 / Affected Modules 章节内匹配）。
_TECH_HINTS = (
    (re.compile(r"前端|页面|渲染|组件|样式|浏览器|css|scss|less|html|markdown|web", re.I),
     "web"),
)

# 模块路径候选：只把「看起来是仓库内路径」的 token 当作强校验对象，
# 中文描述性模块名（如「前端渲染」）不参与路径存在性判定，避免误阻断。
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{2,}")
_SOURCE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".go", ".java",
                ".kt", ".rs", ".php", ".rb", ".css", ".scss", ".html", ".md")
_MODULE_ROOTS = ("src/", "app/", "apps/", "lib/", "libs/", "packages/",
                 "pkg/", "tests/", "test/", "scripts/", "configs/", "config/")
# monorepo 前端子包根候选（apps/web / packages/web 等），用于语言 marker 探测。
_MONOREPO_ROOTS = ("apps", "app", "packages", "libs", "lib")
# 模块路径可能是目录，探测常见入口文件判断存在性。
_MODULE_PROBE_SUFFIXES = (
    "", "/__init__.py", "/index.ts", "/index.tsx", "/index.js", "/index.jsx",
    "/index.vue", "/main.py", "/mod.rs", "/README.md", "/package.json",
)

# URL / markdown 链接：正文里的地址不是模块（Issue #6101 QA 误阻断修复）。
_URL_RE = re.compile(r"https?://[^\s)<>\]}]+", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
# 章节标题 / 表格分隔行。
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*\S)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}")
_TECH_HEADING_RE = re.compile(
    r"tech\s*stack|技术栈|语言栈|language|stack|框架|framework", re.IGNORECASE)
_MODULE_HEADING_RE = re.compile(
    r"affected\s*modules?|影响模块|涉及模块|模块清单|改动模块|影响范围|modules?",
    re.IGNORECASE)
# Affected Modules 表格/列表里的「改动类型」列词，不是模块名。
_CHANGE_WORDS = {"修改", "新增", "删除", "重构", "变更", "可选", "改动", "modify", "add",
                 "new", "delete", "refactor", "optional", "change"}
_HEADER_WORDS = {"模块", "module", "modules", "文件", "file", "files", "路径", "path",
                 "位置", "area", "说明", "description", "改动类型", "type"}


def _norm_lang(value) -> str:
    key = str(value or "").strip().lower()
    return _LANGUAGE_ALIASES.get(key, key)


def _split_branch(value: str) -> tuple[str, str]:
    """拆分 ``<repo>[:branch]``（provider 前缀保留在 repo 内）。

    QA 复审（Issue #6101）：分支名常含 ``/``（``feat/issue-6101``、
    ``release/1.0``），不能在末段含 ``/`` 时整串放弃拆分，否则内联
    ``repo:branch`` 会生成畸形 repo_key 且丢分支。做法：先按首个冒号判定
    provider 前缀（冒号前无 ``/``、冒号后含 ``owner/repo`` 的 ``/``），再在
    剩余 ``owner/repo[:branch]`` 上按最后一个冒号切分支（owner/repo 段不含冒号，
    因此分支可自由含 ``/``）。
    """
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    head, sep, tail = raw.partition(":")
    # provider:owner/repo[:branch]（head 为 provider，无 /；tail 含 owner/repo 的 /）
    if sep and "/" not in head and "/" in tail:
        repo_part, bsep, branch = tail.rpartition(":")
        if bsep and branch:
            return f"{head}:{repo_part}", branch
        return f"{head}:{tail}", ""
    # owner/repo:branch（branch 可含 /）；head 本身是 owner/repo。
    if sep and "/" in head and tail:
        return head, tail
    # 裸 owner/repo 或无法拆分的伪键，原样返回。
    return raw, ""


def _normalize_repo(value: str) -> str:
    """``owner/repo`` / ``gitcode:owner/repo`` / ``gitcode:owner/repo:branch`` → repo_key。

    QA 复审：复用 ``_split_branch`` 剥离内联分支，避免 ``gitcode:owner/repo:branch``
    被整串归一成畸形 repo_key（与 docstring 一致）。
    """
    repo, _branch = _split_branch(value)
    return to_repo_key(repo.strip())


def _normalize_spec_newlines(text: str) -> str:
    """把平台 Spec 评论里的字面量 ``\\n`` / ``\\r\\n`` 归一为真实换行。

    QA 复审（Issue #6101）：平台落库的 Spec 评论正文实测 0 个真实换行 / 60 个
    字面量 ``\\n``，若直接按行解析会整段当一行、匹配不到任何章节 → 静默 allow。
    先归一再解析，保证章节/表格/bullet 结构可用。
    """
    raw = str(text or "")
    return (raw.replace("\\r\\n", "\n")
               .replace("\\n", "\n")
               .replace("\\r", "\n"))


def _clean_spec_text(text: str) -> str:
    """剥掉 URL / markdown 链接地址，仅保留可读链接文本（防 URL 被当模块）。"""
    text = _URL_RE.sub(" ", str(text or ""))
    return _MD_LINK_RE.sub(r"\1", text)


def _split_sections(text: str) -> list[tuple[str, list[str]]]:
    """按 markdown 标题切分章节，返回 ``[(heading_lower, lines), ...]``。"""
    sections: list[tuple[str, list[str]]] = []
    heading = ""
    lines: list[str] = []
    for raw in str(text or "").splitlines():
        m = _HEADING_RE.match(raw)
        if m:
            sections.append((heading, lines))
            heading = m.group(1).strip().lower()
            lines = []
        else:
            lines.append(raw)
    sections.append((heading, lines))
    return sections


def _match_langs(line: str, *, include_hints: bool) -> list[str]:
    """从一行文本匹配已知语言别名 / 中文技术词。"""
    found: list[str] = []
    lower = line.lower()
    for alias in _LANGUAGE_ALIASES:
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])", lower):
            found.append(_LANGUAGE_ALIASES[alias])
    if include_hints:
        for pat, lang in _TECH_HINTS:
            if pat.search(line):
                found.append(lang)
    return found


def _looks_like_module_path(tok: str, *, allow_bare_file: bool) -> bool:
    """是否为强模块路径（``src/...`` / ``a/b.ts`` / 章节内 ``foo.py``）。"""
    if tok.startswith(_MODULE_ROOTS):
        return True
    if "/" in tok and tok.endswith(_SOURCE_EXTS):
        return True
    if allow_bare_file and "/" not in tok and tok.endswith(_SOURCE_EXTS):
        return True
    return False


def _module_token_from_cell(cell: str) -> str:
    """从表格单元格/bullet 文本提取第一个路径 token（无则空串）。"""
    clean = cell.replace("**", "").replace("`", "").strip()
    clean = clean.strip("|").strip()
    m = _PATH_TOKEN_RE.search(clean)
    return (m.group(0).strip().strip(".:/-") if m else "")


def _is_descriptive_entry(cell: str) -> bool:
    """单元格是否为有意义的（非路径/非改动词/非表头）描述性模块。"""
    clean = cell.replace("**", "").replace("`", "").strip().strip("|").strip()
    if not clean:
        return False
    core = re.sub(r"[\s\-—:：|]+", "", clean)
    if not core or core.lower() in _HEADER_WORDS or core in _CHANGE_WORDS:
        return False
    if _looks_like_module_path(clean, allow_bare_file=False):
        return False
    if re.fullmatch(r"[\d.]+", clean):
        return False
    return len(core) >= 2


def extract_spec_requirements(spec_text: str) -> dict:
    """从 Spec 文本提取语言栈与仓库内模块路径声明（best-effort，容忍解析缺失）。

    - 语言：技术栈章节内的 bullet / 行内「语言栈：...」+ 中文技术词映射；
    - 路径模块：Affected Modules 章节的表格首列 / bullet，以及正文强路径 token；
    - 描述性模块：中文/非路径描述（无法直接探测），供 ``requirements_unverified``
      判定与提示显式 ``required_modules``；
    - 正文 URL / 普通文件名不进入要求（防误阻断）。
    """
    text = _clean_spec_text(_normalize_spec_newlines(spec_text))
    languages: list[str] = []
    modules: list[str] = []
    descriptive: list[str] = []
    if not text.strip():
        return {"languages": languages, "modules": modules,
                "descriptive_modules": descriptive}

    def _add_lang(lang: str) -> None:
        lang = _norm_lang(lang)
        if lang and lang not in languages:
            languages.append(lang)

    def _add_module(tok: str) -> None:
        if tok and tok not in modules:
            modules.append(tok)

    def _add_descriptive(cell: str) -> None:
        clean = cell.replace("**", "").replace("`", "").strip().strip("|").strip()
        clean = re.sub(r"\s+", " ", clean)
        if clean and clean not in descriptive:
            descriptive.append(clean)

    for heading, lines in _split_sections(text):
        in_tech = bool(_TECH_HEADING_RE.search(heading))
        in_modules = bool(_MODULE_HEADING_RE.search(heading))
        for line in lines:
            if not line.strip():
                continue
            # 语言：技术栈章节内所有行；行内含「语言栈/技术栈/stack」关键字的行。
            if in_tech or re.search(r"语言栈|技术栈|tech\s*stack|language|框架|stack",
                                    line, re.IGNORECASE):
                for lang in _match_langs(line, include_hints=in_tech):
                    _add_lang(lang)
            if in_modules:
                for lang in _match_langs(line, include_hints=True):
                    _add_lang(lang)
                _parse_module_line(line, _add_module, _add_descriptive)
            else:
                # 正文：只认强路径 token（不认裸文件名，避免正文文件名词误阻断）。
                for tok in _PATH_TOKEN_RE.findall(line):
                    tok = tok.strip().strip(".:/-")
                    if _looks_like_module_path(tok, allow_bare_file=False):
                        _add_module(tok)

    # 由路径模块扩展名补充语言声明（.vue/.ts/.py 等）。
    for tok in list(modules):
        _ext_lang = _ext_to_lang(tok)
        if _ext_lang:
            _add_lang(_ext_lang)
    return {"languages": languages, "modules": modules,
            "descriptive_modules": descriptive}


def _ext_to_lang(tok: str) -> str:
    if "." not in tok.rsplit("/", 1)[-1]:
        return ""
    ext = "." + tok.rsplit(".", 1)[-1].lower()
    return {".py": "python", ".ts": "typescript", ".tsx": "typescript",
            ".js": "javascript", ".jsx": "javascript", ".vue": "vue",
            ".go": "go", ".java": "java", ".kt": "kotlin", ".rs": "rust",
            ".php": "php", ".rb": "ruby"}.get(ext, "")


def _parse_module_line(line: str, add_module, add_descriptive) -> None:
    """从 Affected Modules 章节的一行（表格行 / bullet）提取模块与描述。"""
    stripped = line.strip()
    if _TABLE_SEP_RE.match(stripped):
        return
    if stripped.startswith("|"):
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if not cells:
            return
        first = cells[0]
        tok = _module_token_from_cell(first)
        if tok and _looks_like_module_path(tok, allow_bare_file=True):
            add_module(tok)
            return
        if _is_descriptive_entry(first):
            add_descriptive(first)
        return
    bullet = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", stripped)
    if bullet == stripped:
        # 非列表行：仍尝试整行提取路径
        tok = _module_token_from_cell(stripped)
        if tok and _looks_like_module_path(tok, allow_bare_file=True):
            add_module(tok)
        return
    # bullet 形如 "- src/foo.vue — 修改" 或 "- 前端渲染"
    tok = _module_token_from_cell(bullet)
    if tok and _looks_like_module_path(tok, allow_bare_file=True):
        add_module(tok)
        return
    if _is_descriptive_entry(bullet):
        add_descriptive(bullet)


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


def _target_from_opts(host: str, opts: dict) -> dict:
    """从已读取的场景选项解析目标仓（供单一读点复用，避免重复读库）。"""
    target = _target_from_options(opts) if opts else None
    if target and target.get("repo_key"):
        return target
    for lr in (opts.get("linked_repos") or []):
        if not isinstance(lr, dict):
            continue
        role = str(lr.get("role") or lr.get("purpose") or "").strip().lower()
        if role in _TARGET_ROLE_VALUES and lr.get("repo_key"):
            repo, inline_branch = _split_branch(lr["repo_key"])
            return {"repo_key": _normalize_repo(repo),
                    "branch": str(lr.get("branch") or inline_branch).strip(),
                    "source": _SOURCE_LINKED}
    return {"repo_key": host, "branch": "", "source": _SOURCE_HOST}


def resolve_dispatch_context(repo_key: str, issue_number="", scene_id: str = "") -> dict:
    """一次性解析 scene_id + advanced_options + 目标仓（QA 复审：收敛重复读）。

    返回 ``{"scene_id", "options", "target"}``；读取失败时降级为空选项 + 宿主仓。
    """
    host = str(repo_key or "").strip()
    _sid = str(scene_id or "").strip()
    opts: dict = {}
    if not _sid:
        try:
            from src.api.session_store import resolve_scene_id
            _sid = str(resolve_scene_id(host, issue_number) or "")
        except Exception as exc:  # noqa: BLE001 - 场景解析失败降级为未声明
            log.warning(f"target_repo: resolve scene failed repo={host} "
                        f"issue=#{issue_number}: {exc}")
            _sid = ""
    if _sid:
        try:
            from src.api.session_store import get_scene_advanced_options
            opts = get_scene_advanced_options(host, _sid) or {}
        except Exception as exc:  # noqa: BLE001 - 配置读取失败回退宿主仓
            log.warning(f"target_repo: read scene advanced_options failed "
                        f"repo={host} scene={_sid}: {exc}")
            opts = {}
    return {"scene_id": _sid, "options": opts,
            "target": _target_from_opts(host, opts)}


def resolve_target_repo(repo_key: str, scene_id: str = "", issue_number="") -> dict:
    """解析场景目标实现仓：显式 target_repo > 标注 role 的 linked_repos > 宿主仓。

    解析异常回退宿主仓，绝不放宽授权。
    """
    host = str(repo_key or "").strip()
    try:
        return resolve_dispatch_context(host, issue_number, scene_id)["target"]
    except Exception as exc:  # noqa: BLE001 - 解析失败回退宿主仓（授权不放宽）
        log.warning(f"resolve_target_repo failed repo={host} "
                    f"issue={issue_number}: {exc}")
        return {"repo_key": host, "branch": "", "source": _SOURCE_HOST}


def _default_probe():
    """默认能力探测：按 test_file(repo_key, ref, path)->bool 判定存在性。

    MR !3080 坏味道修复：探测客户端外层复用（同一探测会话内同仓只
    create_client 一次）+ path 级缓存（同 (repo,ref,path) 不重复拉取；
    缓存作用域=单次探测会话，失败也会话内缓存，避免 N+1 重复探测）。
    """
    client_cache: dict = {}
    path_cache: dict = {}

    def test_file(repo_key: str, ref: str, path: str) -> bool:
        _key = (str(repo_key), str(ref or ""), str(path))
        if _key in path_cache:
            return path_cache[_key]
        try:
            from src.domains.runtime.vcs.api_client import create_client
            _client = client_cache.get(repo_key)
            if _client is None:
                _client = create_client(repo_key)
                client_cache[repo_key] = _client
            hit = bool((_client.get_file(path, ref=ref or "") or {}).get("content"))
        except Exception as exc:  # noqa: BLE001 - 单文件探测失败视为不存在
            log.debug(f"target_repo probe {repo_key}:{ref}:{path} failed: {exc}")
            hit = False
        path_cache[_key] = hit
        return hit
    return test_file


def _module_root_candidates(modules) -> list[str]:
    """从模块路径推导 monorepo 子包根（apps/web、packages/web 等）。"""
    roots: list[str] = []
    for mod in (modules or []):
        parts = str(mod or "").strip("/").split("/")
        if len(parts) >= 2 and parts[0] in _MONOREPO_ROOTS:
            root = "/".join(parts[:2])
            if root not in roots:
                roots.append(root)
    return roots


def _probe_language(test_file, repo_key: str, ref: str, lang: str,
                    module_roots=()) -> bool:
    markers = LANGUAGE_MARKERS.get(lang, ())
    for prefix in ("", *[f"{r}/" for r in module_roots]):
        for marker in markers:
            if test_file(repo_key, ref, prefix + marker):
                return True
    return False


def _probe_module(test_file, repo_key: str, ref: str, module: str) -> bool:
    base = module.rstrip("/")
    for suffix in _MODULE_PROBE_SUFFIXES:
        if test_file(repo_key, ref, base + suffix):
            return True
    return False


def _action_allow(host: str, target: dict) -> dict:
    return {
        "action": "allow", "reason": "no_target_repo",
        "target_repo": target.get("repo_key") or host,
        "target_branch": target.get("branch") or "",
        "source": target.get("source") or _SOURCE_HOST,
        "missing_languages": [], "missing_modules": [],
        "requirements": {"languages": [], "modules": []},
    }


def evaluate_coding_target_dispatch(repo_key: str, issue_number="", scene_id: str = "",
                                    spec_text: str = "",
                                    probe=None, context: dict | None = None) -> dict:
    """coding 派发前判定目标实现仓是否具备 Spec 声明的能力。

    返回 dict：
      action: ``allow`` | ``block`` | ``fallback_issue``
      reason: 机读原因码
      target_repo / target_branch / source
      missing_languages / missing_modules / requirements

    语义：
    - 未声明目标实现仓（回退宿主仓）→ allow（旧场景零改动）；
    - 声明目标仓但 Spec 文本为空且场景无显式要求 → allow（无从校验，不空阻断）；
    - Spec 文本非空却提不出任何可探测要求 / 只有无法探测的描述性模块 →
      不静默放行：默认 block（``target_repo_requirements_unverified``），配置
      ``mismatch_action=fallback_issue`` 时回退 issue 补配置；
    - requirement 全部存在 → allow；
    - 任一缺失 / 探测失败 → fail-closed：默认 block，配置
      ``mismatch_action=fallback_issue`` 时回退 issue 补配置。
    """
    ctx = context or resolve_dispatch_context(repo_key, issue_number, scene_id)
    opts = ctx.get("options") or {}
    target = ctx.get("target") or {}
    host = str(repo_key or "").strip()
    if not target.get("repo_key") or target.get("repo_key") == host:
        return _action_allow(host, target)

    scene_reqs = _scene_requirements(opts)
    spec_reqs = extract_spec_requirements(spec_text)
    reqs = merge_requirements(scene_reqs, spec_reqs)
    descriptive = list(spec_reqs.get("descriptive_modules") or [])
    # QA 复审（Issue #6101）：目标仓已声明且 Spec 文本非空，却未提取到任何
    # 可探测要求也无可推导描述 → 不能静默 allow（真实平台 Spec 形态曾落此类）。
    spec_present = bool(_normalize_spec_newlines(spec_text).strip())
    if not reqs["languages"] and not reqs["modules"]:
        if descriptive or spec_present:
            mismatch_action = str(opts.get("mismatch_action") or "block").strip().lower()
            action = ("fallback_issue"
                      if mismatch_action in ("fallback", "fallback_issue", "reissue")
                      else "block")
            reason = ("target_repo_fallback_issue" if action == "fallback_issue"
                      else "target_repo_requirements_unverified")
            return {
                "action": action, "reason": reason,
                "target_repo": target["repo_key"],
                "target_branch": target.get("branch") or "",
                "source": target.get("source") or _SOURCE_SCENE,
                "missing_languages": [], "missing_modules": [],
                "requirements": {**reqs, "descriptive_modules": descriptive,
                                 "spec_unparsed": spec_present and not descriptive},
                "unverified_modules": descriptive,
            }
        return {**_action_allow(host, target), "reason": "no_requirements",
                "requirements": reqs}

    test_file = probe or _default_probe()
    ref = target.get("branch") or ""
    module_roots = _module_root_candidates(reqs["modules"])
    missing_langs = [lang for lang in reqs["languages"]
                     if not _probe_language(test_file, target["repo_key"], ref, lang,
                                            module_roots)]
    missing_mods = [mod for mod in reqs["modules"]
                    if not _probe_module(test_file, target["repo_key"], ref, mod)]

    base = {
        "target_repo": target["repo_key"],
        "target_branch": ref,
        "source": target.get("source") or _SOURCE_SCENE,
        "missing_languages": missing_langs,
        "missing_modules": missing_mods,
        "requirements": {**reqs, "descriptive_modules": descriptive},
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
    """把目标实现仓并入 linked_repos（供既有 worktree 初始化链路复用）。

    目标条目必须带 ``target: True``：worker/direct 的开工前置 ``target_linked_repos_from_env``
    只认该标记来物化目标仓 worktree 并按仓签发凭据；仅写 ``role`` 会让目标仓落进普通
    关联仓分支（无目标前置、无可用凭据），跨仓任务仍在会话仓开工（Issue #6471）。
    """
    items = [dict(x) for x in (linked_repos or []) if isinstance(x, dict)]
    repo = str((target or {}).get("repo_key") or "").strip()
    if not repo or repo == str(host_repo_key or "").strip():
        return items
    for item in items:
        if str(item.get("repo_key") or "").strip() == repo:
            item["target"] = True
            item.setdefault("role", "target")
            if not item.get("branch") and (target or {}).get("branch"):
                item["branch"] = target["branch"]
            return items
    entry = {"repo_key": repo, "branch": str((target or {}).get("branch") or ""),
             "target": True, "role": "target"}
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


def augment_and_inject_target(repo_key: str, issue_id="", agent_type: str = "",
                              env_extra: dict | None = None, linked_repos=None,
                              scene_id: str = "", context: dict | None = None) -> dict:
    """单一 helper：resolve → augment linked_repos → inject env（三入口共用）。

    收敛 event_pipeline / direct_executor / webhook 三处近似重复的
    resolve→augment→inject 逻辑（Issue #6101 QA 复审）。

    返回 ``{"linked_repos", "target", "degraded"}``：
    - coding 才注入 ``GRAPE_TARGET_REPO*``（其它 agent 仅并入 linked_repos）；
    - 处理异常不阻断派发，但在 ``degraded`` 与 ``env_extra[GRAPE_TARGET_REPO_DEGRADED]``
      打显式降级标记（fail-open 可观测，不再静默）。
    """
    linked = [dict(x) for x in (linked_repos or []) if isinstance(x, dict)]
    degraded: dict = {}
    try:
        ctx = context or resolve_dispatch_context(repo_key, issue_id, scene_id)
        target = ctx.get("target") or {"repo_key": repo_key, "branch": "",
                                       "source": _SOURCE_HOST}
        linked = augment_linked_repos_with_target(linked, target, repo_key)
        if agent_type == "coding" and isinstance(env_extra, dict):
            inject_target_repo_env(env_extra, repo_key, target)
        return {"linked_repos": linked, "target": target, "degraded": degraded}
    except Exception as exc:  # noqa: BLE001 - 注入失败降级，标记后继续派发
        _marker = f"target_repo_inject_failed: {exc}"
        degraded["target_repo"] = _marker
        if isinstance(env_extra, dict):
            env_extra["GRAPE_TARGET_REPO_DEGRADED"] = _marker
        log.warning(f"target_repo inject degraded repo={repo_key} "
                    f"agent={agent_type}: {exc}")
        return {"linked_repos": linked,
                "target": {"repo_key": repo_key, "branch": "", "source": _SOURCE_HOST},
                "degraded": degraded}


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