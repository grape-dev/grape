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
from typing import Any

log = logging.getLogger("grape.scene_env_detect")

# ---- 平台保留 / 运行期注入：与 src/kernel/scene_custom_env 同口径 ----
_PLATFORM_PREFIX = ("GRAPE_", "BOT_", "USER_", "DEVOPS_", "REPO_", "HUAWEICLOUD_SDK_")
_PLATFORM_EXACT = {
    "ORG_ISSUE_NUMBER", "DISPATCH_ID", "REPO_KEY", "REPO_IDENTITY_SOURCE",
    "GRAPE_ISSUE_ID", "GRAPE_ORG_ID", "ORG_ID", "CODEOWNERS", "ACCOUNT",
    "ISSUE_NUMBER", "PR_NUMBER", "AGENT_NAME", "BOT_USERNAME",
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
- 例：HUAWEI_AK → 「20 位 AK 字符串」；ECS_IP → 「192.168.1.10」；BLOG_HOST → 「http://blog.example.com」；
- 不确定就写「按控制台/文档格式填写」。

必须只输出 JSON：
{"required":[{"name":"VAR","fill":"不超过22字的填写提示","example":"不超过24字的示例或格式"}],
 "other":[{"name":"VAR","kind":"platform|internal|optional","why":"不超过12字"}]}
没有 required 就输出 {"required":[],"other":[...]}，不得返回空内容。"""


def _fallback_endpoint() -> tuple[str, str, str]:
    """平台 LLM 配置缺 key 时的兜底端点（本地/离线环境）。

    顺序：OPENAI_API_KEY / OPENGW_API_KEY / GRAPE_AI_KEY 环境变量
         → ~/.hermes/config.yaml 的 model.{api_key,base_url,model} 字面值。
    """
    import os as _os

    for env in ("OPENAI_API_KEY", "OPENGW_API_KEY", "GRAPE_AI_KEY"):
        key = _os.environ.get(env, "")
        if key:
            base = _os.environ.get("OPENAI_BASE_URL") or "https://opengw.clouddeveloper.club/v1"
            return base.rstrip("/"), _os.environ.get("DETECT_MODEL", "deepseek-v4.1-flash-1017"), key
    try:
        import yaml as _yaml
        from pathlib import Path as _Path

        cfg_path = _Path(_os.path.expanduser("~/.hermes/config.yaml"))
        if cfg_path.is_file():
            cfg = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            mc = cfg.get("model") or {}
            key = str(mc.get("api_key") or "")
            base = str(mc.get("base_url") or "").rstrip("/")
            model = str(mc.get("model") or mc.get("default") or "")
            if key and base and model:
                return base, model, key
    except Exception:  # noqa: BLE001
        pass
    raise RuntimeError("LLM 配置不可用（缺 base_url/api_key/model）")


def _chat(prompt: str, stats: dict | None = None) -> str:
    """优先用平台公共封装；配置不兼容时用兜底端点直连（同一 OpenAI 兼容协议）。"""
    import time as _time

    stats = stats if isinstance(stats, dict) else {}
    _t0 = _time.monotonic()
    try:
        from src.kernel.llm import chat_completion

        out = chat_completion(prompt, max_tokens=4000, temperature=0.0,
                              caller="scenes.custom_env_detect")
        stats["llm_calls"] = stats.get("llm_calls", 0) + 1
        stats["llm_ms"] = stats.get("llm_ms", 0) + int((_time.monotonic() - _t0) * 1000)
        stats.setdefault("model", "platform")
        log.info("custom-env detect: llm(platform) duration_ms=%s out_chars=%s",
                 int((_time.monotonic() - _t0) * 1000), len(out or ""))
        return out
    except Exception as primary_exc:  # noqa: BLE001
        import json as _json
        import urllib.request as _url

        base, model, key = _fallback_endpoint()
        body = _json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 4000,
        }).encode()
        req = _url.Request(f"{base}/chat/completions", data=body,
                           headers={"Authorization": f"Bearer {key}",
                                    "Content-Type": "application/json"})
        try:
            with _url.urlopen(req, timeout=180) as resp:
                data = _json.loads(resp.read().decode())
        except Exception:  # noqa: BLE001
            raise primary_exc
        content = str(data["choices"][0]["message"].get("content") or "")
        stats["llm_calls"] = stats.get("llm_calls", 0) + 1
        stats["llm_ms"] = stats.get("llm_ms", 0) + int((_time.monotonic() - _t0) * 1000)
        stats["model"] = model
        log.info("custom-env detect: llm(fallback) model=%s duration_ms=%s out_chars=%s",
                 model, int((_time.monotonic() - _t0) * 1000), len(content))
        return content


_CACHE_VERSION = 26
# 强制 AI：把每个技能的全部候选（除平台注入名）交给模型判定，不再只判“契约型”
FORCE_AI = os.environ.get("GRAPE_CUSTOM_ENV_FORCE_AI", "1") not in ("0", "false", "False")
_CACHE: dict[tuple, dict] = {}
_CACHE_LOCK = threading.Lock()


def _judge(text: str, cands: dict[str, str], *, skill_label: str = "", stats: dict | None = None) -> dict:
    """让模型对每个候选都给出判定（required / platform / internal / optional）。

    不做正则在模型结论上的改写：只要求「每个候选都有归属」，模型漏判时再问一次（仍是模型判定）。
    """
    if not cands:
        return {"required": [], "demoted": []}

    lines_by_name: dict[str, list[str]] = {k: [] for k in cands}
    for line in (text or "").splitlines():
        for name in cands:
            if name in line:
                lines_by_name[name].append(line.strip()[:150])

    def _ask(names: list[str]) -> dict:
        block = []
        for nm in names:
            hint = cands.get(nm) or ""
            ctx = " / ".join(lines_by_name.get(nm, [])[:2])[:220]
            block.append(f"- {nm}" + (f"（{hint}）" if hint else "") + (f" | 原文：{ctx}" if ctx else ""))
        prompt = _PROMPT + "\n\n候选清单（必须逐条判定，不能遗漏）：\n" + "\n".join(block) + \
                 "\n\n输出里 required 与 other 的 name 必须覆盖上面每一个候选。"
        raw = ""
        for _ in range(2):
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
            seen.add(name)
            fill = str(item.get("fill") or "").strip()[:26] or (_FILL_HINTS.get(name) or (None, f"{name} 的值"))[1]
            example = str(item.get("example") or "").strip()[:30] or _EXAMPLE_HINTS.get(name, "")
            required.append({"name": name, "fill": fill, "example": example,
                             "placeholder": f"请填入：{fill}"})

    _collect(data)
    classified = {str((i or {}).get("name") or "").strip() for i in (data.get("required") or []) + (data.get("other") or [])}
    missing = [nm for nm in cands if nm not in classified]
    if missing:
        _collect(_ask(missing))
    return {"required": required, "demoted": []}


# ---- 场景 → 技能 ----

def _classify_other(text: str, cands: dict[str, str], required_names: set[str]) -> list[dict]:
    """确定性归类「检测到但不用填」的变量（不依赖模型，避免波动）。"""
    assigned = {m.group(1) for m in _ASSIGN_RE.finditer(text or "")}
    out: list[dict] = []
    for name in cands:
        if name in required_names:
            continue
        if _is_platform(name):
            out.append({"name": name, "kind": "platform", "why": "平台注入"})
        elif name in assigned:
            out.append({"name": name, "kind": "internal", "why": "脚本内赋值/派生"})
        else:
            out.append({"name": name, "kind": "internal", "why": "脚本读取的内部值"})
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
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            cur = db.cursor()
            cur.execute(
                "SELECT id FROM skill WHERE skill_name=? AND is_active=1 "
                "ORDER BY CASE scope WHEN 'official' THEN 0 ELSE 1 END, id LIMIT 1",
                (nm,),
            )
            r = cur.fetchone()
        return int(r[0] or 0) if r else 0
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: skill name sql fallback failed name=%s err=%s", nm, exc)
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
    "ECS_IP": "192.168.1.10",
}

_CRED_KEYS = {
    "HUAWEICLOUD_SDK_AK": ("huawei_cloud", "华为云 Access Key（AK）"),
    "HUAWEICLOUD_SDK_SK": ("huawei_cloud", "华为云 Secret Key（SK）"),
    "CODEARTS_CLI_AK": ("codearts", "码道 AK"),
    "CODEARTS_CLI_SK": ("codearts", "码道 SK"),
}


def _configured_providers(user_id) -> set[str]:
    """用户已配置 AK/SK 的凭据 provider 集合（缺失即视为平台不会注入）。"""
    try:
        from src.domains.mgmt.public import get_credentials
        got: set[str] = set()
        for c in get_credentials(user_id) or []:
            provider = str(c.get("provider") or "")
            cfg = c.get("config") or {}
            ak, sk = str(cfg.get("ak") or ""), str(cfg.get("sk") or "")
            # 过短视为占位值（华为云 AK≈20 位、SK≈40 位），不算已配置
            if provider and len(ak) >= 16 and len(sk) >= 16:
                got.add(provider)
        return got
    except Exception as exc:  # noqa: BLE001
        log.warning("custom-env detect: read credentials failed user=%s err=%s", user_id, exc)
        return set()

def _skill_result(skill_id: int, agent: str, providers: set[str], stats: dict | None = None) -> tuple[str, list[dict], list[dict]]:
    """单个技能的（名称, required, other）。带内容哈希缓存。"""
    stats = stats if isinstance(stats, dict) else {}
    stats["skills"] = stats.get("skills", 0) + 1
    name, _display, content = _skill_text(skill_id)
    if not content:
        return name, [], []
    cache_key = (_CACHE_VERSION, skill_id, hashlib.sha1(content.encode("utf-8", "replace")).hexdigest()[:16])
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
    if cached is not None:
        stats["cache_hits"] = stats.get("cache_hits", 0) + 1
    if cached is None:
        cands = recall_candidates(content)
        # 只把「文档明确声明为输入契约」的候选交给模型：
        #   变量表格行 / 正文 name=VAR（含“场景自定义配置”）/ “请填写…VAR”
        assigned = {mm.group(1) for mm in _ASSIGN_RE.finditer(content or "")}
        strong: set[str] = {mm.group(1) for mm in _ROW_RE.finditer(content or "")}
        strong |= {mm.group(1) or mm.group(2) or mm.group(3)
                   for mm in _PROSE_RE.finditer(content or "") if (mm.group(1) or mm.group(2) or mm.group(3))}
        _cred_names = set(_CRED_KEYS) | set(_FILL_HINTS)
        judge_cands = {
            k: v for k, v in cands.items()
            if (k in _cred_names and _key_in_contract(content, k)) or not _is_platform(k)
        }
        if judge_cands:
            stats["contract_hits"] = stats.get("contract_hits", 0) + 1
        judged = _judge(content, judge_cands, skill_label=name, stats=stats)
        req = list(judged.get("required") or [])
        # 只做安全过滤（保留名/形状），不再用正则改写模型结论
        req = [r for r in req if r.get("name") and _NAME_RE.match(r["name"]) and not _is_platform(r["name"])]
        others = _classify_other(content, cands, {r["name"] for r in req})
        for d in judged.get("demoted") or []:
            if d["name"] not in {o["name"] for o in others}:
                others.append(d)
        cached = {"required": req, "other": others}
        with _CACHE_LOCK:
            _CACHE[cache_key] = cached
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
            _fill = _FILL_HINTS.get(_k, (None, _f))[1]
            _cached_req.append({
                "name": _k,
                "fill": _fill,
                "example": _EXAMPLE_HINTS.get(_k, ""),
                "placeholder": f"请填入：{_fill}",
                "source": "credential",
            })
            _have.add(_k)
    return name, _cached_req, list(cached.get("other") or [])


def detect(scene_id: str, repo_key: str = "", user_id=None) -> tuple[list[dict], list[dict], dict, list[dict]]:
    """识别某场景所有节点技能的自定义配置项，返回 (required, skipped)。"""
    if repo_key:
        try:
            from src.kernel.repo_key import to_repo_key
            repo_key = to_repo_key(repo_key) or repo_key
        except Exception:  # noqa: BLE001
            pass
    stats: dict = {"skills": 0, "contract_hits": 0, "llm_calls": 0, "llm_ms": 0, "cache_hits": 0}
    warnings: list[dict] = []
    items: list[dict] = []
    by_name: dict[str, dict] = {}
    skipped: list[dict] = []
    seen_skipped: set[str] = set()

    providers = _configured_providers(user_id) if user_id else set()
    pairs = _iter_scene_skills(scene_id, repo_key, user_id)
    if not pairs:
        return items, skipped, stats, warnings

    # 多技能并发裁定，避免逐个 10s 串行
    import concurrent.futures as _cf
    results: dict[int, tuple[str, list[dict], list[dict]]] = {}
    with _cf.ThreadPoolExecutor(max_workers=min(4, len(pairs))) as pool:
        futs = {pool.submit(_skill_result, sid, agent, providers, stats): (sid, agent) for sid, agent in pairs}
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
        items[:] = [i for i in items if i["name"] not in _drop]
    # 按要求：凭据类已直接进配置行，不再单独提示
    return items, skipped, stats, warnings

    # 多技能并发裁定，避免逐个 10s 串行
    import concurrent.futures as _cf
    results: dict[int, tuple[str, list[dict], list[dict]]] = {}
    with _cf.ThreadPoolExecutor(max_workers=min(4, len(pairs))) as pool:
        futs = {pool.submit(_skill_result, sid, agent, providers, stats): (sid, agent) for sid, agent in pairs}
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

    # 凭据缺口告警（只提示，不替模型生成配置项）
    _gap_keys = sorted(set(stats.get("cred_gap") or []))
    # 场景级去重：只要已识别到 HUAWEI_AK/HUAWEI_SK（或 HW_*），SDK 同一套凭据不再单独提示
    _scene_alias = {i["name"] for i in items} & {"HUAWEI_AK", "HUAWEI_SK", "HW_ACCESS_KEY", "HW_SECRET_KEY"}
    if _scene_alias:
        _gap_keys = [k for k in _gap_keys if k not in ("HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK")]
    if _gap_keys:
        warnings.append({
            "code": "missing_credential",
            "keys": _gap_keys,
            "message": "技能引用了 Access Key/Secret Key，但当前账号未配置对应凭据："
                       "请到「通用设置 / 仓库凭据」配置后重试。",
        })
    return items, skipped, stats, warnings
