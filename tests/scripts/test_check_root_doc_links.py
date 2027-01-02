from __future__ import annotations

import importlib.util
import os

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check_root_doc_links.py")

_spec = importlib.util.spec_from_file_location("check_root_doc_links_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


def test_scan_detects_missing_relative_link(tmp_path):
    (tmp_path / "README.md").write_text("see [doc](docs/missing.md)\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert len(hits) == 1
    assert "docs/missing.md" in hits[0]


def test_scan_accepts_existing_link_and_anchor(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ok.md").write_text("# ok\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "[ok](docs/ok.md#section) [ext](https://example.com/doc)\n", encoding="utf-8"
    )
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert not hits


def test_scan_ignores_anchor_only_link(tmp_path):
    (tmp_path / "README.md").write_text("[top](#top)\n", encoding="utf-8")
    hits, errors = gate._scan(tmp_path)
    assert not errors
    assert not hits
