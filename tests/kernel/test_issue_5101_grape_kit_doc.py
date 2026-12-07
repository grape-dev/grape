"""Issue #5101: help/usage/grape-kit.md 与 grape-kit 0.5.2 口径对齐（内容契约测试）。

事实源 = grape-kit 仓 dev 分支 README.zh.md「受支持宿主（10 个 --target）」矩阵。
测试 seam = 帮助页公开面：help/usage/grape-kit.md 文本
+ src/kernel/help_page_gen.render_markdown 渲染产物（help.html#/usage/grape-kit 的直接上游）。
只断言用户可见行为（页面内容/渲染），不测生成器实现细节。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DOC = REPO_ROOT / "help" / "usage" / "grape-kit.md"

# 与 grape-kit README.zh.md（dev @ 0.5.2）矩阵同口径、同行序的 10 宿主
HOSTS = [
    "opencode", "workbuddy", "codearts", "officeace", "dsh",
    "codex", "openclaw", "hermes", "atomcode", "trae",
]

# 每行必须命中的「路径 / 格式 / 特别口径」关键事实（取自 README 矩阵行与各宿主小节）
EXPECTED_ROW_FRAGMENTS = {
    "opencode": ["~/.config/opencode/opencode.json", "JSONC `mcp.grape`", "skill 副本"],
    "workbuddy": ["~/.workbuddy/mcp.json", "mcpServers.grape-kit", "skill 副本", "环境变量"],
    "codearts": ["~/.codeartsdoer/codearts_cli.jsonc", "mcp.grape-kit", "IDE 内重启"],
    "officeace": ["~/.officeace/mcp.json", "仅导入用清单"],
    "dsh": ["$DSH_HOME/profiles/web/cordis.patch.yml", "YAML 托管块", "grape-dsh"],
    "codex": ["~/.codex/config.toml", "[mcp_servers.grape-kit]", "保注释", "重启会话"],
    "openclaw": ["~/.openclaw/openclaw.json", "mcp.servers", "mcpServers", "clawhub:grape-kit@latest"],
    "hermes": ["~/.hermes/config.yaml", "mcp_servers", "~/.hermes/skills/", "MCP client"],
    "atomcode": ["~/.atomcode/mcp.json", "ATOMCODE_HOME"],
    "trae": [".trae/mcp.json", "GRAPE_TRAE_CONFIG", "仅项目级", "--target all"],
}


def _content() -> str:
    return DOC.read_text(encoding="utf-8")


def _matrix_rows(content: str) -> list[str]:
    """提取宿主矩阵表（表头以 | `--target` | 开头）的数据行。"""
    lines = content.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if ln.startswith("| `--target` |"):
            start = i
            break
    assert start is not None, "宿主矩阵表（| `--target` | 表头）不存在"
    rows: list[str] = []
    for ln in lines[start + 1:]:
        if not ln.startswith("|"):
            break
        if re.match(r"^\|[-\s|:]+\|$", ln):  # 分隔行
            continue
        rows.append(ln)
    return rows


def _intro_line(content: str) -> str:
    for ln in content.splitlines():
        if "装上后你的 Agent 获得" in ln:
            return ln
    raise AssertionError("grape-kit 简介段（含「装上后你的 Agent 获得」的行）不存在")


class TestHostMatrix:
    """Spec ①：宿主表由 4 行补齐到 10 行，与 README.zh.md 矩阵逐行同口径、行序一致。"""

    def test_matrix_has_ten_rows_in_readme_order(self):
        rows = _matrix_rows(_content())
        assert len(rows) == 10, f"宿主矩阵应有 10 行，实际 {len(rows)} 行"
        for i, host in enumerate(HOSTS):
            first_cell = rows[i].strip().strip("|").split("|")[0].strip()
            assert first_cell == f"`{host}`", \
                f"第 {i + 1} 行应为 `{host}`，实际 {first_cell}"

    def test_matrix_rows_carry_path_format_and_specials(self):
        rows = _matrix_rows(_content())
        for host, fragments in EXPECTED_ROW_FRAGMENTS.items():
            row = rows[HOSTS.index(host)]
            for frag in fragments:
                assert frag in row, f"`{host}` 行缺少关键口径「{frag}」：{row}"

    def test_plugin_table_covers_ten_hosts(self):
        content = _content()
        plugin_rows = [ln for ln in content.splitlines() if "@grape-dev/grape-kit" in ln and ln.startswith("|")]
        assert plugin_rows, "插件对照表缺少 grape-kit 行"
        row = plugin_rows[0]
        for host in HOSTS:
            assert host.lower() in row.lower(), f"插件对照表适配对象缺少宿主 {host}：{row}"

    def test_intro_covers_ten_hosts(self):
        intro = _intro_line(_content())
        for host in HOSTS:
            assert host.lower() in intro.lower(), f"grape-kit 简介首句缺少宿主 {host}"

    def test_no_legacy_four_host_enum(self):
        content = _content()
        assert "OpenCode / CodeArts / WorkBuddy / openclaw" not in content, \
            "残留旧 4 宿主枚举「OpenCode / CodeArts / WorkBuddy / openclaw」"


class TestToolFace50:
    """Spec ②：工具面「36 个工具」→「50 工具」（简介段 + doctor --probe 两处）。"""

    def test_no_residual_36(self):
        content = _content()
        assert "36 个工具" not in content, "全文不得残留「36 个工具」口径"

    def test_intro_says_50_tools(self):
        assert "50 个工具" in _intro_line(_content())

    def test_doctor_probe_50(self):
        assert "50 工具逐项自检" in _content()

    def test_surface_increment_named(self):
        content = _content()
        for tool in (
            "grape_git_credential", "grape_create_pull",
            "grape_kit_version", "grape_kit_check_update",
            "grape_kit_upgrade", "grape_kit_install", "grape_kit_uninstall",
        ):
            assert tool in content, f"缺少数面增量工具「{tool}」"
        assert "只生成可复制命令" in content, "自管理后三件「只生成可复制命令、不执行任何变更」口径缺失"


class TestTakeoverFacts:
    """Spec ③：接管段补 workspace 入参优先级、workspace_effective、换券 600s 三项事实。"""

    def test_workspace_param_and_priority(self):
        intro = _intro_line(_content())
        for kw in ("workspace", "bundle.workspace.cwd_hint", "process.cwd()", "workspace_effective"):
            assert kw in intro, f"简介端云协同段缺少「{kw}」"

    def test_credential_600s_boundary(self):
        intro = _intro_line(_content())
        for kw in ("tko_", "600 秒", "GIT_ASKPASS", "0600", "grape_create_pull"):
            assert kw in intro, f"简介端云协同段缺少换券边界事实「{kw}」"


class TestDshTwoChannels:
    """Spec ④⑤：grape-dsh 节维持 33 工具口径，并与 grape-kit `--target dsh` 明确区分。"""

    def test_dsh_section_keeps_33_and_distinguishes_channel(self):
        content = _content()
        assert "## grape-dsh" in content
        dsh_section = content.split("## grape-dsh", 1)[1]
        assert "33 个 grape 工具" in dsh_section, "grape-dsh 节应维持 33 工具口径"
        assert "--target dsh" in dsh_section, "grape-dsh 节应点明与 grape-kit --target dsh 的区分"

    def test_matrix_dsh_row_references_grape_dsh(self):
        row = _matrix_rows(_content())[HOSTS.index("dsh")]
        assert "grape-dsh" in row, "矩阵 dsh 行应引用 grape-dsh 承载完整形态"


class TestStyleAndRender:
    """Spec ⑤⑥：无编号体例；markdown 结构良构；经 help_page_gen 渲染正常。"""

    def test_no_numbered_list_style(self):
        content = _content()
        outside_fences = re.sub(r"```.*?```", "", content, flags=re.DOTALL)
        numbered = re.findall(r"^\s*\d+[.、）)]\s", outside_fences, flags=re.MULTILINE)
        assert not numbered, f"出现编号体例行：{numbered[:3]}"

    def test_fences_closed(self):
        assert _content().count("```") % 2 == 0, "代码块围栏未闭合"

    def test_table_rows_uniform_columns(self):
        content = _content()
        blocks, cur = [], []
        for ln in content.splitlines():
            if ln.startswith("|"):
                cur.append(ln)
            else:
                if len(cur) >= 2:
                    blocks.append(cur)
                cur = []
        if len(cur) >= 2:
            blocks.append(cur)
        assert len(blocks) >= 2, "应至少有插件对照表与宿主矩阵两张表"
        for block in blocks:
            counts = {
                len(row.strip().strip("|").split("|")) for row in block
            }
            assert len(counts) == 1, f"表格列数不一致：{block[0][:40]}… -> {counts}"

    def test_renders_via_help_page_gen(self):
        from src.kernel.help_page_gen import render_markdown

        html = render_markdown(_content())
        assert "<h1" in html, "渲染产物缺少 H1 文档标题"
        assert html.count("<table>") >= 2, "渲染产物缺少表格（插件对照表 + 宿主矩阵）"
        rendered_rows = html.count("<tr>")
        assert rendered_rows >= 12, f"渲染表格行数异常（<tr>={rendered_rows}，应含 10 行矩阵）"
        assert "workspace_effective" in html
        assert "50" in html
        assert "trae" in html.lower()
