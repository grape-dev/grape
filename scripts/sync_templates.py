import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


DEFAULT_REPO = "https://gitcode.com/grape-dev/grape-template.git"
DEFAULT_REF = "main"
RECOVERY_HINT = "python scripts/sync_templates.py"


def _local_template_ids(registry: Path) -> list[str]:
    data = json.loads(registry.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"invalid registry {registry}: root must be a JSON object")
    ids = []
    for category in data.get("categories", []) or []:
        if not isinstance(category, dict):
            continue
        for template in category.get("templates", []) or []:
            if not isinstance(template, dict) or template.get("source") != "local":
                continue
            template_id = template.get("id") or template.get("default_repo_name")
            if template_id and template_id not in ids:
                ids.append(template_id)
    return ids


def sync_templates(root: Path) -> None:
    repo = os.getenv("TEMPLATES_REPO") or DEFAULT_REPO
    if Path(repo).is_dir():
        repo = str(Path(repo).resolve())
    ref = os.getenv("TEMPLATES_REF") or DEFAULT_REF
    with tempfile.TemporaryDirectory() as temp:
        checkout = Path(temp) / "templates"

        def git(*args: str) -> None:
            try:
                result = subprocess.run(
                    ["git", *args],
                    cwd=temp,
                    stdin=subprocess.DEVNULL,
                    env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except FileNotFoundError as e:
                raise RuntimeError(
                    "git executable not found; install Git and make sure it is on PATH"
                ) from e
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(
                    f"git {args[0]} failed (exit={result.returncode}) for {repo}@{ref}: {detail}"
                )

        if re.fullmatch(r"[0-9a-fA-F]{7,40}", ref):
            git("init", "-q", "templates")
            git("-C", "templates", "remote", "add", "origin", repo)
            git("-C", "templates", "fetch", "-q", "--depth", "1", "origin", ref)
            git("-C", "templates", "checkout", "-q", "FETCH_HEAD")
        else:
            git("clone", "-q", "--depth", "1", "--branch", ref, "--", repo, "templates")

        registry = checkout / "project-templates.json"
        if not registry.is_file():
            raise ValueError(f"template repository is missing project-templates.json: {repo}@{ref}")
        try:
            local_ids = _local_template_ids(registry)
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid registry {registry}: {e}") from e
        templates = [p for p in checkout.iterdir()
                     if not p.name.startswith(".") and p.is_dir() and not p.is_symlink()]
        if not templates:
            raise ValueError("Template repository contains no template directories")
        missing_local = [tid for tid in local_ids if not (checkout / tid).is_dir()]
        if missing_local:
            raise ValueError(
                "registry declares local templates missing from template repository: "
                + ", ".join(missing_local)
            )

        examples = root / "examples"
        examples.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=examples, prefix=".sync-") as staging:
            for source in templates:
                staged = shutil.copytree(source, Path(staging) / source.name, symlinks=True)
                target = examples / source.name
                if target.exists():
                    shutil.rmtree(target)
                staged.replace(target)
        configs = root / "configs"
        configs.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=configs) as staging:
            staged = shutil.copy2(registry, Path(staging) / registry.name)
            staged.replace(configs / registry.name)

        missing_installed = [tid for tid in local_ids if not (examples / tid).is_dir()]
        if missing_installed:
            raise ValueError(
                "local template directories missing after sync: " + ", ".join(missing_installed)
            )


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    try:
        sync_templates(root)
    except Exception as e:
        print(f"[sync-templates] FAILED: {e}", file=sys.stderr)
        print(
            "[sync-templates] recovery: ensure Git and network access to the template "
            f"repository, then run `{RECOVERY_HINT}` (configure TEMPLATES_REPO / TEMPLATES_REF "
            "for a mirror or pinned ref)",
            file=sys.stderr,
        )
        return 1
    repo = os.getenv("TEMPLATES_REPO") or DEFAULT_REPO
    ref = os.getenv("TEMPLATES_REF") or DEFAULT_REF
    print(f"[sync-templates] OK: configs/project-templates.json + examples/ synced ({repo}@{ref})")
    return 0


if __name__ == "__main__":
    sys.exit(main())