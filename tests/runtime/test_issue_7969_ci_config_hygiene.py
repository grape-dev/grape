import configparser
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_windows_smoke_3822_paths_exist():
    workflow = (REPO / ".github" / "workflows" / "windows-smoke.yml").read_text(encoding="utf-8")
    block = workflow.split("issue #3822", 1)[1].split("issue #3764", 1)[0]
    paths = [
        "tests/runtime/test_issue_3822_engine_model_prefix.py",
        "tests/runtime/test_issue_3822_hermes_fallback.py",
        "tests/runtime/test_issue_3822_model_config_alert.py",
        "tests/insight/test_issue_3822_obs_model_config_alert.py",
    ]
    for rel in paths:
        assert rel in block, f"{rel} 未出现在 #3822 步骤"
        assert (REPO / rel).is_file(), f"{rel} 文件不存在"


def test_pytest_ini_marker_unique_and_loop_scope():
    parser = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    parser.read(REPO / "pytest.ini", encoding="utf-8")
    section = parser["pytest"]
    assert section.get("asyncio_mode") == "auto"
    assert section.get("asyncio_default_fixture_loop_scope") == "function"
    marker_lines = [
        line.strip()
        for line in section["markers"].splitlines()
        if line.strip().startswith("atomic:")
    ]
    assert len(marker_lines) == 1, marker_lines


def test_gitlab_platform_json_has_no_duplicate_keys():
    duplicates = []

    def hook(pairs):
        keys = [key for key, _ in pairs]
        repeated = {key for key in keys if keys.count(key) > 1}
        if repeated:
            duplicates.extend(sorted(repeated))
        return dict(pairs)

    data = json.loads(
        (REPO / "configs" / "platforms" / "gitlab.json").read_text(encoding="utf-8"),
        object_pairs_hook=hook,
    )
    assert duplicates == [], duplicates
    assert data["branch_create_form"] == "form"
