from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[2]
SRC = REPO / "src"


def _py_files(root: pathlib.Path):
    for p in root.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        yield p


def test_admin_repository_is_the_only_card_writer():
    hits = []
    for p in _py_files(SRC):
        text = p.read_text(encoding="utf-8", errors="ignore")
        if "upsert_admin(" in text:
            hits.append(str(p.relative_to(REPO)))
    assert set(hits) == {"src/kernel/persistence/repositories_platform_object.py",
                         "src/domains/mgmt/admin/platform_cards/repository.py"}, (
        f"upsert_admin 调用方应只有定义处 + 管理面仓储，实际: {sorted(hits)}"
    )
    assert len(hits) == 2, f"存在重复出现的调用点文件: {sorted(hits)}"


def test_admin_save_does_not_use_upsert_manual():
    p = SRC / "domains/mgmt/admin/platform_cards/repository.py"
    text = p.read_text(encoding="utf-8")
    assert "upsert_manual(" not in text, "管理面保存必须走 upsert_admin（避免 config_owned 拦写）"


def test_no_meta_write_for_card_definition():
    offenders = []
    for p in _py_files(SRC / "domains" / "mgmt"):
        text = p.read_text(encoding="utf-8", errors="ignore")
        for key in ("vcs_providers_config", "vcs_platform_overrides"):
            if re.search(rf"\(\s*[\"']{key}[\"']\s*,", text):
                offenders.append(f"{p.relative_to(REPO)}: {key}")
    assert not offenders, f"mgmt 域仍有卡定义 meta 写入: {offenders}"


def test_overrides_layer_only_in_degraded_assembly():
    allowed = {
        "src/domains/runtime/vcs/card_overrides.py",
        "src/domains/runtime/vcs/card_sources.py",
        "src/domains/runtime/vcs/platform_card.py",
        "src/domains/runtime/public/__init__.py",
        "src/domains/mgmt/admin/platform_cards/service.py",
    }
    offenders = []
    for p in _py_files(SRC):
        rel = str(p.relative_to(REPO))
        text = p.read_text(encoding="utf-8", errors="ignore")
        if "vcs_platform_overrides" in text and rel not in allowed:
            offenders.append(rel)
    assert not offenders, f"覆盖层 meta 键出现未授权位置: {offenders}"
