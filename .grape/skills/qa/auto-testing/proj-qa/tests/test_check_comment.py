#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Contract tests for scripts/check_comment.py (comment hygiene gate)."""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import check_comment as cc  # noqa: E402

GOOD = """[VOD Agent] 需求已收敛：新增 2 站场景
### a 目标
给评审用，解决漏审
<!-- requirement:v1
{"schema":"proj-requirement/v1","goal":{"metric":"漏审率"}}
-->
"""


class CheckCommentTest(unittest.TestCase):
    def codes(self, text, allow_missing=False):
        return [c for c, _ in cc.lint(text, allow_missing)]

    def test_good_comment_passes(self):
        self.assertEqual(cc.lint(GOOD), [])

    def test_fenced_code_block_fails(self):
        text = GOOD + "\n```json\n{\"a\":1}\n```\n"
        self.assertIn("C1", self.codes(text))

    def test_tilde_fence_fails(self):
        self.assertIn("C1", self.codes(GOOD + "\n~~~\nx\n~~~\n"))

    def test_inline_command_fails(self):
        self.assertIn("C5", self.codes(GOOD + "\n已跑 `python3 -m py_compile a.py`\n"))

    def test_shell_transcript_line_fails(self):
        for line in ("grape scenes detail --scene_id x", "python3 -m pytest -q",
                     "$ ls -la", "+++ b/file.py", "@@ -1,2 +1,2 @@"):
            self.assertIn("C4", self.codes(GOOD + "\n" + line + "\n"), line)

    def test_raw_json_in_prose_fails(self):
        text = GOOD + '\n机读内容：{"schema":"proj-plan/v1","nodes":[{"role":"issue"}]}\n'
        self.assertIn("C6", self.codes(text))

    def test_short_inline_json_is_tolerated(self):
        self.assertNotIn("C6", self.codes(GOOD + "\n表格证据 {\"a\":1} 通过\n"))

    def test_html_code_tags_fail(self):
        self.assertIn("C7", self.codes(GOOD + "\n<pre>{\"a\":1}</pre>\n"))

    def test_missing_machine_block_fails(self):
        text = "[QA Agent] 结论如下"
        self.assertIn("C2", self.codes(text))
        self.assertEqual(self.codes(text, allow_missing=True), [])

    def test_unparsable_machine_block_fails(self):
        text = "[QA Agent] 结论\n<!-- qa-verdict {\"schema\":\"qa-verdict/v1\",\"checks\":[ } -->\n"
        self.assertIn("C8", self.codes(text))

    def test_empty_machine_block_fails(self):
        self.assertIn("C8", self.codes("[QA Agent] 结论\n<!-- qa-verdict -->\n"))

    def test_too_long_visible_text_fails(self):
        self.assertIn("C3", self.codes(GOOD + "\n" + "字" * 1300 + "\n"))

    def test_cli_exit_codes(self):
        tmp = tempfile.mkdtemp()
        ok = os.path.join(tmp, "ok.md")
        bad = os.path.join(tmp, "bad.md")
        with open(ok, "w", encoding="utf-8") as f:
            f.write(GOOD)
        with open(bad, "w", encoding="utf-8") as f:
            f.write(GOOD + "\n```json\n{}\n```\n")
        self.assertEqual(cc.main(["x", ok]), 0)
        self.assertEqual(cc.main(["x", bad]), 1)
        self.assertEqual(cc.main(["x"]), 2)



    def test_versioned_machine_block_is_recognised(self):
        """requirement blocks are versioned: v2 must not trip C2."""
        text = ("[VOD Agent] 需求评审单 · v2\n"
                "<!-- requirement:v2\n"
                '{"schema":"proj-requirement/v1"}\n'
                "-->\n")
        self.assertEqual(self.codes(text), [])


    def test_limit_flag(self):
        long_text = GOOD + "字" * 1250 + "\n"
        self.assertIn("C3", self.codes(long_text))
        self.assertEqual(cc.lint(long_text, limit=1600), [])

if __name__ == "__main__":
    unittest.main()