from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

TARGET_FILES = (
    "scripts/install-worker.sh",
    "scripts/install-worker.ps1",
    "src/domains/runtime/engine/health_scorer.py",
    "src/domains/runtime/engine/dispatch_decision.py",
    "src/domains/runtime/engine/agent.py",
    "src/domains/runtime/engine/checkpoint.py",
    ".github/workflows/lint.yml",
)

FORBIDDEN_PROCESS_MARKERS = (
    "配置目录实例化 · 用户裁定",
    "1118 行清空",
    "F2 中改",
    "R1（第 10 轮）",
    "QA R3",
    "QA R4",
    "Issue #3508 复审",
    "Issue #4346（复审 R1）",
    "PR #3546 QA C-2",
    "os_adapter 为本 PR",
    "per user ruling 2026-12-10",
)


def test_flagged_narrative_comments_are_removed():
    leftovers = []
    for rel in TARGET_FILES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for marker in FORBIDDEN_PROCESS_MARKERS:
            if marker in text:
                leftovers.append(f"{rel}: {marker}")
    assert not leftovers, "\n".join(leftovers)
