
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "verify_merge_content.sh"

MOCK = r"""#!/usr/bin/env bash
case "$*" in
  *"pulls get"*)
    case "$MOCK_MODE" in
      aligned) echo '{"data":{"state":"merged","merged_at":"x","head":{"sha":"aaaaaaaa111111111111111111111111111111"},"base":{"sha":"0000000000000000000000000000000000000000","ref":"dev"}}}' ;;
      report) echo '{"data":{"state":"merged","merged_at":"x","head":{"sha":"ab12cd34111111111111111111111111111111"},"base":{"sha":"0000000000000000000000000000000000000000","ref":"dev"}}}' ;;
      *) echo '{"data":{"state":"merged","merged_at":"x","head":{"sha":"2222222222222222222222222222222222222222"},"base":{"sha":"0000000000000000000000000000000000000000","ref":"dev"}}}' ;;
    esac ;;
  *"pulls comments list"*)
    case "$MOCK_MODE" in
      report) echo '{"data":[{"created_at":"2026-12-18T00:00:00Z","body":"[QA Agent] review_head_sha=ab12cd34 ..."}],"_pagination":{"page":1,"per_page":100,"count":1,"has_more":false}}' ;;
      *) echo '{"data":[],"_pagination":{"page":1,"per_page":100,"count":0,"has_more":false}}' ;;
    esac ;;
  *"issues comments list"*) echo '{"data":[],"_pagination":{"page":1,"per_page":100,"count":0,"has_more":false}}' ;;
  *"pulls files"*)
    case "$MOCK_MODE" in
      aligned) echo "ERR" >&2; exit 1 ;;
      files-unreadable) echo "ERR" >&2; exit 1 ;;
      mismatch|advanced) echo '{"data":[{"filename":"a.txt","blob_id":"bbb","patch":{"new_path":"a.txt","old_path":"a.txt","new_file":false,"deleted_file":false,"renamed_file":false}}],"_pagination":{"page":1,"per_page":100,"count":1,"has_more":false}}' ;;
      report) echo '{"data":[{"filename":"a.txt","blob_id":"bbb","patch":{"new_path":"a.txt","old_path":"a.txt"}}],"_pagination":{"page":1,"per_page":100,"count":1,"has_more":false}}' ;;
      *) echo '{"data":[{"filename":"a.txt","blob_id":"bbb","patch":{"new_path":"a.txt","old_path":"a.txt","new_file":false,"deleted_file":false,"renamed_file":false}},{"filename":"new.txt","blob_id":"ccc","patch":{"new_path":"new.txt","old_path":"new.txt","new_file":true,"deleted_file":false,"renamed_file":false}},{"filename":"gone.txt","blob_id":"-","patch":{"new_path":"gone.txt","old_path":"gone.txt","new_file":false,"deleted_file":true,"renamed_file":false}},{"filename":"oldname.txt","blob_id":"ddd","patch":{"new_path":"newname.txt","old_path":"oldname.txt","new_file":false,"deleted_file":false,"renamed_file":true}}],"_pagination":{"page":1,"per_page":100,"count":4,"has_more":false}}' ;;
    esac ;;
  *"contents"*)
    case "$*" in
      *"--path a.txt"*) if [ "$MOCK_MODE" = mismatch ] || [ "$MOCK_MODE" = advanced ]; then echo '{"data":{"sha":"zzz"}}'; else echo '{"data":{"sha":"bbb"}}'; fi ;;
      *"--path new.txt"*) echo '{"data":{"sha":"ccc"}}' ;;
      *"--path gone.txt"*|*"--path oldname.txt"*) echo "Error: HTTP 404: path not found" >&2; exit 148 ;;
      *"--path newname.txt"*) echo '{"data":{"sha":"ddd"}}' ;;
      *) echo "Error: HTTP 404: path not found" >&2; exit 148 ;;
    esac ;;
  *"commits"*)
    if [ "$MOCK_MODE" = advanced ]; then echo '{"data":[{"sha":"2222222222222222222222222222222222222222"}]}'; else echo '{"data":[]}'; fi ;;
  *) echo "mock unhandled: $*" >&2; exit 1 ;;
esac
"""


class VerifyMergeContentTest(unittest.TestCase):
    def run_script(self, mode, review_head):
        with tempfile.TemporaryDirectory() as tmp:
            grape = Path(tmp) / "grape"
            grape.write_text(MOCK, encoding="utf-8")
            grape.chmod(grape.stat().st_mode | stat.S_IXUSR)
            env = os.environ.copy()
            env.update(
                PATH=f"{tmp}:{env.get('PATH', '')}",
                MOCK_MODE=mode,
                REPO_OWNER="o",
                REPO_NAME="r",
                PR_NUMBER="1",
                ISSUE_NUMBER="1",
                WORK_BRANCH="dev",
            )
            env.pop("NEW_HEAD", None)
            env.pop("REVIEW_HEAD", None)
            if review_head:
                env["REVIEW_HEAD"] = review_head
            proc = subprocess.run(
                ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def test_aligned_head_returns_equal_without_blob_fallback(self):
        out = self.run_script("aligned", "aaaaaaaa")
        self.assertEqual(out, "VERDICT=equal")

    def test_blob_match_with_unaligned_head_returns_mismatch_head(self):
        out = self.run_script("blobok", "99999999")
        self.assertEqual(out, "VERDICT=mismatch:head")

    def test_blob_mismatch_reports_blocked_file(self):
        out = self.run_script("mismatch", "99999999")
        self.assertEqual(out, "VERDICT=mismatch:blob blocked: a.txt")

    def test_history_witness_not_used_when_review_head_differs(self):
        out = self.run_script("advanced", "99999999")
        self.assertEqual(out, "VERDICT=mismatch:blob blocked: a.txt")

    def test_missing_review_head_returns_unverified_in_domain(self):
        out = self.run_script("aligned", "")
        self.assertEqual(out, "VERDICT=unverified blocked:review-head-missing")
        self.assertNotIn("unverified:", out.replace("VERDICT=unverified", ""))

    def test_short_review_head_is_rejected(self):
        out = self.run_script("aligned", "9")
        self.assertEqual(out, "VERDICT=unverified blocked:review-head-invalid")

    def test_files_unreadable_returns_unverified(self):
        out = self.run_script("files-unreadable", "99999999")
        self.assertEqual(out, "VERDICT=unverified blocked:files-unreadable")

    def test_report_review_head_sha_tier_is_parsed_from_data_envelope(self):
        out = self.run_script("report", "")
        self.assertEqual(out, "VERDICT=equal")


if __name__ == "__main__":
    unittest.main()