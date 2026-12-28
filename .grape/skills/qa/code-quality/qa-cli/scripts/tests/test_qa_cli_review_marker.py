"""Unit tests for qa-cli review-marker / report contract (Issue #13365).

被验对象：`skills/qa/code-quality/qa-cli/` 下的 runbook / analysis / SKILL / troubleshooting 文档口径。
本测试只做文档不变式校验 + 把 Step A2 的可执行片段抽出来复跑（零第三方依赖、零运行时副作用）。

覆盖口径：
  1. 复核标记读写对称，主判据 = 报告 `review_head_sha`，本地标记降级为可选缓存。
  2. Step A2 三分支收束（首审 / 复评 / 无新变更）：`review_decision` 唯一出口，报告与标记同权参与等值判定。
  3. 写缓存失败记 `marker=unwritable`，禁止静默退化为全量首审。
  4. 报告模板含六态节点执行表（未执行/执行中/已完成/失败/跳过/阻断），且模板与自检同源。
  5. 发布前重读 head/base，收尾后回读 status/merged。
  6. 409 一致性断言按正文首句主语判定，禁按频次判定。
  7. F-2 读通道：裸数组 / 信封 / items 三态归一，取「最近一条」报告（不依赖列表排序）。
  8. 纯 PR 事件（`ISSUE_NUMBER` 为空）不得把 Issue 回退通道当成读失败。
  9. A2A 非 2xx / 超时记「失败」+ `retry={n}`，不得记「跳过」。

Run: python3 -m unittest discover -s skills/qa/code-quality/qa-cli/scripts/tests
"""

import re
import subprocess
import sys
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
SKILL_DIR = TEST_DIR.parent.parent
ANALYSIS = SKILL_DIR / "references" / "qa-runbook-analysis.md"
RUNBOOK = SKILL_DIR / "references" / "qa-runbook.md"
TROUBLESHOOTING = SKILL_DIR / "references" / "qa-troubleshooting.md"
SKILL = SKILL_DIR / "SKILL.md"


def read(path):
    return path.read_text(encoding="utf-8", errors="replace")


class ReviewMarkerContract(unittest.TestCase):
    def test_review_head_sha_is_primary(self):
        text = read(ANALYSIS)
        self.assertIn("review_head_sha", text)
        self.assertIn("可选缓存", text)

    def test_marker_write_failure_is_recorded(self):
        text = read(ANALYSIS)
        self.assertIn("marker=unwritable", text)
        self.assertIn("不得回退为全量首审", text)

    def test_step_a2_three_branches(self):
        text = read(ANALYSIS)
        self.assertIn("review_decision=first", text)
        self.assertIn("review_decision=recheck", text)
        self.assertIn("review_decision=unchanged", text)
        # 三分支必须由同一处脚本产出（文本与脚本不得各持一套结论）
        self.assertIn('print("first")', text)
        self.assertIn('print("recheck")', text)

    def test_cache_variable_is_not_shell_special(self):
        # `$_QADIR` 缺首字母，照抄为非法赋值
        text = read(ANALYSIS)
        self.assertNotIn("$_QADIR=", text)
        self.assertIn('_QADIR="', text)


class ReportTemplateContract(unittest.TestCase):
    def _template_block(self):
        text = read(SKILL)
        m = re.search(r"## 输出规范\s*```markdown\n(.*?)\n```", text, re.S)
        self.assertIsNotNone(m, "SKILL.md 必须保留「## 输出规范」markdown 模板块")
        return m.group(1)

    def test_six_state_table(self):
        text = read(SKILL)
        self.assertIn("未执行 / 执行中 / 已完成 / 失败 / 跳过 / 阻断", text)
        self.assertIn("只列", text)

    def test_template_has_node_execution_section(self):
        # 模板本体必须有该节，否则「照模板产出必然过不了自检」（Spec 验收项 4）
        block = self._template_block()
        self.assertIn("### 节点执行表", block)
        self.assertIn("| 节点 | 状态 | 说明 |", block)

    def test_self_check_and_template_same_source(self):
        text = read(SKILL)
        self.assertIn("「节点执行表」须与模板同源", text)
        self.assertIn("全部节点已执行完毕：无未执行节点", text)

    def test_head_base_reread_and_merged(self):
        text = read(RUNBOOK)
        self.assertIn("head.sha`/`base.sha", text)
        self.assertIn("state=merged", text)

    def test_409_subject_assertion(self):
        text = read(RUNBOOK)
        self.assertIn("正文首句", text)
        self.assertIn("唯一主语", text)
        self.assertIn("禁用按 `#N` 频次判定", text)

    def test_a2a_failure_is_not_recorded_as_skip(self):
        text = read(TROUBLESHOOTING) + read(SKILL)
        self.assertIn("retry={n}", text)
        self.assertIn("不得记「跳过」", text)


class ReportReadChannelContract(unittest.TestCase):
    """F-2: pulls comments list 出参两态（信封 / 裸数组）都必须可解析，且失败不得静默首审。"""

    def _parse_script(self):
        text = read(ANALYSIS)
        m = re.search(r"_parse_head\(\) \{\s*\n\s*python3 -c '(.*?)'\s*\n\}", text, re.S)
        self.assertIsNotNone(m, "Step A2 必须内置 _parse_head 两态解析函数")
        return m.group(1)

    def _run(self, payload):
        return subprocess.run(
            [sys.executable, "-c", self._parse_script()],
            input=payload,
            capture_output=True,
            text=True,
        )

    def test_bare_array_shape(self):
        r = self._run('[{"body":"x review_head_sha=1111111","created_at":"2026-12-01T00:00:00+08:00"}]')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "1111111")

    def test_envelope_comments_shape(self):
        r = self._run('{"comments":[{"body":"review_head_sha=abcdef0"}]}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "abcdef0")

    def test_envelope_items_shape(self):
        r = self._run('{"items":[{"body":"review_head_sha=1234567"}]}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "1234567")

    def test_first_occurrence_in_report_body(self):
        r = self._run('[{"body":"review_head_sha=2f397ce6 ... example review_head_sha=abcdef12"}]')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "2f397ce6")

    def test_newest_report_wins_on_desc_order(self):
        # pulls comments list 默认 --order=desc：首位=最新。取「最近一条」报告，不得取列表末位（最旧）。
        payload = (
            '[{"body":"review_head_sha=bbbbbbb","created_at":"2026-12-10T02:00:00+08:00"},'
            '{"body":"review_head_sha=aaaaaaa","created_at":"2026-12-09T02:00:00+08:00"}]'
        )
        r = self._run(payload)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "bbbbbbb", "列表末位是最旧报告，不得当基准")

    def test_newest_report_wins_on_asc_order(self):
        # 通道若给 asc（旧→新）也必须命中最新，判定不依赖列表排序
        payload = (
            '[{"body":"review_head_sha=aaaaaaa","created_at":"2026-12-09T02:00:00+08:00"},'
            '{"body":"review_head_sha=bbbbbbb","created_at":"2026-12-10T02:00:00+08:00"}]'
        )
        r = self._run(payload)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "bbbbbbb")

    def test_empty_array_means_no_report(self):
        r = self._run("[]")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "")

    def test_null_body_is_tolerated(self):
        r = self._run('[{"body":null},{"body":"review_head_sha=abcdef0"}]')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "abcdef0")

    def test_invalid_json_is_fail_loud(self):
        r = self._run("not-json")
        self.assertNotEqual(r.returncode, 0, "非法 JSON 必须非 0 退出，禁止静默当作无报告")

    def test_no_broken_shorthand_remains(self):
        text = read(ANALYSIS)
        self.assertNotIn("(.comments // . // [])", text)
        self.assertIn("report=unreadable", text)
        self.assertIn("禁止判首审", text)
        self.assertIn("_fetch_comments", text)

    def test_retry_backoff_gradient(self):
        # 与全仓只读重试口径一致：1s → 2s → 4s
        text = read(ANALYSIS)
        self.assertIn("for d in 1 2 4; do", text)
        self.assertNotIn("for i in 1 2 3; do", text)

    def test_executable_blocks_are_jq_free(self):
        # base #13399 已把 qa-runbook-analysis.md 的可执行块改为 python3，本改动不得回退
        self.assertNotIn("| jq", read(ANALYSIS))


class PurePrEventContract(unittest.TestCase):
    """纯 PR 事件（无关联单）：Issue 回退通道不得把「号为空」判成读失败。"""

    def test_issue_fallback_has_empty_guard(self):
        text = read(ANALYSIS)
        self.assertIn('[ -n "${ISSUE_NUMBER:-}" ]', text)
        self.assertIn("issue_channel=skipped", text)

    def test_issue_fallback_guard_before_command(self):
        # 空值围栏必须出现在 issues 回退取数之前，否则 `--number ""` 直接 400 → 误判 unreadable
        text = read(ANALYSIS)
        guard = text.index('[ -n "${ISSUE_NUMBER:-}" ]')
        call = text.index('_fetch_comments issues "$ISSUE_NUMBER"')
        self.assertLess(guard, call)

    def test_issue_fallback_not_fatal(self):
        # 空号分支只打日志、不 exit 1（与 report=unreadable 的 fatal 分支区分）
        text = read(ANALYSIS)
        seg = text[text.index('[ -n "${ISSUE_NUMBER:-}" ]'):]
        seg = seg[: seg.index('[ "$_REPORT_UNREADABLE" -eq 0 ] ||')]
        self.assertNotIn("exit 1", seg)


if __name__ == "__main__":
    unittest.main()