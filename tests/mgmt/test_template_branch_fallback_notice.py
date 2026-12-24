from __future__ import annotations

import inspect


def test_create_from_template_surfaces_pushed_to():
    from src.domains.mgmt.routes import templates as t

    src = inspect.getsource(t.create_from_template)
    assert "pushed_to" in src
    assert '"pushed_to": pushed_to' in src
    assert "模板代码已推送到分支" in src
    assert 'if pushed_to != "main":' in src


def test_branch_note_mentions_default_branch_is_empty():
    from src.domains.mgmt.routes import templates as t

    src = inspect.getsource(t.create_from_template)
    assert "默认分支" in src
