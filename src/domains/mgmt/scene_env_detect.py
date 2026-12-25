"""场景自定义配置项智能识别（规则召回 + LLM 裁定）。

设计文档：docs/scene-custom-env-ai-detect.md

链路：
  scene nodes → skill_id → SKILL.md 正文
    → ① 规则召回：变量表格行 / 显式 `name=VAR` 句式 / “请填写…VAR”
        （排除平台保留名 + 技能内 `VAR=` 赋值定义）
    → ② 模型裁定：只对候选做判断，输出 fill（可作 placeholder）
    → ③ 后处理：名称合法性 + 平台运行期注入键剔除

模型调用复用平台公共封装 src.kernel.llm.chat_completion（与技能 AI 填写同源）。
结果按 (skill_id, content_hash) 进程级缓存；技能内容变化自动失效。
"""
from __future__ import annotations

import hashlib
import os
import json
import logging
import re
import threading
from collections import OrderedDict

log = logging.getLogger("grape.scene_env_detect")

# ---- 平台保留 / 运行期注入：与 src/kernel/scene_custom_env 同口径 ----
_PLATFORM_PREFIX = ("GRAPE_", "BOT_", "USER_", "DEVOPS_", "REPO_", "HUAWEICLOUD_SDK_")
_PLATFORM_EXACT = {
    "ORG_ISSUE_NUMBER", "DISPATCH_ID", "REPO_KEY", "REPO_IDENTITY_SOURCE",
    "GRAPE_ISSUE_ID", "GRAPE_ORG_ID", "ORG_ID", "CODEOWNERS", "ACCOUNT",
    "ISSUE_NUMBER", "PR_NUMBER", "AGENT_NAME", "BOT_USERNAME",
    # 去前缀写法：技能文档里的 `$WORK_BRANCH` 是 `GRAPE_WORK_BRANCH` 的解析结果，
    # 同样由服务端注入，不能当成用户要填的分支名。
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
    except Exception:  # noqa: BLE001 - 判定失败不阻断识别
        return False


# ---- ① 规则召回 ----
_ROW_RE = re.compile(r"(?m)^\s*\|\s*`?([A-Z][A-Z0-9_]{2,})`?\s*\|\s*([^|\n]{0,80})")
_ASSIGN_RE = re.compile(r"(?m)^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})=")
_REF_RE = re.compile(r"\{\{\s*([A-Z][A-Z0-9_]{2,})\s*\}\}|\$\{([A-Z][A-Z0-9_]{2,})\}|\$([A-Z][A-Z0-9_]{2,})\b")
_PROSE_RE = re.compile(
    r"(?:name\s*=\s*`?([A-Z][A-Z0-9_]{2,})`?"
    r"|自定义配置[^\n]{0,40}?`([A-Z][A-Z0-9_]{2,})`"
    r"|(?:请填写|需要配置|必填|需配置)[^\n]{0,30}?`([A-Z][A-Z0-9_]{2,})`)"
)


def recall_candidates(text: str, *, include_platform: bool = True, limit: int = 80) -> dict[str, str]:
    """返回 {候选名: 表格说明}。

    include_platform=True（默认）连平台注入名一起收，交给模型分到 platform 类，
    这样页面能解释「为什么没让你填」。limit 防止超长技能膨胀 prompt。
    """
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


# ---- ② 模型裁定 ----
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
    """平台公共封装直连；配置不可用或调用失败一律向上抛，由调用方决定降级。

    不再自行读取本机 ~/.hermes/config.yaml：服务端部署通常没有该文件，
    两套端点解析会漂移；统一以 ``src.kernel.llm.resolve_llm_endpoint`` 为唯一真相。
    """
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


# 缓存版本：召回正则 / PROMPT 口径变化时必须递增，否则旧结果不会失效
_CACHE_VERSION = 32
# 并发上限：场景节点常见 4–5 个；实测 3 并发墙钟≈最慢单次（2.1s），再高只放大网关限流
_MAX_WORKERS = 4
# 响应里回传的 skipped 明细上限（完整清单仍可用于排障日志）
_SKIPPED_LIMIT = 40
# 声明变量文案的截断：详情页表格一行显示约 40 字，超长换行影响扫描
_DECLARED_FILL_MAX = 40
# CJK 判定：lang=en 时命中即视为未本地化，回退英文占位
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
# 单次模型调用超时：交互式点击，宁可 60s 后降级回退，也不让页面等默认 180s
_LLM_TIMEOUT_SECONDS = int(os.environ.get("GRAPE_CUSTOM_ENV_DETECT_TIMEOUT", "60"))
_CACHE_MAX = 256  # 76 个技能 × 内容版本平均 2–3 份，覆盖现役技能且不随请求增长
# 识别任务表：job_id -> {status, result, error, started_at}
_JOBS: "OrderedDict[str, dict]" = OrderedDict()
_JOBS_MAX = 50      # 同时点识别的人数上限（交互页面一次 1 个任务）
_JOB_TTL_SECONDS = 600  # 10 分钟足够前端轮询，过期回收避免任务表常驻
_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_STATS_LOCK = threading.Lock()
# 送入模型/展示的截断：候选行 150 字、上下文 220 字、fill 26 字、example 30 字
_LINE_TRUNC = 150
_CTX_TRUNC = 220
_FILL_MAX = 26
_EXAMPLE_MAX = 30
_LLM_RETRIES = 2  # 模型偶发空响应/非 JSON，一轮重试即可恢复



def _bump(stats: dict, key: str, n: int = 1) -> None:
    """并发 worker 共享 stats：自增必须串行，否则 trace 计数丢更新。"""
    with _STATS_LOCK:
        stats[key] = stats.get(key, 0) + n

def _judge(text: str, cands: dict[str, str], *, skill_label: str = "", stats: dict | None = None, lang: str = "zh") -> dict:
    """让模型对每个候选都给出判定（required / platform / internal / optional）。

    不做正则在模型结论上的改写：只要求「每个候选都有归属」，模型漏判时再问一次（仍是模型判定）。
    """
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
            except Exception as exc:  # noqa: BLE001
                log.warning("custom-env detect: llm failed skill=%s err=%s", skill_label, exc)
        m = re.search(r"\{.*\}", raw or "", re.S)
        try:
            return json.loads(m.group(0)) if m else {}
        except Exception:  # noqa: BLE001
            log.warning("custom-env detect: non-json skill=%s raw=%s", skill_label, (raw or "")[:120])
            # 输出被截断（other 列表太长）：只要求 required，压缩一轮再问
            try:
                simple = _chat(prompt.split("候选清单")[0] +
                               "\n\n候选清单：\n" + "\n".join(block) +
                               "\n\n只输出 {\"required\":[{\"name\",\"fill\",\"example\"}]}，省略 other。", stats)
                m2 = re.search(r"\{.*\}", simple or "", re.S)
                return json.loads(m2.group(0)) if m2 else {}
            except Exception:  # noqa: BLE001
                return {}

    data = _ask(list(cands))
    required: list[dict] = []
    seen: set[str] = set()

    def _collect(d: dict) -> None:
        for item in d.get("required") or d.get("keep") or []:
            name = str((item or {}).get("name") or "").strip()
            if not name or name in seen or not _NAME_RE.match(name):
                continue
            if name not in cands:   # 模型可能凭空补变量（如 TASK_ID/BUILD_ENV），一律丢弃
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


# ---- 场景 → 技能 ----

def _classify_other(text: str, cands: dict[str, str], required_names: set[str], lang: str = "zh") -> list[dict]:
    """确定性归类「检测到但不用填」的变量（不依赖模型，避免波动）。"""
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
    """节点只写了技能名时按名称解析 id（用户可见集优先，其次全局同名）。"""
    nm = (name or "").strip()
    if not nm:
        return 0
    try:
        from src.domains.runtime import public as rt_skills
        row = rt_skills.read_one_any("skill_detail_by_name", (nm, str(user_id or "")))
        if row:
            return int(row[7] or 0)
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: resolve skill name failed name=%s err=%s", nm, exc)
    # 跨域约束：技能表归运行域，名称解析只走 runtime public（三库独立拓扑下无本地表）
    return 0


def _key_in_contract(content: str, key: str) -> bool:
    """凭据键是否在技能中真实被使用/声明（表格行 / 赋值 / $ 引用 / name=），
    而非仅出现在「本技能不涉及 XXX」这类说明文字里。"""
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
    """返回 [(skill_id, agent_type)]，按 skill_id 去重。

    节点只写技能名（无 skill_id）时按名称解析，不跳过——所有绑定技能都参与核查。
    """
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
    """(skill_name, display_name, content)。"""
    from src.domains.runtime import public as rt_skills

    row = rt_skills.read_one_any("skill_detail_by_id", (int(skill_id),))
    if not row:
        return "", "", ""
    skill_name = str(row[0] or "")          # skill.skill_name（zip 内目录名）
    display = str(row[1] or skill_name)     # skill.display_name
    content = ""
    object_key = ""
    try:
        from src.domains.mgmt.user.db import get_skill_object_key
        object_key = get_skill_object_key(int(skill_id)) or ""
    except Exception:  # noqa: BLE001
        object_key = ""
    try:
        content = rt_skills.skill_md_content(object_key, skill_name) or ""
    except Exception as exc:  # noqa: BLE001
        # 官方技能无对象键属正常（下面走磁盘兜底），降级为 debug
        log.debug("custom-env detect: object read skipped skill=%s err=%s", skill_id, exc)
    if not content:
        # 官方/内置技能未转存对象存储时，回退技能物化目录
        try:
            from pathlib import Path as _Path
            from src.kernel.config import SKILLS_DIR
            rel = str(row[4] or "").strip().lstrip("/")
            if rel:
                md = _Path(SKILLS_DIR) / rel / "SKILL.md"
                if md.is_file():
                    content = md.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            log.warning("custom-env detect: fallback SKILL.md read failed skill=%s err=%s", skill_id, exc)
    return display, display, content



# 平台凭据类变量：平时由「通用设置/仓库凭据」注入（_collect_server_env），
# 未配置凭据时技能会 STOP，此时才需要用户在场景自定义配置里兜底填写。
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
    """技能详情页「自定义变量说明」里声明的变量（优先于 SKILL.md 扫描）。"""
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
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: read declared custom_vars failed skill=%s err=%s", skill_id, exc)
        return []

def _skill_result(skill_id: int, agent: str, stats: dict | None = None, lang: str = "zh") -> tuple[str, list[dict], list[dict]]:
    """单个技能的（名称, required, other）。带内容哈希缓存。"""
    stats = stats if isinstance(stats, dict) else {}
    _bump(stats, "skills")
    name, _display, content = _skill_text(skill_id)
    if not content:
        return name, [], []
    cache_key = (_CACHE_VERSION, skill_id, hashlib.sha1(content.encode("utf-8", "replace")).hexdigest()[:16], lang)
    _declared = _declared_vars(skill_id)
    if _declared:
        # 作者已声明：直接生成配置行，不再让模型猜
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
        # 只把「文档明确声明为输入契约」的候选交给模型：
        #   变量表格行 / 正文 name=VAR（含“场景自定义配置”）/ “请填写…VAR”
        _cred_names = set(_CRED_KEYS) | set(_FILL_HINTS)
        judge_cands = {
            k: v for k, v in cands.items()
            if (k in _cred_names and _key_in_contract(content, k)) or not _is_platform(k)
        }
        # 同一份文档里出现 `VAR=` 定义（mktemp、case 探测、固定 URL 拼接）时，
        # 该名字是脚本内部值：不送模型，避免被「必须由用户提供」式表格带偏。
        # 凭据类即使另有 `VAR=` 示例也保留（文档常附带配置样例）。
        _assigned = {m.group(1) for m in _ASSIGN_RE.finditer(content)}
        judge_cands = {k: v for k, v in judge_cands.items()
                       if k not in _assigned or ("{{" + k + "}}") in content
                       or (k in _cred_names and _key_in_contract(content, k))}
        if judge_cands:
            _bump(stats, "contract_hits")
        judged = _judge(content, judge_cands, skill_label=name, stats=stats, lang=lang)
        req = list(judged.get("required") or [])
        # 只做安全过滤（保留名/形状），不再用正则改写模型结论
        req = [r for r in req if r.get("name") and _NAME_RE.match(r["name"]) and not _is_platform(r["name"])]
        # 已知变量（凭据等）用固定文案，避免模型给出的「VAR 的值」这类空洞占位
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
    # 凭据缺口只做提示（每次请求都算，缓存命中也生效），不替模型加配置项
    # 技能引用到凭据类变量 → 直接放进自定义配置（不再单独提示）
    _alias_names = {r["name"] for r in _cached_req}
    _cred_alias_present = bool({"HUAWEI_AK", "HUAWEI_SK", "HW_ACCESS_KEY", "HW_SECRET_KEY"} & _alias_names)
    _have = set(_alias_names)
    for _k, (_prov, _f) in _CRED_KEYS.items():
        if _k in content and _k not in _have and _key_in_contract(content, _k):
            # 同一套凭据的别名只列一次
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
    """识别某场景所有节点技能的自定义配置项。

    返回 4 元组 (items, skipped, trace, warnings)：items 可直接落表单；skipped 为
    平台注入/脚本内部/别名覆盖项；trace 为技能与调用统计；warnings 保留空列表兼容。
    """
    if repo_key:
        try:
            from src.kernel.repo_key import to_repo_key
            repo_key = to_repo_key(repo_key) or repo_key
        except Exception as _rke:  # noqa: BLE001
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

    # 多技能并发裁定，避免逐个 10s 串行
    import concurrent.futures as _cf
    results: dict[int, tuple[str, list[dict], list[dict]]] = {}
    with _cf.ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(pairs))) as pool:
        futs = {pool.submit(_skill_result, sid, agent, stats, lang): (sid, agent) for sid, agent in pairs}
        for fut in _cf.as_completed(futs):
            sid, agent = futs[fut]
            try:
                results[sid] = fut.result()
            except Exception as exc:  # noqa: BLE001
                log.warning("custom-env detect: skill=%s failed err=%s", sid, exc)
                results[sid] = ("", [], [])

    for sid, agent in pairs:      # 保持节点顺序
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

    # 场景级去重：已识别到 HUAWEI_AK/HUAWEI_SK（或 HW_*）时，SDK 同一套凭据不再重复列行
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
    # 全量失败（有候选但一次模型调用都没成）向上抛，让路由回 5xx、前端走既有正则兜底，
    # 不能用 items=[] + 200 把「模型不可用」伪装成「没有需要填的配置项」。
    if stats.get("llm_errors"):
        log.warning("custom-env detect: partial llm failures scene=%s errors=%s calls=%s",
                    scene_id, stats.get("llm_errors"), stats.get("llm_calls"))
        stats["partial_failures"] = stats.get("llm_errors")
    if stats.get("llm_errors") and not stats.get("llm_calls") and stats.get("contract_hits"):
        raise RuntimeError("LLM endpoint unavailable for custom env detection")
    # 按要求：凭据类已直接进配置行，不再单独提示
    return items, skipped, stats, warnings


from src.domains.mgmt.scene_detect_jobs_schema import (  # noqa: E402
    SCENE_DETECT_JOBS_TABLE as _JOB_TABLE,
    ensure_scene_detect_jobs_table as _ensure_scene_detect_jobs_table,
)


def _job_db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _ensure_job_table(cur) -> None:
    _ensure_scene_detect_jobs_table(cur)


def _job_prune(cur, now: float) -> None:
    cur.execute("DELETE FROM " + _JOB_TABLE + " WHERE started_at < ?", (now - _JOB_TTL_SECONDS,))


def start_detect_job(scene_id: str, repo_key: str = "", user_id=None, lang: str = "zh",
                     owner_user_id=None) -> str:
    """异步启动识别任务（状态落库，多 worker 共享），立即返回 job_id。"""
    import time as _time
    import uuid as _uuid

    job_id = _uuid.uuid4().hex
    owner = str(owner_user_id or user_id or "")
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
                " (job_id, scene_id, repo_key, user_id, status, result_json, error, started_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (job_id, scene_id, repo_key, owner, "running", None, "", started))
            db.commit()
        persisted = True
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: job table unavailable, fallback to memory: %s", exc)
        with _CACHE_LOCK:
            _JOBS[job_id] = {"status": "running", "result": None, "error": "",
                             "started_at": started, "scene_id": scene_id,
                             "user_id": owner}
            while len(_JOBS) > _JOBS_MAX:
                _JOBS.popitem(last=False)

    def _persist(status: str, result: dict | None, error: str) -> None:
        if not persisted:
            with _CACHE_LOCK:
                _JOBS[job_id] = {"status": status, "result": result, "error": error,
                                 "started_at": started, "scene_id": scene_id,
                                 "user_id": owner}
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
        except Exception as exc:  # noqa: BLE001
            log.warning("custom-env detect: persist job failed id=%s err=%s", job_id, exc)

    def _run() -> None:
        try:
            try:
                from src.kernel.otel import feature_span
                _span = feature_span("scenes.custom_env_detect", {"scene_id": scene_id})
            except Exception:  # noqa: BLE001
                import contextlib as _ctx
                _span = _ctx.nullcontext()
            with _span:
                items, skipped, trace, warnings = detect(scene_id, repo_key, user_id, lang)
            payload = {"items": items, "skipped": skipped[:_SKIPPED_LIMIT],
                       "count": len(items), "trace": trace}
            _persist("done", payload, "")
        except Exception as exc:  # noqa: BLE001
            _persist("error", None, str(exc)[:200])
            log.warning("custom-env detect job failed scene=%s err=%s", scene_id, exc)

    import threading as _threading

    _threading.Thread(target=_run, daemon=True, name=f"custom-env-detect-{job_id[:8]}").start()
    return job_id


def get_detect_job(job_id: str, scene_id: str = "", user_id=None) -> dict | None:
    """读取任务状态；scene/user 必须与创建时一致（跨场景/跨用户按不存在处理）。"""
    import time as _time

    try:
        db, lock = _job_db()
        with lock:
            cur = db.cursor()
            _ensure_job_table(cur)
            cur.execute(
                "SELECT scene_id, user_id, status, result_json, error, started_at FROM " +
                _JOB_TABLE + " WHERE job_id=?", (job_id,))
            row = cur.fetchone()
            if row and row[5] and _time.time() - float(row[5]) > _JOB_TTL_SECONDS:
                cur.execute("DELETE FROM " + _JOB_TABLE + " WHERE job_id=?", (job_id,))
                db.commit()
                return None
            if row and scene_id and str(row[0] or "") != str(scene_id):
                return None
            if row and user_id and str(row[1] or "") and str(row[1]) != str(user_id):
                return None
            if not row:
                return None
            result = None
            try:
                result = json.loads(row[3]) if row[3] else None
            except Exception:  # noqa: BLE001
                result = None
            return {"status": row[2], "result": result, "error": row[4] or "",
                    "started_at": row[5]}
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: read job table failed, fallback memory: %s", exc)
        with _CACHE_LOCK:
            job = _JOBS.get(job_id)
            if not job:
                return None
            if scene_id and str(job.get("scene_id") or "") != str(scene_id):
                return None
            if user_id and str(job.get("user_id") or "") and str(job["user_id"]) != str(user_id):
                return None
            return dict(job)
