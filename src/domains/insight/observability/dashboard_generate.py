"""档 2 对话生成：自然语言 → 看板布局声明（设计文档 §4.1 档 2 / §6 第 4 步）。

生成引擎：本机 hermes CLI（`hermes chat -q <prompt> --yolo -Q --source obs-dashboard-gen`），
与 engine_probe 同模式；-Q 把 session_id 写 stderr 便于清理，--source 打来源标。

可靠性兜底（强断言，不软化）：
1. 生成的 JSON 必须通过 dashboard_store.validate_layout 的**全部**保存校验
   （metric 可见性、组件白名单、坐标、组件数、repo 过滤值）——LLM 不能越权
2. 解析失败 / 校验失败 → 抛 GenerateError（路由层 422 + 原因），**不静默降级**
   ——前端把错误带回档 1 编辑器由用户手动修正，这是设计 §4.1 的回退路径
3. 组件 type / metric 一律按 catalog 建议；LLM 只决定"哪些指标、什么组件、怎么摆"
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Dict, List, Optional

from src.kernel.config import log

from src.domains.insight.observability import dashboard_catalog
from src.domains.insight.observability import dashboard_store as store

# 生成超时、prompt 长度上限与会话清理超时均由部署环境显式配置（无隐藏默认值；
# 缺失或非法时生成显式失败 422，端点能力等价禁用）。变量清单见
# help/usage/server-environment-variables.md。
GENERATE_TIMEOUT_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_TIMEOUT_SECONDS"
MAX_PROMPT_CHARS_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_MAX_PROMPT_CHARS"
SESSION_DELETE_TIMEOUT_ENV = "GRAPE_OBS_DASHBOARD_GENERATE_SESSION_DELETE_TIMEOUT_SECONDS"
_MAX_COMPONENTS = store.MAX_COMPONENTS


class GenerateError(Exception):
    """生成失败（解析/校验/引擎），路由层 422 + 原因。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _required_positive_int(name: str) -> int:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        raise GenerateError(f"生成能力未配置：缺少环境变量 {name}")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise GenerateError(f"生成能力配置非法：{name} 必须为正整数")
    if value <= 0:
        raise GenerateError(f"生成能力配置非法：{name} 必须为正整数")
    return value


def _optional_positive_int(name: str) -> Optional[int]:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        log.warning(f"dashboard_generate: invalid {name}={raw!r}; cleanup disabled")
        return None
    if value <= 0:
        log.warning(f"dashboard_generate: invalid {name}={raw!r}; cleanup disabled")
        return None
    return value


def _catalog_prompt_block(user: Dict[str, Any]) -> str:
    """把调用者可见 catalog 压成 prompt 用的紧凑清单。"""
    lines: List[str] = []
    for m, spec in sorted(dashboard_catalog.visible_catalog(user).items()):
        zh = (spec.get("viz") or {}).get("description_zh") or m
        dims = ",".join(spec.get("dims") or []) or "-"
        sug = ",".join((spec.get("viz") or {}).get("suggested") or ["line"])
        lines.append(f"- {m}（{zh}；维度:{dims}；建议组件:{sug}）")
    return "\n".join(lines)


def _prompt(user_request: str, catalog_block: str, max_prompt_chars: int) -> str:
    return f"""你是可观测性看板生成器。根据指标目录和用户需求，输出一个自定义看板的 JSON 布局。

【指标目录】
{catalog_block}

【组件类型】line（折线）、area（面积）、bar（柱状）、kpi（单值大数字）、table（明细表，source=logs|events）
【时间范围】只能是 1h / 6h / 24h / 7d
【网格】12 列；layout 用 {{x,y,w,h}}，x+w 不得超 12，w>=3，h 建议 4 或 8；组件数量不超过 {_MAX_COMPONENTS} 个
【用户需求】{user_request[:max_prompt_chars]}

【输出要求】只输出一个 JSON 对象，不要 markdown 代码块标记，不要解释文字。格式：
{{"title": "看板标题", "components": [{{"id": "c1", "type": "line", "binding": {{"metric": "指标名", "range": "24h"}}, "layout": {{"x": 0, "y": 0, "w": 6, "h": 8}}}}]}}
binding.metric 必须来自上面的指标目录；binding.type=table 时 binding.source 填 logs 或 events。"""


def _extract_json(text: str) -> Dict[str, Any]:
    """从 LLM 输出提取第一个 JSON 对象（容忍 ```json 包裹与前后噪声）。"""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    # 找第一个 { 与最后一个 } 之间
    start = t.find("{")
    end = t.rfind("}")
    if start < 0 or end <= start:
        raise GenerateError("LLM 输出中未找到 JSON 对象")
    try:
        obj = json.loads(t[start:end + 1])
    except Exception as e:
        raise GenerateError(f"LLM 输出 JSON 解析失败: {e}")
    if not isinstance(obj, dict):
        raise GenerateError("LLM 输出不是 JSON 对象")
    return obj


def _hermes_generate(prompt: str) -> str:
    """调 hermes CLI 单轮生成（-Q：session_id 走 stderr；--source 打标）。"""
    timeout = _required_positive_int(GENERATE_TIMEOUT_ENV)
    try:
        r = subprocess.run(
            ["hermes", "chat", "-q", prompt, "--yolo", "-Q",
             "--source", "obs-dashboard-gen"],
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise GenerateError("生成引擎不可用（hermes CLI 未安装）")
    except subprocess.TimeoutExpired:
        raise GenerateError(f"生成引擎超时（>{timeout}s）")
    if r.returncode != 0:
        raise GenerateError(f"生成引擎退出码 {r.returncode}: {(r.stderr or '')[:200]}")
    out = (r.stdout or "").strip()
    if not out:
        raise GenerateError("生成引擎返回空输出")
    _cleanup_session(r.stderr or "")
    return out


def _cleanup_session(stderr: str) -> None:
    """-Q 模式 session_id 在 stderr，生成完删掉会话（不污染历史）。"""
    m = re.search(r"^session_id:\s*(\d{8}_\d{6}_[a-f0-9]{6})", stderr, re.MULTILINE)
    if not m:
        return
    timeout = _optional_positive_int(SESSION_DELETE_TIMEOUT_ENV)
    if timeout is None:
        log.debug(f"dashboard_generate: session cleanup disabled; "
                  f"set {SESSION_DELETE_TIMEOUT_ENV} to enable")
        return
    try:
        subprocess.run(["hermes", "sessions", "delete", m.group(1).strip(), "--yes"],
                       capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    except Exception as _de:  # noqa: BLE001 - 会话清理尽力而为（留痕）
        log.debug(f"dashboard_generate: hermes session cleanup failed: {_de}")


def generate_dashboard(user: Dict[str, Any], user_request: str,
                        repo_key: str = "") -> Dict[str, Any]:
    """对话生成入口：需求 → 校验通过的布局声明（含 name）。

    返回 {name, repo_key, layout}（与 POST /obs/dashboards 的 body 同形状），
    校验用 validate_layout —— 与手动保存同一条规则，无第二口径。
    """
    user_request = str(user_request or "").strip()
    if not user_request:
        raise GenerateError("需求描述为空")
    catalog_block = _catalog_prompt_block(user)
    if not catalog_block:
        raise GenerateError("指标目录为空（无可绑定指标）")

    _required_positive_int(GENERATE_TIMEOUT_ENV)
    max_prompt_chars = _required_positive_int(MAX_PROMPT_CHARS_ENV)
    raw = _hermes_generate(_prompt(user_request, catalog_block, max_prompt_chars))
    obj = _extract_json(raw)

    title = str(obj.get("title") or "").strip() or "生成的看板"
    comps = obj.get("components")
    if not isinstance(comps, list) or not comps:
        raise GenerateError("LLM 未生成任何组件")

    # 手动补齐 id（LLM 常漏）
    for i, c in enumerate(comps):
        if isinstance(c, dict) and not (c.get("id") or "").strip():
            c["id"] = f"c{i + 1}"

    layout = {"schema_version": 1, "title": title,
              "grid": {"cols": store.GRID_COLS}, "components": comps}
    try:
        norm = store.validate_layout(user, layout)
    except store.LayoutValidationError as e:
        raise GenerateError(f"生成结果未通过保存校验: {e.reason}")
    name = title[:store.MAX_TITLE_LEN]
    return {"name": name, "repo_key": repo_key or "", "layout": norm}
