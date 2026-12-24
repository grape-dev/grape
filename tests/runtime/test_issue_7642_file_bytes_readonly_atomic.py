"""Issue #7642：同属主只读目标在可写目录下不得被原子替换绕过 0444。"""
import os
import shutil
import stat
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401
from src.domains.runtime.agents import file_bytes  # noqa: E402


def _make_target(directory, mode):
    target = os.path.join(directory, "target.txt")
    with open(target, "wb") as f:
        f.write(b"old\n")
    os.chmod(target, mode)
    return target


def _assert_readonly_write_rejected():
    directory = tempfile.mkdtemp(prefix="fs-readonly-atomic-", dir="/tmp")
    target = None
    try:
        os.chmod(directory, 0o777)
        target = _make_target(directory, 0o444)
        before = os.stat(target)
        with pytest.raises(PermissionError):
            file_bytes.write_text_exact(target, "new\n")
        after = os.stat(target)
        assert after.st_ino == before.st_ino
        assert stat.S_IMODE(after.st_mode) == 0o444
        with open(target, "rb") as f:
            assert f.read() == b"old\n"
    finally:
        os.chmod(directory, 0o755)
        if target is not None and os.path.exists(target):
            os.chmod(target, 0o644)
        shutil.rmtree(directory)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX ownership model")
def test_same_owner_readonly_target_is_rejected_and_keeps_identity():
    if os.geteuid() != 0:
        _assert_readonly_write_rejected()
        return
    assert hasattr(os, "fork"), "dropping root privileges needs fork"
    pid = os.fork()
    if pid == 0:
        try:
            os.setgid(65534)
            os.setuid(65534)
            _assert_readonly_write_rejected()
        except BaseException:
            os._exit(1)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX ownership model")
def test_same_owner_writable_target_still_replaces():
    directory = tempfile.mkdtemp(prefix="fs-writable-atomic-", dir="/tmp")
    try:
        os.chmod(directory, 0o777)
        target = _make_target(directory, 0o644)
        before = os.stat(target)
        file_bytes.write_text_exact(target, "new\n")
        assert os.stat(target).st_ino != before.st_ino
        with open(target, "rb") as f:
            assert f.read() == b"new\n"
    finally:
        os.chmod(directory, 0o755)
        shutil.rmtree(directory)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0,
                    reason="root keeps kernel write permission")
def test_root_still_writes_a_readonly_target():
    directory = tempfile.mkdtemp(prefix="fs-root-atomic-", dir="/tmp")
    try:
        os.chmod(directory, 0o777)
        target = _make_target(directory, 0o444)
        file_bytes.write_text_exact(target, "new\n")
        with open(target, "rb") as f:
            assert f.read() == b"new\n"
    finally:
        os.chmod(directory, 0o755)
        os.chmod(target, 0o644)
        shutil.rmtree(directory)