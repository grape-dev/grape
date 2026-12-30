import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._account_mirror_support import configure_crypto as _reset_crypto

LEDGER_TABLE = "grape_t_account_mirror_ledger"
SOURCE_DDL = (
    "CREATE TABLE grape_accounts (id TEXT PRIMARY KEY, username TEXT, email TEXT, "
    "email_source TEXT, password_hash TEXT, nickname TEXT, avatar_url TEXT, "
    "status INTEGER, token_version INTEGER, email_verified INTEGER, "
    "email_is_placeholder INTEGER, created_by_oauth INTEGER, last_active_at TEXT, "
    "last_login_at TEXT, created_at TEXT, updated_at TEXT)"
)


def _make_source(path):
    conn = sqlite3.connect(path)
    conn.execute(SOURCE_DDL)
    conn.execute(
        "INSERT INTO grape_accounts (id, username, email, password_hash, status, "
        "token_version, nickname) VALUES "
        "('overlap','src_user','alice@example.com','hash-plaintext',1,0,'src-nick')"
    )
    conn.execute(
        "INSERT INTO grape_accounts (id, username, email, password_hash, status, "
        "token_version, nickname) VALUES "
        "('only-src','bob','bob@example.com','hash-bob',1,0,'bob-nick')"
    )
    conn.commit()
    conn.close()


def _make_target(path, domain):
    from src.domains.contracts.account_mirror_schema import (
        account_table_ddl,
        ledger_table_ddl,
    )
    from src.kernel.account_mirror_fields import MIRROR_TABLES

    table = MIRROR_TABLES[domain]
    conn = sqlite3.connect(path)
    conn.execute(account_table_ddl(table))
    conn.execute(ledger_table_ddl(LEDGER_TABLE))
    conn.execute(
        f"INSERT INTO {table} (id, username, email, status, token_version, nickname) "
        "VALUES ('overlap','local_user','local@example.com',1,7,'local-nick')"
    )
    conn.commit()
    conn.close()
    return table


def _install_fake_pymysql(monkeypatch, db_paths):
    def _connect(**kwargs):
        return sqlite3.connect(db_paths[kwargs["database"]], check_same_thread=False)

    mod = types.ModuleType("pymysql")
    mod.connect = _connect
    monkeypatch.setitem(sys.modules, "pymysql", mod)
    import bootstrap_3db

    monkeypatch.setattr(
        bootstrap_3db, "_parse_dsn", lambda dsn: {"database": dsn}
    )
    return bootstrap_3db


def _single_target_env(tmp_path, domain="runtime"):
    src_path = str(tmp_path / "src.db")
    tgt_path = str(tmp_path / f"{domain}.db")
    _make_source(src_path)
    table = _make_target(tgt_path, domain)
    return src_path, tgt_path, table


def test_bootstrap_mirror_cli_flags_import_cleanly():
    script = SCRIPTS / "bootstrap_3db.py"
    for flag in ("--mirror-accounts", "--revert-accounts"):
        result = subprocess.run(
            [sys.executable, str(script), "--env-file", "/dev/null", flag],
            check=False,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        assert "ModuleNotFoundError" not in result.stderr
        assert "No module named 'src'" not in result.stderr
        assert "Traceback" not in result.stderr
    help_result = subprocess.run(
        [sys.executable, str(script), "--help"],
        check=False,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert help_result.returncode == 0
    for flag in ("--mirror-accounts", "--revert-accounts", "--dry-run", "--check"):
        assert flag in help_result.stdout


def test_bootstrap_env_file_and_secret_masking(tmp_path):
    import bootstrap_3db

    env_file = tmp_path / "3db.env"
    env_file.write_text(
        "# comment\n"
        "export GRAPE_DSN_MGMT='mysql://user:secret@host/mgmt'\n"
        "GRAPE_DSN_RUNTIME=\"runtime\"\n",
        encoding="utf-8",
    )
    env = bootstrap_3db.load_env_file(str(env_file))
    assert env == {
        "GRAPE_DSN_MGMT": "mysql://user:secret@host/mgmt",
        "GRAPE_DSN_RUNTIME": "runtime",
    }
    masked = bootstrap_3db._mask_secrets(
        "connect mysql://user:secret@host/db password=secret",
        {"password": "secret"},
    )
    assert "secret" not in masked
    assert "mysql://user:***@host/db" in masked


@pytest.mark.parametrize(
    "env_name,env_value",
    [
        ("GRAPE_SKIP_DB_INIT", "1"),
        ("GRAPE_SKIP_DB_INIT", " true "),
        ("GRAPE_SKIP_DB_INIT", "YES"),
        ("GRAPE_SKIP_DB_INIT", "on"),
        ("GRAPE_PROCESS_ROLE", " Worker "),
        ("GRAPE_SERVICE_NAME", "worker"),
    ],
)
def test_bootstrap_startup_guard_skips_without_connecting(
        monkeypatch, env_name, env_value):
    for key in (
        "GRAPE_SKIP_DB_INIT", "GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(env_name, env_value)

    def _forbidden_connect(**kwargs):
        raise AssertionError("pymysql.connect must not run when startup is blocked")

    fake = types.ModuleType("pymysql")
    fake.connect = _forbidden_connect
    monkeypatch.setitem(sys.modules, "pymysql", fake)
    import bootstrap_3db

    env = {"GRAPE_DSN_MGMT": "src", "GRAPE_DSN_RUNTIME": "runtime"}
    assert bootstrap_3db._run_account_mirror(env, revert=False, dry_run=False) == 0
    assert bootstrap_3db._run_account_mirror(env, revert=True, dry_run=False) == 0
    assert bootstrap_3db._mirror_health(env) == 0
    assert bootstrap_3db.main(
        ["--env-file", "/dev/null", "--mirror-accounts"]
    ) == 0
    assert bootstrap_3db.main(
        ["--env-file", "/dev/null", "--revert-accounts"]
    ) == 0


def test_bootstrap_falsy_skip_flag_does_not_block_missing_dsn(monkeypatch):
    for key in (
        "GRAPE_SKIP_DB_INIT", "GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "0")
    import bootstrap_3db

    assert bootstrap_3db._startup_blocked() is False
    assert bootstrap_3db.main(
        ["--env-file", "/dev/null", "--mirror-accounts"]
    ) == 1


def test_bootstrap_mirror_health_dry_run_apply_and_revert(monkeypatch, tmp_path):
    _reset_crypto(monkeypatch)
    src_path, tgt_path, table = _single_target_env(tmp_path, "runtime")
    bootstrap_3db = _install_fake_pymysql(
        monkeypatch, {"src": src_path, "runtime": tgt_path}
    )
    env = {"GRAPE_DSN_MGMT": "src", "GRAPE_DSN_RUNTIME": "runtime"}
    assert bootstrap_3db._mirror_health(env) == 1
    assert bootstrap_3db._run_account_mirror(env, revert=False, dry_run=True) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    assert conn.execute(f"SELECT COUNT(*) FROM {LEDGER_TABLE}").fetchone()[0] == 0
    assert conn.execute(
        f"SELECT username FROM {table} WHERE id='overlap'"
    ).fetchone()[0] == "local_user"
    conn.close()
    assert bootstrap_3db._run_account_mirror(env, revert=False, dry_run=False) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    stored_email = conn.execute(
        f"SELECT email FROM {table} WHERE id='overlap'"
    ).fetchone()[0]
    assert stored_email.startswith("enc:mirror:v1:")
    assert "alice@example.com" not in stored_email
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    assert "password_hash" not in cols
    conn.close()
    assert bootstrap_3db._mirror_health(env) == 0
    assert bootstrap_3db._run_account_mirror(env, revert=True, dry_run=True) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    assert conn.execute(
        f"SELECT COUNT(*) FROM {LEDGER_TABLE} WHERE COALESCE(reverted_at,'')!=''"
    ).fetchone()[0] == 0
    conn.close()
    assert bootstrap_3db._run_account_mirror(env, revert=True, dry_run=False) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    restored = conn.execute(
        f"SELECT username, email, token_version FROM {table} WHERE id='overlap'"
    ).fetchone()
    assert restored[0] == "local_user" and restored[2] == 7
    assert restored[1].startswith("enc:mirror:v1:")
    from src.domains.runtime import public as runtime_public

    assert runtime_public.read_mirrored_account_email(
        "overlap", restored[1]
    ) == "local@example.com"
    conn.close()
    assert bootstrap_3db._mirror_health(env) == 1


def test_bootstrap_mirror_routes_both_domains_through_public_primitives(
        monkeypatch, tmp_path):
    _reset_crypto(monkeypatch)
    src_path = str(tmp_path / "src.db")
    runtime_path = str(tmp_path / "runtime.db")
    insight_path = str(tmp_path / "insight.db")
    _make_source(src_path)
    runtime_table = _make_target(runtime_path, "runtime")
    insight_table = _make_target(insight_path, "insight")
    bootstrap_3db = _install_fake_pymysql(
        monkeypatch,
        {"src": src_path, "runtime": runtime_path, "insight": insight_path},
    )
    from src.domains.insight import public as insight_public
    from src.domains.runtime import public as runtime_public

    assert bootstrap_3db._target_public("runtime") is runtime_public
    assert bootstrap_3db._target_public("insight") is insight_public
    env = {
        "GRAPE_DSN_MGMT": "src",
        "GRAPE_DSN_RUNTIME": "runtime",
        "GRAPE_DSN_INSIGHT": "insight",
    }
    assert bootstrap_3db._run_account_mirror(env, revert=False, dry_run=False) == 0
    assert bootstrap_3db._mirror_health(env) == 0
    for path, table in (
        (runtime_path, runtime_table),
        (insight_path, insight_table),
    ):
        conn = sqlite3.connect(path)
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
        stored = conn.execute(
            f"SELECT email FROM {table} WHERE id='only-src'"
        ).fetchone()[0]
        assert stored.startswith("enc:mirror:v1:")
        assert "bob@example.com" not in stored
        conn.close()
    assert bootstrap_3db._run_account_mirror(env, revert=True, dry_run=False) == 0


def test_mirror_accounts_check_cli_behavior(monkeypatch, tmp_path):
    _reset_crypto(monkeypatch)
    src_path, tgt_path, table = _single_target_env(tmp_path, "runtime")
    _install_fake_pymysql(monkeypatch, {"src": src_path, "runtime": tgt_path})
    import mirror_accounts

    env_file = tmp_path / "3db.env"
    env_file.write_text(
        "GRAPE_DSN_MGMT=src\nGRAPE_DSN_RUNTIME=runtime\n", encoding="utf-8"
    )
    assert mirror_accounts.main(["--env-file", str(env_file), "--check"]) == 1
    assert mirror_accounts.main(["--env-file", str(env_file)]) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    conn.close()
    assert mirror_accounts.main(["--env-file", str(env_file), "--check"]) == 0
    assert mirror_accounts.main(
        ["--env-file", str(env_file), "--revert", "--dry-run"]
    ) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    conn.close()
    assert mirror_accounts.main(["--env-file", str(env_file), "--revert"]) == 0
    conn = sqlite3.connect(tgt_path)
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    conn.close()
    assert mirror_accounts.main(["--env-file", str(env_file), "--check"]) == 1
    help_result = subprocess.run(
        [sys.executable, str(SCRIPTS / "mirror_accounts.py"), "--help"],
        check=False,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert help_result.returncode == 0
    for flag in ("--check", "--dry-run", "--revert", "--env-file"):
        assert flag in help_result.stdout
    syntax = subprocess.run(
        ["bash", "-n", str(SCRIPTS / "restart-four-process.sh")],
        check=False,
        capture_output=True,
        text=True,
    )
    assert syntax.returncode == 0


def _fake_restart_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "venv" / "bin").mkdir(parents=True)
    script = (SCRIPTS / "restart-four-process.sh").read_text(encoding="utf-8")
    script = script.replace("/tmp/grape", str(tmp_path / "grape"))
    script_path = repo / "scripts" / "restart-four-process.sh"
    script_path.write_text(script, encoding="utf-8")
    script_path.chmod(0o755)
    fake_python = repo / "venv" / "bin" / "python"
    fake_python.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$FAKE_PY_LOG"\n'
        'case "$*" in\n'
        '  *scripts/mirror_accounts.py*) exit "${FAKE_MIRROR_RC:-0}" ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name, body in (
        ("systemctl", "#!/usr/bin/env bash\nexit 3\n"),
        ("ss", "#!/usr/bin/env bash\nexit 0\n"),
        ("curl", '#!/usr/bin/env bash\nprintf "200"\nexit 0\n'),
    ):
        tool = fake_bin / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)
    env_file = tmp_path / "3db.env"
    env_file.write_text("GRAPE_DSN_MGMT=src\n", encoding="utf-8")
    return repo, fake_bin, env_file


def _run_restart_script(tmp_path, repo, fake_bin, env_file, *, extra_env,
                        log_name="py.log"):
    log_path = tmp_path / log_name
    log_path.write_text("", encoding="utf-8")
    env = dict(os.environ)
    for key in (
        "GRAPE_SKIP_DB_INIT", "GRAPE_PROCESS_ROLE", "GRAPE_SERVICE_NAME",
        "GRAPE_3DB_ENV", "FAKE_MIRROR_RC",
    ):
        env.pop(key, None)
    env.update({
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "FAKE_PY_LOG": str(log_path),
    })
    env.update(extra_env)
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "restart-four-process.sh")],
        check=False,
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
    )
    return result, log_path.read_text(encoding="utf-8")


def test_restart_script_systemd_guard_exits_before_side_effects(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    systemctl = fake_bin / "systemctl"
    systemctl.write_text("#!/usr/bin/env bash\necho enabled\n", encoding="utf-8")
    systemctl.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"
    result = subprocess.run(
        ["bash", str(SCRIPTS / "restart-four-process.sh")],
        check=False,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert "systemd" in result.stderr


def test_restart_script_mirror_check_respects_guards_and_warns(tmp_path):
    repo, fake_bin, env_file = _fake_restart_repo(tmp_path)
    result, log_text = _run_restart_script(
        tmp_path, repo, fake_bin, env_file,
        extra_env={"GRAPE_3DB_ENV": str(env_file)},
        log_name="normal.log",
    )
    assert result.returncode == 0
    assert "accounts mirror consistent" in result.stdout
    assert "scripts/mirror_accounts.py --check" in log_text

    for index, extra in enumerate((
        {"GRAPE_3DB_ENV": str(env_file), "GRAPE_SKIP_DB_INIT": " TRUE "},
        {"GRAPE_3DB_ENV": str(env_file), "GRAPE_PROCESS_ROLE": "Worker"},
        {"GRAPE_3DB_ENV": str(env_file), "GRAPE_SERVICE_NAME": "worker"},
    )):
        result, log_text = _run_restart_script(
            tmp_path, repo, fake_bin, env_file,
            extra_env=extra,
            log_name=f"skip{index}.log",
        )
        assert result.returncode == 0
        assert "accounts mirror consistent" not in result.stdout
        assert "mirror_accounts.py" not in log_text

    result, log_text = _run_restart_script(
        tmp_path, repo, fake_bin, env_file,
        extra_env={
            "GRAPE_3DB_ENV": str(env_file),
            "FAKE_MIRROR_RC": "1",
        },
        log_name="fail.log",
    )
    assert result.returncode == 0
    assert "WARNING: accounts mirror inconsistent" in result.stdout
    assert "scripts/mirror_accounts.py --check" in log_text