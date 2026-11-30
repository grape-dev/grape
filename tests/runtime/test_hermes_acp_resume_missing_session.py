"""Regression guard: ACP resume with a stale session id must not reuse that id.

Observed behavior (2026-11-28):
- The platform passes a session id that no longer exists in the local ACP state.db
  to ``session/resume``.
- Hermes ACP does not fail on an unknown session: the server silently creates a
  fresh session and returns a result containing only ``models``/``modes`` -- no
  ``sessionId``. A successful resume instead echoes the same id under
  ``_meta.hermes.sessionProvenance.acpSessionId``.
- The old code fell back to the stale id (``_extract_session_id(result) or
  session_id``) and issued ``session/prompt`` with it, so the server answered
  ``stopReason=refusal`` with no text. Because refusal also fell through to
  ``exit_code = 0``, the turn was recorded as a successful empty reply.

This test pins the three invariants of the fix:
1. ``stream_execute`` never reuses the stale id after resume;
2. ``_run_acp_session`` treats an echoed id as a successful resume (only an empty
   id means the session is gone), so context is not rebuilt on every turn;
3. refusal is attributed as a failure instead of a silent empty success.
"""
import os
import re
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

SRC_PATH = os.path.join(ROOT, "src", "domains", "runtime", "agents", "hermes_acp.py")


def _src() -> str:
    with open(SRC_PATH, encoding="utf-8") as f:
        return f.read()


def test_stream_execute_resume_never_reuses_stale_session_id():
    src = _src()
    # Only the streaming implementation is asserted here; in the non-streaming path the
    # id is read after the "resume returned nothing -> session/new" guard, which is safe.
    stream_part = src.split("def _run_acp_session(", 1)[0]
    assert not re.search(
        r"new_session_id = _extract_session_id\(result\) or session_id", stream_part
    ), (
        "stream_execute falls back to the stale session id again: ACP silently creates a "
        "new session for unknown ids and returns no id, so prompting with the old id "
        "yields stopReason=refusal"
    )
    assert "returned no session id" in src
    assert src.count('client.request("session/new"') >= 4


def test_non_stream_resume_treats_echoed_id_as_success():
    src = _src()
    assert "_check_sid == session_id" not in src, (
        "an echoed session id is being treated as an invalid resume; that rebuilds the "
        "session on every turn and drops the conversation context"
    )
    assert "if not _check_sid:" in src


def test_refusal_is_failure_not_silent_success():
    src = _src()
    idx = src.find('elif stop_reason == "refusal"')
    assert idx > 0, (
        "refusal is not attributed: it still falls through to exit 0, so an empty reply "
        "is reported as success"
    )
    tail = src[idx: idx + 1200]
    assert "exit_code = -1" in tail
    assert "error_events.append" in tail