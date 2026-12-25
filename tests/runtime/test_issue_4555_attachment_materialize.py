"""Issue #4555：任务附件物化 + prompt 引用路径自检回归。

覆盖 #2123 Spec 验收标准：
- 带非图片附件：{issue_workdir}/attachments/{filename} 存在，可直接 read；
- 物化失败（下载失败/超限）：不写死文件，prompt 缺失路径改写为带 expires_at 的签名 URL；
- 路径自检输出缺失清单；无附件不产生空「## User Attachments」段；
- OBS（storage_key 直连）与本地（local_path 复制）双存储均覆盖，不连真实 OBS。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.domains.runtime.engine import attachment_materialize as am
from src.kernel.endpoint_guard import PinnedTarget


class _FakeStorage:
    def __init__(self, objects=None):
        self.objects = objects or {}
        self.read_keys = []

    def read_bytes(self, key):
        self.read_keys.append(key)
        return self.objects.get(key)


class _FakeResp:
    status = 200

    def __init__(self, data):
        self._data = data
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        if self._pos >= len(self._data):
            return b""
        if size is None or size < 0:
            size = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


def _att(filename="spec.md", **kw):
    base = {"filename": filename, "url": "https://signed.example/" + filename,
            "size": 4, "is_image": False, "expires_at": "2026-12-15T00:00:00+00:00",
            "storage_key": "", "local_path": ""}
    base.update(kw)
    return base


def test_materialize_obs_storage_key_writes_bytes(monkeypatch, tmp_path):
    fake = _FakeStorage({"pre/issue_attachments/o/r/1/spec.md": b"hello"})
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments([_att(storage_key="pre/issue_attachments/o/r/1/spec.md")], dest)
    assert res["materialized"] == ["spec.md"]
    assert res["degraded"] == []
    with open(os.path.join(dest, "spec.md"), "rb") as fh:
        assert fh.read() == b"hello"
    assert fake.read_keys == ["pre/issue_attachments/o/r/1/spec.md"]


def test_materialize_local_path_copies_file(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    src = tmp_path / "local-spec.md"
    src.write_bytes(b"local")
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments([_att(local_path=str(src))], dest)
    assert res["materialized"] == ["spec.md"]
    with open(os.path.join(dest, "spec.md"), "rb") as fh:
        assert fh.read() == b"local"


def test_materialize_url_fallback_downloads(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    target = PinnedTarget(
        url="https://signed.example/spec.md", scheme="https", host="signed.example",
        port=443, netloc="signed.example", pinned_ip="93.184.216.34",
        request_path="/spec.md")
    monkeypatch.setattr(am, "resolve_pinned_target", lambda url, allow_private=False: target)
    resp = _FakeResp(b"from-url")

    class _Conn:
        def request(self, method, path, headers=None):
            return None

        def getresponse(self):
            return resp

        def close(self):
            return None

    monkeypatch.setattr(am, "open_pinned_connection", lambda target, timeout=None: _Conn())
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments([_att()], dest)
    assert res["materialized"] == ["spec.md"]
    with open(os.path.join(dest, "spec.md"), "rb") as fh:
        assert fh.read() == b"from-url"


def test_materialize_download_failure_degrades_without_dead_file(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    target = PinnedTarget(
        url="https://signed.example/spec.md", scheme="https", host="signed.example",
        port=443, netloc="signed.example", pinned_ip="93.184.216.34",
        request_path="/spec.md")
    monkeypatch.setattr(am, "resolve_pinned_target", lambda url, allow_private=False: target)

    def _open(target, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(am, "open_pinned_connection", _open)
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments([_att()], dest)
    assert res["materialized"] == []
    assert res["degraded"][0]["filename"] == "spec.md"
    assert not os.path.exists(os.path.join(dest, "spec.md"))


def test_materialize_oversize_degrades_before_write(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    dest = str(tmp_path / "attachments")
    res = am.materialize_attachments([_att(size=999)], dest, max_bytes=10)
    assert res["materialized"] == []
    assert "size limit" in res["degraded"][0]["reason"]
    assert not os.path.exists(os.path.join(dest, "spec.md"))


def test_selfcheck_missing_ref_rewritten_to_signed_url(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    ref = os.path.join(dest, "spec.md")
    prompt = f"read {ref} now"
    out, missing = am.rewrite_prompt_attachment_refs(prompt, dest, [_att()])
    assert missing == ["spec.md"]
    assert ref not in out
    assert "https://signed.example/spec.md" in out
    assert "expires_at: 2026-12-15T00:00:00+00:00" in out


def test_selfcheck_present_ref_kept(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    ref = os.path.join(dest, "spec.md")
    with open(ref, "wb") as fh:
        fh.write(b"x")
    prompt = f"read {ref} now"
    out, missing = am.rewrite_prompt_attachment_refs(prompt, dest, [_att()])
    assert missing == []
    assert out == prompt


def test_placeholder_fallback_rewrites_missing_to_url(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    prompt = "read {{ATTACHMENTS_DIR}}/spec.md"
    out = am.rewrite_unresolved_attachments_placeholder(prompt, dest, [_att()])
    assert "{{ATTACHMENTS_DIR}}" not in out
    assert "https://signed.example/spec.md" in out


def test_safe_filename_rejects_dot_and_dotdot():
    assert am._safe_filename(".") == ""
    assert am._safe_filename("..") == ""
    assert am._safe_filename("../../etc/passwd") == "passwd"


def test_parse_attachments_accepts_list_and_json_and_bad():
    import json as _json
    assert am.parse_attachments([_att()])[0]["filename"] == "spec.md"
    assert am.parse_attachments(_json.dumps([_att()]))[0]["filename"] == "spec.md"
    assert am.parse_attachments(None) == []
    assert am.parse_attachments("not-json") == []
    assert am.parse_attachments('{"a": 1}') == []


def test_apply_prompt_placeholder_present_rewritten_to_local(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    ref = os.path.join(dest, "spec.md")
    with open(ref, "wb") as fh:
        fh.write(b"x")
    out, missing = am.apply_attachment_prompt(
        "read {{ATTACHMENTS_DIR}}/spec.md", dest, [_att()])
    assert missing == []
    assert out == f"read {ref}"


def test_apply_prompt_placeholder_missing_rewritten_to_url(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    out, missing = am.apply_attachment_prompt(
        "read {{ATTACHMENTS_DIR}}/spec.md", dest, [_att()])
    assert missing == ["spec.md"]
    assert "{{ATTACHMENTS_DIR}}" not in out
    assert "https://signed.example/spec.md" in out


# ---------- _attach_list 元数据口径（#1996 同源 expires_at） ----------

def test_attach_list_obs_metadata_has_expires_at_and_storage_key(monkeypatch):
    import src.domains.runtime.issues_center as ic

    class _Obs:
        def __init__(self):
            self.key = ic._attach_obs_key("o", "r", 1, "spec.md")

        def list_objects_with_meta(self, prefix, cursor="", limit=1000):
            return [{"key": self.key, "size": 3}], None

        def temporary_url(self, key, expires=300):
            return f"https://obs.example/{key}?Expires={expires}"

    fake = _Obs()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    atts = ic._attach_list("o", "r", 1, materialize_meta=True)
    assert atts[0]["expires_at"]
    assert atts[0]["storage_key"] == fake.key
    assert atts[0]["local_path"] == ""


def test_attach_list_local_metadata_permanent_url(monkeypatch, tmp_path):
    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url",
                        lambda: "https://grape.test")
    ic._attach_save("o", "r", 1, "spec.md", b"abc")
    atts = ic._attach_list("o", "r", 1, materialize_meta=True)
    assert atts[0]["expires_at"] == ""
    assert atts[0]["storage_key"] == ""
    assert atts[0]["local_path"].endswith("spec.md")
    assert os.path.isfile(atts[0]["local_path"])


# ---------- prompt 分级：本地路径优先；无附件不渲染空段 ----------

def _inject(monkeypatch, agent_type, attachments):
    import src.kernel.prompt_builder as pb
    monkeypatch.setattr("src.domains.runtime.issues_center._attach_list",
                        lambda *a, **k: list(attachments), raising=False)
    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_user_images",
                        lambda *a, **k: {"ok": [], "failed": []}, raising=False)
    monkeypatch.setattr("src.domains.runtime.issues_center._collect_issue_media_attachments",
                        lambda *a, **k: {"ok": [], "failed": []}, raising=False)
    monkeypatch.setattr(pb, "_collect_comment_files_for_injection",
                        lambda *a, **k: "", raising=False)
    pb._USER_IMAGE_CACHE.clear()
    pb._COMMENT_MEDIA_CACHE.clear()
    pb._COMMENT_FILE_CACHE.clear()
    parts = []
    evt = {"type": "a2a_event", "source": "gitcode", "repository": "grape-dev/grape",
           "repo_key": "gitcode:grape-dev/grape", "issue_id": "#4555",
           "payload": {"issue": {"number": 4555, "title": "t", "body": "b"}}}
    pb._inject_attachments_by_role(parts, "gitcode:grape-dev/grape", "#4555",
                                   agent_type, 0, evt=evt)
    return "\n".join(parts)


FILE = {"filename": "spec.md", "url": "https://signed.example/spec.md",
        "size": 4, "is_image": False, "expires_at": "2026-12-15T00:00:00+00:00"}


def test_coding_prompt_uses_local_placeholder_with_url_fallback(monkeypatch):
    out = _inject(monkeypatch, "coding", [FILE])
    assert "## User Attachments" in out
    assert "{{ATTACHMENTS_DIR}}/spec.md" in out
    assert "https://signed.example/spec.md" in out
    assert "expires_at: 2026-12-15T00:00:00+00:00" in out


def test_issue_prompt_uses_local_placeholder(monkeypatch):
    out = _inject(monkeypatch, "issue", [FILE])
    assert "## User Attachments" in out
    assert "{{ATTACHMENTS_DIR}}/spec.md" in out


def test_vod_prompt_keeps_url_with_expiry(monkeypatch):
    out = _inject(monkeypatch, "vod", [FILE])
    assert "https://signed.example/spec.md" in out
    assert "expires_at: 2026-12-15T00:00:00+00:00" in out
    assert "{{ATTACHMENTS_DIR}}" not in out


def test_no_attachments_no_empty_section(monkeypatch):
    for role in ("vod", "issue", "coding"):
        out = _inject(monkeypatch, role, [])
        assert "## User Attachments" not in out

# ---------- 派发 payload / direct evt 透传 ----------

def test_task_columns_include_attachments():
    from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST
    assert "attachments" in _TASK_COLUMNS_LIST


def test_collect_dispatch_attachments_reuses_attach_list(monkeypatch):
    from src.domains.runtime.engine import service
    monkeypatch.setattr("src.domains.runtime.issues_center._attach_list",
                        lambda owner, repo, num, **k: [_att()], raising=False)
    out = service._collect_dispatch_attachments("gitcode:o/r", "#4555", "coding")
    assert out and out[0]["filename"] == "spec.md"


def test_collect_dispatch_attachments_skips_qa(monkeypatch):
    from src.domains.runtime.engine import service
    called = []
    monkeypatch.setattr("src.domains.runtime.issues_center._attach_list",
                        lambda *a, **k: called.append(a) or [], raising=False)
    assert service._collect_dispatch_attachments("gitcode:o/r", "#4555", "qa") == []
    assert called == []


def test_rebuild_evt_from_task_restores_attachments():
    import json
    from src.domains.runtime.engine.local_claimer import _rebuild_evt_from_task
    task = {"repo_key": "gitcode:o/r", "issue_id": "#4555", "event_seq": 0,
            "attachments": json.dumps([_att()])}
    evt = _rebuild_evt_from_task(task)
    assert evt["attachments"][0]["filename"] == "spec.md"


def test_attach_list_default_hides_server_paths(monkeypatch, tmp_path):
    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: None)
    monkeypatch.setattr("src.domains.mgmt.public.get_browser_callback_url",
                        lambda: "https://grape.test")
    ic._attach_save("o", "r", 1, "spec.md", b"abc")
    atts = ic._attach_list("o", "r", 1)
    assert "storage_key" not in atts[0]
    assert "local_path" not in atts[0]


# ---------- 角色门控 / 清单外占位符降级（复审 edge） ----------

def test_collect_task_attachments_role_gate_and_repo_issue(monkeypatch):
    import src.domains.runtime.issues_center as ic
    called = []
    monkeypatch.setattr(ic, "_attach_list",
                        lambda owner, repo, num, **k: called.append((owner, repo, num)) or [_att()],
                        raising=False)
    # 非附件角色 → 不回查、不触发 _attach_list
    assert ic.collect_task_attachments("gitcode:o/r", "#4555", "qa") == []
    assert ic.collect_task_attachments("gitcode:o/r", "#4555", "sre") == []
    assert called == []
    # 附件角色 + 合法 repo/issue → 采集
    out = ic.collect_task_attachments("gitcode:o/r", "#4555", "coding")
    assert out and out[0]["filename"] == "spec.md"
    assert called == [("o", "r", "4555")]
    # repo/issue 缺失 → 空清单
    assert ic.collect_task_attachments("", "#4555", "coding") == []
    assert ic.collect_task_attachments("gitcode:o/r", "", "coding") == []


def test_unknown_placeholder_not_replaced_to_absolute_dead_path(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    # 清单仅含 spec.md，但 prompt 引用了清单外的 gone.md（构建与执行间清单过期）
    prompt = "read {{ATTACHMENTS_DIR}}/gone.md and {{ATTACHMENTS_DIR}}/spec.md"
    out = am.rewrite_unresolved_attachments_placeholder(prompt, dest, [_att()])
    assert os.path.join(dest, "gone.md") not in out
    assert "{{ATTACHMENTS_DIR}}/gone.md" in out
    # 已知附件缺失 → 签名 URL（不虚构，走真实 url）
    assert "https://signed.example/spec.md" in out


def test_known_present_placeholder_becomes_local_and_bare_marker_becomes_dir(tmp_path):
    dest = str(tmp_path / "attachments")
    os.makedirs(dest)
    with open(os.path.join(dest, "spec.md"), "wb") as fh:
        fh.write(b"x")
    out = am.rewrite_unresolved_attachments_placeholder(
        "read {{ATTACHMENTS_DIR}}/spec.md via {{ATTACHMENTS_DIR}}", dest, [_att()])
    assert out == f"read {os.path.join(dest, 'spec.md')} via {dest}"
