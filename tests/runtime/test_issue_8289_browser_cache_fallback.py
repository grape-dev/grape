import json
import os
import struct

from src.domains.runtime.engine import native_arch
from src.domains.runtime.engine import workspace_cache_env as wce
from src.domains.runtime.engine.dependency_check import (
    ENV_BROWSER_DEPENDENCY_PROBE,
    probe_browser_dependencies,
    validate_workspace_execution_env,
)

_E_MACHINE = {"x86-64": 0x3E, "aarch64": 0xB7}
_PE_MACHINE = {"x86-64": 0x8664, "aarch64": 0xAA64}
_MACHO_CPU = {"x86-64": 0x01000007, "aarch64": 0x0100000C}


def _elf(path, arch, executable=True):
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2
    header[5] = 1
    header[6] = 1
    struct.pack_into("<H", header, 16, 3)
    struct.pack_into("<H", header, 18, _E_MACHINE[arch])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))
    if executable:
        path.chmod(0o755)
    return path


def _macho(path, arch, executable=True):
    header = bytearray(32)
    header[0:4] = b"\xcf\xfa\xed\xfe"
    struct.pack_into("<I", header, 4, _MACHO_CPU[arch])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))
    if executable:
        path.chmod(0o755)
    return path


def _macho_fat(path, archs, executable=True):
    stride = 20
    header = bytearray(8 + stride * len(archs))
    header[0:4] = b"\xca\xfe\xba\xbe"
    struct.pack_into(">I", header, 4, len(archs))
    for idx, arch in enumerate(archs):
        struct.pack_into(">I", header, 8 + idx * stride, _MACHO_CPU[arch])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))
    if executable:
        path.chmod(0o755)
    return path


def _pe(path, arch, executable=True):
    pe_offset = 0x40
    header = bytearray(pe_offset + 16)
    header[0:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, pe_offset)
    header[pe_offset:pe_offset + 4] = b"PE\x00\x00"
    struct.pack_into("<H", header, pe_offset + 4, _PE_MACHINE[arch])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))
    if executable:
        path.chmod(0o755)
    return path


def _local_cache(home, framework_dir, arch="aarch64"):
    return _elf(home / ".cache" / framework_dir / "chromium-1255" /
                "chrome-linux" / "chromium", arch)


class TestNativeCacheFallback:
    def test_falls_back_to_local_cache_when_injected_path_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        home = tmp_path / "home"
        local = home / ".cache" / "ms-playwright"
        _local_cache(home, "ms-playwright")
        env = {"HOME": str(home), wce.ENV_NATIVE_CACHE_ALLOW_LOCAL: "1"}

        out = wce.inject_native_cache_env(env, str(work))

        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == str(local)
        assert out["playwright"] == str(local)
        assert out["sources"]["playwright"] == "local"
        assert out["sources"]["host"]

    def test_does_not_inject_foreign_local_cache_by_default(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        home = tmp_path / "home"
        _local_cache(home, "ms-playwright")
        env = {"HOME": str(home)}
        default_playwright = os.path.join(str(work), ".native-cache", "aarch64", "playwright")

        out = wce.inject_native_cache_env(env, str(work))

        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == default_playwright
        assert out["sources"]["playwright"] == "default"
        assert out["playwright"] == default_playwright
        assert out["sources"]["host"]

    def test_resolve_allows_local_only_with_explicit_opt_in(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        home = tmp_path / "home"
        local = home / ".cache" / "ms-playwright"
        _local_cache(home, "ms-playwright")

        off = wce.resolve_native_framework_dir(
            {"HOME": str(home)}, "playwright", workdir=str(work), host="aarch64")
        on = wce.resolve_native_framework_dir(
            {"HOME": str(home)}, "playwright", workdir=str(work), host="aarch64",
            allow_local=True)

        assert off == ("", "default")
        assert on == (str(local), "local")

    def test_preserves_existing_valid_env_var(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        home = tmp_path / "home"
        _local_cache(home, "ms-playwright")
        explicit = tmp_path / "explicit" / "chromium"
        _elf(explicit, "aarch64")
        env = {"HOME": str(home),
               wce.ENV_PLAYWRIGHT_BROWSERS_PATH: str(explicit.parent)}

        out = wce.inject_native_cache_env(env, str(work))

        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == str(explicit.parent)
        assert out["sources"]["playwright"] == "existing"

    def test_replaces_invalid_existing_env_var_with_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        home = tmp_path / "home"
        local = home / ".cache" / "ms-playwright"
        _local_cache(home, "ms-playwright")
        env = {"HOME": str(home), wce.ENV_NATIVE_CACHE_ALLOW_LOCAL: "1",
               wce.ENV_PLAYWRIGHT_BROWSERS_PATH: str(tmp_path / "missing")}

        out = wce.inject_native_cache_env(env, str(work))

        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == str(local)
        assert out["sources"]["playwright"] == "local"

    def test_prefers_valid_workspace_native_cache(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        workspace_path = str(work / ".native-cache" / "aarch64" / "playwright")
        _elf(tmp_path / "ws" / ".native-cache" / "aarch64" / "playwright" /
             "chrome-linux" / "chrome", "aarch64")
        home = tmp_path / "home"
        _local_cache(home, "ms-playwright")
        env = {"HOME": str(home)}

        out = wce.inject_native_cache_env(env, str(work))

        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == workspace_path
        assert out["sources"]["playwright"] == "workspace"

    def test_ignores_mismatched_arch_local_cache(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        home = tmp_path / "home"
        _local_cache(home, "ms-playwright", arch="x86-64")
        env = {"HOME": str(home)}

        out = wce.inject_native_cache_env(env, str(work))

        assert out["sources"]["playwright"] == "default"
        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == \
            os.path.join(str(work), ".native-cache", "aarch64", "playwright")
        assert out["playwright"] == env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH]


class TestUsableBrowserBinary:
    def test_rejects_non_elf_script_and_broken_symlink(self, tmp_path):
        script = tmp_path / "script" / "chrome-linux" / "chromium"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        script.chmod(0o755)
        assert native_arch.usable_browser_binary(str(tmp_path / "script"),
                                                 host="aarch64") == ""

        linked = tmp_path / "linked"
        linked.mkdir()
        (linked / "chromium").symlink_to(tmp_path / "absent-target")
        assert native_arch.usable_browser_binary(str(linked),
                                                 host="aarch64") == ""

    def test_rejects_non_executable_elf(self, tmp_path):
        path = _elf(tmp_path / "noexec" / "chrome-linux" / "chromium",
                    "aarch64", executable=False)
        assert native_arch.usable_browser_binary(str(path.parent.parent),
                                                 host="aarch64") == ""

    def test_accepts_executable_matching_arch_elf(self, tmp_path):
        path = _elf(tmp_path / "cache" / "chrome-linux" / "chromium", "aarch64")
        assert native_arch.usable_browser_binary(str(tmp_path / "cache"),
                                                 host="aarch64") == str(path)


class TestNonElfPlatformBrowserBinary:
    def test_darwin_preserves_existing_valid_macho_cache(self, tmp_path):
        cache = tmp_path / "explicit"
        path = _macho(cache / "chromium-1255" / "chrome-mac" / "Chromium.app" /
                      "Contents" / "MacOS" / "Chromium", "aarch64")
        env = {"HOME": str(tmp_path / "home"),
               wce.ENV_PLAYWRIGHT_BROWSERS_PATH: str(cache)}

        resolved, source = wce.resolve_native_framework_dir(
            env, "playwright", workdir=str(tmp_path / "ws"),
            host="aarch64", platform_id="darwin")

        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="darwin") == str(path)
        assert (resolved, source) == (str(cache), "existing")

    def test_darwin_probe_does_not_report_missing_browser(self, tmp_path):
        work = tmp_path / "ws"
        (work / "node_modules" / "playwright").mkdir(parents=True)
        cache = tmp_path / "explicit"
        _macho(cache / "chromium-1255" / "chrome-mac" / "Chromium.app" /
               "Contents" / "MacOS" / "Chromium", "aarch64")
        env = {"HOME": str(tmp_path / "home"),
               wce.ENV_PLAYWRIGHT_BROWSERS_PATH: str(cache)}

        out = probe_browser_dependencies(
            str(work), env, host="aarch64", platform_id="darwin")

        assert out["browser_path"] == str(cache)
        assert out["browser_source"] == "existing"
        assert out["ok"] is True
        assert out["suggested_action"] == ""

    def test_darwin_rejects_mismatched_macho_arch(self, tmp_path):
        cache = tmp_path / "cache"
        _macho(cache / "chromium-1255" / "chrome-mac" / "chromium", "x86-64")
        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="darwin") == ""

    def test_darwin_fat_binary_matches_any_slice(self, tmp_path):
        cache = tmp_path / "cache"
        path = _macho_fat(cache / "chromium-1255" / "chrome-mac" / "chromium",
                          ["x86-64", "aarch64"])
        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="darwin") == str(path)

    def test_windows_preserves_existing_valid_pe_cache(self, tmp_path):
        cache = tmp_path / "explicit"
        path = _pe(cache / "chrome-win" / "chrome.exe", "aarch64")
        env = {"HOME": str(tmp_path / "home"),
               wce.ENV_PUPPETEER_CACHE_DIR: str(cache)}

        resolved, source = wce.resolve_native_framework_dir(
            env, "puppeteer", workdir=str(tmp_path / "ws"),
            host="aarch64", platform_id="win32")

        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="win32") == str(path)
        assert (resolved, source) == (str(cache), "existing")

    def test_windows_rejects_mismatched_pe_arch(self, tmp_path):
        cache = tmp_path / "cache"
        _pe(cache / "chrome-win" / "chrome.exe", "x86-64")
        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="win32") == ""

    def test_darwin_unrecognized_header_degrades_to_executable(self, tmp_path):
        cache = tmp_path / "cache"
        wrapper = cache / "chromium-1255" / "chrome-mac" / "Chromium"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
        wrapper.chmod(0o755)
        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="darwin") == str(wrapper)

    def test_windows_unrecognized_header_degrades_to_executable(self, tmp_path):
        cache = tmp_path / "cache"
        wrapper = cache / "chrome-win" / "chrome.exe"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_bytes(b"not-a-pe")
        wrapper.chmod(0o755)
        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="win32") == str(wrapper)

    def test_linux_still_rejects_non_elf_executable(self, tmp_path):
        cache = tmp_path / "cache"
        script = cache / "chrome-linux" / "chromium"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        script.chmod(0o755)
        assert native_arch.usable_browser_binary(
            str(cache), host="aarch64", platform_id="linux") == ""


class TestBrowserDependencyProbe:
    def test_structured_missing_items_when_deps_and_cache_absent(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        work.mkdir()
        env = {"HOME": str(tmp_path / "home"),
               wce.ENV_PLAYWRIGHT_BROWSERS_PATH: str(tmp_path / "missing")}

        out = probe_browser_dependencies(str(work), env, host="aarch64")

        assert out["node_modules"] == "missing"
        assert out["playwright"] == "missing"
        assert out["browser_path"] == ""
        assert out["browser_source"] == "default"
        assert "npm ci" in out["suggested_action"]
        assert "npx playwright install chromium" in out["suggested_action"]
        assert out["ok"] is False

    def test_passes_after_fallback_injection_and_deps_installed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        (work / "node_modules" / "playwright").mkdir(parents=True)
        home = tmp_path / "home"
        local = home / ".cache" / "ms-playwright"
        _local_cache(home, "ms-playwright")
        env = {"HOME": str(home), wce.ENV_NATIVE_CACHE_ALLOW_LOCAL: "1"}

        wce.inject_native_cache_env(env, str(work))
        out = probe_browser_dependencies(str(work), env, host="aarch64")

        assert out["node_modules"] == "present"
        assert out["playwright"] == "present"
        assert out["browser_path"] == str(local)
        assert out["browser_source"] == "existing"
        assert out["suggested_action"] == ""
        assert out["ok"] is True

    def test_reports_missing_browser_with_deps_installed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        (work / "node_modules" / "playwright").mkdir(parents=True)
        env = {"HOME": str(tmp_path / "home")}

        out = probe_browser_dependencies(str(work), env, host="aarch64")

        assert out["node_modules"] == "present"
        assert out["playwright"] == "present"
        assert out["browser_path"] == ""
        assert out["suggested_action"] == \
            "执行 `npx playwright install chromium` 安装浏览器后复探"
        assert out["ok"] is False

    def test_probe_and_injection_agree_on_workspace_cache_only(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        workspace_path = str(work / ".native-cache" / "aarch64" / "playwright")
        _elf(work / ".native-cache" / "aarch64" / "playwright" /
             "chrome-linux" / "chromium", "aarch64")
        env = {"HOME": str(tmp_path / "home")}

        injected = wce.inject_native_cache_env(dict(env), str(work))
        out = probe_browser_dependencies(str(work), dict(env), host="aarch64")

        assert injected["playwright"] == workspace_path
        assert injected["sources"]["playwright"] == "workspace"
        assert out["browser_path"] == workspace_path
        assert out["browser_source"] == "workspace"


class TestBrowserDependencyPreflight:
    def test_workspace_preflight_publishes_structured_probe(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        work = tmp_path / "ws"
        (work / "node_modules" / "playwright").mkdir(parents=True)
        (work / "package.json").write_text("{}", encoding="utf-8")
        _elf(work / ".native-cache" / "aarch64" / "playwright" /
             "chrome-linux" / "chromium", "aarch64")
        env = {"HOME": str(tmp_path / "home")}

        injected = wce.inject_native_cache_env(env, str(work))
        validate_workspace_execution_env(
            {"id": "t-8289", "agent_type": "coding", "cwd": str(work)}, env)

        probe = json.loads(env[ENV_BROWSER_DEPENDENCY_PROBE])
        assert probe["ok"] is True
        assert probe["browser_path"] == injected["playwright"]
        assert probe["browser_source"] == "existing"
        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == injected["playwright"]


class TestNativeArchStructuralBounds:
    def test_fat_header_arch_count_bounded_by_file_size(self, tmp_path):
        stride = 20
        archs = [_MACHO_CPU["x86-64"]] * 65
        header = bytearray(8 + stride * len(archs))
        header[0:4] = b"\xca\xfe\xba\xbe"
        struct.pack_into(">I", header, 4, len(archs))
        for idx, cpu in enumerate(archs):
            struct.pack_into(">I", header, 8 + idx * stride, cpu)
        path = tmp_path / "fat65"
        path.write_bytes(bytes(header))
        assert native_arch.read_macho_archs(str(path)) == ["x86-64"]

    def test_fat_header_truncated_table_rejected(self, tmp_path):
        header = bytearray(8 + 20)
        header[0:4] = b"\xca\xfe\xba\xbe"
        struct.pack_into(">I", header, 4, 1000000)
        path = tmp_path / "fat_truncated"
        path.write_bytes(bytes(header))
        assert native_arch.read_macho_archs(str(path)) == []

    def test_pe_header_offset_allowed_beyond_legacy_magic_cap(self, tmp_path):
        pe_offset = 17 * 1024 * 1024
        path = tmp_path / "big_offset.exe"
        with open(path, "wb") as fh:
            head = bytearray(0x40)
            head[0:2] = b"MZ"
            struct.pack_into("<I", head, 0x3C, pe_offset)
            fh.write(head)
            fh.seek(pe_offset)
            fh.write(b"PE\x00\x00")
            fh.write(struct.pack("<H", 0x8664))
        assert native_arch.read_pe_arch(str(path)) == "x86-64"

    def test_pe_header_offset_past_file_rejected(self, tmp_path):
        path = tmp_path / "past_eof.exe"
        head = bytearray(0x40)
        head[0:2] = b"MZ"
        struct.pack_into("<I", head, 0x3C, 0x1000)
        path.write_bytes(bytes(head))
        assert native_arch.read_pe_arch(str(path)) == ""
