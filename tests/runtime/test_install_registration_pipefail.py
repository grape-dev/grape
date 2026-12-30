"""Regression guard: registration/journal checks must not use `... | grep -q`
under `set -euo pipefail`.

With pipefail enabled, `journalctl ... | grep -q PATTERN` exits 141 (SIGPIPE)
when grep matches early and closes the pipe while journalctl is still writing,
so the `if` condition evaluates false even though the pattern was found.
install-worker.sh then waits the whole 240s registration window and reports a
false timeout on a healthy worker. Use `grep -c PATTERN >/dev/null` instead
(grep -c drains stdin, so journalctl never gets SIGPIPE).
"""

import os
import re

SH = os.path.join(
    os.path.dirname(__file__), "..", "..", "scripts", "install-worker.sh"
)

# `journalctl ... | grep -q ...` or `tail ... | grep -q ...` all on one logical
# line (backslash continuations are folded first).
_FORBIDDEN = re.compile(r"\b(?:journalctl|tail)\b[^|\n]*\|\s*grep\s+-q")


def _script():
    assert os.path.isfile(SH), "scripts/install-worker.sh should exist"
    with open(SH, encoding="utf-8") as f:
        return f.read()


def test_installer_uses_pipefail():
    assert "set -euo pipefail" in _script()


def test_no_grep_q_on_journal_or_tail_pipelines():
    content = _script().replace("\\\n", " ")
    offenders = []
    for lineno, line in enumerate(content.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if _FORBIDDEN.search(line):
            offenders.append(f"{lineno}: {line.strip()}")
    assert not offenders, (
        "grep -q closes the pipe early; with pipefail the pipeline returns 141 "
        "(SIGPIPE) and the match is treated as a miss. Use "
        "`grep -c PATTERN >/dev/null`:\n" + "\n".join(offenders)
    )
