import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
sys.path.insert(0, ROOT)

EW_LOGGER = "src.domains.runtime.im.engine_wiring"
OUTBOX_LOGGER = "src.domains.runtime.im.outbox"


def test_bare_start_im_path_equals_session_manager():
    script = (
        "import json\n"
        "from src.domains.runtime.im import engine_wiring\n"
        "from src.kernel import session_manager\n"
        "print(json.dumps([engine_wiring.default_db_path(),"
        " session_manager.default_db_path()]))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "DEVOPS_DB_PATH"}
    env["PYTHONPATH"] = ROOT
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env=env, cwd=ROOT, check=True)
    im_path, sm_path = json.loads(proc.stdout.strip().splitlines()[-1])
    from src.kernel import session_manager

    assert im_path == sm_path
    expected = Path(session_manager.__file__).resolve().parents[2] / "data" / "sessions.db"
    assert Path(im_path) == expected
    assert Path(im_path).parent.is_dir()


def test_env_devops_db_path_takes_precedence(monkeypatch, tmp_path):
    env_db = str(tmp_path / "env_sessions.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", env_db)
    from src.domains.runtime.im import engine_wiring
    from src.kernel import session_manager

    assert engine_wiring.default_db_path() == env_db
    assert session_manager.default_db_path() == env_db


def test_connect_open_failure_logs_single_error(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("DEVOPS_DB_PATH", raising=False)
    blocker = tmp_path / "blocker"
    blocker.write_text("parent is a file, not a dir")
    bad_db = str(blocker / "sessions.db")

    from src.domains.runtime.im import engine_wiring

    monkeypatch.setattr(engine_wiring, "_DB_OPEN_ERROR_LOGGED", set())
    caplog.set_level(logging.DEBUG, logger=EW_LOGGER)

    for _ in range(5):
        with pytest.raises(sqlite3.OperationalError):
            engine_wiring._connect(bad_db)

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    msg = errors[0].getMessage()
    assert bad_db in msg
    assert "not set" in msg


def test_outbox_round_db_open_failure_not_spammed(monkeypatch, caplog):
    from src.domains.runtime.im import outbox as ob

    err = sqlite3.OperationalError("unable to open database file")
    err._db_open_logged = True

    consumer = ob.OutboxConsumer(engine=None, poll_interval=0.01)

    async def _run_once():
        raise err

    monkeypatch.setattr(consumer, "run_once", _run_once)

    async def _drive():
        task = asyncio.create_task(consumer.run())
        await asyncio.sleep(0.06)
        await consumer.stop()
        await task

    caplog.set_level(logging.DEBUG, logger=OUTBOX_LOGGER)
    asyncio.run(_drive())
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
