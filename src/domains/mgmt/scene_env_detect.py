from __future__ import annotations

import hashlib
import os
import json
import logging
import re
import threading
from collections import OrderedDict

log = logging.getLogger("grape.scene_env_detect")

_PLATFORM_PREFIX = ("GRAPE_", "BOT_", "USER_", "DEVOPS_", "REPO_", "HUAWEICLOUD_SDK_")
_PLATFORM_EXACT = {
    "ORG_ISSUE_NUMBER", "DISPATCH_ID", "REPO_KEY", "REPO_IDENTITY_SOURCE",
    "GRAPE_ISSUE_ID", "GRAPE_ORG_ID", "ORG_ID", "CODEOWNERS", "ACCOUNT",
    "ISSUE_NUMBER", "PR_NUMBER", "AGENT_NAME", "BOT_USERNAME",
    "WORK_BRANCH", "ISSUE_ID", "SCENE_ID",
}

_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _is_platform(name: str) -> bool:
    n = (name or "").strip()
    if not n:
        return True
    if n in _PLATFORM_EXACT or n.startswith(_PLATFORM_PREFIX):
        return True
    try:
        from src.kernel.scene_custom_env import is_reserved_name
        return bool(is_reserved_name(n))
    except Exception:
        return False


_ROW_RE = re.compile(r"(?m)^\s*\|\s*`?([A-Z][A-Z0-9_]{2,})`?\s*\|\s*([^|\n]{0,80})")
_ASSIGN_RE = re.compile(r"(?m)^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})=")
_REF_RE = re.compile(r"\{\{\s*([A-Z][A-Z0-9_]{2,})\s*\}\}|\$\{([A-Z][A-Z0-9_]{2,})\}|\$([A-Z][A-Z0-9_]{2,})\b")
_PROSE_RE = re.compile(
    r"(?:name\s*=\s*`?([A-Z][A-Z0-9_]{2,})`?"
    r"|自定义配置[^\n]{0,40}?`([A-Z][A-Z0-9_]{2,})`"
    r"|(?:请填写|需要配置|必填|需配置)[^\n]{0,30}?`([A-Z][A-Z0-9_]{2,})`)"
)


def recall_candidates(text: str, *, include_platform: bool = True, limit: int = 80) -> dict[str, str]:
    cands: dict[str, str] = {}
    for m in _ROW_RE.finditer(text or ""):
        cands.setdefault(m.group(1), m.group(2).strip()[:40])
    for m in _PROSE_RE.finditer(text or ""):
        cands.setdefault(m.group(1) or m.group(2) or m.group(3), "")
    for m in _REF_RE.finditer(text or ""):
        cands.setdefault(m.group(1) or m.group(2) or m.group(3), "")
    for m in _ASSIGN_RE.finditer(text or ""):
        cands.setdefault(m.group(1), "")
    if not include_platform:
        cands = {k: v for k, v in cands.items() if not _is_platform(k)}
    return dict(list(cands.items())[:limit])


_PROMPT = """你是 Grape 平台的「场景自定义配置审查器」。
给定一个技能文档的候选变量与相关原文片段，判断哪些变量属于「用户必须在场景自定义配置里手工提供」的项。

保留（true）：
- 用户必须提供的业务参数/凭据（AK/SK、token、密码、主机 IP、外部服务地址、业务开关等）；
- 文档明确要求在「场景自定义配置」里添加的变量；
- 无默认值、无法由平台注入或其它变量派生的输入。

丢弃（false）：
- 平台注入变量（GRAPE_*/REPO_*/ACCOUNT/ISSUE_NUMBER/PR_NUMBER/AGENT_NAME/BOT_*/USER_*/DEVOPS_*/HUAWEICLOUD_SDK_*）；
- 脚本内部赋值、临时变量、从命令输出解析的值；
  例：`APP_ARCH`（uname 判断）、`DL_URL`（由 APP_ARCH 拼接）、`HC_PROFILE`（task-$$）、
  `ECS_IP`（从 `hc ECS ListServersDetails` 输出取得）都属于这一类，不是用户输入；
- 有明确默认值且可选的环境变量；
- 示例数据里的变量；
- 枚举取值（机型/资源规格/区域代码/状态值）不是变量名。

每条保留项必须给出「填什么」的提示（fill），用于输入框占位文案：
- 名词短语，不超过 22 个汉字；
- 不带「请填入：」前缀，不编造具体值（AK/IP/密钥都不许编）；
- 示例：HUAWEI_AK → 华为云 Access Key（AK）；ECS_IP → 云服务器公网 IP。

对每个候选判定归属类别：
- required：用户必须在场景自定义配置里手工提供（上面的规则）；
- platform：平台自动注入（GRAPE_*/REPO_*/ACCOUNT/ISSUE_NUMBER/PR_NUMBER/AGENT_NAME/BOT_*/USER_*/DEVOPS_*/HUAWEICLOUD_SDK_* 等）；
- internal：脚本内部赋值、临时变量、命令输出解析的值；
- optional：有默认值、可选项。

每条 required 还要给出示例值（example）：
- 只写格式/典型值，便于用户照着填；严禁编造真实密钥；
- 例：HUAWEI_AK → 「20 位 AK 字符串」；ECS_IP → 「203.0.113.10」；BLOG_HOST → 「http://blog.example.com」；
- 不确定就写「按控制台/文档格式填写」。

必须只输出 JSON：
{"required":[{"name":"VAR","fill":"不超过22字的填写提示","example":"不超过24字的示例或格式"}],
 "other":[{"name":"VAR","kind":"platform|internal|optional","why":"不超过12字"}]}
没有 required 就输出 {"required":[],"other":[...]}，不得返回空内容。"""


def _chat(prompt: str, stats: dict | None = None) -> str:
    import time as _time

    stats = stats if isinstance(stats, dict) else {}
    _t0 = _time.monotonic()
    try:
        from src.kernel.llm import AI_FILL_MAX_TOKENS, chat_completion

        out = chat_completion(prompt, max_tokens=AI_FILL_MAX_TOKENS, temperature=0.0,
                              timeout=_LLM_TIMEOUT_SECONDS,
                              caller="scenes.custom_env_detect")
    except Exception:
        _bump(stats, "llm_errors")
        raise
    _bump(stats, "llm_calls")
    stats["llm_ms"] = stats.get("llm_ms", 0) + int((_time.monotonic() - _t0) * 1000)
    stats.setdefault("model", "platform")
    log.info("custom-env detect: llm duration_ms=%s out_chars=%s",
             int((_time.monotonic() - _t0) * 1000), len(out or ""))
    return out


_CACHE_VERSION = 32
_MAX_WORKERS = 4
_SKIPPED_LIMIT = 40
_DECLARED_FILL_MAX = 40
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_EXAMPLE_HINTS_EN = {
    "HUAWEI_AK": "20-char AK string", "HUAWEI_SK": "40-char SK string",
    "HUAWEICLOUD_SDK_AK": "Huawei Cloud SDK AK", "HUAWEICLOUD_SDK_SK": "Huawei Cloud SDK SK",
    "BLOG_HOST": "http(s)://host", "DEPLOY_PORT": "e.g. 8080",
    "DEPLOY_APP_NAME": "app name (defaults to repo name)",
    "ARTIFACT_SOURCE": "artifact source (defaults to git)",
    "GIT_REPO_URL": "repository clone URL",
    "OUTPUT_DIR": "build output directory",
    "DEPLOY_PATH": "deployment target directory",
    "BUILD_COMMAND": "build command",
    "AI_MODELS_IMAGE_URL": "model service URL",
    "AI_MODELS_IMAGE_MODEL": "model name",
    "AI_MODELS_IMAGE_KEY": "model service key",
}
# ── 五源 ──────────────────────────────────────────────
# 来源1 (POSIX/标准文档): 无直接 POSIX 对应；LLM 调用超时属应用层策略
# 来源2 (行为验证): tests/api/test_scene_custom_env_detect.py 验证 LLM 超时行为
# 来源3 (env 覆盖可调): GRAPE_CUSTOM_ENV_DETECT_TIMEOUT，未设→默认 60
# 来源4 (业务上下文): 场景自定义配置识别为短时 LLM 调用，60s 超时兼顾响应与不阻塞
# 来源5 (类比标准库): requests 默认无超时；httpx 默认 5s；60s 对 LLM 调用合理
# 已定案 — 有值默认 60 + env 覆盖
_LLM_TIMEOUT_SECONDS = int(os.environ.get("GRAPE_CUSTOM_ENV_DETECT_TIMEOUT", "60"))
_CACHE_MAX = 256
_JOBS: "OrderedDict[str, dict]" = OrderedDict()
# ── 五源 ──────────────────────────────────────────────
# 来源1 (POSIX/标准文档): 无直接 POSIX 对应；并发任务上限属应用层调度决策
# 来源2 (行为验证): tests/api/test_scene_custom_env_detect.py 验证 _JOBS_MAX=6 对并发识别任务的裁剪行为
# 来源3 (env 覆盖可调): GRAPE_CUSTOM_ENV_DETECT_JOBS_MAX，未设→默认 6
# 来源4 (业务上下文): 场景自定义配置识别为短时 LLM 调用，6 并发兼顾吞吐与后端限流
# 来源5 (类比标准库): concurrent.futures.ThreadPoolExecutor max_workers 常取 CPU*2~4，6 在 2~4 核区间合理
# 已定案 docs/issue-6890/pending-values.md — 有值默认 6 + env 覆盖
_JOBS_MAX = int(os.environ.get("GRAPE_CUSTOM_ENV_DETECT_JOBS_MAX", "6"))
# ── 五源 ──────────────────────────────────────────────
# 来源1 (POSIX/标准文档): 无直接 POSIX 对应；TTL 属应用层缓存策略
# 来源2 (行为验证): tests/api/test_scenes_custom_env_routes.py 验证 _JOB_TTL_SECONDS=600 对过期判定的行为
# 来源3 (env 覆盖可调): GRAPE_CUSTOM_ENV_DETECT_JOB_TTL，未设→默认 600
# 来源4 (业务上下文): 识别结果 10 分钟内可复用，超时重识别成本可控
# 来源5 (类比标准库): functools.lru_cache 无 TTL；cachetools.TTLCache 典型默认 300~600s
# 已定案 docs/issue-6890/pending-values.md — 有值默认 600 + env 覆盖
_JOB_TTL_SECONDS = int(os.environ.get("GRAPE_CUSTOM_ENV_DETECT_JOB_TTL", "600"))
# ── 五源 ──────────────────────────────────────────────
# 来源1 (POSIX/标准文档): 无直接 POSIX 对应；墓碑窗口属应用层缓存内部策略
# 来源2 (行为验证): tests/api/test_scenes_custom_env_routes.py 验证 _JOB_TOMBSTONE_SECONDS=2 对 expired/剪枝时机的行为
# 来源3 (env 覆盖可调): GRAPE_CUSTOM_ENV_DETECT_TOMBSTONE_SECONDS，未设→默认 2
# 来源4 (业务上下文): 过期后 2s 墓碑窗口，使 expired 查询有短暂缓冲再剪枝
# 来源5 (类比标准库): django 缓存墓碑默认数秒；redis TTL+grace 常取 1~5s
# 已定案 docs/issue-6890/pending-values.md — 有值默认 2 + env 覆盖
_tombstone_raw = os.environ.get("GRAPE_CUSTOM_ENV_DETECT_TOMBSTONE_SECONDS", "2")
_JOB_TOMBSTONE_SECONDS = int(_tombstone_raw)
#墓碑窗口内 expired 仍可查；TTL+墓碑窗口后才剪枝
_JOB_PRUNE_AFTER_SECONDS = _JOB_TTL_SECONDS + _JOB_TOMBSTONE_SECONDS
DETECT_JOB_TTL_SECONDS = _JOB_TTL_SECONDS

JOB_STATE_OK = "ok"
JOB_STATE_NOT_FOUND = "not_found"
JOB_STATE_FORBIDDEN = "forbidden"
JOB_STATE_EXPIRED = "expired"
_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_STATS_LOCK = threading.Lock()
_LINE_TRUNC = 150
_CTX_TRUNC = 220
_FILL_MAX = 26
_EXAMPLE_MAX = 30
_LLM_RETRIES = 2



def _bump(stats: dict, key: str, n: int = 1) -> None:
    with _STATS_LOCK:
        stats[key] = stats.get(key, 0) + n

def _judge(text: str, cands: dict[str, str], *, skill_label: str = "", stats: dict | None = None, lang: str = "zh") -> dict:
    if not cands:
        return {"required": [], "demoted": []}

    lines_by_name: dict[str, list[str]] = {k: [] for k in cands}
    for line in (text or "").splitlines():
        for name in cands:
            if name in line:
                lines_by_name[name].append(line.strip()[:_LINE_TRUNC])

    def _ask(names: list[str]) -> dict:
        block = []
        for nm in names:
            hint = cands.get(nm) or ""
            ctx = " / ".join(lines_by_name.get(nm, [])[:2])[:_CTX_TRUNC]
            block.append(f"- {nm}" + (f"（{hint}）" if hint else "") + (f" | 原文：{ctx}" if ctx else ""))
        _lang_line = ("填写提示语言：中文（不超过 22 个汉字）。" if str(lang).lower().startswith("zh")
                      else "Fill hint language: English (max 22 characters, no Chinese).")
        prompt = _PROMPT + "\n\n" + _lang_line + "\n候选清单（必须逐条判定，不能遗漏）：\n" + "\n".join(block) + \
                 "\n\n输出里 required 与 other 的 name 必须覆盖上面每一个候选。"
        raw = ""
        for _ in range(_LLM_RETRIES):
            try:
                raw = _chat(prompt, stats)
                if raw:
                    break
            except Exception as exc:
                log.warning("custom-env detect: llm failed skill=%s err=%s", skill_label, exc)
        m = re.search(r"\{.*\}", raw or "", re.S)
        try:
            return json.loads(m.group(0)) if m else {}
        except Exception:
            log.warning("custom-env detect: non-json skill=%s raw=%s", skill_label, (raw or "")[:120])
            try:
                simple = _chat(prompt.split("候选清单")[0] +
                               "\n\n候选清单：\n" + "\n".join(block) +
                               "\n\n只输出 {\"required\":[{\"name\",\"fill\",\"example\"}]}，省略 other。", stats)
                m2 = re.search(r"\{.*\}", simple or "", re.S)
                return json.loads(m2.group(0)) if m2 else {}
            except Exception:
                return {}

    data = _ask(list(cands))
    required: list[dict] = []
    seen: set[str] = set()

    def _collect(d: dict) -> None:
        for item in d.get("required") or d.get("keep") or []:
            name = str((item or {}).get("name") or "").strip()
            if not name or name in seen or not _NAME_RE.match(name):
                continue
            if name not in cands:
                continue
            seen.add(name)
            fill = str(item.get("fill") or "").strip()[:_FILL_MAX] or (_FILL_HINTS.get(name) or (None, f"{name} 的值"))[1]
            example = str(item.get("example") or "").strip()[:_EXAMPLE_MAX] or _EXAMPLE_HINTS.get(name, "")
            required.append({"name": name, "fill": fill, "example": example,
                             "placeholder": fill})

    _collect(data)
    classified = {str((i or {}).get("name") or "").strip() for i in (data.get("required") or []) + (data.get("other") or [])}
    missing = [nm for nm in cands if nm not in classified]
    if missing:
        _collect(_ask(missing))
    return {"required": required, "demoted": []}



def _classify_other(text: str, cands: dict[str, str], required_names: set[str], lang: str = "zh") -> list[dict]:
    assigned = {m.group(1) for m in _ASSIGN_RE.finditer(text or "")}
    out: list[dict] = []
    for name in cands:
        if name in required_names:
            continue
        if _is_platform(name):
            out.append({"name": name, "kind": "platform", "why": ("injected by platform" if not str(lang).lower().startswith("zh") else "平台注入")})
        elif name in assigned:
            out.append({"name": name, "kind": "internal",
                        "why": ("assigned/derived inside the script" if not str(lang).lower().startswith("zh")
                                else "脚本内赋值/派生")})
        else:
            out.append({"name": name, "kind": "internal",
                        "why": ("internal value read by the script" if not str(lang).lower().startswith("zh")
                                else "脚本读取的内部值")})
    return out


def _resolve_skill_id_by_name(name: str, user_id=None) -> int:
    nm = (name or "").strip()
    if not nm:
        return 0
    try:
        from src.domains.runtime import public as rt_skills
        row = rt_skills.read_one_any("skill_detail_by_name", (nm, str(user_id or "")))
        if row:
            return int(row[7] or 0)
    except Exception as exc:
        log.warning("custom-env detect: resolve skill name failed name=%s err=%s", nm, exc)
    return 0


def _key_in_contract(content: str, key: str) -> bool:
    if not content or not key:
        return False
    if re.search(r"(?m)^\s*\|[^\n]*`" + re.escape(key) + r"`", content):
        return True
    if re.search(r"(?m)^\s*\|\s*`?" + re.escape(key) + r"`?\s*\|", content):
        return True
    if re.search(r"(?m)^\s*(?:export\s+)?" + re.escape(key) + r"\s*=", content):
        return True
    if re.search(r"\$\{?" + re.escape(key) + r"\b", content):
        return True
    if re.search(r"name\s*=\s*`?" + re.escape(key) + r"`?", content):
        return True
    return False

def _iter_scene_skills(scene_id: str, repo_key: str, user_id=None) -> list[tuple[int, str]]:
    from src.domains.mgmt.pipeline_config import get_pipeline_config

    cfg = get_pipeline_config(scene_id, repo_key, use_cache=False) or {}
    nodes = cfg.get("nodes") or []
    seen: dict[int, str] = {}
    valid_agents = {"vod", "issue", "coding", "qa", "sre"}
    for node in nodes:
        try:
            sid = int((node or {}).get("skill_id") or 0)
        except (TypeError, ValueError):
            sid = 0
        if not sid:
            sid = _resolve_skill_id_by_name(str((node or {}).get("skill") or ""), user_id)
        if not sid:
            log.warning("custom-env detect: node without resolvable skill scene=%s node=%s skill=%s",
                        scene_id, (node or {}).get("id"), (node or {}).get("skill"))
            continue
        tag = str((node or {}).get("tag") or (node or {}).get("id") or "").strip().lower()
        agent = tag if tag in valid_agents else ""
        if sid not in seen or (not seen[sid] and agent):
            seen[sid] = agent or seen.get(sid, "")
    return [(sid, agent) for sid, agent in seen.items()]


def _skill_text(skill_id: int) -> tuple[str, str, str]:
    from src.domains.runtime import public as rt_skills

    row = rt_skills.read_one_any("skill_detail_by_id", (int(skill_id),))
    if not row:
        return "", "", ""
    skill_name = str(row[0] or "")
    display = str(row[1] or skill_name)
    content = ""
    object_key = ""
    try:
        from src.domains.mgmt.user.db import get_skill_object_key
        object_key = get_skill_object_key(int(skill_id)) or ""
    except Exception:
        object_key = ""
    try:
        content = rt_skills.skill_md_content(object_key, skill_name) or ""
    except Exception as exc:
        log.debug("custom-env detect: object read skipped skill=%s err=%s", skill_id, exc)
    if not content:
        try:
            from pathlib import Path as _Path
            from src.kernel.config import SKILLS_DIR
            rel = str(row[4] or "").strip().lstrip("/")
            if rel:
                md = _Path(SKILLS_DIR) / rel / "SKILL.md"
                if md.is_file():
                    content = md.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            log.warning("custom-env detect: fallback SKILL.md read failed skill=%s err=%s", skill_id, exc)
    return display, display, content



_FILL_HINTS = {
    "HUAWEI_AK": ("huawei_cloud", "华为云 Access Key（AK）"),
    "HUAWEI_SK": ("huawei_cloud", "华为云 Secret Key（SK）"),
    "HW_ACCESS_KEY": ("huawei_cloud", "华为云 Access Key（AK）"),
    "HW_SECRET_KEY": ("huawei_cloud", "华为云 Secret Key（SK）"),
    "GITHUB_TOKEN": ("github", "GitHub 个人访问令牌"),
    "CLAWHUB_TOKEN": ("clawhub", "ClawHub API 访问令牌"),
    "BLOG_HOST": ("blog", "博客系统访问地址"),
}

_EXAMPLE_HINTS = {
    "HUAWEI_AK": "20 位 AK 字符串",
    "HUAWEI_SK": "40 位 SK 字符串",
    "HW_ACCESS_KEY": "20 位 AK 字符串",
    "HW_SECRET_KEY": "40 位 SK 字符串",
    "HUAWEICLOUD_SDK_AK": "20 位 AK 字符串",
    "HUAWEICLOUD_SDK_SK": "40 位 SK 字符串",
    "CODEARTS_CLI_AK": "码道 AK",
    "CODEARTS_CLI_SK": "码道 SK",
    "GITHUB_TOKEN": "ghp_ 开头的 40 位 token",
    "CLAWHUB_TOKEN": "ClawHub 令牌",
    "BLOG_HOST": "http://blog.example.com",
    "ECS_IP": "203.0.113.10",
    # Issue #6890：部署业务变量与模型配置缺省值的填写提示
    "DEPLOY_APP_NAME": "应用名（默认取仓库名）",
    "ARTIFACT_SOURCE": "产物来源（默认 git）",
    "GIT_REPO_URL": "仓库 clone 地址",
    "OUTPUT_DIR": "构建产物目录",
    "DEPLOY_PATH": "部署目标目录",
    "BUILD_COMMAND": "构建命令",
    "AI_MODELS_IMAGE_URL": "模型服务地址",
    "AI_MODELS_IMAGE_MODEL": "模型名",
    "AI_MODELS_IMAGE_KEY": "模型服务密钥",
}

_FILL_HINTS_EN = {
    "HUAWEI_AK": "Huawei Cloud Access Key (AK)",
    "HUAWEI_SK": "Huawei Cloud Secret Key (SK)",
    "HUAWEICLOUD_SDK_AK": "Huawei Cloud SDK Access Key",
    "HUAWEICLOUD_SDK_SK": "Huawei Cloud SDK Secret Key",
    "HW_ACCESS_KEY": "Huawei Cloud Access Key",
    "HW_SECRET_KEY": "Huawei Cloud Secret Key",
    "GITHUB_TOKEN": "GitHub access token",
    "CLAWHUB_TOKEN": "ClawHub access token",
    "VODTOKEN": "Grape user API key",
    "GITCODE_PATH": "GitCode token or token file path",
}
_CRED_KEYS = {
    "HUAWEICLOUD_SDK_AK": ("huawei_cloud", "华为云 Access Key（AK）"),
    "HUAWEICLOUD_SDK_SK": ("huawei_cloud", "华为云 Secret Key（SK）"),
    "CODEARTS_CLI_AK": ("codearts", "码道 AK"),
    "CODEARTS_CLI_SK": ("codearts", "码道 SK"),
}




def _declared_vars(skill_id: int) -> list[dict]:
    try:
        from src.domains.runtime import public as rt

        row = rt.read_one_any("skill_custom_vars_by_id", (int(skill_id),))
        data = json.loads((row[0] if row else "") or "[]")
        out = []
        for x in (data if isinstance(data, list) else []):
            if not isinstance(x, dict):
                continue
            nm = str(x.get("name") or "").strip().upper()
            if not nm or not _NAME_RE.match(nm) or _is_platform(nm):
                continue
            out.append(x)
        return out
    except Exception as exc:
        log.warning("custom-env detect: read declared custom_vars failed skill=%s err=%s", skill_id, exc)
        return []

def _skill_result(skill_id: int, agent: str, stats: dict | None = None, lang: str = "zh") -> tuple[str, list[dict], list[dict]]:
    stats = stats if isinstance(stats, dict) else {}
    _bump(stats, "skills")
    name, _display, content = _skill_text(skill_id)
    if not content:
        return name, [], []
    cache_key = (_CACHE_VERSION, skill_id, hashlib.sha1(content.encode("utf-8", "replace")).hexdigest()[:16], lang)
    _declared = _declared_vars(skill_id)
    if _declared:
        _bump(stats, "declared_hits")
        rows = []
        _zh = str(lang).lower().startswith("zh")
        for it in _declared:
            nm = str(it.get("name") or "").strip().upper()
            if not nm or not _NAME_RE.match(nm) or _is_platform(nm):
                continue
            if _zh:
                desc = str(it.get("desc") or "").strip()
                fill = desc[:_DECLARED_FILL_MAX] or _FILL_HINTS.get(nm, (None, nm))[1]
                example = str(it.get("example") or "")
            else:
                desc = str(it.get("desc_en") or "").strip()
                if not desc:
                    desc = _FILL_HINTS_EN.get(nm, "")
                fill = desc[:_DECLARED_FILL_MAX] or f"Value for {nm}"
                example = str(it.get("example_en") or "") or _EXAMPLE_HINTS_EN.get(nm, "")
            rows.append({"name": nm, "fill": fill, "example": example,
                         "placeholder": fill, "source": "declared"})
        return name, rows, []

    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
    if cached is not None:
        _bump(stats, "cache_hits")
    if cached is None:
        cands = recall_candidates(content)
        _cred_names = set(_CRED_KEYS) | set(_FILL_HINTS)
        judge_cands = {
            k: v for k, v in cands.items()
            if (k in _cred_names and _key_in_contract(content, k)) or not _is_platform(k)
        }
        _assigned = {m.group(1) for m in _ASSIGN_RE.finditer(content)}
        judge_cands = {k: v for k, v in judge_cands.items()
                       if k not in _assigned or ("{{" + k + "}}") in content
                       or (k in _cred_names and _key_in_contract(content, k))}
        if judge_cands:
            _bump(stats, "contract_hits")
        judged = _judge(content, judge_cands, skill_label=name, stats=stats, lang=lang)
        req = list(judged.get("required") or [])
        req = [r for r in req if r.get("name") and _NAME_RE.match(r["name"]) and not _is_platform(r["name"])]
        _zh = str(lang).lower().startswith("zh")
        for _r in req:
            if not _zh:
                _en = _FILL_HINTS_EN.get(_r["name"])
                _fill_now = str(_r.get("fill") or "")
                if _en:
                    _r["fill"] = _en
                elif not _fill_now or _CJK_RE.search(_fill_now):
                    _r["fill"] = f"Value for {_r['name']}"
                _r["placeholder"] = _r["fill"]
                continue
            _hint = _FILL_HINTS.get(_r["name"])
            if not _hint and _r["name"] in _CRED_KEYS:
                _hint = (None, _CRED_KEYS[_r["name"]][1])
            if _hint and (not _r.get("fill") or "的值" in str(_r.get("fill"))):
                _r["fill"] = _hint[1]
                _r["placeholder"] = _hint[1]
                _r.setdefault("example", _EXAMPLE_HINTS.get(_r["name"], ""))
        others = _classify_other(content, cands, {r["name"] for r in req}, lang)
        for d in judged.get("demoted") or []:
            if d["name"] not in {o["name"] for o in others}:
                others.append(d)
        cached = {"required": req, "other": others}
        with _CACHE_LOCK:
            _CACHE[cache_key] = cached
            _CACHE.move_to_end(cache_key)
            while len(_CACHE) > _CACHE_MAX:
                _CACHE.popitem(last=False)
    _cached_req = list(cached.get("required") or [])
    _alias_names = {r["name"] for r in _cached_req}
    _cred_alias_present = bool({"HUAWEI_AK", "HUAWEI_SK", "HW_ACCESS_KEY", "HW_SECRET_KEY"} & _alias_names)
    _have = set(_alias_names)
    for _k, (_prov, _f) in _CRED_KEYS.items():
        if _k in content and _k not in _have and _key_in_contract(content, _k):
            if _prov == "huawei_cloud" and _cred_alias_present:
                continue
            _fill = (_FILL_HINTS_EN.get(_k) if not str(lang).lower().startswith("zh") else None) \
                or _FILL_HINTS.get(_k, (None, _f))[1]
            _cached_req.append({
                "name": _k,
                "fill": _fill,
                "example": _EXAMPLE_HINTS.get(_k, ""),
                "placeholder": _fill,
                "source": "credential",
            })
            _have.add(_k)
    return name, _cached_req, list(cached.get("other") or [])


def detect(scene_id: str, repo_key: str = "", user_id=None, lang: str = "zh") -> tuple[list[dict], list[dict], dict, list[dict]]:
    if repo_key:
        try:
            from src.kernel.repo_key import to_repo_key
            repo_key = to_repo_key(repo_key) or repo_key
        except Exception as _rke:
            log.debug(f"scene env detect: repo_key normalize failed for "
                      f"{repo_key!r}, keep as-is: {_rke}")
    stats: dict = {"skills": 0, "contract_hits": 0, "llm_calls": 0, "llm_ms": 0, "cache_hits": 0}
    warnings: list[dict] = []
    items: list[dict] = []
    by_name: dict[str, dict] = {}
    skipped: list[dict] = []
    seen_skipped: set[str] = set()

    pairs = _iter_scene_skills(scene_id, repo_key, user_id)
    if not pairs:
        return items, skipped, stats, warnings

    import concurrent.futures as _cf
    results: dict[int, tuple[str, list[dict], list[dict]]] = {}
    with _cf.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(pairs))) as pool:
        futs = {pool.submit(_skill_result, sid, agent, stats, lang): (sid, agent) for sid, agent in pairs}
        for fut in _cf.as_completed(futs):
            sid, agent = futs[fut]
            try:
                results[sid] = fut.result()
            except Exception as exc:
                log.warning("custom-env detect: skill=%s failed err=%s", sid, exc)
                results[sid] = ("", [], [])

    for sid, agent in pairs:
        name, required, other = results.get(sid, ("", [], []))
        for it in required:
            row = by_name.get(it["name"])
            if row:
                if "all" in row["scope"] or not agent:
                    row["scope"] = ["all"]
                elif agent not in row["scope"]:
                    row["scope"].append(agent)
                continue
            row = {
                **it,
                "skill_id": sid,
                "skill": name,
                "scope": ["all"] if not agent else [agent],
            }
            by_name[it["name"]] = row
            items.append(row)
        for it in other:
            nm = it["name"]
            if nm in by_name or nm in seen_skipped:
                continue
            seen_skipped.add(nm)
            skipped.append({**it, "skill_id": sid, "skill": name})

    _alias_rows = {i["name"] for i in items} & {"HUAWEI_AK", "HUAWEI_SK", "HW_ACCESS_KEY", "HW_SECRET_KEY"}
    if _alias_rows:
        _drop = {"HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK"}
        for _it in [i for i in items if i["name"] in _drop]:
            _alias_why = ("same credential as HUAWEI_AK/HUAWEI_SK"
                          if not str(lang).lower().startswith("zh")
                          else "与 HUAWEI_AK/HUAWEI_SK 同套凭据，已由别名覆盖")
            skipped.append({"name": _it["name"], "kind": "alias", "why": _alias_why,
                            "skill_id": _it.get("skill_id"), "skill": _it.get("skill", "")})
        items[:] = [i for i in items if i["name"] not in _drop]
    if stats.get("llm_errors"):
        log.warning("custom-env detect: partial llm failures scene=%s errors=%s calls=%s",
                    scene_id, stats.get("llm_errors"), stats.get("llm_calls"))
        stats["partial_failures"] = stats.get("llm_errors")
    if stats.get("llm_errors") and not stats.get("llm_calls") and stats.get("contract_hits"):
        raise RuntimeError("LLM endpoint unavailable for custom env detection")
    return items, skipped, stats, warnings


from src.domains.mgmt.scene_detect_jobs_schema import (
    SCENE_DETECT_JOBS_TABLE as _JOB_TABLE,
    ensure_scene_detect_jobs_table as _ensure_scene_detect_jobs_table,
)


def _job_db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _ensure_job_table(cur) -> None:
    _ensure_scene_detect_jobs_table(cur)


def _job_prune(cur, now: float) -> None:
    cur.execute("DELETE FROM " + _JOB_TABLE + " WHERE started_at < ?",
                (now - _JOB_PRUNE_AFTER_SECONDS,))


def _job_owner_matches(job: dict, principal: str | None, user_id) -> bool:
    stored = str(job.get("principal") or "")
    legacy_uid = str(job.get("user_id") or "")
    if principal is not None:
        if stored:
            return bool(principal) and stored == str(principal)
        return (str(principal).startswith("user:") and legacy_uid not in ("", "0")
                and str(principal) == f"user:{legacy_uid}")
    if user_id not in (None, "", 0, "0"):
        return not legacy_uid or legacy_uid == str(user_id)
    return True


def _job_scene_matches(job: dict, scene_id: str) -> bool:
    return not scene_id or str(job.get("scene_id") or "") == str(scene_id)


def _job_is_expired(job: dict, now: float) -> tuple[bool, float]:
    started = float(job.get("started_at") or 0)
    if str(job.get("status") or "") == "expired":
        return True, started
    return bool(started and now - started > float(_JOB_TTL_SECONDS)), started


def _expired_payload(started: float) -> dict:
    _ttl = _JOB_TTL_SECONDS
    return {
        "status": "expired",
        "result": None,
        "error": "",
        "started_at": started,
        "expired_at": started + float(_ttl),
        "ttl_seconds": int(_ttl),
    }


def _memory_lookup(job_id: str, now: float, scene_id: str, principal, user_id) -> tuple[str, dict | None]:
    with _CACHE_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return JOB_STATE_NOT_FOUND, None
        started = float(job.get("started_at") or 0)
        if started and now - started > float(_JOB_PRUNE_AFTER_SECONDS):
            _JOBS.pop(job_id, None)
            return JOB_STATE_NOT_FOUND, None
        if not _job_scene_matches(job, scene_id):
            return JOB_STATE_NOT_FOUND, None
        if not _job_owner_matches(job, principal, user_id):
            return JOB_STATE_FORBIDDEN, None
        expired, started = _job_is_expired(job, now)
        if expired:
            job["status"] = "expired"
            job["result"] = None
            job["error"] = ""
            return JOB_STATE_EXPIRED, _expired_payload(started)
        return JOB_STATE_OK, dict(job)


def start_detect_job(scene_id: str, repo_key: str = "", user_id=None, lang: str = "zh",
                     owner_user_id=None, principal: str = "") -> str:
    """异步启动识别任务（状态落库，多 worker 共享），立即返回 job_id。"""
    import time as _time
    import uuid as _uuid

    job_id = _uuid.uuid4().hex
    _owner_raw = owner_user_id if owner_user_id not in (None, "") else user_id
    owner = "" if _owner_raw in (None, "") else str(_owner_raw)
    subject = str(principal or "") or (f"user:{owner}" if owner else "")
    started = _time.time()
    persisted = False
    try:
        db, lock = _job_db()
        with lock:
            cur = db.cursor()
            _ensure_job_table(cur)
            _job_prune(cur, started)
            cur.execute(
                "INSERT INTO " + _JOB_TABLE +
                " (job_id, scene_id, repo_key, user_id, principal, status, result_json, error, started_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (job_id, scene_id, repo_key, owner, subject, "running", None, "", started))
            db.commit()
        persisted = True
    except Exception as exc:
        log.warning("custom-env detect: job table unavailable, fallback to memory: %s", exc)
        with _CACHE_LOCK:
            _JOBS[job_id] = {"status": "running", "result": None, "error": "",
                             "started_at": started, "scene_id": scene_id,
                             "user_id": owner, "principal": subject}
            while len(_JOBS) > _JOBS_MAX:
                _JOBS.popitem(last=False)

    def _persist(status: str, result: dict | None, error: str) -> None:
        if not persisted:
            with _CACHE_LOCK:
                _JOBS[job_id] = {"status": status, "result": result, "error": error,
                                 "started_at": started, "scene_id": scene_id,
                                 "user_id": owner, "principal": subject}
            return
        try:
            db2, lock2 = _job_db()
            with lock2:
                cur = db2.cursor()
                cur.execute(
                    "UPDATE " + _JOB_TABLE +
                    " SET status=?, result_json=?, error=? WHERE job_id=?",
                    (status, json.dumps(result, ensure_ascii=False) if result else None,
                     error, job_id))
                db2.commit()
        except Exception as exc:
            log.warning("custom-env detect: persist job failed id=%s err=%s", job_id, exc)

    def _run() -> None:
        try:
            try:
                from src.kernel.otel import feature_span
                _span = feature_span("scenes.custom_env_detect", {"scene_id": scene_id})
            except Exception:
                import contextlib as _ctx
                _span = _ctx.nullcontext()
            with _span:
                items, skipped, trace, warnings = detect(scene_id, repo_key, user_id, lang)
            payload = {"items": items, "skipped": skipped[:_SKIPPED_LIMIT],
                       "count": len(items), "trace": trace}
            _persist("done", payload, "")
        except Exception as exc:
            _persist("error", None, str(exc)[:200])
            log.warning("custom-env detect job failed scene=%s err=%s", scene_id, exc)

    import threading as _threading

    _threading.Thread(target=_run, daemon=True, name=f"custom-env-detect-{job_id[:8]}").start()
    return job_id


def lookup_detect_job(job_id: str, *, scene_id: str = "", principal: str | None = None,
                      user_id=None) -> tuple[str, dict | None]:
    """读取任务状态并区分 ok / not_found / forbidden / expired。

    归属按创建主体判定：跨主体返回 forbidden（不是 not_found）；过期任务保留
    墓碑态返回 expired（清空结果），墓碑保留窗口结束后才按 not_found 处理。
    """
    import time as _time

    now = _time.time()
    try:
        db, lock = _job_db()
        with lock:
            cur = db.cursor()
            _ensure_job_table(cur)
            cur.execute(
                "SELECT scene_id, user_id, status, result_json, error, started_at, principal"
                " FROM " + _JOB_TABLE + " WHERE job_id=?", (job_id,))
            row = cur.fetchone()
            if not row:
                return _memory_lookup(job_id, now, scene_id, principal, user_id)
            started = float(row[5] or 0) if row[5] else 0.0
            if started and now - started > float(_JOB_PRUNE_AFTER_SECONDS):
                cur.execute("DELETE FROM " + _JOB_TABLE + " WHERE job_id=?", (job_id,))
                db.commit()
                return JOB_STATE_NOT_FOUND, None
            job = {"scene_id": row[0] or "", "user_id": row[1] or "", "status": row[2] or "",
                   "result_raw": row[3], "error": row[4] or "", "started_at": started,
                   "principal": row[6] or ""}
            if not _job_scene_matches(job, scene_id):
                return JOB_STATE_NOT_FOUND, None
            if not _job_owner_matches(job, principal, user_id):
                return JOB_STATE_FORBIDDEN, None
            expired, started = _job_is_expired(job, now)
            if expired:
                if job["status"] != "expired" or job["result_raw"] is not None:
                    cur.execute(
                        "UPDATE " + _JOB_TABLE +
                        " SET status=?, result_json=NULL, error=? WHERE job_id=?",
                        ("expired", "", job_id))
                    db.commit()
                return JOB_STATE_EXPIRED, _expired_payload(started)
            result = None
            try:
                result = json.loads(row[3]) if row[3] else None
            except Exception:
                result = None
            return JOB_STATE_OK, {"status": row[2], "result": result,
                                  "error": row[4] or "", "started_at": row[5]}
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: read job table failed, fallback memory: %s", exc)
        return _memory_lookup(job_id, now, scene_id, principal, user_id)


def get_detect_job(job_id: str, scene_id: str = "", user_id=None, principal=None) -> dict | None:
    """兼容读取入口：命中/过期返回任务体，无权/不存在返回 None。"""
    state, job = lookup_detect_job(job_id, scene_id=scene_id, principal=principal,
                                   user_id=user_id)
    if state in (JOB_STATE_OK, JOB_STATE_EXPIRED):
        return job
    return None
