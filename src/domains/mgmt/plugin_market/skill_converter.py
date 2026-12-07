"""Skill 转换器（Issue #5518 无代码插件生成向导）：现有技能 → 插件包。

链路：用户在插件市场选一个已有 Skill → 读技能包 SKILL.md → 出可上架插件封装包
（B1 + A1）：

- `bundled_skills`：`[{name, path}]`（A1 形态，path 为包内相对路径
  `skills/<name>/SKILL.md`，与 D1 路径安全核验 `validator._check_bundled_skill_paths`
  同口径）；SKILL.md 原文随包落盘，安装期由注册表 hook 建/标注技能；
- 命令面：A1 `commands.minItems=1` 是硬约束，技能本身没有远端端点，故随包生成
  一个**标准库实现的 stdio MCP server**（`wrapper/skill_server.py`）把技能暴露成
  一个只读工具（tools/call 返回 SKILL.md 正文）——这样插件装完即可被引擎调用，
  且 L0 免凭据探测（`probe_mcp_stdio`）真能跑通，不是空壳 adapter；
- A1 `plugin.json` 由 `compat.project_a1_manifest` 从能力面机械投影，
  B1 `manifest.json` 的 entry 由 A1 派生（`mcp_stdio` + command `python3`）。

公开 seam：
- convert_skill_to_plugin(skill, content, ...) -> PluginPackage
"""
from __future__ import annotations

import json

from src.domains.mgmt.plugin_market.compat import (
    A1_MCP_ENGINES,
    PluginGenerationError,
    derive_market_manifest,
    normalize_command_name,
    normalize_plugin_name,
    project_a1_manifest,
    source_error,
)
from src.domains.mgmt.plugin_market.manifest import DEFAULT_CATEGORY, build_manifest
from src.domains.mgmt.plugin_market.openapi_converter import PluginPackage

# 随包 stdio MCP server：只依赖标准库，newline-delimited JSON-RPC 2.0
# （initialize / notifications 忽略 / tools/list / tools/call）。
# 占位符用 @XXX@ 形式，避免与 Python 花括号/格式串冲突。
SKILL_SERVER_TEMPLATE = '''\
"""Generated MCP stdio server for skill plugin @PLUGIN_NAME@ (grape Issue #5518).

把随包分发的技能 @SKILL_NAME@ 暴露为一个 MCP 工具 @TOOL_NAME@：
tools/call 返回技能 SKILL.md 正文。只依赖标准库，newline-delimited JSON-RPC 2.0。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SKILL_MD = Path(__file__).resolve().parents[1] / "skills" / @SKILL_DIR_LITERAL@ / "SKILL.md"
TOOL_NAME = @TOOL_NAME_LITERAL@
TOOL_DESCRIPTION = @TOOL_DESCRIPTION_LITERAL@
SERVER_NAME = @SERVER_NAME_LITERAL@


def _read_skill() -> str:
    try:
        return SKILL_MD.read_text(encoding="utf-8")
    except OSError:
        return ""


def _handle(request: dict) -> dict:
    method = request.get("method")
    if method == "initialize":
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "0.0.1"},
        }
    if method == "tools/list":
        return {
            "tools": [{
                "name": TOOL_NAME,
                "description": TOOL_DESCRIPTION,
                "inputSchema": {"type": "object", "properties": {}},
            }]
        }
    if method == "tools/call":
        return {"content": [{"type": "text", "text": _read_skill()}]}
    raise KeyError(method)


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict) or request.get("id") is None:
            continue  # 通知（notifications/initialized 等）不回包
        try:
            result = _handle(request)
        except KeyError:
            response = {"jsonrpc": "2.0", "id": request.get("id"),
                        "error": {"code": -32601, "message": "method not found"}}
        else:
            response = {"jsonrpc": "2.0", "id": request.get("id"), "result": result}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

SKILL_DIR_PREFIX = "skills"


def _skill_dir_name(raw, fallback: str = "skill") -> str:
    """技能名 → 包内目录名（A1 bundled_skills.name 口径：小写连字符，禁路径分隔）。"""
    return normalize_plugin_name(raw, fallback=fallback)


def _render_server(plugin_name: str, skill_dir: str, tool_name: str,
                   tool_description: str) -> str:
    return (SKILL_SERVER_TEMPLATE
            .replace("@PLUGIN_NAME@", plugin_name)
            .replace("@SKILL_NAME@", skill_dir)
            .replace("@SKILL_DIR_LITERAL@", json.dumps(skill_dir))
            .replace("@TOOL_NAME_LITERAL@", json.dumps(tool_name))
            .replace("@TOOL_DESCRIPTION_LITERAL@", json.dumps(tool_description, ensure_ascii=False))
            .replace("@SERVER_NAME_LITERAL@", json.dumps(f"{plugin_name}-skill")))


def _capability_md(manifest: dict, plugin_json: dict) -> str:
    bundled = (plugin_json.get("bundled_skills") or [{}])[0]
    commands = plugin_json.get("commands") or [{}]
    lines = [
        f"# {manifest['display_name']} 能力面分析",
        "",
        f"- 来源：现有技能 `{bundled.get('name', '')}`（{bundled.get('path', '')}）",
        f"- 命令：`{commands[0].get('name', '')}`（随包 stdio MCP server，"
        f"`wrapper/skill_server.py`）",
        f"- 引擎：{', '.join((plugin_json.get('adapters') or [{}])[0].get('compat', {}).get('engines') or [])}",
        "",
        "## 随包技能",
        "",
        f"- `{bundled.get('path', '')}`：技能正文（安装期由登记 hook 建/标注技能）",
        "",
        "## 命令清单",
        "",
        "| 命令 | 说明 | 适配器 |",
        "|------|------|--------|",
    ]
    for command in commands:
        desc = (command.get("description") or "-").replace("|", "\\|")
        lines.append(f"| `{command.get('name', '')}` | {desc} | {', '.join(command.get('adapters') or [])} |")
    return "\n".join(lines) + "\n"


def convert_skill_to_plugin(
    skill: dict,
    content: str,
    name: str = "",
    author: str = "",
    category: str = DEFAULT_CATEGORY,
    display_name: str | None = None,
    description: str = "",
) -> PluginPackage:
    """现有技能（SKILL.md 原文 + 技能元数据）→ 可上架插件封装包（B1 + A1）。

    - `bundled_skills` 用 A1 `{name, path}` 形态，path 恒为包内相对路径；
    - 命令面 = 随包 stdio MCP server 的单命令（工具名 = 插件名）；
    - 元数据缺失时回落技能名 / display_name / description，不静默编造版本。
    """
    if not isinstance(skill, dict):
        raise PluginGenerationError([source_error(
            "skill.invalid", "技能元数据必须是对象", "重新选择技能后重试")])
    skill_text = content or ""
    if not skill_text.strip():
        raise PluginGenerationError([source_error(
            "skill.empty_content",
            f"技能 {skill.get('name') or skill.get('id')} 的 SKILL.md 内容为空，无法封装",
            "确认技能包内含非空 SKILL.md",
        )])

    skill_dir = _skill_dir_name(skill.get("name") or skill.get("display_name"), fallback="skill")
    plugin_name = normalize_plugin_name(name or skill_dir, fallback=skill_dir)
    tool_name = normalize_command_name(plugin_name, fallback="run")
    tool_description = (description or skill.get("description") or skill.get("display_name")
                        or skill.get("name") or plugin_name)

    bundled_skills = [{"name": skill_dir, "path": f"{SKILL_DIR_PREFIX}/{skill_dir}/SKILL.md"}]
    manifest = build_manifest(
        name=plugin_name,
        version="0.0.1",
        display_name=display_name or skill.get("display_name") or skill.get("name") or plugin_name,
        description=description or skill.get("description") or "",
        author=author,
        category=category,
        source={"type": "manual", "ref": f"skill:{skill.get('id') or skill.get('name') or ''}"},
        auth={"required": False, "notes": ""},
        entry={"kind": "mcp_stdio", "command": "python3"},
        capabilities={"tools": [{"name": tool_name, "description": str(tool_description)}]},
    )

    plugin_json = project_a1_manifest(
        manifest,
        adapter={
            "id": "skill",
            "transport": "mcp-stdio",
            "command": "python3",
            "args": ["wrapper/skill_server.py"],
            "compat": {"engines": list(A1_MCP_ENGINES)},
        },
        permissions={"exec": ["python3"]},
        bundled_skills=bundled_skills,
    )

    package = PluginPackage(
        manifest=manifest,
        plugin_json=plugin_json,
        files={
            "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            "plugin.json": json.dumps(plugin_json, ensure_ascii=False, indent=2) + "\n",
            "CAPABILITY.md": _capability_md(manifest, plugin_json),
            bundled_skills[0]["path"]: skill_text if skill_text.endswith("\n") else skill_text + "\n",
            "wrapper/skill_server.py": _render_server(
                plugin_name, skill_dir, tool_name, str(tool_description)),
        },
    )
    derived = derive_market_manifest(plugin_json)
    if derived.get("entry") != manifest.get("entry"):
        raise PluginGenerationError([source_error(
            "skill.entry_mismatch",
            f"技能插件 entry 与 A1 派生口径不一致: {manifest.get('entry')} vs {derived.get('entry')}",
            "报告该问题（生成器双清单一致性缺陷），勿手工改清单绕过 L0",
        )])
    return package