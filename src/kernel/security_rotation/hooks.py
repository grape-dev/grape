"""Runtime seam lookups for security_rotation package.

Tests and callers historically monkeypatched private functions on the
``src.kernel.security_rotation`` facade; submodules resolve those seams through
this module so existing patch targets keep working.
"""
from __future__ import annotations


def _facade():
    import importlib
    return importlib.import_module("src.kernel.security_rotation")


def read_config(path):
    return _facade()._read_config(path)


def storage_is_db():
    return _facade()._storage_is_db()


def sleep(seconds):
    return _facade()._sleep(seconds)


def acquire_lock(*args, **kwargs):
    return _facade().acquire_lock(*args, **kwargs)


def release_lock(*args, **kwargs):
    return _facade().release_lock(*args, **kwargs)


def existing_owner(path):
    return _facade()._existing_owner(path)


def reload_runtime():
    return _facade()._reload_runtime()


def fcntl_module():
    return getattr(_facade(), "fcntl", None)


def run_due_rotations(*args, **kwargs):
    return _facade().run_due_rotations(*args, **kwargs)
