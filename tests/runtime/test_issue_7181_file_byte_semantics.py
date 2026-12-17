"""Issue #7181：文件服务的字节口径（写入不变形、回执可区分尾部差异）。

覆盖平台侧唯一落盘实现 file_bytes，以及声明了 fs 能力的两个客户端
（hwcloud / aishell）经 JSON-RPC 的实际落盘结果——引擎“补末尾换行”的整改
依赖这条路径不改写字节。
"""
import ast
import importlib
import json
import os
import stat
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401  先触发，绕开 agents 包循环导入
from src.domains.runtime.agents import file_bytes  # noqa: E402

_AGENTS_DIR = os.path.dirname(os.path.abspath(file_bytes.__file__))
#: ACP 客户端基类：声明了 fs 能力的模块必须由继承它们的一类实际服务。
_CLIENT_BASES = {"_ACPSimpleClient", "_ACPSimpleClientBase"}


def _declares_fs(tree):
    """initialize 载荷是否声明了 ``fs`` 下的 ``readTextFile`` / ``writeTextFile``。"""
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
    """(模块名, 客户端类)：从能力声明派生，新增声明者自动进矩阵。"""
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


# ── file_bytes：字节语义 ──────────────────────────────────────────────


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
    """trim 后相等的比较会把这条改动判成无变化——正是 Issue #7181 的缺陷。"""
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
    """新建文件不得因 mkstemp 的 0600 而收紧成调用方打不开的权限。"""
    written = tmp_path / "via_service.txt"
    file_bytes.write_text_exact(str(written), "x")
    plain = tmp_path / "via_open.txt"
    with open(plain, "w", encoding="utf-8"):
        pass
    assert stat.S_IMODE(written.stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)


def test_write_through_a_symlink_rewrites_the_target(tmp_path):
    """替换链接本身会让「写 link」变成改 link，目标内容反而不动。"""
    target = tmp_path / "target.txt"
    target.write_bytes(b"old\n")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    receipt = file_bytes.write_text_exact(str(link), "new\n")
    assert link.is_symlink()
    assert target.read_bytes() == b"new\n"
    assert receipt.change == file_bytes.CHANGE_CONTENT


def test_write_keeps_the_file_hard_links(tmp_path):
    """原子替换换掉 inode 会把同一文件的其它名字解绑。"""
    first = tmp_path / "first.txt"
    first.write_bytes(b"old\n")
    second = tmp_path / "second.txt"
    os.link(first, second)
    file_bytes.write_text_exact(str(first), "new\n")
    assert second.read_bytes() == b"new\n"
    assert os.stat(first).st_ino == os.stat(second).st_ino


def test_declared_fs_capability_has_a_serving_client():
    """声明了 fs 能力却没有 handler 的客户端会回 -32601（aishell 的实际形态）。"""
    assert _DECLARED, "没有任何模块声明 fs 能力——守卫面为空"
    for module_name, client in _DECLARED:
        for method in ("_fs_read_text_file", "_fs_write_text_file"):
            assert method in vars(client), (
                f"{module_name}:{client.__name__} 声明了 fs 能力，但没有覆盖 {method}"
                "——继承基类会回 -32601")


# ── 客户端契约：声明 fs 能力即按同一字节口径服务 ──────────────────────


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