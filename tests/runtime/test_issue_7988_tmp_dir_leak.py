import os
import stat
import sys
import tempfile
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="fake CLI requires posix executable script")

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

_FAKE_CLI_TEMPLATE = '''#!/usr/bin/env python3
import json
import sys

CWD_LOG = __CWD_LOG__
MODE = __MODE__


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        msg = json.loads(line)
    except Exception:
        continue
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        with open(CWD_LOG, "a", encoding="utf-8") as f:
            f.write((msg.get("params") or {}).get("cwd", "") + "\\n")
        if MODE == "ok":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s-1"}})
        elif MODE == "error":
            send({"jsonrpc": "2.0", "id": msg["id"],
                  "error": {"code": -32000, "message": "boom"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
'''


def _make_fake_cli(tmp_path, cwd_log, mode):
    path = tmp_path / "fake-hwcloud-cli-7988"
    content = (_FAKE_CLI_TEMPLATE
               .replace("__CWD_LOG__", repr(str(cwd_log)))
               .replace("__MODE__", repr(mode)))
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


class TestHwcloudProbeTempCwdCleanup:
    @pytest.mark.parametrize("mode", ["ok", "error", "timeout", "exception"])
    def test_temp_cwd_removed_for_every_outcome(self, tmp_path, monkeypatch, mode):
        from src.domains.runtime.engine import agent as ag

        troot = tmp_path / "tmp"
        troot.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(troot))
        monkeypatch.setattr(ag, "_ACP_PROBE_TIMEOUT", 1)
        monkeypatch.setattr(ag, "_ACP_PROMPT_TIMEOUT", 1)

        if mode == "exception":
            def _raise_error_detail(*_args, **_kwargs):
                raise RuntimeError("boom")

            monkeypatch.setattr(ag, "_acp_error_detail", _raise_error_detail)

        cwd_log = tmp_path / "probe_cwd.log"
        cli = _make_fake_cli(tmp_path, cwd_log, "error" if mode == "exception" else mode)
        result = ag._probe_hwcloud_acp(cli)

        assert result["status"] == ("ok" if mode == "ok" else "fail")
        recorded = [line.strip() for line in cwd_log.read_text(encoding="utf-8").splitlines()
                    if line.strip()]
        assert recorded
        assert recorded[0].startswith(str(troot))
        assert not os.path.exists(recorded[0])
        assert list(troot.iterdir()) == []

    @pytest.mark.parametrize("preaction", ["_terminate_proc_tree", "_close_proc_pipes"])
    def test_temp_cwd_removed_when_cleanup_preaction_raises(self, tmp_path, monkeypatch, preaction):
        from src.domains.runtime.engine import agent as ag

        troot = tmp_path / "tmp"
        troot.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(troot))
        monkeypatch.setattr(ag, "_ACP_PROBE_TIMEOUT", 1)
        monkeypatch.setattr(ag, "_ACP_PROMPT_TIMEOUT", 1)

        other = "_close_proc_pipes" if preaction == "_terminate_proc_tree" else "_terminate_proc_tree"
        calls = []
        real_other = getattr(ag, other)

        def _record(*args, **kwargs):
            calls.append(other)
            return real_other(*args, **kwargs)

        def _raise(_proc, *_args, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(ag, preaction, _raise)
        monkeypatch.setattr(ag, other, _record)

        cwd_log = tmp_path / "probe_cwd.log"
        cli = _make_fake_cli(tmp_path, cwd_log, "ok")
        result = ag._probe_hwcloud_acp(cli)

        assert result["status"] == "ok"
        assert calls == [other]
        recorded = [line.strip() for line in cwd_log.read_text(encoding="utf-8").splitlines()
                    if line.strip()]
        assert recorded
        assert not os.path.exists(recorded[0])
        assert list(troot.iterdir()) == []


class TestVideoKeyframeTempDirCleanup:
    def _patch_extraction(self, iu, monkeypatch, *, returncode, with_frames=False):
        def _fake_run(cmd, **_kwargs):
            if with_frames and returncode == 0:
                with open(cmd[-1], "wb") as f:
                    f.write(b"frame")
            return SimpleNamespace(returncode=returncode, stderr="ffmpeg failed")

        monkeypatch.setattr(iu, "_get_video_duration", lambda _path: 10.0)
        monkeypatch.setattr(iu.subprocess, "run", _fake_run)

    def test_extract_keyframes_cleans_own_temp_dir_when_empty(self, tmp_path, monkeypatch):
        import src.domains.runtime.agents.image_understanding as iu

        troot = tmp_path / "tmp"
        troot.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(troot))
        video = tmp_path / "broken.mp4"
        video.write_bytes(b"not a video")
        self._patch_extraction(iu, monkeypatch, returncode=1)

        assert iu._extract_keyframes(str(video)) == []
        assert list(troot.iterdir()) == []

    def test_understand_video_empty_frames_cleans_temp_dir(self, tmp_path, monkeypatch):
        import src.domains.runtime.agents.image_understanding as iu

        troot = tmp_path / "tmp"
        troot.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(troot))
        video = tmp_path / "broken.mp4"
        video.write_bytes(b"not a video")
        self._patch_extraction(iu, monkeypatch, returncode=1)

        result = iu.understand_video(str(video))

        assert "无法从视频中提取帧" in result
        assert list(troot.iterdir()) == []

    def test_understand_video_exception_with_frames_cleans_temp_dir(self, tmp_path, monkeypatch):
        import src.domains.runtime.agents.image_understanding as iu

        troot = tmp_path / "tmp"
        troot.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(troot))
        video = tmp_path / "video.mp4"
        video.write_bytes(b"video")
        self._patch_extraction(iu, monkeypatch, returncode=0, with_frames=True)

        def _raise_describe(*_args, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(iu, "_describe_frames_with_vlm", _raise_describe)

        with pytest.raises(RuntimeError):
            iu.understand_video(str(video))
        assert list(troot.iterdir()) == []
