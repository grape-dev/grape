"""Issue #6422 复审：运行包按架构携带静态 jq 的选型回归。

受限网络（只放开主控域名）下包管理器不可达，主控下发的包内 jq-<arch>/jq 是升级
兜底。构建机常无 GitHub 出口，默认不得为补下载阻塞打包；已放置的二进制仍必须
按架构校验后入包——错架构的二进制到目标机是 Exec format error，比没有更糟。
"""


def _fake_elf(machine: int, size: int = 600_000) -> bytes:
    header = bytearray(64)
    header[:4] = b"\x7fELF"
    header[18:20] = machine.to_bytes(2, "little")
    return bytes(header) + b"\x00" * (size - len(header))


def test_packager_scans_only_matching_arch_static_jq(tmp_path, monkeypatch):
    import src.kernel.worker_package as wp

    jq_dir = tmp_path / "jq"
    jq_dir.mkdir()
    (jq_dir / "jq-x86_64").write_bytes(_fake_elf(0x3E))
    (jq_dir / "jq-aarch64").write_bytes(_fake_elf(0x3E))  # 架构标错：x86_64 机器码放在 aarch64 名下
    monkeypatch.setattr(wp, "JQ_BIN_DIR", str(jq_dir))
    monkeypatch.setattr(wp, "_JQ_FETCH_DISABLED", False)
    monkeypatch.delenv("GRAPE_JQ_BUNDLE", raising=False)

    def _no_fetch(*_a, **_k):
        raise AssertionError("默认不得为静态 jq 联网（构建机常无 GitHub 出口）")

    monkeypatch.setattr(wp, "_fetch_jq", _no_fetch)
    found = wp._find_jq_binaries()
    assert set(found) == {"x86_64"}, f"错架构的 jq 不得打包: {found}"
    assert not wp._jq_binary_ok(str(jq_dir / "jq-aarch64"), "aarch64")
    assert wp._jq_binary_ok(str(jq_dir / "jq-x86_64"), "x86_64")
