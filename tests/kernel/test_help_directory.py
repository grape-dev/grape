from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
HELP_DIR = REPO_ROOT / "help"
USAGE_DIR = HELP_DIR / "usage"
API_DIR = HELP_DIR / "api"
DEVELOPER_DIR = HELP_DIR / "developer"
OPENAPI_DIR = REPO_ROOT / "docs" / "openapi"
HELP_HTML = REPO_ROOT / "src" / "api" / "frontend" / "shell" / "help.html"

EXPECTED_USAGE_FILES = [
    "overview.md",
    "quickstart.md",
    "agents.md",
    "agent-environment-variables.md",
    "pipeline.md",
    "skills.md",
    "runtimes.md",
    "atomcode.md",
    "ai-shell-devbridge-deploy.md",
    "monitoring.md",
    "knowledge-base.md",
    "faq.md",
    "server-environment-variables.md",
    "grape-kit.md",
    "cli.md",
]

EXPECTED_REFERENCE_FILES = [
    "event-mapping.md",
]

EXPECTED_DEVELOPER_FILES = [
    "00-overview.md",
    "01-gitcode-integration.md",
    "02-github-integration.md",
    "03-im-bot.md",
    "04-storage-and-email.md",
    "05-database-and-sync.md",
    "06-security-and-engine.md",
]

EXPECTED_API_FILES = [
    "00-auth.md",
    "01-tasks.md",
    "02-repos.md",
    "03-agents.md",
    "04-chat.md",
    "05-skills.md",
    "06-scenes.md",
    "07-knowledge.md",
    "08-events.md",
    "09-task-logs.md",
    "10-git-repos.md",
    "11-issues.md",
    "12-a2a.md",
    "13-settings.md",
    "14-runtime.md",
    "15-devstage.md",
    "16-auth-and-misc.md",
    "17-feedback.md",
    "18-patrol.md",
    "19-plugins.md",
    "20-context.md",
    "README.md",
]

API_FILES_DIVERGENT_FROM_SOURCE = {
    "10-git-repos.md",
}


class TestHelpDirectoryStructure:

    def test_help_dir_exists(self):
        assert HELP_DIR.is_dir(), f"{HELP_DIR} does not exist"

    def test_usage_subdir_exists(self):
        assert USAGE_DIR.is_dir(), f"{USAGE_DIR} does not exist"

    def test_api_subdir_exists(self):
        assert API_DIR.is_dir(), f"{API_DIR} does not exist"


class TestUsageFiles:

    def test_all_nine_files_exist(self):
        files = {f.name for f in USAGE_DIR.iterdir() if f.is_file()}
        for name in EXPECTED_USAGE_FILES:
            assert name in files, f"Missing {name} in help/usage/"

    def test_file_count(self):
        files = [f for f in USAGE_DIR.iterdir() if f.is_file()]
        assert len(files) == len(EXPECTED_USAGE_FILES), \
            f"Expected {len(EXPECTED_USAGE_FILES)} files, got {len(files)}"

    @pytest.mark.parametrize("filename", EXPECTED_USAGE_FILES)
    def test_no_residual_html_tags(self, filename):
        content = (USAGE_DIR / filename).read_text(encoding="utf-8")
        cleaned = re.sub(r"```.*?```", "", content, flags=re.DOTALL)
        cleaned = re.sub(r"`[^`]*`", "", cleaned)
        tags = re.findall(r"<(?!/)[a-zA-Z][^>]*>", cleaned)
        assert not tags, f"{filename} contains residual HTML tags: {tags[:5]}"

    @pytest.mark.parametrize("filename", EXPECTED_USAGE_FILES)
    def test_files_are_nonempty(self, filename):
        content = (USAGE_DIR / filename).read_text(encoding="utf-8").strip()
        assert len(content) > 50, f"{filename} is suspiciously short ({len(content)} chars)"

    def test_naming_lowercase_hyphens(self):
        for name in EXPECTED_USAGE_FILES:
            stem = name.replace(".md", "")
            assert stem == stem.lower(), f"{name} not lowercase"
            assert " " not in name, f"{name} contains spaces"
            assert re.match(r"^[a-z0-9-]+\.md$", name), f"{name} violates naming convention"


class TestApiFiles:

    def test_all_expected_files_exist(self):
        files = {f.name for f in API_DIR.iterdir() if f.is_file()}
        for name in EXPECTED_API_FILES:
            assert name in files, f"Missing {name} in help/api/"

    def test_file_count(self):
        files = [f for f in API_DIR.iterdir() if f.is_file() and f.suffix == ".md"]
        assert len(files) == len(EXPECTED_API_FILES), f"Expected {len(EXPECTED_API_FILES)} md files, got {len(files)}"

    @pytest.mark.parametrize("filename", EXPECTED_API_FILES)
    def test_api_matches_openapi_source(self, filename):
        if filename in API_FILES_DIVERGENT_FROM_SOURCE:
            self._test_api_help_usable(filename)
            return
        src = OPENAPI_DIR / filename
        dst = API_DIR / filename
        assert src.exists(), f"Source {src} not found"
        assert dst.exists(), f"Destination {dst} not found"
        assert src.read_bytes() == dst.read_bytes(), f"{filename} differs from source"

    def _test_api_help_usable(self, filename):
        src = OPENAPI_DIR / filename
        dst = API_DIR / filename
        assert src.exists(), f"Source {src} not found"
        assert dst.exists(), f"Destination {dst} not found"
        content = dst.read_text(encoding="utf-8").strip()
        assert len(content) > 200, f"{filename} help 版为空或过短（面向用户不可用）"


class TestDeveloperFiles:

    def test_all_expected_files_exist(self):
        files = {f.name for f in DEVELOPER_DIR.iterdir() if f.is_file()}
        for name in EXPECTED_DEVELOPER_FILES:
            assert name in files, f"Missing {name} in help/developer/"

    def test_file_count(self):
        files = [f for f in DEVELOPER_DIR.iterdir() if f.is_file()]
        assert len(files) == len(EXPECTED_DEVELOPER_FILES), \
            f"Expected {len(EXPECTED_DEVELOPER_FILES)} files, got {len(files)}"

    @pytest.mark.parametrize("filename", EXPECTED_DEVELOPER_FILES)
    def test_no_residual_html_tags(self, filename):
        content = (DEVELOPER_DIR / filename).read_text(encoding="utf-8")
        cleaned = re.sub(r"```.*?```", "", content, flags=re.DOTALL)
        cleaned = re.sub(r"`[^`]*`", "", cleaned)
        tags = re.findall(r"<(?!/)[a-zA-Z][^>]*>", cleaned)
        assert not tags, f"{filename} contains residual HTML tags: {tags[:5]}"

    @pytest.mark.parametrize("filename", EXPECTED_DEVELOPER_FILES)
    def test_files_are_nonempty(self, filename):
        content = (DEVELOPER_DIR / filename).read_text(encoding="utf-8").strip()
        assert len(content) > 50, f"{filename} is suspiciously short ({len(content)} chars)"

    def test_naming_lowercase_hyphens(self):
        for name in EXPECTED_DEVELOPER_FILES:
            stem = name.replace(".md", "")
            assert stem == stem.lower(), f"{name} not lowercase"
            assert " " not in name, f"{name} contains spaces"
            assert re.match(r"^[a-z0-9-]+\.md$", name), f"{name} violates naming convention"

    @pytest.mark.parametrize("filename", EXPECTED_DEVELOPER_FILES)
    def test_triple_structure_where_example_verify(self, filename):
        content = (DEVELOPER_DIR / filename).read_text(encoding="utf-8")
        assert "在哪配" in content, f"{filename} missing 在哪配"
        assert "配置示例" in content or "**配置示例**" in content or "配置示例：" in content, \
            f"{filename} missing 配置示例"
        assert "如何验证" in content, f"{filename} missing 如何验证"

    def test_im_bot_contains_lease_log_keyword(self):
        content = (DEVELOPER_DIR / "03-im-bot.md").read_text(encoding="utf-8")
        assert "connected after acquiring lease" in content


class TestHelpHtmlMigration:

    def test_help_html_exists(self):
        assert HELP_HTML.exists(), "help.html was deleted"

    def test_migration_comment_present(self):
        content = HELP_HTML.read_text(encoding="utf-8")
        assert "迁移说明" in content or "migration" in content.lower(), \
            "help.html missing migration comment"

    def test_migration_comment_in_head(self):
        content = HELP_HTML.read_text(encoding="utf-8")
        head_end = content.find("</head>")
        assert head_end > 0, "Cannot find </head> in help.html"
        head_section = content[:head_end]
        assert "迁移" in head_section or "help/" in head_section, \
            "Migration comment not in <head> section"
