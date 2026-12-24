"""Issue #7163: pre-run input sinking + executor idempotent replay regression.

Covers the Spec acceptance at the shared contract the runtime wires in:

1. engine pre-run consumes an input, sinks it, and the independent executor
   replays the same run with exit 0 instead of exit 3;
2. a still-missing input keeps the executor's original exit 3;
3. large inputs go to the deterministic reference form and resolve back;
4. a broken reference is a distinct failure, not a normal "input absent";
5. the atomic replace never lets a reader see a half-written input.json.
"""
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import run_input_artifact as ria
from src.domains.runtime.engine import run_input_sink as ris


def _write(path, content):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    kwargs = {} if isinstance(content, bytes) else {"encoding": "utf-8"}
    with open(path, mode, **kwargs) as f:
        f.write(content)


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _executor_exit(run_dir):
    """Mirror clean-coding's entry: exit 3 only when the input is truly absent."""
    try:
        ris.load_run_input(run_dir)
    except ria.RunInputMissing:
        return 3
    return 0


@pytest.fixture
def input_file(tmp_path):
    path = tmp_path / "incoming" / "input.json"
    _write(str(path), '{"rows": [1, 2, 3]}\n')
    return str(path)


class TestPreburnReplay:
    def test_preburn_then_direct_rerun_exits_zero(self, tmp_path, input_file):
        run_dir = str(tmp_path / "run_7163")
        os.makedirs(run_dir)
        assert _executor_exit(run_dir) == 3

        res = ris.sink_run_input(run_dir, source_path=input_file)

        assert res["form"] == ris.FORM_COPY
        assert os.path.isfile(os.path.join(run_dir, "input.json"))
        assert _read_json(os.path.join(run_dir, "meta.json"))["input_hash"] == res["input_hash"]
        assert _executor_exit(run_dir) == 0

        loaded = ris.load_run_input(run_dir)
        with open(input_file, "rb") as f:
            assert loaded["bytes"] == f.read()
        assert loaded["hash_match"] is True

    def test_missing_input_keeps_exit_three(self, tmp_path):
        run_dir = str(tmp_path / "run_empty")
        os.makedirs(run_dir)
        assert _executor_exit(run_dir) == 3
        with pytest.raises(ria.RunInputMissing):
            ris.load_run_input(run_dir)

    def test_legacy_input_without_meta_hash_still_replays(self, tmp_path):
        run_dir = str(tmp_path / "run_legacy")
        os.makedirs(run_dir)
        _write(os.path.join(run_dir, "input.json"), '{"rows": [7]}\n')

        loaded = ris.load_run_input(run_dir)

        assert loaded["form"] == ris.FORM_COPY
        assert loaded["hash_match"] is None
        assert _executor_exit(run_dir) == 0


class TestLargeInputReference:
    def test_over_cap_writes_deterministic_reference_and_resolves(self, tmp_path):
        src = tmp_path / "incoming" / "big.json"
        payload = json.dumps({"rows": list(range(2000))}, indent=2).encode()
        _write(str(src), payload)
        run_dir = str(tmp_path / "run_big")
        os.makedirs(run_dir)

        res = ris.sink_run_input(run_dir, source_path=str(src), max_inline_bytes=1024)
        first = ris.load_run_input(run_dir)

        assert res["form"] == ris.FORM_REFERENCE
        assert first["form"] == ris.FORM_REFERENCE
        assert first["bytes"] == payload
        assert first["hash_match"] is True
        meta = _read_json(os.path.join(run_dir, "meta.json"))
        assert meta["input_form"] == ris.FORM_REFERENCE
        assert meta["input_content_sha256"] == ris.sha256_bytes(payload)

        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            before = f.read()
        ris.sink_run_input(run_dir, source_path=str(src), max_inline_bytes=1024)
        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            assert f.read() == before

    def test_resink_reference_with_own_input_keeps_reference(self, tmp_path):
        src = tmp_path / "incoming" / "big.json"
        payload = json.dumps({"rows": list(range(2000))}, indent=2).encode()
        _write(str(src), payload)
        run_dir = str(tmp_path / "run_big_resink")
        os.makedirs(run_dir)
        ris.sink_run_input(run_dir, source_path=str(src), max_inline_bytes=1024)

        dest = os.path.join(run_dir, "input.json")
        res = ris.sink_run_input(run_dir, source_path=dest, max_inline_bytes=1024)

        assert res["form"] == ris.FORM_REFERENCE
        loaded = ris.load_run_input(run_dir)
        assert loaded["form"] == ris.FORM_REFERENCE
        assert loaded["bytes"] == payload
        assert loaded["hash_match"] is True
        meta = _read_json(os.path.join(run_dir, "meta.json"))
        assert meta["input_form"] == ris.FORM_REFERENCE
        assert meta["input_content_sha256"] == ris.sha256_bytes(payload)

    def test_resink_legacy_large_copy_stays_copy(self, tmp_path):
        run_dir = str(tmp_path / "run_legacy_big")
        os.makedirs(run_dir)
        payload = json.dumps({"rows": list(range(2000))}, indent=2).encode()
        dest = os.path.join(run_dir, "input.json")
        _write(dest, payload)

        res = ris.sink_run_input(run_dir, source_path=dest, max_inline_bytes=1024)

        assert res["form"] == ris.FORM_COPY
        with open(dest, "rb") as f:
            assert f.read() == payload
        loaded = ris.load_run_input(run_dir)
        assert loaded["form"] == ris.FORM_COPY
        assert loaded["bytes"] == payload
        assert _read_json(os.path.join(run_dir, "meta.json"))["input_form"] == ris.FORM_COPY

    def test_load_detects_reference_doc_when_meta_says_copy(self, tmp_path):
        src = tmp_path / "incoming" / "big.json"
        payload = json.dumps({"rows": list(range(2000))}, indent=2).encode()
        _write(str(src), payload)
        run_dir = str(tmp_path / "run_big_mislabeled")
        os.makedirs(run_dir)
        ris.sink_run_input(run_dir, source_path=str(src), max_inline_bytes=1024)

        meta_path = os.path.join(run_dir, "meta.json")
        meta = _read_json(meta_path)
        meta["input_form"] = ris.FORM_COPY
        _write(meta_path, json.dumps(meta))

        loaded = ris.load_run_input(run_dir)

        assert loaded["form"] == ris.FORM_REFERENCE
        assert loaded["bytes"] == payload

    def test_reference_source_missing_is_distinct_from_absent(self, tmp_path):
        src = tmp_path / "incoming" / "big.json"
        _write(str(src), json.dumps({"rows": list(range(2000))}))
        run_dir = str(tmp_path / "run_big_gone")
        os.makedirs(run_dir)
        ris.sink_run_input(run_dir, source_path=str(src), max_inline_bytes=1024)

        os.unlink(str(src))

        with pytest.raises(ris.RunInputReferenceSourceMissing) as ei:
            ris.load_run_input(run_dir)
        assert ei.value.code == "input_reference_source_missing"

    def test_reference_tamper_exposes_hash_mismatch(self, tmp_path):
        src = tmp_path / "incoming" / "big.json"
        original = json.dumps({"rows": list(range(2000))}).encode()
        _write(str(src), original)
        run_dir = str(tmp_path / "run_big_tamper")
        os.makedirs(run_dir)
        ris.sink_run_input(run_dir, source_path=str(src), max_inline_bytes=1024)

        _write(str(src), bytes([original[0] ^ 0x01]) + original[1:])

        with pytest.raises(ris.RunInputHashMismatch) as ei:
            ris.load_run_input(run_dir)
        assert ei.value.code == "input_hash_mismatch"

    def test_content_over_cap_without_source_fails_closed(self, tmp_path):
        run_dir = str(tmp_path / "run_content")
        os.makedirs(run_dir)
        with pytest.raises(ris.RunInputTooLarge):
            ris.sink_run_input(run_dir, content=b"x" * 64, max_inline_bytes=16)
        assert not os.path.exists(os.path.join(run_dir, "input.json"))


class TestAtomicWrite:
    def test_copy_preserves_raw_bytes(self, tmp_path):
        src = tmp_path / "incoming" / "raw.bin"
        payload = b"\x00\xffnot json\n"
        _write(str(src), payload)
        run_dir = str(tmp_path / "run_raw")
        os.makedirs(run_dir)

        ris.sink_run_input(run_dir, source_path=str(src))

        with open(os.path.join(run_dir, "input.json"), "rb") as f:
            assert f.read() == payload

    def test_concurrent_sink_never_exposes_half_written_input(self, tmp_path, input_file):
        run_dir = str(tmp_path / "run_concurrent")
        os.makedirs(run_dir)
        workers = 8
        barrier = threading.Barrier(workers)
        failures = []

        def _sink():
            barrier.wait()
            try:
                ris.sink_run_input(run_dir, source_path=input_file)
            except Exception as exc:  # noqa: BLE001
                failures.append(exc)

        def _read():
            for _ in range(40):
                try:
                    loaded = ris.load_run_input(run_dir)
                except ria.RunInputMissing:
                    continue
                assert loaded["text"] == '{"rows": [1, 2, 3]}\n'

        threads = [threading.Thread(target=_sink) for _ in range(workers)]
        readers = [threading.Thread(target=_read) for _ in range(2)]
        for t in readers:
            t.start()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for t in readers:
            t.join()

        assert failures == []
        assert ris.load_run_input(run_dir)["hash_match"] is True
        leftovers = [n for n in os.listdir(run_dir) if n.endswith(".tmp")]
        assert leftovers == []