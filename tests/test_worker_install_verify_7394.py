import os
import shlex
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import install_worker_harness as harness

AGENT_MODULE = "src.domains.runtime.engine.agent"
REGION_START = "# #7394 register-verify begin"
REGION_END = "# #7394 register-verify end"

REAL_CMDLINE = "/opt/grape/.venv/bin/python -m " + AGENT_MODULE
SAME_PREFIX_CMDLINES = (
    "/opt/grape/.venv/bin/python -m " + AGENT_MODULE + "_pool",
    "/opt/grape/.venv/bin/python -m src.domains.runtime.engine.cloud_worker_x",
)


def _escaped_module(module=AGENT_MODULE):
    return module.replace(".", "\\.")


def _cmdline(install_dir, module):
    return os.path.join(install_dir, ".venv", "bin", "python") + " -m " + module

JOURNAL_STUB = r"""journalctl() {
  local since=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --since) since="$2"; shift 2 ;;
      *) shift ;;
    esac
  done
  [ -n "$since" ] || return 0
  if [ "$since" = "-15 min" ]; then
    cat "$JOURNAL"
    return 0
  fi
  awk -v s="$since" '{ if (substr($0, 1, 19) >= s) print }' "$JOURNAL"
}
"""

SYSTEMCTL_STUB = r"""systemctl() {
  local prop=""
  for _a in "$@"; do
    case "$_a" in
      --property=*) prop="${_a#--property=}" ;;
    esac
  done
  case "$prop" in
    ExecMainStartTimestamp) printf '%s\n' "$START_TS" ;;
    MainPID) printf '9001\n' ;;
    *) printf 'active\n' ;;
  esac
  return 0
}
"""

PGREP_STUB = r"""pgrep() {
  local pat="" hit=0 line
  [ "$1" = "-f" ] || return 1
  pat="$2"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    if printf '%s' "$line" | grep -Eq -- "$pat"; then
      printf '9002\n'
      hit=1
      break
    fi
  done < "$CMDLINES"
  [ "$hit" = 1 ]
}
"""


def _region():
    text = harness.script_text()
    start = text.index(REGION_START)
    end = text.index(REGION_END, start)
    return text[start:end]


def _constants(module=AGENT_MODULE):
    lines = [ln for ln in harness.script_text().splitlines()
             if ln.startswith(("WORKER_MODULE_ESC=", "WORKER_MODULE_PAT="))]
    assert len(lines) == 2, "install-worker.sh 应定义 WORKER_MODULE_ESC 与 WORKER_MODULE_PAT"
    return "WORKER_MODULE=" + repr(module) + "\n" + "\n".join(lines)


def _render(template, **paths):
    for key, value in paths.items():
        template = template.replace("@" + key + "@", value)
    return template


def _verify_harness(tmp_path, *, journal_lines=(), start_ts="", modules=(),
                    worker_log=None, rollback_rc=0, loops=2, pgrep_stub=True):
    install_dir = str(tmp_path / "grape")
    data_dir = os.path.join(install_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    journal = str(tmp_path / "journal.txt")
    with open(journal, "w", encoding="utf-8") as f:
        f.writelines(line + "\n" for line in journal_lines)
    cmds = str(tmp_path / "cmdlines.txt")
    with open(cmds, "w", encoding="utf-8") as f:
        f.writelines(_cmdline(install_dir, mod) + "\n" for mod in modules)
    if worker_log is not None:
        with open(os.path.join(data_dir, "worker.log"), "w", encoding="utf-8") as f:
            f.write(worker_log)
    calls = str(tmp_path / "calls.log")

    prelude = _render(
        r"""#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR=@INSTALL_DIR@
VENV=@VENV@
SERVICE_NAME='runtime-agent'
REGISTER_LOG='RuntimeAgent registered'
CRED_TYPE='worker'
JOURNAL=@JOURNAL@
CMDLINES=@CMDLINES@
START_TS=@START_TS@
ROLLBACK_RC=@ROLLBACK_RC@
CALLS=@CALLS@
exec >> "$CALLS"
_reg_ok=""
_reg_timeout_loops=@LOOPS@
_log_start_sd=0
log() { printf '%s\n' "$*" >> "$CALLS"; }
systemd-cat() { :; }
registry_register() { printf 'REGISTER %s\n' "${1:-}" >> "$CALLS"; }
restore_upgrade_backup() { printf 'ROLLBACK %s\n' "${1:-}" >> "$CALLS"; return "$ROLLBACK_RC"; }
sleep() { :; }
@MODULE_CONSTANTS@
@SYSTEMCTL@
@JOURNAL_STUB@
@PGREP@
@EVIDENCE_FN@
@REGEX_ESCAPE@
""",
        INSTALL_DIR=repr(install_dir),
        VENV=repr(os.path.join(install_dir, ".venv")),
        JOURNAL=repr(journal),
        CMDLINES=repr(cmds),
        START_TS=repr(start_ts),
        ROLLBACK_RC=str(rollback_rc),
        CALLS=repr(calls),
        LOOPS=str(loops),
        MODULE_CONSTANTS=_constants(),
        SYSTEMCTL=SYSTEMCTL_STUB,
        JOURNAL_STUB=JOURNAL_STUB,
        PGREP=PGREP_STUB if pgrep_stub else "",
        EVIDENCE_FN=harness.extract_function("log_registration_evidence"),
        REGEX_ESCAPE=harness.extract_function("regex_escape_path"),
    )
    body = prelude + "\n" + _region() + "\n" + 'printf \'REG_OK=%s\\n\' "${_reg_ok:-}" >> "$CALLS"\n'
    return body, calls, install_dir


def _run(body):
    proc = subprocess.run(["bash", "-c", body], capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, f"harness 失败: {proc.stderr}"
    return proc


def _calls(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_pattern_matches_real_exec_start_and_excludes_same_prefix(tmp_path):
    script = _constants() + r"""
for _cmd in @CMDS@; do
  if printf '%s' "$_cmd" | grep -Eq -- "python.*-m ${WORKER_MODULE_PAT}"; then
    printf 'HIT %s\n' "$_cmd"
  else
    printf 'MISS %s\n' "$_cmd"
  fi
done
"""
    script = script.replace("@CMDS@", " ".join(repr(c) for c in (REAL_CMDLINE,) + SAME_PREFIX_CMDLINES))
    proc = _run(script)
    hit, *missed = proc.stdout.splitlines()
    assert hit == f"HIT {REAL_CMDLINE}", proc.stdout
    assert all(line.startswith("MISS ") for line in missed), proc.stdout
    assert "( |$)" in _constants(), "右边界必须以锚点形式进模式"


def test_anchored_check_hits_when_start_ts_lags_registration_by_two_seconds(tmp_path):
    body, calls, _ = _verify_harness(
        tmp_path,
        journal_lines=["2026-12-17 22:30:00 runtime-agent[9001]: RuntimeAgent registered: []"],
        start_ts="Thu 2026-12-17 22:30:02 CST",
        modules=(),
        worker_log=None,
    )
    _run(body)
    log = _calls(calls)
    assert "REG_OK=1" in log, log
    assert "REGISTER 9001" in log, log
    assert "ROLLBACK" not in log, f"健康注册不得回滚: {log}"


def test_anchored_check_without_rollback_would_miss_the_same_line(tmp_path):
    journal = str(tmp_path / "journal.txt")
    line = "2026-12-17 22:30:00 runtime-agent[9001]: RuntimeAgent registered: []"
    with open(journal, "w", encoding="utf-8") as f:
        f.write(line + "\n")
    stub = JOURNAL_STUB
    script = stub + f"""
JOURNAL={journal!r}
if journalctl -u runtime-agent --since "2026-12-17 22:30:02" --no-pager | grep -q "RuntimeAgent registered"; then
  echo HIT
else
  echo MISS
fi
"""
    assert _run(script).stdout.strip() == "MISS", "正锚点必须切掉晚 2s 才出现的注册行"


def test_fallback_check_hits_when_anchored_window_misses(tmp_path):
    body, calls, _ = _verify_harness(
        tmp_path,
        journal_lines=["2026-12-17 22:30:00 runtime-agent[9001]: RuntimeAgent registered: []"],
        start_ts="Thu 2026-12-17 22:31:30 CST",
        modules=(AGENT_MODULE,),
        worker_log=None,
    )
    _run(body)
    log = _calls(calls)
    assert "REG_OK=1" in log, log
    assert "ROLLBACK" not in log, log


def test_live_instance_without_any_registered_line_is_not_success(tmp_path):
    body, calls, _ = _verify_harness(
        tmp_path,
        journal_lines=["2026-12-17 22:30:00 runtime-agent[9001]: starting up"],
        start_ts="Thu 2026-12-17 22:30:02 CST",
        modules=(AGENT_MODULE,),
        worker_log=None,
    )
    _run(body)
    log = _calls(calls)
    assert "REG_OK=" in log and "REG_OK=1" not in log, log
    assert "ROLLBACK systemd" in log, log


def test_fallback_check_hits_a_live_instance_with_real_pgrep(tmp_path):
    install_dir = str(tmp_path / "grape")
    os.makedirs(os.path.join(install_dir, "data"), exist_ok=True)
    os.makedirs(os.path.join(install_dir, ".venv", "bin"), exist_ok=True)
    argv0 = _cmdline(install_dir, AGENT_MODULE)
    proc = subprocess.Popen(["bash", "-c", f"exec -a {shlex.quote(argv0)} sleep 60"])
    try:
        time.sleep(0.3)
        assert proc.poll() is None, "假 worker 进程未起来"
        body, calls, _ = _verify_harness(
            tmp_path,
            journal_lines=["2026-12-17 22:30:00 runtime-agent[9001]: RuntimeAgent registered: []"],
            start_ts="Thu 2026-12-17 22:31:30 CST",
            worker_log=None,
            pgrep_stub=False,
        )
        _run(body)
        log = _calls(calls)
        assert "REG_OK=1" in log, log
        assert "ROLLBACK" not in log, log
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_worker_log_check_is_used_only_when_the_file_exists(tmp_path):
    body_missing, calls_missing, install_missing = _verify_harness(
        tmp_path / "missing",
        journal_lines=[],
        start_ts="Thu 2026-12-17 22:30:02 CST",
        modules=(),
        worker_log=None,
    )
    _run(body_missing)
    log_missing = _calls(calls_missing)
    assert "REG_OK=" in log_missing and "REG_OK=1" not in log_missing, log_missing
    assert not os.path.exists(os.path.join(install_missing, "data", "worker.log"))
    assert "worker.log: absent" in log_missing, log_missing

    body_present, calls_present, _ = _verify_harness(
        tmp_path / "present",
        journal_lines=[],
        start_ts="Thu 2026-12-17 22:30:02 CST",
        modules=(),
        worker_log="[2026-12-17 22:30:01] RuntimeAgent registered: []\n",
    )
    _run(body_present)
    log_present = _calls(calls_present)
    assert "REG_OK=1" in log_present, log_present
    assert "ROLLBACK" not in log_present, log_present


def test_timeout_dumps_three_check_evidence_before_rollback(tmp_path):
    body, calls, install_dir = _verify_harness(
        tmp_path,
        journal_lines=[],
        start_ts="Thu 2026-12-17 22:30:02 CST",
        modules=(),
        worker_log=None,
    )
    _run(body)
    log = _calls(calls)

    for needle in (
        "three-check evidence before rollback",
        "start_ts='Thu 2026-12-17 22:30:02 CST'",
        "since='2026-12-17 22:30:00'",
        "hits=0",
        "-m " + _escaped_module() + "( |$)",
        "pids='<none>'",
        "worker.log: absent",
    ):
        assert needle in log, f"证据缺 {needle!r}: {log}"

    evidence_idx = log.index("three-check evidence before rollback")
    rollback_idx = log.index("ROLLBACK systemd")
    assert evidence_idx < rollback_idx, f"证据必须先于回滚动作: {log}"

    persisted = os.path.join(install_dir, "data", "registration-check.log")
    assert os.path.isfile(persisted), "证据必须落盘到安装目录"
    with open(persisted, encoding="utf-8") as f:
        written = f.read()
    assert "three-check evidence before rollback" in written
    assert "worker.log: absent" in written


def test_timeout_with_failed_rollback_keeps_the_evidence(tmp_path):
    body, calls, _ = _verify_harness(
        tmp_path,
        journal_lines=[],
        start_ts="",
        modules=(),
        worker_log=None,
        rollback_rc=1,
    )
    _run(body)
    log = _calls(calls)
    assert "ROLLBACK systemd" in log, log
    assert "registration timed out and rollback failed" in log, log
    assert "<empty>" in log or "<unparsed" in log, f"start_ts 缺失必须如实标注: {log}"


def _reuse_harness(tmp_path, *, modules=(), extra=""):
    install_dir = str(tmp_path / "grape")
    os.makedirs(os.path.join(install_dir, "data"), exist_ok=True)
    os.makedirs(os.path.join(install_dir, ".upgrade-backup", "src"), exist_ok=True)
    cmds = str(tmp_path / "cmdlines.txt")
    with open(cmds, "w", encoding="utf-8") as f:
        f.writelines(_cmdline(install_dir, mod) + "\n" for mod in modules)
    calls = str(tmp_path / "calls.log")
    start_script = os.path.join(install_dir, "start-worker.sh")
    with open(start_script, "w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env bash\nexit 0\n")
    os.chmod(start_script, 0o755)
    prelude = _render(
        r"""#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR=@INSTALL_DIR@
VENV=@VENV@
START_SCRIPT=@START_SCRIPT@
_upgrade_backup_dir=@BACKUP@
DAEMON_PIDFILE=@INSTALL_DIR@/data/worker.pid
AGENT_PIDFILE=@INSTALL_DIR@/data/worker.agent.pid
SERVICE_NAME='runtime-agent'
ROOT_MODE=0
CMDLINES=@CMDLINES@
CALLS=@CALLS@
log() { printf '%s\n' "$*" >> "$CALLS"; }
fail() { printf 'ERROR: %s\n' "$*" >> "$CALLS"; exit 1; }
sleep() { :; }
systemctl() { return 1; }
setsid() { printf 'SETSID %s\n' "$1" >> "$CALLS"; }
nohup() { :; }
disown() { :; }
registry_clear() { :; }
registry_register() { printf 'REGISTER %s\n' "${1:-}" >> "$CALLS"; }
_stop_pidfile() { :; }
_kill_pids_matching() { printf 'KILLMATCH %s\n' "$1" >> "$CALLS"; }
kill() { printf 'KILL %s\n' "$*" >> "$CALLS"; return 0; }
@MODULE_CONSTANTS@
@PGREP@
@REGEX_ESCAPE@
@EXTRA@
@BODY@
""",
        INSTALL_DIR=repr(install_dir),
        VENV=repr(os.path.join(install_dir, ".venv")),
        START_SCRIPT=repr(start_script),
        BACKUP=repr(os.path.join(install_dir, ".upgrade-backup")),
        CMDLINES=repr(cmds),
        CALLS=repr(calls),
        MODULE_CONSTANTS=_constants(),
        PGREP=PGREP_STUB,
        REGEX_ESCAPE=harness.extract_function("regex_escape_path"),
        EXTRA=extra,
        BODY="",
    )
    return prelude, calls, install_dir


def _scope_extra(*functions):
    names = (
        "own_agent_pids", "own_agent_patterns", "_own_agent_patterns_init",
        "_interpreter_argv0_paths", "_pat_add", "proc_cwd", "_kill_own_agent_pids",
    ) + functions
    return "\n".join(harness.extract_function(fn) for fn in names)


def test_stop_own_worker_and_own_agent_pids_match_no_trailing_arg_cmdline(tmp_path):
    extra = _scope_extra("stop_own_worker")
    prelude, calls, _ = _reuse_harness(tmp_path, modules=(AGENT_MODULE,), extra=extra)
    body = prelude + r"""
_pids="$(own_agent_pids)"
printf 'OWN_PIDS=%s\n' "$_pids" >> "$CALLS"
stop_own_worker
"""
    _run(body)
    log = _calls(calls)
    assert "OWN_PIDS=9002" in log, f"无尾随参数的真实 cmdline 必须被判活命中: {log}"

    assert "KILL -TERM 9002" in log, f"停旧必须按本实例 PID 快照停止: {log}"
    match = [ln for ln in log.splitlines() if ln.startswith("KILLMATCH ")]
    assert match, f"停旧仍须清理本实例 start-worker.sh: {log}"


def test_stop_own_worker_pattern_does_not_match_same_prefix_module(tmp_path):
    extra = _scope_extra("stop_own_worker")
    prelude, calls, _ = _reuse_harness(
        tmp_path, modules=(AGENT_MODULE + "_pool",), extra=extra)
    body = prelude + r"""
printf 'OWN_PIDS=%s\n' "$(own_agent_pids)" >> "$CALLS"
"""
    _run(body)
    log = _calls(calls)
    assert "OWN_PIDS=\n" in log or "OWN_PIDS=" in log, log
    assert "OWN_PIDS=9002" not in log, f"同前缀模块不得被判活: {log}"


def test_rollback_prints_rollback_ok_with_real_cmdline(tmp_path):
    extra = _scope_extra("stop_own_worker", "restore_upgrade_backup", "rollback_reason_label")
    prelude, calls, _ = _reuse_harness(tmp_path, modules=(AGENT_MODULE,), extra=extra)
    body = prelude + "\nrestore_upgrade_backup nohup\n"
    _run(body)
    log = _calls(calls)
    assert "Rollback OK: old agent restored and running" in log, f"回滚确认失败: {log}"
    assert "manual intervention" not in log, log