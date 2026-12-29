import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


class TestPageTypeOfInstance:

    @pytest.mark.parametrize("name,expected", [
        ("hermes", "hermes"),
        ("hermes-worker-1", "hermes"),
        ("opencode", "opencode"),
        ("hwcloud-1", "aishell"),
        ("aishell-dsh-worker-1", "aishell-dsh"),
        ("aishell-worker-1", "aishell"),
        ("codearts", "codearts"),
        ("codex-atomcode-1", "codex"),
        ("atomcode-x", "atomcode"),
        ("cursor", ""),
        ("opencode:hermes-git-a-ode:s2:4", "opencode"),
        ("", ""),
        ("unknown-engine", ""),
        (None, ""),
    ])
    def test_derivation(self, name, expected):
        from src.domains.runtime.engine.instances import page_type_of_instance
        assert page_type_of_instance(name) == expected

    def test_settings_engine_type_of_delegates(self):
        from src.domains.mgmt.routes.settings import _engine_type_of
        from src.domains.runtime.engine.instances import page_type_of_instance
        for n in ("hermes-worker-1", "aishell-dsh-node2", "hwcloud-1", "codex-atomcode-1", ""):
            rt = {"name": n}
            assert _engine_type_of(rt) == page_type_of_instance(n)


class TestEnginesMetaPageTypeIcon:

    def test_meta_fields(self):
        from src.domains.mgmt.routes.engines import engines_meta
        metas = engines_meta()["engines"]
        by_c = {m["canonical"]: m for m in metas}
        assert by_c["hwcloud"]["page_type"] == "aishell"
        assert by_c["aishell-dsh"]["page_type"] == "aishell-dsh"
        assert by_c["hermes"]["page_type"] == "hermes"
        assert by_c["hwcloud"]["display"]["icon"] == "/static/img/engines/AIShell.svg"
        assert by_c["aishell-dsh"]["display"]["icon"] == "/static/img/engines/AIShellDsh.svg"
        assert by_c["hermes"]["display"]["icon"] == "/static/img/engines/Hermes.png"
        assert by_c["opencode"]["display"]["icon"] == "/static/img/engines/opencode.png"
        assert by_c["atomcode"]["display"]["icon"] == "/static/img/engines/atomcode.png"
        assert by_c["dsh"]["display"]["icon"] == "/static/img/engines/dsh.svg"


class TestFrontendIncludesGuard:

    VIEWS = [
        "src/api/frontend/app/src/views/AgentView.vue",
        "src/api/frontend/app/src/views/AutopilotView.vue",
        "src/api/frontend/app/src/views/DashboardView.vue",
        "src/api/frontend/app/src/views/RuntimesView.vue",
    ]
    PAGES = VIEWS
    PAT = re.compile(r"includes\(\s*['\"](?:hermes|opencode|codearts|codex|atomcode|aishell)")

    def test_no_engine_name_includes_chains(self):
        hits = []
        for rel in self.PAGES:
            text = (_ROOT / rel).read_text(encoding="utf-8")
            for m in self.PAT.finditer(text):
                hits.append(f"{rel}:{text[:m.start()].count(chr(10)) + 1}:{m.group(0)}")
        assert not hits, f"前端引擎名 includes 链残留 {len(hits)} 处:\n" + "\n".join(hits)

    def test_pages_read_page_type_field(self):
        for rel in self.PAGES:
            text = (_ROOT / rel).read_text(encoding="utf-8")
            if "AgentView" in rel:
                assert "engineMeta" in text, f"{rel} 未消费 engines/meta（应经 lib/engineMeta.js 读徽标颜色）"
            else:
                assert "page_type" in text, f"{rel} 未消费 page_type 字段（应读后端 annotate 值）"
