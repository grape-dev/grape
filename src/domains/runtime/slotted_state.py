"""Slotted state-container helpers shared by runtime state bags (Issue #7688).

The runtime passes cross-stage state through slotted containers. Field lists live
only in ``__slots__``; annotations and the generic constructor are derived from it
so a new field cannot drift between the two declarations.
"""
from __future__ import annotations

from typing import Any


def build_annotations(slots, overrides=None):
    """Derive ``__annotations__`` from ``__slots__``; ``overrides`` narrows types.

    Unlisted fields default to ``Any`` so ``typing.get_type_hints`` can resolve
    every entry (``Any`` is imported, unlike bare ``"Any"`` strings). An override
    key that names no slot is rejected, so a typo cannot silently fall back to
    ``Any`` on the field it was meant to type.
    """
    overrides = overrides or {}
    stray = sorted(set(overrides) - set(slots))
    if stray:
        raise ValueError(
            "annotation override(s) name no slot: " + ", ".join(stray))
    return {name: overrides.get(name, Any) for name in slots}


def init_slotted(instance, fields, required=()):
    """Fill declared slots from ``fields``; reject illegal keys at the boundary.

    A misspelled keyword is not silently dropped: an undeclared key raises
    ``TypeError``. Fields the container cannot operate without are named in
    ``required``; omitting any of them also raises ``TypeError`` at construction
    instead of surfacing as ``None`` at a later use point. Declared fields
    outside ``required`` stay ``None`` when unset (progressive stage state).
    """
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
