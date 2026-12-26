import re
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent.parent / "src"

_CHANNEL_COLS = ("feishu_open_id", "feishu_name")

_WHITELIST = {
    "domains/runtime/im/channel_directory.py",
    "kernel/session_manager.py",
    "kernel/prompt_builder.py",
}


def test_s110_um_channel_columns_boundary():
    import re as _re
    _SQL_UM = _re.compile(
        r"(FROM|UPDATE|INSERT\s+INTO|DELETE\s+FROM|JOIN)\s+unified_user_mapping", re.I)
    SNAPSHOT = {
        "domains/mgmt/admin/cooldown.py", "api/issues_center.py",
        "domains/mgmt/routes/agents.py", "domains/mgmt/routes/grape_auth.py",
        "domains/runtime/routes/pipeline.py", "domains/mgmt/routes/settings.py",
        "api/session_store.py", "api/db_setup.py",
        "domains/insight/observability/alerts.py", "domains/runtime/engine/engine_select.py",
        "domains/runtime/im/engine_wiring.py", "domains/runtime/routes/chat.py",
        "kernel/session_manager.py", "kernel/prompt_builder.py",
    }
    new_sites = []
    for f in (_SRC).rglob("*.py"):
        rel = str(f.relative_to(_SRC))
        if rel in _WHITELIST:
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if _SQL_UM.search(text) and rel not in SNAPSHOT:
            new_sites.append(rel)
    assert not new_sites, (
        "um 表出现快照外的新 SQL 触点（G1 搁置期：新触点必须走 channel_directory，"
        f"或经重估后登记进快照）：{new_sites}"
    )


def test_s110_channel_directory_is_single_writer():
    cd = (_SRC / "domains" / "runtime" / "im" / "channel_directory.py").read_text(encoding="utf-8")
    assert "unified_user_mapping" in cd, "channel_directory 必须是 um 通道数据的权威访问层"
    known = {
        "domains/runtime/routes/chat.py": {"bind_feishu_identity"},
        "domains/mgmt/routes/feishu_onboard.py": {"bind_feishu_identity"},
        "domains/runtime/im/feishu_async.py": {"bind_feishu_identity", "update_unified_user_info"},
        "domains/runtime/im/handler_async.py": {"bind_feishu_identity"},
        "kernel/session_manager.py": {"bind_feishu_identity", "update_unified_user_info"},
    }
    legacy_writers = ("bind_feishu_identity", "update_unified_user_info")
    import re as _re2
    found = {}
    for f in (_SRC).rglob("*.py"):
        rel = str(f.relative_to(_SRC))
        if rel in _WHITELIST or rel == "domains/runtime/im/channel_directory.py":
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        for w in legacy_writers:
            if (f"import {w}" in text or f", {w}" in text or f"{w}," in text
                    or f"{w}(" in text):
                found.setdefault(rel, set()).add(w)
    for rel, ws in found.items():
        for w in ws:
            assert rel in known and w in known.get(rel, set()), (
                f"新的遗留 um 通道写入引用（边界侵蚀，需登记进快照或改走 "
                f"channel_directory）：{rel} -> {w}")
