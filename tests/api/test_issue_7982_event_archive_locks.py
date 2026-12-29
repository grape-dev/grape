from __future__ import annotations

from src.api import event_archive


def test_event_archive_repo_locks_are_bounded():
    for i in range(200):
        with event_archive._lock_for(f"gitcode:org/repo-{i}"):
            pass
    assert len(event_archive._repo_locks) == 0