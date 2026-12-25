import json
import os
from pathlib import Path

from .credentials import redact


def _redact_deep(value, secrets):
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_deep(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_deep(v, secrets) for v in value]
    return value


class JsonlAuditWriter:

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, record: dict, secrets=()) -> dict:
        redacted = _redact_deep(record, secrets)
        line = json.dumps(redacted, ensure_ascii=False, sort_keys=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        return redacted
