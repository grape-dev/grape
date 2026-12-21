"""Install project templates for both application startup and deployment."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def sync_templates(root: Path) -> None:
    repo = os.getenv("TEMPLATES_REPO") or "https://gitcode.com/grape-dev/grape-template.git"
    if Path(repo).is_dir():
        repo = str(Path(repo).resolve())
    ref = os.getenv("TEMPLATES_REF") or "main"
    with tempfile.TemporaryDirectory() as temp:
        checkout = Path(temp) / "templates"

        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=temp, check=True, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

        if re.fullmatch(r"[0-9a-fA-F]{7,40}", ref):
            git("init", "-q", "templates")
            git("-C", "templates", "remote", "add", "origin", repo)
            git("-C", "templates", "fetch", "-q", "--depth", "1", "origin", ref)
            git("-C", "templates", "checkout", "-q", "FETCH_HEAD")
        else:
            git("clone", "-q", "--depth", "1", "--branch", ref, "--", repo, "templates")

        registry = checkout / "project-templates.json"
        json.loads(registry.read_text(encoding="utf-8-sig"))
        templates = [p for p in checkout.iterdir()
                     if not p.name.startswith(".") and p.is_dir() and not p.is_symlink()]
        if not templates:
            raise ValueError("Template repository contains no template directories")

        examples = root / "examples"
        examples.mkdir(exist_ok=True)
        # 检出目录与目标卷可能跨文件系统，先在目标卷备齐内容再替换。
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


if __name__ == "__main__":
    sync_templates(Path(__file__).resolve().parents[1])
