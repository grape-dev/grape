from __future__ import annotations

from typing import Any


def build_annotations(slots, overrides=None):
    overrides = overrides or {}
    stray = sorted(set(overrides) - set(slots))
    if stray:
        raise ValueError(
            "annotation override(s) name no slot: " + ", ".join(stray))
    return {name: overrides.get(name, Any) for name in slots}


def init_slotted(instance, fields, required=()):
    slots = type(instance).__slots__
    unknown = sorted(set(fields) - set(slots))
    if unknown:
        raise TypeError(
            f"{type(instance).__name__} got unexpected keyword argument(s): "
            + ", ".join(unknown))
    missing = sorted(name for name in required if name not in fields)
    if missing:
        raise TypeError(
            f"{type(instance).__name__} missing required field(s): "
            + ", ".join(missing))
    for name in slots:
        setattr(instance, name, fields.get(name))
