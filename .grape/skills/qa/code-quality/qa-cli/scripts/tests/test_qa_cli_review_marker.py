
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

        self.assertIn('print("first")', text)
        self.assertIn('print("recheck")', text)

    def test_cache_variable_is_not_shell_special(self):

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

        payload = (
            '[{"body":"review_head_sha=bbbbbbb","created_at":"2026-12-10T02:00:00+08:00"},'
            '{"body":"review_head_sha=aaaaaaa","created_at":"2026-12-09T02:00:00+08:00"}]'
        )
        r = self._run(payload)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "bbbbbbb", "列表末位是最旧报告，不得当基准")

    def test_newest_report_wins_on_asc_order(self):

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

        text = read(ANALYSIS)
        self.assertIn("for d in 1 2 4; do", text)
        self.assertNotIn("for i in 1 2 3; do", text)

    def test_executable_blocks_are_jq_free(self):

        self.assertNotIn("| jq", read(ANALYSIS))


class PurePrEventContract(unittest.TestCase):

    def test_issue_fallback_has_empty_guard(self):
        text = read(ANALYSIS)
        self.assertIn('[ -n "${ISSUE_NUMBER:-}" ]', text)
        self.assertIn("issue_channel=skipped", text)

    def test_issue_fallback_guard_before_command(self):

        text = read(ANALYSIS)
        guard = text.index('[ -n "${ISSUE_NUMBER:-}" ]')
        call = text.index('_fetch_comments issues "$ISSUE_NUMBER"')
        self.assertLess(guard, call)

    def test_issue_fallback_not_fatal(self):

        text = read(ANALYSIS)
        seg = text[text.index('[ -n "${ISSUE_NUMBER:-}" ]'):]
        seg = seg[: seg.index('[ "$_REPORT_UNREADABLE" -eq 0 ] ||')]
        self.assertNotIn("exit 1", seg)


if __name__ == "__main__":
    unittest.main()