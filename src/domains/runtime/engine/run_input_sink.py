"""Pre-run input sinking and executor-side input loading for a run directory.

The engine consumes the input during its pre-run (``step/start`` -> ``clean``)
but the run root only keeps ``01_clean/`` and ``run.json``. The independent
executor (``clean-coding``) takes ``<run_root>/<run_id>/input.json`` as its
idempotent-rerun entry and exits 3 when the file is absent, so a pre-run run
cannot be replayed.

This module is the single implementation the runtime wires into both sides:

- :func:`sink_run_input` writes the consumed input to ``<run_dir>/input.json``
  atomically after the engine consumed it (full copy, or a deterministic
  reference document when the input exceeds the inline cap) and registers it
  through :mod:`run_input_artifact` so ``meta.input_hash`` is populated;
- :func:`load_run_input` resolves the payload from either form and recomputes
  ``input_hash``; only a genuinely missing ``input.json`` raises
  :class:`RunInputMissing` (the executor keeps its exit-3 behaviour for that
  case), while an unresolvable reference or a hash mismatch raises a distinct
  error so the executor cannot fail as if the input were simply absent.

The run directory writer and the executor are produced by the task runtime
(vod service), not by this repository; this module is the shared implementation
the runtime wires in. See ``docs/issue-7163/integration.md``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile

from src.domains.runtime.engine.run_input_artifact import (
    INPUT_PATH,
    INPUT_STAGE,
    RunInputMissing,
    atomic_write_bytes,
    atomic_write_json,
    env_int,
    fsync_dir,
    register_input_artifact,
    sha256_bytes,
    sha256_file,
)

log = logging.getLogger("devops-bot")

__all__ = [
    "DEFAULT_MAX_INLINE_BYTES",
    "FIELD_INPUT_CONTENT_SHA256",
    "FIELD_INPUT_FORM",
    "FIELD_INPUT_REF_SOURCE",
    "FORM_COPY",
    "FORM_REFERENCE",
    "MAX_INLINE_ENV",
    "REFERENCE_MARKER",
    "REFERENCE_VERSION",
    "RunInputHashMismatch",
    "RunInputReferenceInvalid",
    "RunInputReferenceSourceMissing",
    "RunInputSinkError",
    "RunInputTooLarge",
    "default_max_inline_bytes",
    "is_reference_doc",
    "load_run_input",
    "sink_run_input",
]

DEFAULT_MAX_INLINE_BYTES = 1048576
MAX_INLINE_ENV = "RUN_INPUT_MAX_INLINE_BYTES"

REFERENCE_MARKER = "__run_input_ref__"
REFERENCE_VERSION = 1

FIELD_INPUT_FORM = "input_form"
FIELD_INPUT_CONTENT_SHA256 = "input_content_sha256"
FIELD_INPUT_REF_SOURCE = "input_ref_source"

FORM_COPY = "copy"
FORM_REFERENCE = "reference"

_HASH_ALGORITHM = "sha256"


class RunInputSinkError(Exception):

    code = "run_input_sink_error"


class RunInputTooLarge(RunInputSinkError):

    code = "input_too_large"


class RunInputReferenceInvalid(RunInputSinkError):

    code = "input_reference_invalid"


class RunInputReferenceSourceMissing(RunInputSinkError):

    code = "input_reference_source_missing"


class RunInputHashMismatch(RunInputSinkError):

    code = "input_hash_mismatch"


def default_max_inline_bytes() -> int:
    """Inline-copy cap; inputs at or below it are copied, larger ones referenced."""
    return env_int(MAX_INLINE_ENV, DEFAULT_MAX_INLINE_BYTES)


def _run_dir(run_dir) -> str:
    raw = os.fspath(run_dir) if run_dir is not None else ""
    path = str(raw or "").strip()
    if not path:
        raise RunInputMissing("run_dir 为空")
    return os.path.abspath(path)


def _input_path(run_dir: str) -> str:
    return os.path.join(run_dir, INPUT_PATH)


def is_reference_doc(payload) -> bool:
    return (isinstance(payload, dict)
            and payload.get(REFERENCE_MARKER) == REFERENCE_VERSION)


def _atomic_copy_and_hash(src_path: str, dest_path: str) -> tuple[int, str]:
    """Copy ``src_path`` to ``dest_path`` atomically, hashing the copied bytes."""
    directory = os.path.dirname(os.path.abspath(dest_path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(dest_path) + ".",
                               suffix=".tmp", dir=directory)
    digest = hashlib.sha256()
    size = 0
    try:
        with open(src_path, "rb") as src, os.fdopen(fd, "wb") as dst:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, dest_path)
        fsync_dir(directory)
        return size, digest.hexdigest()
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError as exc:
                log.debug("run_input_sink: 临时文件清理失败: %s", exc)


def _reference_doc(source: str, size: int, digest: str) -> dict:
    # Deterministic: same source/size/hash produces byte-identical input.json,
    # so a repeated sink over the same run does not change input_hash.
    return {
        REFERENCE_MARKER: REFERENCE_VERSION,
        "algorithm": _HASH_ALGORITHM,
        "sha256": digest,
        "size": size,
        "source": source,
    }


def _write_payload(run_dir: str, *, source_path, content, cap: int):
    """Write input.json and return ``(form, payload_size, payload_sha256, source)``."""
    dest = _input_path(run_dir)
    if content is not None:
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if len(data) > cap:
            raise RunInputTooLarge(
                f"输入 {len(data)} 字节超过内联上限 {cap}，且未提供 source_path，"
                "无法写确定性引用")
        atomic_write_bytes(dest, data)
        return FORM_COPY, len(data), sha256_bytes(data), INPUT_PATH

    src = os.path.abspath(os.fspath(source_path))
    if not os.path.isfile(src):
        raise RunInputMissing(f"input 源文件缺失: {src}（run_dir={run_dir}）")
    if os.path.realpath(src) == os.path.realpath(dest):
        # Re-sinking the run's own input.json must keep the form already on
        # disk: a reference document stays a reference (registered with its
        # declared size/hash), a plain copy stays a copy regardless of size.
        # Reading a reference document's bytes as the payload, or overwriting
        # the input with a reference to itself, hands the executor wrong input.
        return _describe_existing_input(src, run_dir)
    size = os.path.getsize(src)
    if size <= cap:
        written_size, digest = _atomic_copy_and_hash(src, dest)
        return FORM_COPY, written_size, digest, INPUT_PATH

    digest = sha256_file(src)
    atomic_write_json(dest, _reference_doc(src, size, digest))
    return FORM_REFERENCE, size, digest, src


def _describe_existing_input(path: str, run_dir: str):
    """Describe an in-place input.json as ``(form, size, payload_sha256, source)``."""
    size = os.path.getsize(path)
    digest = sha256_file(path)
    try:
        with open(path, "rb") as f:
            doc = json.loads(f.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        doc = None
    if not is_reference_doc(doc):
        return FORM_COPY, size, digest, INPUT_PATH
    source, ref_size, ref_hash = _parse_reference(doc, run_dir)
    return FORM_REFERENCE, ref_size, ref_hash, source


def sink_run_input(run_dir, *, source_path=None, content=None,
                   max_inline_bytes=None, stage: str = INPUT_STAGE,
                   now=None) -> dict:
    """Persist the consumed input to ``<run_dir>/input.json`` and register it.

    Call once the engine has consumed the input for the stage. Pick exactly one
    of ``source_path`` (the consumed input file) or ``content`` (the bytes the
    engine already read). Over the inline cap a ``source_path`` is required:
    the run root then stores a deterministic ``{source, sha256, size,
    algorithm}`` reference instead of a copy.

    ``meta.input_hash`` always hashes the bytes of ``input.json`` (the full copy
    or the reference document), which keeps it identical to the artifact
    record; ``meta.input_content_sha256`` carries the payload hash for both
    forms. Returns the same shape for either form.
    """
    run_dir = _run_dir(run_dir)
    if not os.path.isdir(run_dir):
        raise RunInputMissing(f"run 目录不存在: {run_dir}")
    if (source_path is None) == (content is None):
        raise RunInputSinkError("source_path 与 content 必须且只能提供一个")

    cap = (max_inline_bytes if max_inline_bytes is not None
           else default_max_inline_bytes())
    form, size, content_hash, source = _write_payload(
        run_dir, source_path=source_path, content=content, cap=cap)

    extra = {
        FIELD_INPUT_FORM: form,
        FIELD_INPUT_CONTENT_SHA256: content_hash,
    }
    if form == FORM_REFERENCE:
        extra[FIELD_INPUT_REF_SOURCE] = source
    record = register_input_artifact(
        run_dir, stage=stage, path=INPUT_PATH, source=INPUT_PATH,
        now=now, extra_meta=extra)
    return {
        "form": form,
        "input_path": INPUT_PATH,
        "input_hash": record["sha256"],
        "content_sha256": content_hash,
        "size": size,
        "source": source,
    }


def _load_meta(run_dir: str) -> dict:
    meta_path = os.path.join(run_dir, "meta.json")
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        log.warning(f"run_input_sink: meta 读取失败 path={meta_path}: {exc}")
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_reference_source(run_dir: str, source) -> str:
    raw = str(source or "").strip()
    if not raw:
        raise RunInputReferenceInvalid("引用缺少 source 字段")
    if os.path.isabs(raw):
        return raw
    return os.path.abspath(os.path.join(run_dir, raw))


def _parse_reference(doc: dict, run_dir: str) -> tuple[str, int, str]:
    digest = str(doc.get("sha256") or "")
    if str(doc.get("algorithm") or "").lower() != _HASH_ALGORITHM:
        raise RunInputReferenceInvalid(
            f"引用算法不受支持: {doc.get('algorithm')!r}（需 {_HASH_ALGORITHM}）")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest.lower()):
        raise RunInputReferenceInvalid(f"引用 sha256 非法: {digest!r}")
    raw_size = doc.get("size")
    if isinstance(raw_size, bool):
        raise RunInputReferenceInvalid(f"引用 size 非法: {raw_size!r}")
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        raise RunInputReferenceInvalid(
            f"引用 size 非法: {raw_size!r}") from None
    if size < 0:
        raise RunInputReferenceInvalid(f"引用 size 非法: {size}")
    return _resolve_reference_source(run_dir, doc.get("source")), size, digest.lower()


def load_run_input(run_dir) -> dict:
    """Resolve a run's input payload from the full copy or the reference form.

    ``RunInputMissing`` means no ``input.json`` at all: the executor keeps its
    original exit-3 behaviour. Any other failure (unreadable reference, missing
    referenced source, hash mismatch) is a distinct error code, so the caller
    must not report it as a normal "input absent" exit.
    """
    run_dir = _run_dir(run_dir)
    path = _input_path(run_dir)
    if not os.path.isfile(path):
        raise RunInputMissing(f"runs/<id>/input.json 缺失: {run_dir}")

    with open(path, "rb") as f:
        artifact_bytes = f.read()
    artifact_hash = sha256_bytes(artifact_bytes)
    meta = _load_meta(run_dir)
    expected_hash = str(meta.get("input_hash") or "")

    form_hint = str(meta.get(FIELD_INPUT_FORM) or "").strip().lower()
    # Always inspect the bytes for the reference marker, even when meta says
    # copy: a run re-sunk before this contract kept a reference document on disk
    # while meta.input_form read copy, and treating those bytes as the payload
    # would silently hand the executor the reference document instead of input.
    try:
        doc = json.loads(artifact_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        doc = None
    if form_hint == FORM_REFERENCE and not is_reference_doc(doc):
        raise RunInputReferenceInvalid(
            f"meta.input_form=reference，但 input.json 不是引用文档（run_dir={run_dir}）")

    if is_reference_doc(doc):
        source, size, ref_hash = _parse_reference(doc, run_dir)
        if not os.path.isfile(source):
            raise RunInputReferenceSourceMissing(
                f"引用输入源缺失: {source}（run_dir={run_dir}）")
        actual_size = os.path.getsize(source)
        if actual_size != size:
            raise RunInputReferenceInvalid(
                f"引用 size 不一致: 登记 {size}，实取 {actual_size}（{source}）")
        payload = _read_bytes(source)
        payload_hash = sha256_bytes(payload)
        form = FORM_REFERENCE
    else:
        source = INPUT_PATH
        payload = artifact_bytes
        payload_hash = artifact_hash
        ref_hash = ""
        form = FORM_COPY

    if expected_hash and artifact_hash != expected_hash:
        raise RunInputHashMismatch(
            f"input.json 重算 {artifact_hash} 与 meta.input_hash {expected_hash} 不一致")
    if form == FORM_REFERENCE and payload_hash != ref_hash:
        raise RunInputHashMismatch(
            f"引用源重算 {payload_hash} 与引用 sha256 {ref_hash} 不一致（{source}）")
    declared_content = str(meta.get(FIELD_INPUT_CONTENT_SHA256) or "")
    if declared_content and payload_hash != declared_content:
        raise RunInputHashMismatch(
            f"负载重算 {payload_hash} 与 meta.input_content_sha256 "
            f"{declared_content} 不一致")
    verified = bool(expected_hash) or (form == FORM_REFERENCE and bool(ref_hash))
    return _result(form, source, payload, payload_hash, artifact_hash,
                   expected_hash, ref_hash, True if verified else None)


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _result(form, source, payload, payload_hash, artifact_hash,
            expected_hash, ref_hash, hash_match) -> dict:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        text = payload.decode("utf-8", errors="replace")
    return {
        "form": form,
        "source": source,
        "bytes": payload,
        "text": text,
        "size": len(payload),
        "input_hash": expected_hash or artifact_hash,
        "artifact_sha256": artifact_hash,
        "content_sha256": payload_hash,
        "reference_sha256": ref_hash,
        "hash_match": hash_match,
    }