import importlib


def test_cleanup_module_import_closure():
    m = importlib.import_module("src.domains.runtime.engine.cleanup")
    for name in (
        "sweep_loop",
        "sweep_events_loop",
        "sweep_tasks_loop",
        "sweep_once",
        "sweep_stuck_events_once",
        "sweep_stuck_agent_tasks_once",
        "sweep_events_once",
        "sweep_tasks_once",
        "ArtifactScope",
        "precheck_issue_artifacts",
        "clean_issue_artifacts",
        "_resolve_repo_git_token",
    ):
        assert hasattr(m, name), f"cleanup.py 缺符号 {name}（疑似截断/融合丢失）"


def test_cleanup_source_not_truncated():
    import ast
    import inspect
    src = inspect.getsource(
        importlib.import_module("src.domains.runtime.engine.cleanup"))
    lines = src.rstrip("\n").split("\n")
    assert len(lines) > 900, f"cleanup.py 仅 {len(lines)} 行，疑似被截断"
    tree = ast.parse(src)
    last = tree.body[-1]
    assert not isinstance(last, ast.Expr) or not isinstance(
        last.value, (ast.Name, ast.Constant)), \
        "cleanup.py 末条语句是裸表达式（疑似截断残片）"
