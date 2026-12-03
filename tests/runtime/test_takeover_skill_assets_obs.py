import io
import json
import zipfile

from src.domains.runtime.engine import takeover


def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("qa-cli/SKILL.md", "# qa-cli\n")
        zf.writestr("qa-cli/references/cli.md", "# cli\n")
    return buf.getvalue()


class _Storage:
    def temporary_url(self, key, expires=300):
        assert key == "skills/qa-cli/qa-cli.zip"
        return "https://obs.example/qa-cli.zip?sig=x"

    def read_bytes(self, key):
        assert key == "skills/qa-cli/qa-cli.zip"
        return _zip_bytes()


class _FileStorage(_Storage):
    """生产路径桩：实现 read_file，验证落盘分支（不再走 read_bytes）。"""

    def __init__(self, ok=True, raise_exc=None, payload=None):
        self.ok = ok
        self.raise_exc = raise_exc
        self.payload = payload if payload is not None else _zip_bytes()
        self.read_file_calls = 0
        self.read_bytes_calls = 0

    def read_file(self, key, local_path):
        self.read_file_calls += 1
        if self.raise_exc:
            raise self.raise_exc
        if not self.ok:
            return False
        with open(local_path, "wb") as f:
            f.write(self.payload)
        return True

    def read_bytes(self, key):
        self.read_bytes_calls += 1
        return self.payload


def test_skill_assets_resolves_obs_reference(monkeypatch):
    """#5348: 入队降级 OBS 引用必须换 zip_url，不能误当 inline。"""
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _Storage())
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "inline"
    assert assets["zip_url"] == "https://obs.example/qa-cli.zip?sig=x"
    assert assets["files"]["qa-cli/references/cli.md"] == "# cli\n"
    assert assets["has_references"] is True
    assert "skill_no_references" not in warnings


def test_skill_assets_obs_unavailable_is_explicit(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: None)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "none"
    assert assets["has_references"] is False
    assert "skill_obs_unavailable" in warnings
    assert "skill_no_references" not in warnings


def test_skill_assets_unwraps_worker_skill_map(monkeypatch):
    warnings = []
    task = {"skill": "vod-cli", "skill_files": json.dumps({
        "vod-cli": {"SKILL.md": "# vod", "references/vod-runbook.md": "# run"}
    })}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "inline"
    assert assets["files"]["SKILL.md"] == "# vod"
    assert assets["has_references"] is True
    assert "skill_no_references" not in warnings


def test_skill_assets_storage_constructor_error_is_warning(monkeypatch):
    """CS3-08: storage 构造异常必须显式告警，不能触发未绑定 NameError。"""
    import src.domains.runtime.storage as storage_mod

    def boom():
        raise RuntimeError("obs down")

    monkeypatch.setattr(storage_mod, "get_skill_storage", boom)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "none"
    assert "skill_obs_unavailable" in warnings


def test_skill_assets_rejects_zip_path_escape(monkeypatch):
    """B2/CS3: zip 条目路径逃逸必须拒绝，且不能静默丢弃。"""
    import src.domains.runtime.storage as storage_mod

    class _EscapeStorage:
        def temporary_url(self, key, expires=300):
            return "https://obs.example/qa-cli.zip?sig=x"

        def read_bytes(self, key):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("../evil.md", "evil")
                zf.writestr("qa-cli/..", "evil2")
                zf.writestr("qa-cli/SKILL.md", "# ok")
            return buf.getvalue()

    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _EscapeStorage())
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "../evil.md" not in assets["files"]
    assert "qa-cli/.." not in assets["files"]
    assert "skill_files_rejected" in warnings
    assert all(":" not in w for w in warnings), warnings


def test_skill_assets_uses_read_file_production_path(monkeypatch):
    """CS8-02: 生产 storage.read_file 分支必须被覆盖（不能只测 read_bytes 兼容分支）。"""
    import src.domains.runtime.storage as storage_mod
    st = _FileStorage()
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: st)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["has_references"] is True
    assert assets["files"]["qa-cli/references/cli.md"] == "# cli\n"
    assert st.read_file_calls == 1
    assert st.read_bytes_calls == 0


def test_skill_assets_read_file_false_and_raise(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    for st in (_FileStorage(ok=False), _FileStorage(raise_exc=RuntimeError("obs down"))):
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda st=st: st)
        warnings = []
        task = {"skill": "qa-cli",
                "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
        assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
        assert assets["mode"] == "zip"
        assert "skill_obs_read_failed" in warnings


def test_skill_assets_zip_too_large_is_stable_code(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _FileStorage())
    monkeypatch.setattr(takeover, "SKILL_ZIP_MAX_BYTES", 10)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_zip_too_large" in warnings
    assert assets["files"] == {}


def test_skill_assets_multiple_obs_keys_warns(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _FileStorage())
    warnings = []
    task = {"skill": "qa-cli", "skill_files": json.dumps({
        "qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"},
        "extra": {"__obs_key__": "skills/extra/extra.zip"},
    })}
    takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_obs_multiple_keys" in warnings


def test_warn_once_deduplicates():
    warnings = ["skill_files_skipped"]
    takeover._warn_once(warnings, "skill_files_skipped")
    takeover._warn_once(warnings, "skill_files_rejected")
    assert warnings == ["skill_files_skipped", "skill_files_rejected"]


def _zip_with_dir_entry() -> bytes:
    """带目录条目的技能 zip：条目 `qa-cli/references/` 只有 0 字节且以 / 结尾。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("qa-cli/", "")
        zf.writestr("qa-cli/references/", "")
        zf.writestr("qa-cli/SKILL.md", "# qa-cli\n")
        zf.writestr("qa-cli/references/cli.md", "# cli\n")
    return buf.getvalue()


def test_zip_directory_entries_are_skipped(monkeypatch):
    """CS8-02 整改：zip 目录条目不得被当成非法路径（误报 skill_files_rejected），

    也不计入 SKILL_MAX_FILES 条数——删掉 `if info.is_dir(): continue` 本用例必须红。
    """
    import src.domains.runtime.storage as storage_mod
    st = _FileStorage(payload=_zip_with_dir_entry())
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: st)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert set(assets["files"]) == {"qa-cli/SKILL.md", "qa-cli/references/cli.md"}
    assert "skill_files_rejected" not in warnings, warnings
    assert "skill_files_skipped" not in warnings, warnings
    assert assets["has_references"] is True
    assert assets["references_verified"] is True

    # 目录条目不计条数：上限 2 时真实文件刚好 2 条，不应触发截断
    monkeypatch.setattr(takeover, "SKILL_MAX_FILES", 2)
    warnings2 = []
    takeover._skill_assets(task, {"id": "u1"}, warnings2)
    assert "skill_files_truncated" not in warnings2, warnings2


def test_zip_url_only_assets_are_marked_unverified(monkeypatch):
    """I-3 整改：只拿到 zip_url、包内没解析出文件时，references 必须显式标「未核验」。"""
    import src.domains.runtime.storage as storage_mod
    st = _FileStorage(ok=False)  # temporary_url 可用，但 read_file 失败 → 无文件
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: st)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "zip"
    assert assets["zip_url"] == "https://obs.example/qa-cli.zip?sig=x"
    assert assets["has_references"] is True  # 旧行为保留：worker 仍需下载 zip
    assert assets["references_verified"] is False
    assert "skill_references_unverified" in warnings
    assert "skill_obs_read_failed" in warnings


def _zip_custom(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, payload in entries:
            zf.writestr(name, payload)
    return buf.getvalue()


def test_oversized_file_is_skipped_with_stable_code(monkeypatch):
    """CS8-02：单文件超上限 → 跳过该文件并亮 skill_files_skipped（不得整包丢）。"""
    import src.domains.runtime.storage as storage_mod
    payload = _zip_custom([("qa-cli/SKILL.md", b"# ok\n"),
                           ("qa-cli/big.md", b"x" * 40)])
    monkeypatch.setattr(storage_mod, "get_skill_storage",
                        lambda: _FileStorage(payload=payload))
    monkeypatch.setattr(takeover, "SKILL_FILE_MAX_BYTES", 20)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_files_skipped" in warnings, warnings
    assert "qa-cli/big.md" not in assets["files"]
    assert assets["files"]["qa-cli/SKILL.md"] == "# ok\n"


def test_budget_exhaustion_truncates_remaining_entries(monkeypatch):
    """CS8-02：总字节预算耗尽 → 后续条目截断并亮 skill_files_truncated。"""
    import src.domains.runtime.storage as storage_mod
    payload = _zip_custom([("qa-cli/SKILL.md", b"# ok\n")])
    monkeypatch.setattr(storage_mod, "get_skill_storage",
                        lambda: _FileStorage(payload=payload))
    monkeypatch.setattr(takeover, "SKILL_TOTAL_BYTES_BUDGET", 4)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_files_truncated" in warnings, warnings
    assert assets["files"] == {}


def test_non_utf8_entry_is_skipped(monkeypatch):
    """CS8-02：非 UTF-8 条目解码失败 → 跳过并亮 skill_files_skipped（不炸整包）。"""
    import src.domains.runtime.storage as storage_mod
    payload = _zip_custom([("qa-cli/SKILL.md", b"# ok\n"),
                           ("qa-cli/bin.dat", b"\xff\xfe\x00\x01")])
    monkeypatch.setattr(storage_mod, "get_skill_storage",
                        lambda: _FileStorage(payload=payload))
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_files_skipped" in warnings, warnings
    assert "qa-cli/bin.dat" not in assets["files"]
    assert assets["files"]["qa-cli/SKILL.md"] == "# ok\n"


def test_inline_payload_parse_failure_is_logged_and_falls_through(monkeypatch):
    """CS3-07 整改：内联包 JSON 坏了要 warning + 稳定 code，并继续走后续链路。"""
    warnings = []
    task = {"skill": "qa-cli", "skill_files": "{not-json"}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_files_parse_failed" in warnings, warnings
    # 后续平台链路查库：技能不存在（本用例没建表数据）→ 明确告警而非静默空壳
    assert assets["mode"] == "none"
    assert "skill_not_found" in warnings or "skill_assets_error" in warnings, warnings
