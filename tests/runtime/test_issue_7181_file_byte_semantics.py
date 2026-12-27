import ast
import errno
import importlib
import json
import os
import shutil
import stat
import struct
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry
from src.domains.runtime.agents import file_bytes

_AGENTS_DIR = os.path.dirname(os.path.abspath(file_bytes.__file__))
_CLIENT_BASES = {"_ACPSimpleClient", "_ACPSimpleClientBase"}


def _declares_fs(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if not (isinstance(key, ast.Constant) and key.value == "fs"):
                continue
            if not isinstance(value, ast.Dict):
                continue
            declared = {k.value for k in value.keys if isinstance(k, ast.Constant)}
            if {"readTextFile", "writeTextFile"} <= declared:
                return True
    return False


def _fs_clients():
    found = []
    for filename in sorted(os.listdir(_AGENTS_DIR)):
        if not filename.endswith("_acp.py"):
            continue
        module_name = f"src.domains.runtime.agents.{filename[:-3]}"
        with open(os.path.join(_AGENTS_DIR, filename), encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=filename)
        if not _declares_fs(tree):
            continue
        module = importlib.import_module(module_name)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = {getattr(b, "id", getattr(b, "attr", "")) for b in node.bases}
            client = getattr(module, node.name, None)
            if bases & _CLIENT_BASES and client is not None:
                found.append((module_name, client))
    return found


_DECLARED = _fs_clients()
_CLIENTS = [client for _, client in _DECLARED]


class _FakeStdin:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def flush(self):
        pass


def _make_client(cls):
    stdin = _FakeStdin()
    return cls(stdin=stdin, stdout=object(), label="[test] "), stdin


def _fs_call(client, stdin, req_id, method, **params):
    client.handle_line(json.dumps({
        "jsonrpc": "2.0", "id": req_id, "method": method, "params": params,
    }))
    return json.loads(stdin.written[-1])




def test_write_keeps_content_without_trailing_newline(tmp_path):
    target = tmp_path / "no_eol.txt"
    file_bytes.write_text_exact(str(target), "a\nb")
    assert target.read_bytes() == b"a\nb"


def test_write_keeps_trailing_newline(tmp_path):
    target = tmp_path / "eol.txt"
    receipt = file_bytes.write_text_exact(str(target), "a\nb\n")
    assert target.read_bytes() == b"a\nb\n"
    assert receipt.bytes_written == 4


def test_appending_one_newline_is_an_effective_write(tmp_path):
    target = tmp_path / "grow.txt"
    target.write_bytes(b"a\nb")
    receipt = file_bytes.write_text_exact(str(target), "a\nb\n")
    assert receipt.change == file_bytes.CHANGE_TRAILING
    assert target.read_bytes() == b"a\nb\n"


def test_identical_write_reports_identical_and_leaves_the_file_alone(tmp_path):
    target = tmp_path / "same.txt"
    target.write_bytes(b"a\nb\n")
    before = os.stat(target).st_mtime_ns
    receipt = file_bytes.write_text_exact(str(target), "a\nb\n")
    assert receipt.change == file_bytes.CHANGE_IDENTICAL
    assert target.read_bytes() == b"a\nb\n"
    assert os.stat(target).st_mtime_ns == before


def test_content_change_is_reported_as_content(tmp_path):
    target = tmp_path / "changed.txt"
    target.write_bytes(b"a\nb\n")
    receipt = file_bytes.write_text_exact(str(target), "a\nc\n")
    assert receipt.change == file_bytes.CHANGE_CONTENT
    assert target.read_bytes() == b"a\nc\n"


def test_read_then_write_round_trips_non_utf8_bytes(tmp_path):
    target = tmp_path / "latin1.txt"
    original = b"caf\xe9\n"
    target.write_bytes(original)
    file_bytes.write_text_exact(str(target), file_bytes.read_text_exact(str(target)))
    assert target.read_bytes() == original


def test_new_file_gets_the_mode_a_plain_open_would_give(tmp_path):
    written = tmp_path / "via_service.txt"
    file_bytes.write_text_exact(str(written), "x")
    plain = tmp_path / "via_open.txt"
    with open(plain, "w", encoding="utf-8"):
        pass
    assert stat.S_IMODE(written.stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)


def test_write_through_a_symlink_rewrites_the_target(tmp_path):
    target = tmp_path / "target.txt"
    target.write_bytes(b"old\n")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    receipt = file_bytes.write_text_exact(str(link), "new\n")
    assert link.is_symlink()
    assert target.read_bytes() == b"new\n"
    assert receipt.change == file_bytes.CHANGE_CONTENT


def test_write_keeps_the_file_hard_links(tmp_path):
    first = tmp_path / "first.txt"
    first.write_bytes(b"old\n")
    second = tmp_path / "second.txt"
    os.link(first, second)
    file_bytes.write_text_exact(str(first), "new\n")
    assert second.read_bytes() == b"new\n"
    assert os.stat(first).st_ino == os.stat(second).st_ino


# ── file_bytes：元数据随 inode 保留（Issue #7643） ────────────────────

_ACL_USER_OBJ, _ACL_USER, _ACL_GROUP_OBJ, _ACL_MASK, _ACL_OTHER = (
    0x01, 0x02, 0x04, 0x10, 0x20)
_ACL_UNDEFINED_ID = 0xFFFFFFFF


def _posix_acl(extra_uid):
    """POSIX ACL 内核 xattr 形态：一个命名用户条目 + 基础条目。"""
    entries = (
        (_ACL_USER_OBJ, 0o6, _ACL_UNDEFINED_ID),
        (_ACL_USER, 0o4, extra_uid),
        (_ACL_GROUP_OBJ, 0o4, _ACL_UNDEFINED_ID),
        (_ACL_MASK, 0o4, _ACL_UNDEFINED_ID),
        (_ACL_OTHER, 0o4, _ACL_UNDEFINED_ID),
    )
    return struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perm, ident) for tag, perm, ident in entries)


def _set_acl(target):
    """给 target 挂一条命名用户 ACL；文件系统不支持 ACL 时跳过。"""
    acl = _posix_acl(65534 if os.getuid() != 65534 else 65533)
    try:
        os.setxattr(str(target), "system.posix_acl_access", acl)
    except OSError as err:
        pytest.skip(f"filesystem carries no POSIX ACL (errno={err.errno})")
    return acl


def _dir_with_user_xattrs(tmp_path):
    """落在支持 user.* 属性的文件系统上的临时目录（tmpfs 可能不支持）。"""
    for base in (str(tmp_path), "/var/tmp"):
        directory = tempfile.mkdtemp(prefix="fs-xattr-", dir=base)
        probe = os.path.join(directory, "probe")
        with open(probe, "wb"):
            pass
        try:
            os.setxattr(probe, "user.probe", b"1")
        except OSError:
            shutil.rmtree(directory, ignore_errors=True)
            continue
        os.remove(probe)
        return directory
    pytest.skip("no temporary directory on a filesystem with user.* xattr")


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="platform has no xattr API")
def test_write_keeps_the_target_posix_acl(tmp_path):
    """原子替换的新 inode 只带 mode 位：目标原有的 ACL 条目会随替换消失。"""
    target = tmp_path / "acl.txt"
    target.write_bytes(b"old\n")
    acl = _set_acl(target)
    inode = os.stat(target).st_ino
    file_bytes.write_text_exact(str(target), "new\n")
    assert target.read_bytes() == b"new\n"
    assert os.stat(target).st_ino != inode
    assert os.getxattr(str(target), "system.posix_acl_access") == acl


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="platform has no xattr API")
def test_write_keeps_the_target_extended_attributes(tmp_path):
    """扩展属性同样挂在 inode 上：替换 inode 前必须一并复制到临时文件。"""
    directory = _dir_with_user_xattrs(tmp_path)
    try:
        target = os.path.join(directory, "tagged.txt")
        with open(target, "wb") as f:
            f.write(b"old\n")
        os.setxattr(target, "user.origin", b"engine")
        inode = os.stat(target).st_ino
        file_bytes.write_text_exact(target, "new\n")
        with open(target, "rb") as f:
            assert f.read() == b"new\n"
        assert os.stat(target).st_ino != inode
        assert os.getxattr(target, "user.origin") == b"engine"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="platform has no xattr API")
def test_rejected_attribute_copy_falls_back_to_in_place(tmp_path, monkeypatch):
    """属性复制被拒：替换 inode 会静默丢元数据，就地重写保留原 inode 与属性。"""
    target = tmp_path / "keep-inode.txt"
    target.write_bytes(b"old\n")
    acl = _set_acl(target)
    inode = os.stat(target).st_ino

    def refuse(*_args):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(file_bytes.os, "setxattr", refuse)
    receipt = file_bytes.write_text_exact(str(target), "new\n")
    assert receipt.change == file_bytes.CHANGE_CONTENT
    assert target.read_bytes() == b"new\n"
    assert os.stat(target).st_ino == inode
    assert os.getxattr(str(target), "system.posix_acl_access") == acl


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="platform has no xattr API")
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO])
def test_attribute_copy_io_failure_propagates_without_touching_target(
        tmp_path, monkeypatch, code):
    """底层 I/O 失败不是「属性无法落地」：必须上抛，不能转成就地重写。"""
    directory = _dir_with_user_xattrs(tmp_path)
    try:
        target = os.path.join(directory, "intact.txt")
        with open(target, "wb") as f:
            f.write(b"old\n")
        os.setxattr(target, "user.origin", b"engine")
        inode = os.stat(target).st_ino

        def fail(*_args):
            raise OSError(code, os.strerror(code))

        monkeypatch.setattr(file_bytes.os, "setxattr", fail)
        with pytest.raises(OSError) as excinfo:
            file_bytes.write_text_exact(target, "new\n")
        assert excinfo.value.errno == code
        with open(target, "rb") as f:
            assert f.read() == b"old\n"
        assert os.stat(target).st_ino == inode
        assert not [name for name in os.listdir(directory)
                    if name.startswith(".fs-write-")]
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_plain_file_write_still_replaces_the_inode(tmp_path):
    """无属性的常规文件保持原子替换，不退化成就地重写。"""
    target = tmp_path / "plain.txt"
    target.write_bytes(b"old\n")
    inode = os.stat(target).st_ino
    file_bytes.write_text_exact(str(target), "new\n")
    assert target.read_bytes() == b"new\n"
    assert os.stat(target).st_ino != inode


@pytest.mark.skipif(not hasattr(os, "chown"), reason="platform has no os.chown")
def test_atomic_write_keeps_the_existing_file_owner(tmp_path, monkeypatch):
    target = tmp_path / "owned.txt"
    target.write_bytes(b"old\n")
    owner = (os.stat(target).st_uid, os.stat(target).st_gid)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chown(target, 1000, 1000)
        owner = (1000, 1000)
    requested = []
    real_chown = os.chown
    monkeypatch.setattr(
        file_bytes.os, "chown",
        lambda path, uid, gid: (requested.append((uid, gid)),
                                real_chown(path, uid, gid))[1])
    file_bytes.write_text_exact(str(target), "new\n")
    assert requested == [owner]
    landed = os.stat(target)
    assert (landed.st_uid, landed.st_gid) == owner
    assert target.read_bytes() == b"new\n"


@pytest.mark.skipif(not hasattr(os, "chown"), reason="platform has no os.chown")
def test_chown_refusal_falls_back_to_in_place_and_keeps_the_owner(monkeypatch):
    directory = tempfile.mkdtemp(prefix="fs-cross-owner-")
    try:
        os.chmod(directory, 0o777)
        writable = os.path.join(directory, "writable.txt")
        with open(writable, "wb") as f:
            f.write(b"old\n")
        os.chmod(writable, 0o666)
        readonly = os.path.join(directory, "readonly.txt")
        with open(readonly, "wb") as f:
            f.write(b"old\n")
        os.chmod(readonly, 0o444)

        inodes = {p: os.stat(p).st_ino for p in (writable, readonly)}
        if os.geteuid() == 0:
            os.chown(writable, 0, 0)
            os.chown(readonly, 0, 0)
            expected_owner = (0, 0)
            outcomes = {}
            for name, target in (("writable", writable), ("readonly", readonly)):
                pid = os.fork()
                if pid == 0:
                    try:
                        os.setgid(65534)
                        os.setuid(65534)
                        file_bytes.write_text_exact(target, "new\n")
                    except PermissionError:
                        os._exit(10)
                    except BaseException:
                        os._exit(1)
                    os._exit(0)
                outcomes[name] = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            assert outcomes == {"writable": 0, "readonly": 10}
        else:
            expected_owner = (os.stat(writable).st_uid, os.stat(writable).st_gid)

            def refuse(*_args):
                raise PermissionError("Operation not permitted")

            monkeypatch.setattr(file_bytes.os, "chown", refuse)
            file_bytes.write_text_exact(writable, "new\n")
            with pytest.raises(PermissionError):
                file_bytes.write_text_exact(readonly, "new\n")

        for path in (writable, readonly):
            info = os.stat(path)
            assert (info.st_uid, info.st_gid) == expected_owner
            assert info.st_ino == inodes[path]
        with open(writable, "rb") as f:
            assert f.read() == b"new\n"
        with open(readonly, "rb") as f:
            assert f.read() == b"old\n"
    finally:
        os.chmod(directory, 0o755)
        shutil.rmtree(directory)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork to drop privileges")
def test_write_into_a_read_only_directory_edits_the_existing_file_in_place():
    directory = tempfile.mkdtemp(prefix="fs-readonly-")
    try:
        os.chmod(directory, 0o755)
        target = os.path.join(directory, "file.txt")
        with open(target, "wb") as f:
            f.write(b"old\n")
        os.chmod(target, 0o666)
        os.chmod(directory, 0o555)

        def write():
            file_bytes.write_text_exact(target, "new\n")

        if os.geteuid() == 0:
            pid = os.fork()
            if pid == 0:
                try:
                    os.setgid(65534)
                    os.setuid(65534)
                    write()
                except BaseException:
                    os._exit(1)
                os._exit(0)
            assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        else:
            write()
        with open(target, "rb") as f:
            assert f.read() == b"new\n"
    finally:
        os.chmod(directory, 0o755)
        shutil.rmtree(directory)


def test_declared_fs_capability_has_a_serving_client():
    assert _DECLARED, "没有任何模块声明 fs 能力——守卫面为空"
    for module_name, client in _DECLARED:
        for method in ("_fs_read_text_file", "_fs_write_text_file"):
            assert method in vars(client), (
                f"{module_name}:{client.__name__} 声明了 fs 能力，但没有覆盖 {method}"
                "——继承基类会回 -32601")




@pytest.mark.parametrize("client_cls", _CLIENTS)
def test_fs_write_lands_requested_bytes(client_cls, tmp_path):
    client, stdin = _make_client(client_cls)
    plain = tmp_path / "plain.txt"
    resp = _fs_call(client, stdin, 1, "fs/write_text_file", sessionId="s1",
                    path=str(plain), content="a\nb")
    assert resp["result"]["bytesWritten"] == 3
    assert plain.read_bytes() == b"a\nb"

    with_eol = tmp_path / "with_eol.txt"
    _fs_call(client, stdin, 2, "fs/write_text_file", sessionId="s1",
             path=str(with_eol), content="a\nb\n")
    assert with_eol.read_bytes() == b"a\nb\n"


@pytest.mark.parametrize("client_cls", _CLIENTS)
def test_fs_write_of_only_a_newline_applies(client_cls, tmp_path):
    client, stdin = _make_client(client_cls)
    target = tmp_path / "tail.txt"
    _fs_call(client, stdin, 1, "fs/write_text_file", sessionId="s1",
             path=str(target), content="a\nb")
    resp = _fs_call(client, stdin, 2, "fs/write_text_file", sessionId="s1",
                    path=str(target), content="a\nb\n")
    assert resp["result"]["change"] == file_bytes.CHANGE_TRAILING
    assert target.read_bytes() == b"a\nb\n"


@pytest.mark.parametrize("client_cls", _CLIENTS)
def test_fs_write_of_identical_content_reports_identical(client_cls, tmp_path):
    client, stdin = _make_client(client_cls)
    target = tmp_path / "twice.txt"
    _fs_call(client, stdin, 1, "fs/write_text_file", sessionId="s1",
             path=str(target), content="a\nb\n")
    resp = _fs_call(client, stdin, 2, "fs/write_text_file", sessionId="s1",
                    path=str(target), content="a\nb\n")
    assert resp["result"]["change"] == file_bytes.CHANGE_IDENTICAL
    assert target.read_bytes() == b"a\nb\n"


@pytest.mark.parametrize("client_cls", _CLIENTS)
def test_fs_read_returns_what_a_write_puts_back(client_cls, tmp_path):
    client, stdin = _make_client(client_cls)
    target = tmp_path / "round_trip.txt"
    original = b"caf\xe9\n"
    target.write_bytes(original)
    resp = _fs_call(client, stdin, 1, "fs/read_text_file", sessionId="s1",
                    path=str(target))
    _fs_call(client, stdin, 2, "fs/write_text_file", sessionId="s1",
             path=str(target), content=resp["result"]["content"])
    assert target.read_bytes() == original


@pytest.mark.parametrize("client_cls", _CLIENTS)
def test_fs_write_rejects_non_string_content(client_cls, tmp_path):
    client, stdin = _make_client(client_cls)
    resp = _fs_call(client, stdin, 1, "fs/write_text_file", sessionId="s1",
                    path=str(tmp_path / "bad.txt"), content=None)
    assert resp["error"]["code"] == -32602