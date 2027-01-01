"""Issue #6101：场景「实现仓声明 + coding 派发前目标仓校验」单一实现。

背景：Issue 宿主仓是反馈/文档仓，需求真正要改的前端模块在另一个仓库，
旧链路只按宿主仓派发 coding，导致在错误工作区空跑、零 PR、回退人工。
本模块在**配置层**声明目标实现仓（含基础分支），在**派发层**校验目标仓
是否具备 Spec 声明的语言栈 / Affected Modules，不匹配则阻断（fail-closed）
或回退 issue 阶段补配置，避免「已派发但不可交付」。

设计约束（对齐仓内既有口径，避免双实现漂移）：
- 场景配置统一读 ``advanced_options``（``get_scene_advanced_options``），
  不新增 DB 列、不写迁移；旧场景无声明时回退宿主仓（向后兼容）。
- 目标仓声明按优先级取：场景 ``target_repo``（字符串或对象）> 标注
  ``target`` / ``implementation`` 角色的 ``linked_repos`` 条目 > A2A
  ``carried_context`` > Issue 正文显式字段（``目标仓库：owner/repo`` /
  ``target_repo: owner/repo``，见 ``parse_issue_target_repo``）> 宿主仓。
  ``target_repo`` 字符串支持 ``owner/repo`` / ``gitcode:owner/repo`` 并可带
  ``:branch`` 后缀，分支另取 ``target_branch`` / ``work_branch``。
- Issue 正文是外部可控输入（见 ``_issue_body_target_allowed``）：正文声明的
  目标仓仅在「与宿主仓同 org」或运营白名单 ``GRAPE_ISSUE_TARGET_ALLOWED_ORGS``
  内才并入换券授权面；否则忽略并打降级标记，不放宽授权。A2A ``carried_context``
  与场景配置是平台/运营侧可信来源，不受此限。
- 能力探测默认走 ``VcsApiClient.get_file``（marker 文件判定语言栈、
  候选文件判定模块路径），可注入 ``probe`` 便于单测，不依赖网络。

Spec 提取口径（Issue #6101）：
- 真实 Spec 的 Affected Modules 常为**中文表格/章节**描述（如「前端渲染 /
  Markdown 渲染器 / CSS / 测试」），不能只认英文源码路径；本模块按章节解析
  表格首列/bullet，中文技术词映射到可探测的语言栈（``web`` 等），并对
  「无法转成可探测要求」的描述性模块走 ``requirements_unverified``（fail-closed
  或回退 issue 提示显式配置 ``required_modules``），不再静默 ``allow``。
- 正文 URL / markdown 链接 / 普通文件名不得被当成硬模块要求（避免误阻断）。
"""
from __future__ import annotations

import os
import re

from src.kernel.config import log
from src.kernel.repo_key import (
    from_repo_key,
    parse_repo_key,
    provider_prefixes,
    to_repo_key,
)
from src.kernel.ttl_cache import TTLCache
from src.api import session_store as _api_session_store

_TARGET_ROLE_VALUES = ("target", "implementation", "impl", "实现")
_SOURCE_SCENE = "scene_target_repo"
_SOURCE_LINKED = "linked_repos"
_SOURCE_HOST = "host"
# Issue 上下文（正文 / A2A carried_context）声明的目标内容仓。
_SOURCE_ISSUE_BODY = "issue_body"
_SOURCE_CARRIED = "carried_context"

LANGUAGE_MARKERS = {
    "python": ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"),
    "javascript": ("package.json",),
    "typescript": ("package.json", "tsconfig.json"),
    "node": ("package.json",),
    "vue": ("package.json",),
    "react": ("package.json",),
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

_TECH_HINTS = (
    (re.compile(r"前端|页面|渲染|组件|样式|浏览器|css|scss|less|html|markdown|web", re.I),
     "web"),
)

_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{2,}")
_SOURCE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".go", ".java",
                ".kt", ".rs", ".php", ".rb", ".css", ".scss", ".html", ".md")
_MODULE_ROOTS = ("src/", "app/", "apps/", "lib/", "libs/", "packages/",
                 "pkg/", "tests/", "test/", "scripts/", "configs/", "config/")
_MONOREPO_ROOTS = ("apps", "app", "packages", "libs", "lib")
_MODULE_PROBE_SUFFIXES = (
    "", "/__init__.py", "/index.ts", "/index.tsx", "/index.js", "/index.jsx",
    "/index.vue", "/main.py", "/mod.rs", "/README.md", "/package.json",
)

_URL_RE = re.compile(r"https?://[^\s)<>\]}]+", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*\S)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}")
_TECH_HEADING_RE = re.compile(
    r"tech\s*stack|技术栈|语言栈|language|stack|框架|framework", re.IGNORECASE)
_MODULE_HEADING_RE = re.compile(
    r"affected\s*modules?|影响模块|涉及模块|模块清单|改动模块|影响范围|modules?",
    re.IGNORECASE)
_CHANGE_WORDS = {"修改", "新增", "删除", "重构", "变更", "可选", "改动", "modify", "add",
                 "new", "delete", "refactor", "optional", "change"}
_HEADER_WORDS = {"模块", "module", "modules", "文件", "file", "files", "路径", "path",
                 "位置", "area", "说明", "description", "改动类型", "type"}


def _norm_lang(value) -> str:
    key = str(value or "").strip().lower()
    return _LANGUAGE_ALIASES.get(key, key)


def _split_branch(value: str) -> tuple[str, str]:
    """拆分 ``<repo>[:branch]``（provider 前缀保留在 repo 内）。

    分支名可含 ``/``（``feat/issue-6101``、``release/1.0``），因此先按首个冒号
    判定 provider 前缀（冒号前无 ``/``、冒号后含 ``owner/repo`` 的 ``/``），再在
    剩余 ``owner/repo[:branch]`` 上按最后一个冒号切分支（owner/repo 段不含冒号，
    分支因而可自由含 ``/``）。
    """
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    head, sep, tail = raw.partition(":")
    if sep and "/" not in head and "/" in tail:
        repo_part, bsep, branch = tail.rpartition(":")
        if bsep and branch:
            return f"{head}:{repo_part}", branch
        return f"{head}:{tail}", ""
    if sep and "/" in head and tail:
        return head, tail
    return raw, ""


def _normalize_repo(value: str) -> str:
    """``owner/repo`` / ``gitcode:owner/repo`` / ``gitcode:owner/repo:branch`` → repo_key。

    复用 ``_split_branch`` 剥离内联分支，避免 ``gitcode:owner/repo:branch``
    被整串归一成畸形 repo_key。
    """
    repo, _branch = _split_branch(value)
    return to_repo_key(repo.strip())


# Issue 正文的目标内容仓显式字段。只认「字段名 + 分隔符 + 值」，
# 不认散文里的仓库提及——正文常在背景/参考里引用无关仓库，按散文识别会把
# 平台级修复单误判成内容任务（把被引用仓当成实现落点）。
_ISSUE_TARGET_FIELD_KEYS = (
    r"target[_\s-]?repo(?:sitory)?(?:_key)?",
    r"implementation[_\s-]?repo(?:sitory)?",
    r"target[_\s-]?content[_\s-]?repo(?:sitory)?",
    r"目标仓库", r"目标仓", r"实现仓库", r"目标内容仓", r"内容仓库",
)
_ISSUE_TARGET_FIELD_RE = re.compile(
    r"^[ \t]{0,3}(?:[-*+][ \t]+)?(?:\*\*)?(?:"
    + "|".join(_ISSUE_TARGET_FIELD_KEYS)
    + r")(?:\*\*)?[ \t]*[:：=][ \t]*(.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE)
_ISSUE_TARGET_URL_RE = re.compile(
    r"https?://(?:[^\s/]+\.)?(gitcode|github|gitee)\.com/"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=$|[/?#\s)\]}>，,。；;])",
    re.IGNORECASE)
_ISSUE_TARGET_REPO_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:([A-Za-z][A-Za-z0-9_-]*):)?"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
    r"(?::([A-Za-z0-9_./-]+))?")


def _repo_from_declared_value(value: str, default_provider: str = "") -> dict:
    """从字段值里取出 ``{repo_key}``：支持裸/带前缀 repo、URL、内联分支。

    裸 ``owner/repo`` 无 provider 前缀时继承 ``default_provider``（宿主仓平台），
    否则非 gitcode 宿主会把同平台声明误判成跨平台。
    """
    raw = str(value or "").strip().strip("`'\" ").replace("**", "")
    if not raw:
        return {}
    url = _ISSUE_TARGET_URL_RE.search(raw)
    if url:
        provider = url.group(1).lower()
        return {"repo_key": to_repo_key(f"{url.group(2)}/{url.group(3)}",
                                        provider=provider), "branch": ""}
    hit = _ISSUE_TARGET_REPO_RE.search(raw)
    if not hit:
        return {}
    provider = (hit.group(1) or "").strip().lower()
    owner, name, branch = hit.group(2), hit.group(3), (hit.group(4) or "")
    if owner.lower() in ("gitcode.com", "github.com", "gitee.com", "gitlab.com"):
        return {}
    if provider and provider not in provider_prefixes():
        provider = ""
    if not provider:
        provider = str(default_provider or "").strip().lower()
        if provider not in provider_prefixes():
            provider = ""
    return {"repo_key": to_repo_key(f"{owner}/{name}", provider=provider),
            "branch": branch}


def parse_issue_target_repo(text: str, host_repo_key: str = "") -> dict:
    """解析 Issue 正文声明的目标内容仓（Issue #6853）。

    返回 ``{"repo_key", "branch", "target", "source": "issue_body"}``（无声明返回 ``{}``）。
    只认显式字段行（``目标仓库：owner/repo`` / ``target_repo: owner/repo``），
    散文里的仓库名不作声明，避免平台级 Issue 被误判成跨仓内容任务。``host_repo_key``
    提供裸声明的默认 provider（同平台），缺省按 ``to_repo_key`` 的默认平台。
    """
    host_provider, _, _ = parse_repo_key(str(host_repo_key or ""))
    for match in _ISSUE_TARGET_FIELD_RE.finditer(str(text or "")):
        repo = _repo_from_declared_value(match.group(1), host_provider)
        if repo.get("repo_key"):
            return {"repo_key": repo["repo_key"],
                    "branch": repo.get("branch") or "",
                    "target": True, "source": _SOURCE_ISSUE_BODY}
    return {}


_ISSUE_BODY_CACHE = TTLCache(
    "issue-target-repo", ttl_provider=lambda: int(
        os.environ.get("GRAPE_ISSUE_TARGET_CACHE_S", "300") or 300))
# 失败负缓存：读不到正文（无凭据/超时/上游错误）时不钉住成功缓存，否则一次失败
# 会 TTL 内挡死恢复；但也不能每次重新同步读——换券热路径会反复付满超时并刷日志。
# 失败单独短 TTL 缓存，窗口内直接返回失败状态、不再打网络、不再刷 warning。
_ISSUE_BODY_FAIL_CACHE = TTLCache(
    "issue-target-repo-fail", ttl_provider=lambda: int(
        os.environ.get("GRAPE_ISSUE_TARGET_FAIL_CACHE_S", "60") or 60))


# 换券在认证热路径上解析目标仓，正文读取是同步网络读；认证热路径用显式短超时，
# 避免首次未预热时把 30s 读满拖住换券。派发路径非阻塞、可容忍更长超时，仍用默认值。
# 运行时读取，配置改了立即生效。
def _issue_body_auth_timeout() -> float:
    try:
        return float(os.environ.get("GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S", "5") or 5)
    except (TypeError, ValueError):
        return 5.0


def _issue_fetch_timeout_default() -> float:
    try:
        return float(
            os.environ.get("GRAPE_ISSUE_FETCH_TIMEOUT_S", "30") or 30)
    except (TypeError, ValueError):
        return 30.0

# Issue 正文是外部可控输入，正文声明的目标内容仓不能
# 无条件并入换券授权面——否则任务仓内任一可发 Issue 者都能把 bot 凭据作用域扩到
# 任意「bot 有凭据」的仓（以 bot 身份 clone/push），与 Spec 非目标「不放宽授权」
# 相悖。跨 org 的目标仓需运营在 `GRAPE_ISSUE_TARGET_ALLOWED_ORGS`（逗号分隔的
# owner / provider:owner 白名单，`*` 表示显式接受全量风险）显式登记；同平台同
# owner 默认放行，属同一信任边界内。白名单默认含内容仓所属 org（见
# `get_issue_target_allowed_orgs`），使跨 org 内容任务在默认部署即可用。
# 跨平台同名 owner 不属同一凭据主体：同 org 判定需 provider 也一致，否则必须显式
# 白名单。A2A carried_context 与场景配置是平台/运营侧可信来源，不受此限。
_ISSUE_FETCH_TIMEOUT = _issue_fetch_timeout_default()


def _issue_body_target_allowed(host_repo_key: str, target_repo_key: str) -> bool:
    _host_provider, _host_owner, _ = parse_repo_key(host_repo_key)
    _tgt_provider, _tgt_owner, _ = parse_repo_key(target_repo_key)
    _host_provider = (_host_provider or "").strip().lower()
    _tgt_provider = (_tgt_provider or "").strip().lower()
    _host_owner = (_host_owner or "").strip().lower()
    _tgt_owner = (_tgt_owner or "").strip().lower()
    if not _tgt_owner:
        return False
    if _host_owner and _tgt_provider == _host_provider and _tgt_owner == _host_owner:
        return True
    from src.kernel.config import get_issue_target_allowed_orgs
    for entry in get_issue_target_allowed_orgs():
        _entry = str(entry or "").strip().lower()
        if not _entry:
            continue
        if _entry == "*":
            return True
        if ":" in _entry:
            _e_provider, _, _e_owner = _entry.partition(":")
            if _e_provider.strip() == _tgt_provider and _e_owner.strip() == _tgt_owner:
                return True
        elif _entry == _tgt_owner:
            return True
    return False


def fetch_issue_body(repo_key: str, issue_number, timeout: float = 30.0,
                     status: dict | None = None) -> str:
    num = str(issue_number or "").lstrip("#").strip()
    if not num.isdigit() or not str(repo_key or "").strip():
        return ""
    key = (str(repo_key), num)
    try:
        cached = _ISSUE_BODY_CACHE.get(key)
        if cached is not None:
            if isinstance(status, dict):
                status["cached"] = True
            return cached
    except Exception:
        pass
    try:
        failed = _ISSUE_BODY_FAIL_CACHE.get(key)
        if failed:
            if isinstance(status, dict):
                status["error"] = str(failed)
                status["cached"] = True
            return ""
    except Exception:
        pass

    def _remember_failure(reason: str) -> str:
        try:
            _ISSUE_BODY_FAIL_CACHE.set(key, reason)
        except Exception:
            pass
        return reason

    try:
        from src.domains.runtime.vcs.api_client import create_client
        data = create_client(repo_key).get_issue(int(num), timeout=timeout)
    except Exception as exc:
        _err = _remember_failure(f"read_failed: {exc}")
        if isinstance(status, dict):
            status["error"] = _err
        log.warning(f"issue target: read issue body failed "
                    f"repo={repo_key} issue=#{num}: {exc}")
        return ""
    body = ""
    if isinstance(data, dict) and "error" not in data:
        body = str(data.get("body") or data.get("description") or "")
    elif isinstance(data, dict):
        _err = _remember_failure(
            f"upstream: {data.get('error') or data.get('detail') or ''}")
        if isinstance(status, dict):
            status["error"] = _err
        log.warning(f"issue target: read issue body got upstream error "
                    f"repo={repo_key} issue=#{num}: {data.get('error') or data.get('detail')}")
        return ""
    try:
        _ISSUE_BODY_CACHE.set(key, body)
    except Exception:
        pass
    return body


def _normalize_spec_newlines(text: str) -> str:
    raw = str(text or "")
    return (raw.replace("\\r\\n", "\n")
               .replace("\\n", "\n")
               .replace("\\r", "\n"))


def _clean_spec_text(text: str) -> str:
    text = _URL_RE.sub(" ", str(text or ""))
    return _MD_LINK_RE.sub(r"\1", text)


def _split_sections(text: str) -> list[tuple[str, list[str]]]:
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
    if tok.startswith(_MODULE_ROOTS):
        return True
    if "/" in tok and tok.endswith(_SOURCE_EXTS):
        return True
    if allow_bare_file and "/" not in tok and tok.endswith(_SOURCE_EXTS):
        return True
    return False


def _module_token_from_cell(cell: str) -> str:
    clean = cell.replace("**", "").replace("`", "").strip()
    clean = clean.strip("|").strip()
    m = _PATH_TOKEN_RE.search(clean)
    return (m.group(0).strip().strip(".:/-") if m else "")


def _is_descriptive_entry(cell: str) -> bool:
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
            if in_tech or re.search(r"语言栈|技术栈|tech\s*stack|language|框架|stack",
                                    line, re.IGNORECASE):
                for lang in _match_langs(line, include_hints=in_tech):
                    _add_lang(lang)
            if in_modules:
                for lang in _match_langs(line, include_hints=True):
                    _add_lang(lang)
                _parse_module_line(line, _add_module, _add_descriptive)
            else:
                for tok in _PATH_TOKEN_RE.findall(line):
                    tok = tok.strip().strip(".:/-")
                    if _looks_like_module_path(tok, allow_bare_file=False):
                        _add_module(tok)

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
        tok = _module_token_from_cell(stripped)
        if tok and _looks_like_module_path(tok, allow_bare_file=True):
            add_module(tok)
        return
    tok = _module_token_from_cell(bullet)
    if tok and _looks_like_module_path(tok, allow_bare_file=True):
        add_module(tok)
        return
    if _is_descriptive_entry(bullet):
        add_descriptive(bullet)


def merge_requirements(scene_reqs: dict | None, spec_reqs: dict | None) -> dict:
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


def resolve_issue_scene_binding(repo_key: str, issue_id: str = "") -> tuple[str, int]:
    if issue_id:
        scene, uid = _api_session_store.get_issue_scene(repo_key, issue_id)
        return str(scene or ""), int(uid or 0)
    return str(_api_session_store.resolve_scene_id(repo_key, "") or ""), 0


def resolve_dispatch_context(repo_key: str, issue_number="", scene_id: str = "",
                             issue_body: str = "", carried: dict | None = None,
                             issue_fetch_timeout: float = _ISSUE_FETCH_TIMEOUT) -> dict:
    """一次性解析 scene_id + advanced_options + 目标仓（QA 复审：收敛重复读）。

    目标仓优先级：场景显式声明 > A2A ``carried`` 声明 > Issue 正文显式声明 > 宿主仓。
    场景配置是运营显式配置，优先于单条 Issue 的声明；Issue 声明只在场景未声明时
    生效（Issue #6853：跨仓内容任务的目标内容仓随 Issue 下发，不必先改场景配置）。
    无场景会话不解析正文声明（无场景即无其来源，认证热路径不为无关会话读正文）；
    ``carried`` 是平台侧可信来源，不受场景限制。
    返回 ``{"scene_id", "options", "target", "degraded"}``；读取失败时降级为空选项 +
    宿主仓，``degraded`` 携带可观测的降级原因（正文读失败 / 声明不受信）。
    """
    host = str(repo_key or "").strip()
    _sid = str(scene_id or "").strip()
    opts: dict = {}
    if not _sid:
        try:
            _sid = str(_api_session_store.resolve_scene_id(host, issue_number) or "")
        except Exception as exc:
            log.warning(f"target_repo: resolve scene failed repo={host} "
                        f"issue=#{issue_number}: {exc}")
            _sid = ""
    if _sid:
        try:
            opts = _api_session_store.get_scene_advanced_options(host, _sid) or {}
        except Exception as exc:
            log.warning(f"target_repo: read scene advanced_options failed "
                        f"repo={host} scene={_sid}: {exc}")
            opts = {}
    target = _target_from_opts(host, opts)
    degraded: dict = {}
    if target.get("source") == _SOURCE_HOST:
        declared, _deg = _declared_target(
            host, issue_number, issue_body, carried,
            issue_fetch_timeout=issue_fetch_timeout,
            allow_issue_body=bool(_sid))
        if declared.get("repo_key"):
            target = declared
        if _deg:
            degraded["target_repo"] = _deg
    return {"scene_id": _sid, "options": opts, "target": target,
            "degraded": degraded}


def _declared_target(host: str, issue_number, issue_body: str,
                     carried: dict | None, issue_fetch_timeout: float = _ISSUE_FETCH_TIMEOUT,
                     allow_issue_body: bool = True) -> tuple[dict, str]:
    """场景未声明时的 Issue 级目标仓：carried_context 优先，其次 Issue 正文。

    返回 ``(target, degraded)``：``degraded`` 非空表示目标仓回退宿主仓是因正文不
    可用（读取失败或声明不受信），供调用方打 ``GRAPE_TARGET_REPO_DEGRADED``；正常
    无声明时为空串。``allow_issue_body=False``（无场景）时不读正文——无场景即无
    正文声明进入授权的来源，派发与换券两条链路因此保持同一口径；carried_context
    是平台侧可信来源，不受此限。
    """
    if isinstance(carried, dict) and str(carried.get("repo_key") or "").strip():
        repo = to_repo_key(str(carried["repo_key"]).strip())
        if repo and repo != host:
            return ({"repo_key": repo, "branch": str(carried.get("branch") or ""),
                     "source": _SOURCE_CARRIED}, "")
    if not allow_issue_body:
        return ({}, "")
    _status: dict = {}
    body = issue_body if issue_body else fetch_issue_body(
        host, issue_number, timeout=issue_fetch_timeout, status=_status)
    parsed = parse_issue_target_repo(body, host) if body else {}
    if parsed.get("repo_key") and parsed["repo_key"] != host:
        if not _issue_body_target_allowed(host, parsed["repo_key"]):
            log.warning(f"issue target: declared repo not trusted, ignored "
                        f"host={host} target={parsed['repo_key']}")
            return ({}, f"issue_body_repo_untrusted: {parsed['repo_key']}")
        return (parsed, "")
    if _status.get("error") and not issue_body:
        return ({}, f"issue_body_read_failed: {_status['error']}")
    return ({}, "")


def resolve_target_repo(repo_key: str, scene_id: str = "", issue_number="",
                        carried: dict | None = None) -> dict:
    """解析目标实现仓：场景显式 > A2A/Issue 声明 > 宿主仓。

    本函数是换券认证热路径的唯一入口，正文读取用显式短超时
    （``GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S``，默认 5s），避免首次未预热时把
    同步网络读满 30s 拖住换券。解析异常回退宿主仓，绝不放宽授权。
    """
    host = str(repo_key or "").strip()
    try:
        return resolve_dispatch_context(
            host, issue_number, scene_id, carried=carried,
            issue_fetch_timeout=_issue_body_auth_timeout())["target"]
    except Exception as exc:  # noqa: BLE001 - 解析失败回退宿主仓（授权不放宽）
        log.warning(f"resolve_target_repo failed repo={host} "
                    f"issue={issue_number}: {exc}")
        return {"repo_key": host, "branch": "", "source": _SOURCE_HOST}


def _default_probe():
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
        except Exception as exc:
            log.debug(f"target_repo probe {repo_key}:{ref}:{path} failed: {exc}")
            hit = False
        path_cache[_key] = hit
        return hit
    return test_file


def _module_root_candidates(modules) -> list[str]:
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
    items = [dict(x) for x in (linked_repos or []) if isinstance(x, dict)]
    repo = str((target or {}).get("repo_key") or "").strip()
    if not repo or repo == str(host_repo_key or "").strip():
        return items
    for item in items:
        if str(item.get("repo_key") or "").strip() == repo:
            if not item.get("target") and not item.get("role"):
                item["role"] = "target"
            item["target"] = True
            if not item.get("branch") and (target or {}).get("branch"):
                item["branch"] = target["branch"]
            return items
    entry = {"repo_key": repo, "branch": str((target or {}).get("branch") or ""),
             "target": True, "role": "target"}
    items.append(entry)
    return items


def inject_target_repo_env(env: dict, repo_key: str, target: dict | None) -> None:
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
      打显式降级标记（fail-open 可观测，不再静默）；
    - 正文读取失败 / 正文声明不受信回退宿主仓也在 ``ctx["degraded"]`` 里，一并
      落到 ``GRAPE_TARGET_REPO_DEGRADED``，静默回退可见。
    """
    linked = [dict(x) for x in (linked_repos or []) if isinstance(x, dict)]
    degraded: dict = {}
    try:
        ctx = context or resolve_dispatch_context(repo_key, issue_id, scene_id)
        degraded = dict(ctx.get("degraded") or {})
        target = ctx.get("target") or {"repo_key": repo_key, "branch": "",
                                       "source": _SOURCE_HOST}
        linked = augment_linked_repos_with_target(linked, target, repo_key)
        if agent_type == "coding" and isinstance(env_extra, dict):
            inject_target_repo_env(env_extra, repo_key, target)
        _deg_marker = str(degraded.get("target_repo") or "").strip()
        if _deg_marker and isinstance(env_extra, dict):
            env_extra["GRAPE_TARGET_REPO_DEGRADED"] = _deg_marker
        return {"linked_repos": linked, "target": target, "degraded": degraded}
    except Exception as exc:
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
    num = str(issue_number or "").lstrip("#").strip()
    if not num or not str(repo_key or "").strip():
        return ""
    try:
        from src.domains.runtime.vcs.api_client import create_client
        comments = create_client(repo_key).list_issue_comments(int(num)) or []
    except Exception as exc:
        log.warning(f"target_repo gate: read issue comments failed "
                    f"repo={repo_key} issue=#{num}: {exc}")
        return ""
    best = ""
    for c in comments:
        body = str((c or {}).get("body") or "")
        if "## Affected Modules" in body or "Affected Modules" in body:
            best = body
    return best