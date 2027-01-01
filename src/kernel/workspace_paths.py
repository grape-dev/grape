import os


def resolve_task_root(workspace_dir: str = "", *, home_func=None) -> str:
    """Resolve the local task root: explicit > DEVOPS_WORKSPACE_DIR > CHAT_CWD_BASE > ~/grape-workspaces."""
    for candidate in (
        workspace_dir,
        os.environ.get("DEVOPS_WORKSPACE_DIR", ""),
        os.environ.get("CHAT_CWD_BASE", ""),
    ):
        val = (candidate or "").strip()
        if val:
            return os.path.abspath(os.path.expanduser(os.path.expandvars(val)))
    home = home_func() if callable(home_func) else os.path.expanduser("~")
    return os.path.join(home, "grape-workspaces")
