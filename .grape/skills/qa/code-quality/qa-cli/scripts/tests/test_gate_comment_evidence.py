
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "gate_comment_evidence.py"
HEAD = "c6332e8d0f122f185c02146857c0c80e9e3eb537"


def run(head, payload):
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as handle:
        json.dump(payload, handle, ensure_ascii=False)
        path = handle.name
    try:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--head", head, "--comments", path],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(path).unlink(missing_ok=True)
    return proc.returncode, proc.stdout.strip()


def gate_comment(comment_id, head_marker, verdict="❌ 不通过", created_at="2026-12-18T00:00:00Z"):
    body = "\n".join([
        "[QA Agent] 规范门验收报告",
        "",
        "**被测目标**：qa-cli@2.4.18",
        "**被审 head**：" + head_marker,
        "",
        "## 一、验收结论",
        "**判定**：" + verdict,
        "",
        "<!-- spec-gate:report -->",
    ])
    return {"id": comment_id, "body": body, "created_at": created_at}


class GateCommentEvidence(unittest.TestCase):
    def test_compliant_real_format_matches(self):
        payload = [gate_comment(211354027, "`" + HEAD + "`", "✅ 通过")]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "gate-comment(211354027,通过)")

    def test_stale_head_is_not_trusted(self):
        payload = [gate_comment(211352802, "`deadbeefdeadbeefdeadbeefdeadbeefdeadbeef`")]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "gate-comment-stale(211352802)")

    def test_missing_head_is_skipped(self):
        body = "[QA Agent] 规范门验收结论\n判定：✅ 通过\n<!-- spec-gate:report -->"
        payload = [{"id": 1, "body": body, "created_at": "2026-12-18T00:00:00Z"}]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_ascii_colon_and_plain_head_forms(self):
        for marker in ("head=" + HEAD, "head " + HEAD):
            payload = [gate_comment(7, marker)]
            code, out = run(HEAD, payload)
            self.assertEqual(code, 0, marker)
            self.assertEqual(out, "gate-comment(7,不通过)", marker)

    def test_issue_agent_comments_are_excluded(self):
        payload = [gate_comment(9, "`" + HEAD + "`")]
        payload[0]["body"] = "[Issue Agent] " + payload[0]["body"]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_envelope_and_newest_compliant_wins(self):
        payload = {"data": [
            gate_comment(1, "`" + HEAD + "`", "✅ 通过", "2026-12-17T00:00:00Z"),
            gate_comment(2, "`" + HEAD + "`", "❌ 不通过", "2026-12-18T00:00:00Z"),
        ]}
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "gate-comment(2,不通过)")

    def test_unreadable_payload_reports_error(self):
        code, out = run(HEAD, {"data": "not-a-list"})
        self.assertEqual(code, 2)
        self.assertEqual(out, "gate-comment-error")

    def test_unrecognized_envelope_reports_error(self):
        code, out = run(HEAD, {"result": {"comments": [gate_comment(3, "`" + HEAD + "`")]}})
        self.assertEqual(code, 2)
        self.assertEqual(out, "gate-comment-error")

    def test_verdict_binds_conclusion_line_not_body_pass_stats(self):
        body = "\n".join([
            "[QA Agent] 规范门验收结论",
            "**被审 head**：`" + HEAD + "`",
            "通过项 74/74，失败项 0",
            "**判定**：❌ 不通过",
            "<!-- spec-gate:report -->",
        ])
        payload = [{"id": 11, "body": body, "created_at": "2026-12-18T00:00:00Z"}]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "gate-comment(11,不通过)")

    def test_verdict_binds_conclusion_line_not_body_fail_narrative(self):
        body = "\n".join([
            "[QA Agent] 规范门验收结论",
            "**被审 head**：`" + HEAD + "`",
            "以上为不通过项清单（本次为空）",
            "**判定**：✅ 通过",
            "<!-- spec-gate:report -->",
        ])
        payload = [{"id": 12, "body": body, "created_at": "2026-12-18T00:00:00Z"}]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "gate-comment(12,通过)")

    def test_review_comment_mentioning_gate_report_is_not_evidence(self):
        body = "\n".join([
            "[QA Agent] PR #2395 复审（复测整改轮）｜质量门禁取证",
            "**被审 head**：`" + HEAD + "`",
            "**判定**：❌ 不通过",
            "本评论引用「门禁报告」一词，但不是门禁报告评论。",
        ])
        payload = [{"id": 13, "body": body, "created_at": "2026-12-18T00:00:00Z"}]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_firstline_gate_report_form_and_blocked(self):
        body = "\n".join([
            "[QA Agent] 质量门禁报告（BLOCKED）",
            "**被审 head**：`" + HEAD + "`",
            "compileall / pytest 结果见下。",
            "**结论**：BLOCKED",
        ])
        payload = [{"id": 14, "body": body, "created_at": "2026-12-18T00:00:00Z"}]
        code, out = run(HEAD, payload)
        self.assertEqual(code, 0)
        self.assertEqual(out, "gate-comment(14,BLOCKED)")


if __name__ == "__main__":
    unittest.main()