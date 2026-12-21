"""Guard: hosting must accept the repository bot's invitation regardless of webhook path.

GitCode is invite-based: the platform sends the collaborator invitation and the bot
only becomes a member after that invitation is accepted. Accepting the invitation is
therefore independent of which token builds the webhook (path B is a webhook-token
choice only). The AST check below fails if the accept call drifts back under a
``_use_path_b`` branch, which leaves the bot pending forever while hosting still
reports success.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE = REPO_ROOT / "src" / "domains" / "mgmt" / "routes" / "repos.py"
ACCEPT_CALL = "accept_invite_for_repo"


def _guards_of_accept_call(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    guards = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name != ACCEPT_CALL:
            continue
        chain = []
        cursor = node
        while cursor in parents:
            cursor = parents[cursor]
            if isinstance(cursor, ast.If):
                chain.append(ast.unparse(cursor.test))
        guards.append(chain)
    return guards


def test_accept_invite_is_not_gated_by_webhook_path():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    guards = _guards_of_accept_call(tree)
    assert guards, f"{ACCEPT_CALL} call not found in {SOURCE}"
    for chain in guards:
        gated = [g for g in chain if "_use_path_b" in g]
        assert not gated, (
            "accepting the repository bot invitation must not depend on the webhook "
            f"path; found guards {chain}"
        )


def test_accept_invite_still_requires_a_real_invite_flow():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    guards = _guards_of_accept_call(tree)
    assert any(any("_bot_usable" in g for g in chain) for chain in guards), (
        "accepting the invitation must stay inside the invite branch "
        "(bot token/owner token available)"
    )
