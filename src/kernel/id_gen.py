import uuid

__all__ = ["uuid7_str"]


def uuid7_str() -> str:
    u7 = getattr(uuid, "uuid7", None)
    if u7 is not None:
        return str(u7())
    try:
        from uuid6 import uuid7 as _uuid7
    except ImportError:
        return str(uuid.uuid4())
    return str(_uuid7())
