#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.kernel import worker_package as wp
from src.kernel.config import log
from src.domains.runtime.storage import worker_package_obs as wpo

PEER_URLS_ENV = "GRAPE_WORKER_PACKAGE_PEER_URLS"
PEER_TOKEN_ENV = "GRAPE_WORKER_PACKAGE_PEER_TOKEN"
RETAIN_VERSIONS = 30
LOCK_TTL_SECONDS = 300
LOCK_WAIT_ENV = "GRAPE_WORKER_PACKAGE_PUBLISH_LOCK_WAIT_SECONDS"


def _lock_wait_seconds() -> float:
    raw = (os.environ.get(LOCK_WAIT_ENV) or "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return 30.0


class PublishError(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", wp.ROOT, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _variant_version() -> str:
    return wp.package_version(force=True)


def _cached_variant_version() -> str:
    try:
        with open(wp.VERSION_PATH, encoding="utf-8") as fh:
            value = fh.read().strip()
            if value:
                return value
    except Exception:
        pass
    return _variant_version()


def _verify_built_package(pkg: str, source_version: str) -> None:
    if not pkg or not os.path.isfile(pkg):
        raise PublishError("build package artifact missing")
    try:
        with tarfile.open(pkg, "r:gz") as tar:
            names = tar.getnames()
        if "grape-worker/VERSION" not in names:
            raise PublishError("built package missing grape-worker/VERSION")
        if "grape-worker/SHA256SUMS" not in names:
            raise PublishError("built package missing grape-worker/SHA256SUMS")
    except PublishError:
        raise
    except Exception as exc:
        raise PublishError(f"built package integrity check failed: {exc}") from exc
    pkg_version = ""
    try:
        pkg_version = wp.pkg_code_version(pkg)
    except Exception:
        pkg_version = ""
    if not pkg_version:
        raise PublishError("built package VERSION unreadable")
    if wp.normalize_worker_version(pkg_version) != wp.normalize_worker_version(source_version):
        raise PublishError(
            f"built package VERSION mismatch: package={pkg_version} expected={source_version}")


def _read_manifest(cfg: wpo.WorkerPackageObsConfig, client) -> dict | None:
    try:
        data, reason = wpo.get_object_bytes(cfg, client, wpo.manifest_pointer_key(cfg))
    except wpo.WorkerPackageUnavailable as err:
        if err.reason == wpo.REASON_MANIFEST_MISSING:
            return None
        raise PublishError(str(err)) from err
    if reason or data is None:
        return None
    try:
        raw = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise PublishError(f"current.json invalid json: {exc}") from exc
    if not isinstance(raw, dict):
        raise PublishError("current.json is not an object")
    return raw


def _manifest_variant(manifest: dict | None) -> dict:
    if not isinstance(manifest, dict):
        return {}
    variants = manifest.get("variants")
    if not isinstance(variants, dict):
        return {}
    linux = variants.get("linux")
    return linux if isinstance(linux, dict) else {}


def _download_hash(cfg: wpo.WorkerPackageObsConfig, client, key: str) -> tuple[str, int]:
    with tempfile.TemporaryDirectory(prefix="worker-pkg-verify-") as td:
        path = os.path.join(td, "pkg.tar.gz")
        wpo.download_to_file(cfg, client, key, path)
        return _sha256_file(path), os.path.getsize(path)


def _is_idempotent(cfg: wpo.WorkerPackageObsConfig, client, manifest: dict | None,
                   normalized_version: str, expected_key: str) -> tuple[bool, dict]:
    variant = _manifest_variant(manifest)
    if not variant:
        return False, {}
    if str(manifest.get("source_version") or "").strip():
        if wp.normalize_worker_version(str(manifest.get("source_version"))) != normalized_version:
            return False, {}
    if str(variant.get("key") or "") != expected_key:
        return False, {}
    expected_sha = str(variant.get("sha256") or "").strip().lower()
    if not expected_sha:
        return False, {}
    try:
        wpo.head_object(cfg, client, expected_key)
    except wpo.WorkerPackageUnavailable as err:
        if err.reason == wpo.REASON_OBJECT_MISSING:
            return False, {}
        raise PublishError(str(err)) from err
    actual_sha, actual_size = _download_hash(cfg, client, expected_key)
    if actual_sha != expected_sha:
        return False, {}
    if variant.get("size") and int(variant.get("size")) != actual_size:
        return False, {}
    return True, {"sha256": actual_sha, "size": actual_size, "key": expected_key}


def _cleanup_old_versions(cfg: wpo.WorkerPackageObsConfig, client, current_version: str,
                          retain: int = RETAIN_VERSIONS) -> tuple[list[str], list[str]]:
    items = wpo.list_objects(cfg, client, "")
    versions: dict[str, str] = {}
    for item in items:
        rel = str(item.get("key") or "")
        parts = rel.split("/")
        if len(parts) != 2:
            continue
        ver, name = parts
        if name == f"grape-worker-linux-{ver}.tar.gz":
            last_mod = str(item.get("last_modified") or "")
            if last_mod > versions.get(ver, ""):
                versions[ver] = last_mod
    keep = set()
    if current_version:
        keep.add(current_version)
    for ver in sorted(versions, key=lambda v: versions[v], reverse=True):
        if ver in keep:
            continue
        if len(keep) < retain:
            keep.add(ver)
    deleted: list[str] = []
    failed: list[str] = []
    for ver in versions:
        if ver in keep:
            continue
        stats = wpo.delete_prefix_stats(cfg, client, f"{ver}/")
        total = int(stats.get("total") or 0)
        removed = int(stats.get("deleted") or 0)
        if total > 0 and removed == total:
            deleted.append(ver)
        else:
            failed.append(ver)
    return sorted(deleted), sorted(failed)


def _ensure_kernel_ports() -> None:
    try:
        from src.api import contracts_wiring
        contracts_wiring.ensure_bound()
    except Exception as exc:
        raise PublishError(
            f"publish lock requires kernel ports/DB: {type(exc).__name__}: {exc}") from exc


class _PublishLockHandle:
    def __init__(self, key: str = "", lost: threading.Event | None = None):
        self.key = key
        self._lost = lost

    def ensure_held(self) -> None:
        if self._lost is not None and self._lost.is_set():
            raise PublishError(f"publish lock lost key={self.key}")


@contextmanager
def _publish_lock_key(normalized_version: str, enabled: bool):
    if not enabled:
        yield _PublishLockHandle()
        return
    _ensure_kernel_ports()
    from src.kernel import lock as kl
    key = f"worker-package-publish:{normalized_version}"
    acquired = kl.acquire_lock_with_retry(
        key, ttl=LOCK_TTL_SECONDS, wait_seconds=_lock_wait_seconds(), interval=1.0)
    if not acquired:
        raise PublishError(f"publish lock timeout key={key}")
    stop = threading.Event()
    lost = threading.Event()

    def _renew():
        while not stop.wait(max(1.0, LOCK_TTL_SECONDS / 3.0)):
            try:
                if not kl.renew_lock(key, ttl=LOCK_TTL_SECONDS):
                    lost.set()
                    log.warning(f"worker_package_publish: lock renew failed key={key}")
            except Exception as exc:
                lost.set()
                log.warning(f"worker_package_publish: lock renew error key={key}: {exc}")

    thread = threading.Thread(target=_renew, daemon=True, name="worker-pkg-lock-renew")
    thread.start()
    try:
        yield _PublishLockHandle(key, lost)
    finally:
        stop.set()
        thread.join(timeout=2.0)
        try:
            kl.release_lock(key)
        except Exception as exc:
            log.warning(f"worker_package_publish: lock release error key={key}: {exc}")


def _peer_urls() -> list[str]:
    raw = (os.environ.get(PEER_URLS_ENV) or "").strip()
    if not raw:
        return []
    return [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]


def _fetch_peer_version(url: str, token: str = "") -> str:
    target = f"{url}/api/runtime/install/latest"
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(target, headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        log.warning(
            f"worker_package_publish peer_fetch_failed url={url} "
            f"elapsed={time.monotonic() - started:.3f}s error={exc}")
        raise PublishError(f"peer version fetch failed url={url}: {exc}") from exc
    if not isinstance(payload, dict) or not str(payload.get("code_version") or "").strip():
        log.warning(
            f"worker_package_publish peer_fetch_invalid url={url} status={status} "
            f"elapsed={time.monotonic() - started:.3f}s reason=code_version_missing")
        raise PublishError(f"peer code_version missing url={url}")
    normalized = wp.normalize_worker_version(str(payload.get("code_version")))
    log.info(
        f"worker_package_publish peer_fetch url={url} status={status} "
        f"elapsed={time.monotonic() - started:.3f}s code_version={normalized}")
    return normalized


def _verify_peers(local_normalized: str) -> list[str]:
    urls = _peer_urls()
    if not urls:
        raise PublishError(f"--verify-peers requires {PEER_URLS_ENV}")
    token = (os.environ.get(PEER_TOKEN_ENV) or "").strip()
    mismatch: list[str] = []
    for url in urls:
        peer_norm = _fetch_peer_version(url, token)
        if peer_norm != local_normalized:
            mismatch.append(f"{url}={peer_norm}")
    if mismatch:
        raise PublishError(
            f"peer version drift local={local_normalized} peers={','.join(mismatch)}")
    return urls


def _audit_record(result: dict) -> dict:
    return {
        "time": _utc_now(),
        "host": socket.gethostname(),
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        "target": result.get("target", ""),
        "status": result.get("status", ""),
        "version": result.get("version", ""),
        "source_version": result.get("source_version", ""),
        "normalized_version": result.get("normalized_version", ""),
        "key": result.get("key", ""),
        "sha256": result.get("sha256", ""),
        "size": result.get("size", 0),
    }


def _finalize_result(result: dict) -> dict:
    result["audit"] = _audit_record(result)
    audit = result["audit"]
    log.info(
        "worker_package_publish audit status=%s target=%s version=%s normalized_version=%s "
        "sha256=%s size=%s host=%s user=%s",
        audit["status"], audit["target"], audit["version"], audit["normalized_version"],
        audit["sha256"], audit["size"], audit["host"], audit["user"])
    return result


def _publish_local(args, source_version: str, normalized_version: str) -> dict:
    pkg_path = wp.PKG_PATH
    already_current = False
    try:
        already_current = os.path.isfile(pkg_path) and not wp.cache_stamp_stale()
    except Exception:
        already_current = False
    if args.dry_run:
        return {
            "status": "dry_run",
            "target": "local",
            "version": _cached_variant_version() if already_current else _variant_version(),
            "source_version": source_version,
            "normalized_version": normalized_version,
            "would_build": not already_current,
            "key": "",
            "sha256": "",
            "size": 0,
        }
    lock_enabled = bool(args.lock)
    with _publish_lock_key(normalized_version, lock_enabled) as lock:
        if already_current:
            return {
                "status": "skipped",
                "target": "local",
                "version": _cached_variant_version(),
                "source_version": source_version,
                "normalized_version": normalized_version,
                "key": "",
                "sha256": _sha256_file(pkg_path),
                "size": os.path.getsize(pkg_path),
            }
        lock.ensure_held()
        pkg = wp.build_package()
        _verify_built_package(pkg, source_version)
        full_version = _cached_variant_version()
        return {
            "status": "published",
            "target": "local",
            "version": full_version,
            "source_version": source_version,
            "normalized_version": normalized_version,
            "key": "",
            "sha256": _sha256_file(pkg),
            "size": os.path.getsize(pkg),
        }


def _obs_upload_package(cfg: wpo.WorkerPackageObsConfig, client, source_version: str,
                        normalized_version: str, lock: _PublishLockHandle) -> dict:
    lock.ensure_held()
    pkg = wp.build_package()
    _verify_built_package(pkg, source_version)
    full_version = _cached_variant_version()
    key = wpo.version_object_key(cfg, full_version)
    sha = _sha256_file(pkg)
    size = os.path.getsize(pkg)
    lock.ensure_held()
    wpo.put_file(cfg, client, key, pkg)
    readback_sha, readback_size = _download_hash(cfg, client, key)
    if readback_sha != sha or readback_size != size:
        raise PublishError(
            f"upload verification failed key={key} local_sha={sha} "
            f"remote_sha={readback_sha} local_size={size} remote_size={readback_size}")
    return {
        "version": full_version,
        "normalized_version": normalized_version,
        "key": key,
        "sha256": sha,
        "size": size,
    }


def _obs_manifest_document(source_version: str, uploaded: dict, built_at: str) -> dict:
    return {
        "schema": 1,
        "generated_at": built_at,
        "build_host": socket.gethostname(),
        "build_commit": _build_commit(),
        "source_version": source_version,
        "variants": {
            "linux": {
                "key": uploaded["key"],
                "version": uploaded["version"],
                "normalized_version": uploaded["normalized_version"],
                "size": uploaded["size"],
                "sha256": uploaded["sha256"],
                "built_at": built_at,
            },
        },
    }


def _obs_write_pointer(cfg: wpo.WorkerPackageObsConfig, client,
                       lock: _PublishLockHandle, manifest: dict) -> str:
    lock.ensure_held()
    pointer_key = wpo.manifest_pointer_key(cfg)
    wpo.put_bytes(cfg, client, pointer_key,
                  json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return pointer_key


def _publish_obs(args, source_version: str, normalized_version: str,
                 peers: list[str]) -> dict:
    cfg = wpo.load_config(role="publish")
    client = wpo.make_client(cfg)
    predicted_full = _variant_version()
    predicted_key = wpo.version_object_key(cfg, predicted_full)
    manifest = _read_manifest(cfg, client)
    skip, skip_info = _is_idempotent(cfg, client, manifest, normalized_version, predicted_key)
    base = {
        "target": "obs",
        "version": predicted_full,
        "source_version": source_version,
        "normalized_version": normalized_version,
        "key": predicted_key,
        "sha256": skip_info.get("sha256", ""),
        "size": skip_info.get("size", 0),
        "peers": peers,
    }
    if skip:
        return {**base, "status": "skipped"}
    if args.dry_run:
        return {**base, "status": "dry_run", "would_build": True}
    with _publish_lock_key(normalized_version, True) as lock:
        manifest = _read_manifest(cfg, client)
        skip, skip_info = _is_idempotent(cfg, client, manifest, normalized_version, predicted_key)
        if skip:
            return {
                **base,
                "status": "skipped",
                "sha256": skip_info.get("sha256", ""),
                "size": skip_info.get("size", 0),
            }
        uploaded = _obs_upload_package(cfg, client, source_version,
                                       normalized_version, lock)
        built_at = _utc_now()
        new_manifest = _obs_manifest_document(source_version, uploaded, built_at)
        pointer_key = _obs_write_pointer(cfg, client, lock, new_manifest)
        deleted, cleanup_failed = _cleanup_old_versions(cfg, client, uploaded["version"])
        result = {
            "status": "published",
            "target": "obs",
            "version": uploaded["version"],
            "source_version": source_version,
            "normalized_version": normalized_version,
            "key": uploaded["key"],
            "sha256": uploaded["sha256"],
            "size": uploaded["size"],
            "pointer_key": pointer_key,
            "deleted_versions": deleted,
            "peers": peers,
            "lock_key": lock.key,
        }
        if cleanup_failed:
            result["cleanup_failed"] = cleanup_failed
            log.warning(
                "worker_package_publish cleanup incomplete deleted=%s failed=%s",
                ",".join(deleted) or "-", ",".join(cleanup_failed))
        return result


def run(args) -> dict:
    source_version = wp.worker_code_version()
    normalized_version = wp.normalize_worker_version(source_version)
    if not normalized_version:
        raise PublishError("normalized worker version empty")
    if args.expect_version:
        expected_norm = wp.normalize_worker_version(args.expect_version)
        if expected_norm != normalized_version:
            raise PublishError(
                f"version mismatch expected={args.expect_version} local={source_version}")
    peers: list[str] = []
    if args.verify_peers:
        peers = _verify_peers(normalized_version)
    if args.target == "local":
        return _publish_local(args, source_version, normalized_version)
    if args.target == "obs":
        return _publish_obs(args, source_version, normalized_version, peers)
    raise PublishError(f"unsupported target: {args.target}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Publish the worker runtime package to local cache or private OBS.")
    parser.add_argument("--target", choices=("obs", "local"), default="local")
    parser.add_argument("--expect-version", default="")
    parser.add_argument("--verify-peers", action="store_true", default=False)
    parser.add_argument("--lock", action="store_true", default=False)
    parser.add_argument("--dry-run", action="store_true", default=False)
    parser.add_argument("--json", action="store_true", default=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = _finalize_result(run(args))
    except Exception as exc:
        payload = {"status": "failed", "target": args.target, "error": str(exc)}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        else:
            print(f"worker package publish failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(
            f"{result.get('status')}: target={result.get('target')} "
            f"version={result.get('version')} normalized={result.get('normalized_version')} "
            f"sha256={result.get('sha256')} size={result.get('size')}")
    if result.get("cleanup_failed"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())