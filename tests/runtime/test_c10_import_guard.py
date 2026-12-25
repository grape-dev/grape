import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

_CORE_TARGETS = [
    "src/domains/runtime/agents/executor.py",
    "src/domains/runtime/engine",
]

_SDK_MODULES = (
    "cubesandbox", "devbox",
    "anthropic", "openai", "google", "boto3",
    "dashscope", "qwen", "zhipuai", "codearts_sdk",
)

_SDK_IMPORT_RE = re.compile(
    rf"^\s*(?:import|from)\s+(?:{'|'.join(_SDK_MODULES)})\b"
)

_BASELINE_ALLOWLIST = {
    "src/domains/runtime/engine/cloud_worker.py:1565",
}


def find_sdk_imports(paths, repo_root: Path | None = None) -> list[str]:
    root = repo_root or _REPO
    hits: list[str] = []
    for p in paths:
        full = root / p
        if full.is_dir():
            files = sorted(full.rglob("*.py"))
        else:
            files = [full] if full.exists() else []
        for f in files:
            rel = f.relative_to(root).as_posix()
            for i, line in enumerate(
                f.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if _SDK_IMPORT_RE.match(line) and f"{rel}:{i}" not in _BASELINE_ALLOWLIST:
                    hits.append(f"{rel}:{i}: {line.strip()}")
    return hits


class TestImportGuard:

    def test_a1_core_zero_sdk_imports(self):
        hits = find_sdk_imports(_CORE_TARGETS)
        assert not hits, "SDK import 泄漏进核心面:\n" + "\n".join(hits)

    def test_step2_injected_violation_flags_with_file_line(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td)
            core_dir = fake / "src/domains/runtime/engine"
            core_dir.mkdir(parents=True)
            good = core_dir / "fine.py"
            good.write_text("import os\nimport json\n")
            bad = core_dir / "leak.py"
            bad.write_text(
                "import os\n"
                "from anthropic import AnthropicClient  # 注入违规\n"
                "    from cubesandbox import PtySize  # 缩进内泄漏也算\n"
            )
            hits = find_sdk_imports(_CORE_TARGETS, repo_root=fake)
            assert len(hits) == 2, f"应抓 2 处违规, 实抓: {hits}"
            assert "leak.py:2:" in hits[0] and "anthropic" in hits[0], \
                f"未指出 文件:行: {hits}"
            assert "leak.py:3:" in hits[1] and "cubesandbox" in hits[1]
            assert not any("fine.py" in h for h in hits), "合法 stdlib import 被误伤"

    def test_a2_batch0_boundary_no_conflict(self):
        assert not any("backends" in t for t in _CORE_TARGETS)
        _transport_re = re.compile(
            r"^\s*(?:import|from)\s+.*\b(CubeSandboxTransport|DevBoxTransport)\b")
        for f in ["src/domains/runtime/agents/executor.py",
                  "src/domains/runtime/engine/cloud_worker.py"]:
            for i, line in enumerate((_REPO / f).read_text(
                    encoding="utf-8").splitlines(), 1):
                assert not _transport_re.match(line), \
                    f"{f}:{i} 不得 import SDK transport 类: {line.strip()}"
