"""Unit tests for qa-cli 文档行号引用校验脚本（Issue #4183）。

被验对象：`skills/qa/code-quality/qa-cli/scripts/check_line_refs.py`
（单文件 python3、零第三方依赖；按 CLI 契约以子进程方式验证退出码 / 判定等级 / 行数基准）。

覆盖点（对应 Issue #4183 验收标准）：
  - 正例：越界 `L` 引用 → 命中 Critical、退出码 1，输出被引文件 + 实际行数 + 越界行号
  - 负例：引用全部正确 → 零缺陷、退出码 0
  - 悬空引用（目标文件不存在）→ Required，退出码 1
  - 外部 URL / 跨仓限定 → 降级标注，不计缺陷（退出码 0）
  - 无路径裸 `L数字` → 仅计数（unbound），不判缺陷（退出码 0）
  - 行数基准：`count("\\n")` + 无尾换行补 1（禁用 `--raw | wc -l`，#4182 口径）
  - 区间引用 `L1-L9` 首尾各校验一次；`line-refs-ignore` 围栏块豁免
  - 输入/环境错误 → 退出码 2

Run: python3 -m unittest discover -s skills/qa/code-quality/qa-cli/scripts/tests -v
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
SKILL_DIR = TEST_DIR.parent.parent
REPO_ROOT = SKILL_DIR.parent.parent.parent.parent
SCRIPT = SKILL_DIR / "scripts" / "check_line_refs.py"


def run_cli(md_text, files, extra_args=None, md_rel="doc.md", md_dir=None):
    """在工作区夹具里跑一次脚本；返回 (exit_code, stdout, stderr)。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target_md = root / (md_dir or "") / md_rel
        target_md.parent.mkdir(parents=True, exist_ok=True)
        target_md.write_text(md_text, encoding="utf-8")
        for rel, content in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--repo-root",
            str(root),
            "--md",
            str(target_md),
        ]
        cmd.extend(extra_args or [])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        return proc.returncode, proc.stdout, proc.stderr


APP_PY = "l1\nl2\nl3\nl4\nl5\n"


class CheckLineRefsPositiveCase(unittest.TestCase):
    """正例：越界 / 悬空 → 非 0 退出并给出清单。"""

    def test_overrun_reference_is_critical(self):
        md = "见 `src/app.py:L99` 的实现。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("src/app.py", out)
        self.assertIn("99 > 文件实际 5 行", out)
        self.assertIn("❌ 需修改", out)

    def test_dangling_reference_is_required(self):
        md = "见 `src/not_there.py:L7` 的实现。\n"
        rc, out, _ = run_cli(md, {})
        self.assertEqual(rc, 1)
        self.assertIn("Required", out)
        self.assertIn("悬空引用", out)
        self.assertIn("src/not_there.py", out)

    def test_range_end_overrun_is_critical(self):
        md = "区间 `src/app.py:L2-L99`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("2/99", out)

    def test_zero_line_number_is_critical(self):
        md = "非法引用 `src/app.py:L0`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("Critical", out)
        self.assertIn("行号 <= 0", out)


class CheckLineRefsNegativeCase(unittest.TestCase):
    """负例：无缺陷 → 0 退出。"""

    def test_all_references_valid(self):
        md = (
            "见 `src/app.py:L1` 与 `src/app.py L5` 以及 [链接](src/app.py#L3)。\n"
            "区间 `src/app.py:L1-L5` 也合法。\n"
        )
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("✅ 全部通过（4 条引用）", out)
        self.assertIn("Critical 0 / Required 0", out)

    def test_external_url_and_cross_repo_are_downgraded(self):
        md = (
            "[外链](https://example.com/doc.md#L900) 与 `other-org/other-repo:lib/x.py:L900`\n"
            "以及 `src/app.py:L3`。\n"
        )
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("Downgrade", out)
        self.assertIn("降级 2", out)
        self.assertIn("✅ 全部通过", out)

    def test_bare_line_number_only_counted(self):
        md = "第 L42 行（无路径）与 `src/app.py:L2`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("未绑定裸行号 1 条", out)
        self.assertIn("Critical 0 / Required 0", out)
        self.assertIn("✅ 全部通过", out)

    def test_pure_anchor_link_is_counted_as_unbound(self):
        # 纯锚点 `[x](#L12)` 无被引文件 → 仅计入未绑定裸行号，不判缺陷
        md = "见 [锚点](#L12) 与 `src/app.py:L2`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("未绑定裸行号 1 条", out)
        self.assertIn("✅ 全部通过", out)

    def test_line_refs_ignore_fence_is_exempt(self):
        md = (
            "正常引用 `src/app.py:L2`。\n\n"
            "```text line-refs-ignore\n"
            "| `nope/missing.md:L9999` | nope/missing.md | 9999 | - | Critical | 示例 |\n"
            "```\n"
        )
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("✅ 全部通过（1 条引用）", out)

    def test_relative_dot_slash_resolves_from_md_dir(self):
        md = "见 `./sibling.md:L2`。\n"
        rc, out, _ = run_cli(
            md, {"docs/sub/sibling.md": "a\nb\n"}, md_rel="doc.md", md_dir="docs/sub"
        )
        self.assertEqual(rc, 0)
        self.assertIn("✅ 全部通过", out)


class CheckLineRefsLineCountBasis(unittest.TestCase):
    """行数基准：count('\\n') + 无尾换行补 1（与 #4182 的 `--raw | wc -l` 偏差互斥）。"""

    def test_no_trailing_newline_last_line_is_in_range(self):
        # 3 行内容、末行无换行：`wc -l` 只数到 2，真实行数为 3
        md = "见 `src/noeol.py:L3`。\n"
        rc, out, _ = run_cli(md, {"src/noeol.py": "a\nb\nc"})
        self.assertEqual(rc, 0)
        self.assertIn("3", out)
        self.assertIn("✅ 全部通过", out)

    def test_no_trailing_newline_first_beyond_last_is_critical(self):
        md = "见 `src/noeol.py:L4`。\n"
        rc, out, _ = run_cli(md, {"src/noeol.py": "a\nb\nc"})
        self.assertEqual(rc, 1)
        self.assertIn("4 > 文件实际 3 行", out)

    def test_trailing_newline_not_double_counted(self):
        # 5 行内容 + 末尾换行：真实 5 行，不得被算成 6
        md = "见 `src/tail.py:L6`。\n"
        rc, out, _ = run_cli(md, {"src/tail.py": APP_PY})
        self.assertEqual(rc, 1)
        self.assertIn("6 > 文件实际 5 行", out)

    def test_in_range_reference_prints_source_line_text(self):
        md = "见 `src/app.py:L3`。\n"
        rc, out, _ = run_cli(md, {"src/app.py": APP_PY})
        self.assertEqual(rc, 0)
        self.assertIn("| 引用原文 | 被引路径 | 行号 | 实际行数 | 等级 | 说明 |", out)
        self.assertIn("待核语义 → l3", out)


class CheckLineRefsUsageErrors(unittest.TestCase):
    """输入 / 环境错误 → 退出码 2。"""

    def test_missing_md_argument(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo-root", "."],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未提供 --md", proc.stderr)

    def test_md_file_not_found(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--md", "definitely/not/here.md"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不存在", proc.stderr)

    def test_ref_without_repo_is_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = Path(tmp) / "doc.md"
            md.write_text("x\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--md", str(md), "--ref", "deadbeef"],
                capture_output=True,
                text=True,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--repo", proc.stderr)


class CheckLineRefsSelfScan(unittest.TestCase):
    """本技能自带文档必须零缺陷（示例块已标 `line-refs-ignore`）。"""

    def test_skill_docs_scan_clean(self):
        docs = [
            SKILL_DIR / "SKILL.md",
            SKILL_DIR / "references" / "qa-runbook.md",
        ]
        cmd = [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT)]
        for doc in docs:
            cmd.extend(["--md", str(doc)])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("✅ 全部通过", proc.stdout)


if __name__ == "__main__":
    unittest.main()