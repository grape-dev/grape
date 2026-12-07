"""Issue #6082：run 落盘登记 input.json 为 artifact + meta.input_hash 独立核验回归。

覆盖 Spec 验收：
1. ``input.json`` 按 stage+path 可被 artifact 取回（登记前 404 / 登记后 200）；
2. ``meta.input_hash`` 非空且与 artifact 内容一致，可独立重算；
3. 缺登记/缺文件时收据显式 ``verifiable=False`` 并带 warning（不静默通过）；
4. 篡改后重算不一致暴露 ``input_hash_mismatch``；
5. 路径安全（``..``/绝对路径/符号链接逃逸）、幂等登记、原子写、旧 meta 字段保留。
"""
import hashlib
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import run_input_artifact as ria


def _write(path, content):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if isinstance(content, bytes):
        with open(path, "wb") as f:
            f.write(content)
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run_6082"
    d.mkdir()
    _write(str(d / "input.json"), '{"rows": [1, 2, 3]}\n')
    return str(d)


class TestRegister:
    def test_meta_input_hash_written_and_non_empty(self, run_dir):
        rec = ria.register_input_artifact(run_dir, now="2026-12-05T00:00:00Z")
        meta = _read(os.path.join(run_dir, "meta.json"))
        assert meta["input_hash"]
        assert meta["input_hash"] == rec["sha256"]
        assert meta["input_stage"] == ria.INPUT_STAGE
        assert meta["input_path"] == ria.INPUT_PATH
        assert meta["input_source"] == ria.INPUT_PATH
        assert meta["input_size"] == os.path.getsize(os.path.join(run_dir, "input.json"))
        assert meta["input_registered_at"] == "2026-12-05T00:00:00Z"
        assert meta["updated_at"] == "2026-12-05T00:00:00Z"

    def test_hash_matches_sha256_of_input(self, run_dir):
        rec = ria.register_input_artifact(run_dir)
        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            expected = hashlib.sha256(f.read()).hexdigest()
        assert rec["sha256"] == expected
        assert ria.compute_input_hash(run_dir) == expected

    def test_artifact_registered_in_manifest(self, run_dir):
        rec = ria.register_input_artifact(run_dir)
        manifest = _read(os.path.join(run_dir, "artifacts.json"))
        assert manifest["version"] == ria.MANIFEST_VERSION
        assert manifest["artifacts"] == [rec]

    def test_preserves_existing_meta_fields(self, run_dir):
        _write(os.path.join(run_dir, "meta.json"), '{"status": "success", "output_hash": "x"}')
        ria.register_input_artifact(run_dir)
        meta = _read(os.path.join(run_dir, "meta.json"))
        assert meta["status"] == "success"
        assert meta["output_hash"] == "x"
        assert meta["input_hash"]

    def test_idempotent_reregister_updates_hash_without_duplicate(self, run_dir):
        ria.register_input_artifact(run_dir)
        _write(os.path.join(run_dir, "input.json"), '{"rows": [9]}\n')
        ria.register_input_artifact(run_dir)
        manifest = _read(os.path.join(run_dir, "artifacts.json"))
        assert len(manifest["artifacts"]) == 1
        meta = _read(os.path.join(run_dir, "meta.json"))
        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            assert meta["input_hash"] == hashlib.sha256(f.read()).hexdigest()

    def test_custom_stage(self, run_dir):
        rec = ria.register_input_artifact(run_dir, stage="01_clean")
        assert rec["stage"] == "01_clean"
        assert ria.resolve_artifact(run_dir, "01_clean", "input.json")["sha256"] == rec["sha256"]

    def test_missing_input_fails_closed(self, tmp_path):
        empty = tmp_path / "empty_run"
        empty.mkdir()
        with pytest.raises(ria.RunInputMissing):
            ria.register_input_artifact(str(empty))
        assert not os.path.exists(os.path.join(str(empty), "meta.json"))

    def test_atomic_write_leaves_no_tmp(self, run_dir):
        ria.register_input_artifact(run_dir)
        leftovers = [n for n in os.listdir(run_dir) if n.endswith(".tmp")]
        assert leftovers == []

    def test_invalid_manifest_not_silently_dropped(self, run_dir):
        _write(os.path.join(run_dir, "artifacts.json"), "not-json")
        with pytest.raises(ria.RunArtifactManifestInvalid):
            ria.register_input_artifact(run_dir)


class TestResolveAndRead:
    def test_unregistered_artifact_is_not_found(self, run_dir):
        with pytest.raises(ria.RunArtifactNotFound) as ei:
            ria.resolve_artifact(run_dir, "input", "input.json")
        assert ei.value.code == "artifact_not_found"

    def test_registered_artifact_resolves_by_stage_and_path(self, run_dir):
        rec = ria.register_input_artifact(run_dir)
        got = ria.resolve_artifact(run_dir, "input", "input.json")
        assert got["sha256"] == rec["sha256"]
        assert got["source"] == "input.json"

    def test_read_artifact_returns_content_and_matching_hash(self, run_dir):
        ria.register_input_artifact(run_dir)
        out = ria.read_artifact(run_dir, "input", "input.json")
        assert out["hash_match"] is True
        assert out["text"] == '{"rows": [1, 2, 3]}\n'
        assert out["bytes"] == out["size"]

    def test_list_artifacts(self, run_dir):
        ria.register_input_artifact(run_dir)
        arts = ria.list_artifacts(run_dir)
        assert [a["stage"] + "/" + a["path"] for a in arts] == ["input/input.json"]

    def test_not_found_lists_available_pairs(self, run_dir):
        ria.register_input_artifact(run_dir)
        with pytest.raises(ria.RunArtifactNotFound) as ei:
            ria.resolve_artifact(run_dir, "input", "missing.json")
        assert "input/input.json" in ei.value.available

    def test_tampered_source_exposes_hash_mismatch_on_read(self, run_dir):
        ria.register_input_artifact(run_dir)
        _write(os.path.join(run_dir, "input.json"), '{"rows": [7]}\n')
        out = ria.read_artifact(run_dir, "input", "input.json")
        assert out["hash_match"] is False
        assert out["actual_sha256"] != out["sha256"]


class TestPathSafety:
    def test_stage_traversal_rejected(self, run_dir):
        with pytest.raises(ria.RunArtifactPathNotAllowed):
            ria.resolve_artifact(run_dir, "..", "input.json")

    def test_path_traversal_rejected(self, run_dir):
        with pytest.raises(ria.RunArtifactPathNotAllowed):
            ria.resolve_artifact(run_dir, "input", "../input.json")

    def test_absolute_path_rejected(self, run_dir):
        with pytest.raises(ria.RunArtifactPathNotAllowed):
            ria.resolve_artifact(run_dir, "input", "/etc/passwd")

    def test_register_source_symlink_escape_rejected(self, tmp_path):
        run = tmp_path / "run_symlink"
        run.mkdir()
        outside = tmp_path / "outside.json"
        _write(str(outside), '{"x": 1}')
        os.symlink(str(outside), str(run / "input.json"))
        with pytest.raises(ria.RunArtifactPathNotAllowed):
            ria.register_input_artifact(str(run))


class TestIntegrity:
    def test_verify_ok_after_register(self, run_dir):
        ria.register_input_artifact(run_dir)
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is True
        assert res["match"] is True
        assert res["code"] == "ok"
        assert res["warning"] == ""

    def test_verify_recomputes_independent_artifact_bytes(self, run_dir):
        ria.register_input_artifact(run_dir)
        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            original = f.read()
        _write(os.path.join(run_dir, "input.json"), '{"rows": [7]}\n')
        res = ria.verify_input_integrity(run_dir, artifact_bytes=original)
        assert res["verifiable"] is True
        assert res["match"] is True
        assert res["source"] == "artifact"

    def test_verify_uses_registered_custom_source(self, run_dir):
        _write(os.path.join(run_dir, "data", "actual.json"), '{"rows": [4, 5]}\n')
        ria.register_input_artifact(run_dir, source="data/actual.json")
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is True
        assert res["match"] is True
        assert res["code"] == "ok"
        assert res["source"] == "data/actual.json"

    def test_verify_custom_source_detects_tamper(self, run_dir):
        _write(os.path.join(run_dir, "data", "actual.json"), '{"rows": [4, 5]}\n')
        ria.register_input_artifact(run_dir, source="data/actual.json")
        _write(os.path.join(run_dir, "data", "actual.json"), '{"rows": [9]}\n')
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is True
        assert res["match"] is False
        assert res["code"] == "input_hash_mismatch"
        assert res["source"] == "data/actual.json"

    def test_verify_registered_source_deleted_is_unverifiable(self, run_dir):
        _write(os.path.join(run_dir, "data", "actual.json"), '{"rows": [4, 5]}\n')
        ria.register_input_artifact(run_dir, source="data/actual.json")
        os.remove(os.path.join(run_dir, "data", "actual.json"))
        assert os.path.isfile(os.path.join(run_dir, "input.json"))
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is False
        assert res["match"] is False
        assert res["code"] == "input_source_missing"
        assert "data/actual.json" in res["warning"]
        assert "runs/<id>/input.json 缺失" not in res["warning"]

    def test_verify_registered_source_illegal_is_unverifiable(self, run_dir):
        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        _write(os.path.join(run_dir, "meta.json"),
               json.dumps({"input_hash": digest, "input_source": "../evil.json"}))
        assert os.path.isfile(os.path.join(run_dir, "input.json"))
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is False
        assert res["match"] is False
        assert res["code"] == "input_source_invalid"
        assert "../evil.json" in res["warning"]
        assert "runs/<id>/input.json 缺失" not in res["warning"]

    def test_verify_detects_tamper(self, run_dir):
        ria.register_input_artifact(run_dir)
        _write(os.path.join(run_dir, "input.json"), '{"rows": [7]}\n')
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is True
        assert res["match"] is False
        assert res["code"] == "input_hash_mismatch"
        assert res["warning"]

    def test_missing_input_hash_is_explicitly_unverifiable(self, run_dir):
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is False
        assert res["match"] is False
        assert res["code"] == "input_hash_missing"
        assert res["warning"]

    def test_missing_input_file_is_explicitly_unverifiable(self, run_dir):
        _write(os.path.join(run_dir, "meta.json"), '{"input_hash": "deadbeef"}')
        os.remove(os.path.join(run_dir, "input.json"))
        res = ria.verify_input_integrity(run_dir)
        assert res["verifiable"] is False
        assert res["code"] == "input_missing"
        assert res["warning"]

    def test_receipt_ok_shape(self, run_dir):
        ria.register_input_artifact(run_dir)
        receipt = ria.build_input_integrity_receipt(run_dir)
        assert receipt == {
            "item": "upstream_untampered",
            "verifiable": True,
            "match": True,
            "expected": receipt["expected"],
            "actual": receipt["actual"],
            "code": "ok",
            "warning": "",
        }
        assert receipt["expected"] == receipt["actual"]

    def test_receipt_marks_unverifiable_when_missing(self, run_dir, caplog):
        with caplog.at_level("WARNING", logger="devops-bot"):
            receipt = ria.build_input_integrity_receipt(run_dir)
        assert receipt["verifiable"] is False
        assert receipt["match"] is False
        assert receipt["code"] == "input_hash_missing"
        assert receipt["warning"]
        assert any(r.levelname == "WARNING" for r in caplog.records)

class TestContractSchema:
    def _schema(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "docs", "issue-6082", "artifact.schema.json")
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_artifact_record_matches_schema_required(self, run_dir):
        rec = ria.register_input_artifact(run_dir)
        required = set(self._schema()["$defs"]["artifactRecord"]["required"])
        assert required == set(rec)

    def test_receipt_matches_schema_required(self, run_dir):
        ria.register_input_artifact(run_dir)
        receipt = ria.build_input_integrity_receipt(run_dir)
        required = set(self._schema()["$defs"]["integrityReceipt"]["required"])
        assert required == set(receipt)

    def test_receipt_code_enum_covers_implementation(self, run_dir, tmp_path):
        enum = set(self._schema()["$defs"]["integrityReceipt"]["properties"]["code"]["enum"])
        ria.register_input_artifact(run_dir)
        assert ria.verify_input_integrity(run_dir)["code"] in enum
        empty_dir = tmp_path / "empty_run"
        empty_dir.mkdir()
        assert ria.verify_input_integrity(str(empty_dir))["code"] in enum
