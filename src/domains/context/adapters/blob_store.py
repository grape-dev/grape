from __future__ import annotations

import logging
import os
from typing import Optional

from ..core.ports import BlobStore, ContextStore

_log = logging.getLogger("devops-bot")


def _blob_key(content_hash_value: str) -> str:
    digest = str(content_hash_value or "")
    prefix = digest[:2] if len(digest) >= 2 else "00"
    return f"context/blobs/{prefix}/{digest}"


def _local_root() -> str:
    configured = os.environ.get("GRAPE_CONTEXT_BLOB_DIR", "").strip()
    if configured:
        return configured
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))),
        "data", "cache", "context",
    )


class StorageBlobAdapter:
    def __init__(self, backend) -> None:
        self.backend = backend

    def put(self, content_hash: str, data: bytes) -> None:
        self.backend.save_bytes(_blob_key(content_hash), bytes(data))

    def get(self, content_hash: str) -> Optional[bytes]:
        try:
            return self.backend.read_bytes(_blob_key(content_hash))
        except Exception as exc:
            _log.warning(
                f"context blob read failed hash={str(content_hash or '')[:12]}: {exc}")
            return None

    def delete_contents(self, hashes: list[str]) -> None:
        for hash_value in hashes:
            try:
                self.backend.delete_object(_blob_key(hash_value))
            except Exception as exc:
                _log.warning(
                    f"context blob delete failed hash={str(hash_value or '')[:12]}: {exc}")


class StoreBlobAdapter:
    def __init__(self, store: ContextStore) -> None:
        self.store = store

    def put(self, content_hash: str, data: bytes) -> None:
        self.store.put_content(content_hash, data)

    def get(self, content_hash: str) -> Optional[bytes]:
        return self.store.content(content_hash)

    def delete_contents(self, hashes: list[str]) -> None:
        return None


def build_blob_store(store: ContextStore) -> BlobStore:
    try:
        from src.domains.runtime.storage import get_storage
        backend = get_storage()
    except Exception as exc:
        _log.warning(f"context storage backend lookup failed, using local storage: {exc}")
        backend = None
    if backend is not None:
        return StorageBlobAdapter(backend)
    from src.domains.runtime.storage.local import LocalStorage

    return StorageBlobAdapter(LocalStorage(_local_root()))
