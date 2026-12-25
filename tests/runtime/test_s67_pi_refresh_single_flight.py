import os
import sys
import threading
import time
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from src.domains.runtime.pipeline.event_pipeline import (
    _spawn_project_info_refresh,
    _PI_REFRESH_GATE,
)


class TestPiRefreshSingleFlight:

    def setup_method(self):
        with _PI_REFRESH_GATE:
            _spawn = sys.modules["src.domains.runtime.pipeline.event_pipeline"]
            _spawn._PI_REFRESH_INFLIGHT.clear()

    def test_s67_same_repo_single_flight(self):
        started = threading.Event()
        release = threading.Event()

        def _block(*a, **k):
            started.set()
            release.wait(timeout=10)

        with patch("src.domains.runtime.project_info.builder.maybe_refresh_project_info", side_effect=_block):
            _spawn_project_info_refresh("gitcode:acme/one", "t")
            assert started.wait(timeout=5)
            with _PI_REFRESH_GATE:
                inflight = set(sys.modules["src.domains.runtime.pipeline.event_pipeline"]._PI_REFRESH_INFLIGHT)
            assert inflight == {"gitcode:acme/one"}
            _spawn_project_info_refresh("gitcode:acme/one", "t")
            with _PI_REFRESH_GATE:
                assert sys.modules["src.domains.runtime.pipeline.event_pipeline"]._PI_REFRESH_INFLIGHT == inflight
            release.set()

    def test_s67_concurrency_cap(self):
        from src.domains.runtime.pipeline.event_pipeline import _PI_REFRESH_MAX_CONCURRENT
        started = threading.Semaphore(0)
        release = threading.Event()
        entries = {"n": 0}
        lock = threading.Lock()

        def _work(*a, **k):
            with lock:
                entries["n"] += 1
            started.release()
            release.wait(timeout=10)

        with patch("src.domains.runtime.project_info.builder.maybe_refresh_project_info", side_effect=_work):
            for i in range(_PI_REFRESH_MAX_CONCURRENT + 3):
                _spawn_project_info_refresh(f"gitcode:acme/cap{i}", "t")
            for _ in range(_PI_REFRESH_MAX_CONCURRENT):
                assert started.acquire(timeout=5)
            time.sleep(0.2)
            assert entries["n"] == _PI_REFRESH_MAX_CONCURRENT
            release.set()

    def test_s67_slot_released_after_finish(self):
        done = threading.Event()

        def _quick(*a, **k):
            done.set()

        with patch("src.domains.runtime.project_info.builder.maybe_refresh_project_info", side_effect=_quick):
            _spawn_project_info_refresh("gitcode:acme/rel", "t")
            assert done.wait(timeout=5)
            for _ in range(50):
                with _PI_REFRESH_GATE:
                    if not sys.modules["src.domains.runtime.pipeline.event_pipeline"]._PI_REFRESH_INFLIGHT:
                        break
                time.sleep(0.1)
            with _PI_REFRESH_GATE:
                assert sys.modules["src.domains.runtime.pipeline.event_pipeline"]._PI_REFRESH_INFLIGHT == set()
            _spawn_project_info_refresh("gitcode:acme/rel", "t")
            assert done.wait(timeout=5)

    def test_s67_exception_releases_slot(self):
        def _boom(*a, **k):
            raise RuntimeError("boom")

        with patch("src.domains.runtime.project_info.builder.maybe_refresh_project_info", side_effect=_boom):
            _spawn_project_info_refresh("gitcode:acme/err", "t")
            for _ in range(50):
                with _PI_REFRESH_GATE:
                    if not sys.modules["src.domains.runtime.pipeline.event_pipeline"]._PI_REFRESH_INFLIGHT:
                        break
                time.sleep(0.1)
            with _PI_REFRESH_GATE:
                assert sys.modules["src.domains.runtime.pipeline.event_pipeline"]._PI_REFRESH_INFLIGHT == set()
