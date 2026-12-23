"""Issue #7358：原生二进制架构事实校验与架构维度缓存。

覆盖真实的预检路径：工作区里与主机架构不符的浏览器产物流经
``validate_workspace_execution_env`` 时 fail-closed，文案可执行；目录标签写错但
文件本机能跑时只告警不阻断。缓存身份落到 puppeteer/playwright 读取的根变量，
异架构子目录被清理；安装器把浏览器缓存根按目标架构落到 runtime.env。
"""
import asyncio
import logging
import json
import os
import re
import shlex
import struct

import pytest

from src.domains.runtime.pipeline_status import extract_result_summary
from src.domains.runtime.engine import native_arch, prerender_skip
from src.domains.runtime.engine import workspace_cache_env as wce
from src.domains.runtime.engine.dependency_check import (
    DependencyError,
    validate_workspace_execution_env,
)

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
INSTALL_WORKER = os.path.join(ROOT, "scripts", "install-worker.sh")

_E_MACHINE = {"x86-64": 0x3E, "aarch64": 0xB7}


def _elf(path, arch):
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2
    header[5] = 1
    header[6] = 1
    struct.pack_into("<H", header, 16, 3)
    struct.pack_into("<H", header, 18, _E_MACHINE[arch])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(header))
    return path


def _browser(work, arch, dirname):
    return _elf(work / "node_modules" / "puppeteer" / ".local-chromium" /
                "linux-123" / dirname / "chrome-headless-shell", arch)


def _task(workdir):
    return {"id": "t-7358", "agent_type": "coding", "cwd": str(workdir)}


class TestWorkspacePreflight:
    def test_foreign_arch_blocks_with_actionable_message(self, tmp_path, monkeypatch):
        path = _browser(tmp_path, "x86-64", "chrome-linux64")
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        with pytest.raises(DependencyError) as ei:
            validate_workspace_execution_env(_task(tmp_path), {})
        message = str(ei.value)
        assert str(path.resolve()) in message
        assert "declared=x86-64" in message
        assert "actual=x86-64" in message
        assert "host=aarch64" in message
        assert "cleanup:" in message and "rm -rf" in message

    def test_wrong_dir_label_on_runnable_binary_does_not_block(self, tmp_path, monkeypatch):
        _browser(tmp_path, "x86-64", "linux-arm64")
        monkeypatch.setattr(native_arch, "host_arch", lambda: "x86-64")
        validate_workspace_execution_env(_task(tmp_path), {})
        findings = native_arch.scan_native_arch(str(tmp_path), host="x86-64")
        assert findings["mismatches"] == []
        assert findings["declared_anomalies"][0]["declared"] == "aarch64"

    def test_matching_arch_passes(self, tmp_path, monkeypatch):
        _browser(tmp_path, "aarch64", "chrome-linux-arm64")
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        validate_workspace_execution_env(_task(tmp_path), {})

    def test_worktree_dir_task_view_blocks_foreign_arch(self, tmp_path, monkeypatch):
        _browser(tmp_path, "x86-64", "chrome-linux64")
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        with pytest.raises(DependencyError):
            validate_workspace_execution_env(
                {"id": "t-7358", "agent_type": "coding", "worktree_dir": str(tmp_path)},
                {})

    def test_explicit_cache_dirs_also_scan_legacy_workspace_cache(self, tmp_path, monkeypatch):
        legacy = _elf(tmp_path / ".cache" / "puppeteer" / "chrome" / "linux-123" /
                      "chrome-headless-shell", "x86-64")
        new_dir = tmp_path / ".native-cache" / "aarch64" / "puppeteer"
        new_dir.mkdir(parents=True)
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        findings = native_arch.scan_native_arch(
            str(tmp_path), host="aarch64", cache_dirs=[str(new_dir)])
        assert [m["path"] for m in findings["mismatches"]] == [str(legacy.resolve())]

    def test_default_scan_includes_native_cache_tree(self, tmp_path):
        path = _elf(tmp_path / ".native-cache" / "x86-64" / "puppeteer" / "chrome" /
                    "chrome-headless-shell", "x86-64")
        findings = native_arch.scan_native_arch(str(tmp_path), host="aarch64")
        assert [m["path"] for m in findings["mismatches"]] == [str(path.resolve())]


class TestNativeCacheIdentity:
    def test_layout_single_source(self):
        assert wce.NATIVE_CACHE_DIRNAME == native_arch.NATIVE_CACHE_DIRNAME
        assert wce.native_cache_dir("/ws", "x86_64") == \
            native_arch.native_cache_dir("/ws", "x86_64")
        assert native_arch.cache_arch_tag("x86_64") == "x86-64"

    def test_inject_points_framework_cache_at_arch_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        env = {}
        out = wce.inject_native_cache_env(env, str(tmp_path))
        arch_dir = os.path.join(str(tmp_path), ".native-cache", "aarch64")
        assert out["dir"] == arch_dir
        assert env[wce.ENV_PUPPETEER_CACHE_DIR] == os.path.join(arch_dir, "puppeteer")
        assert env[wce.ENV_PLAYWRIGHT_BROWSERS_PATH] == \
            os.path.join(arch_dir, "playwright")

    def test_prune_removes_only_other_arch_dirs(self, tmp_path, monkeypatch):
        monkeypatch.setattr(native_arch, "host_arch", lambda: "aarch64")
        root = tmp_path / ".native-cache"
        (root / "x86-64").mkdir(parents=True)
        (root / "aarch64").mkdir(parents=True)
        (root / "downloads").mkdir(parents=True)
        out = wce.maybe_inject_native_cache_env({}, str(tmp_path))
        assert out["pruned"]["removed"] == [str(root / "x86-64")]
        assert (root / "aarch64").is_dir()
        assert (root / "downloads").is_dir()

    def test_cleanup_hint_targets_wrong_arch_subdir_and_quotes(self, tmp_path):
        path = tmp_path / ".native-cache" / "x86-64" / "puppeteer" / "chrome-headless-shell"
        hint = native_arch.cleanup_hint(str(path), str(tmp_path))
        assert hint == f"rm -rf {shlex.quote(str(tmp_path / '.native-cache' / 'x86-64'))}"
        quoted = native_arch.cleanup_hint(
            "/tmp/weird'path/.cache/puppeteer/chrome-headless-shell", "/tmp")
        assert quoted == f"rm -rf {shlex.quote('/tmp/weird\'path/.cache/puppeteer')}"

    def test_cleanup_logs_hits_before_removal(self, tmp_path, monkeypatch, caplog):
        root = tmp_path / ".native-cache"
        victim = root / "x86-64"
        victim.mkdir(parents=True)
        seen_before_remove = []

        def _fake_rmtree(path):
            seen_before_remove.append(any(
                "hits=" in record.getMessage() and str(victim) in record.getMessage()
                for record in caplog.records))

        monkeypatch.setattr("shutil.rmtree", _fake_rmtree)
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            out = native_arch.cleanup_mismatched_cache(str(root), host="aarch64")
        assert out["hits"] == [str(victim)]
        assert seen_before_remove == [True]


class TestSkipPrerender:
    def test_default_off(self, monkeypatch):
        monkeypatch.delenv(prerender_skip.SKIP_ENV, raising=False)
        env = {}
        out = prerender_skip.apply_skip_prerender(env, "base prompt")
        assert out["enabled"] is False
        assert env.get(prerender_skip.DEGRADED_ENV) is None
        assert out["prompt"] == "base prompt"

    def test_enabled_marks_env_and_prompt(self):
        env = {prerender_skip.SKIP_ENV: "1"}
        out = prerender_skip.apply_skip_prerender(env, "base prompt")
        assert out["enabled"] is True
        assert env[prerender_skip.DEGRADED_ENV] == "true"
        assert env[prerender_skip.DEGRADED_STEPS_ENV] == "frontend-prerender"
        assert prerender_skip.SKIP_ENV in env[prerender_skip.DEGRADED_REASON_ENV]
        assert "[degraded]" in out["prompt"]
        assert "跳过受影响步骤 frontend-prerender" in out["prompt"]
        assert "conclusion 与 issue_summary" in out["prompt"]
        again = prerender_skip.apply_skip_prerender(env, out["prompt"])
        assert again["prompt"].count("[degraded]") == 1

    def test_annotate_result_text_prefixes_and_survives_summary(self):
        env = {prerender_skip.SKIP_ENV: "1"}
        prerender_skip.apply_skip_prerender(env, "base prompt")
        text = '{"actions":["done"],"conclusion":"build ok"}'
        annotated = prerender_skip.annotate_result_text(env, text)
        assert annotated.startswith("[degraded]")
        assert "frontend-prerender" in annotated
        assert prerender_skip.annotate_result_text(env, annotated) == annotated
        summary = extract_result_summary(annotated)
        assert summary.startswith("[degraded]")
        assert "build ok" in summary


class TestInstallerBrowserCacheRoot:
    def _script(self):
        with open(INSTALL_WORKER, encoding="utf-8") as f:
            return f.read()

    def test_browser_cache_root_keyed_by_canonical_arch_tag(self):
        content = self._script()
        assert 'CACHE_ARCH_TAG="$TARGET_ARCH"' in content
        mapping = re.search(
            r'case "\$TARGET_ARCH" in\n'
            r'  x86_64\) CACHE_ARCH_TAG="([^"]+)" ;;\n'
            r'  aarch64\) CACHE_ARCH_TAG="([^"]+)" ;;\n'
            r'  \*\) CACHE_ARCH_TAG="([^"]+)" ;;\n', content)
        assert mapping, "installer should map TARGET_ARCH to canonical cache tag"
        assert mapping.group(1) == native_arch.cache_arch_tag("x86_64") == "x86-64"
        assert mapping.group(2) == native_arch.cache_arch_tag("aarch64") == "aarch64"
        assert mapping.group(3) == native_arch.cache_arch_tag("riscv64") == "unknown"
        assert "PUPPETEER_CACHE_DIR=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/puppeteer" in content
        assert "PLAYWRIGHT_BROWSERS_PATH=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/playwright" in content
        assert ".native-cache/$TARGET_ARCH/" not in content
        assert "PUPPETEER_CACHE_DIR|PLAYWRIGHT_BROWSERS_PATH" in content


class TestWorkerTerminalReportAnnotation:
    """降级前缀经 worker 的 ``_do_report`` 接线，覆盖完成与失败两种终态。"""

    @staticmethod
    def _client(task):
        class _FakeClient:
            def __init__(self):
                self.queue = [task]
                self.completed = []
                self.failed = []

            async def claim(self, rid, **kwargs):
                if self.queue:
                    return {"task": self.queue.pop(0), "scan_request": False}
                return None

            async def get_tags(self, rid):
                return []

            async def claim_by_tag(self, rid, tag, **kwargs):
                return None

            async def heartbeat(self, runtime_ids, **kwargs):
                return {"status": "ok"}

            def heartbeat_offline(self, threshold=0):
                return False

            async def reset_session(self):
                pass

            async def task_start(self, task_id):
                return {"status": "running"}

            async def complete(self, task_id, text, exit_code=0, **kw):
                self.completed.append((task_id, text, exit_code))
                return {"status": "ok"}

            async def fail(self, task_id, reason, **kw):
                self.failed.append((task_id, reason))
                return {"status": "ok"}

            async def requeue(self, task_id):
                pass

            async def get_task_state(self, task_id):
                return ""

        return _FakeClient()

    @staticmethod
    def _run(monkeypatch, exit_code, text):
        from src.domains.runtime.engine import agent as agent_mod

        task = {
            "id": "t-7358-report",
            "issue_session_id": "isess-7358",
            "agent_session_id": "asess-7358",
            "agent_type": "coding",
            "repo_key": "gitcode:test/7358",
            "skill": "coding-cli-1",
            "prompt": "p",
            "cwd": os.getcwd(),
            "env_extra": json.dumps({prerender_skip.SKIP_ENV: "1"}),
        }
        client = TestWorkerTerminalReportAnnotation._client(task)

        async def _fake_execute(client, task, engine_name=""):
            env = {prerender_skip.SKIP_ENV: "1"}
            prerender_skip.apply_skip_prerender_to_task(task, env, task.get("prompt") or "")
            return {"exit_code": exit_code, "text": text}

        monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
        monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)

        async def _run():
            await agent_mod._run_loop(client, [4], poll_interval=0.001,
                                      heartbeat_interval=999, max_concurrent=20)

        try:
            asyncio.run(asyncio.wait_for(_run(), timeout=1.5))
        except asyncio.TimeoutError:
            pass
        return client

    def test_completed_report_carries_degrade_marker(self, monkeypatch):
        client = self._run(monkeypatch, 0, "build ok")
        assert client.completed, client.failed
        assert client.completed[-1][1].startswith("[degraded]")

    def test_failed_report_carries_degrade_marker(self, monkeypatch):
        client = self._run(monkeypatch, 1, "")
        assert client.failed, client.completed
        assert client.failed[-1][1].startswith("[degraded]")
