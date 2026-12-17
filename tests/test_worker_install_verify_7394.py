"""Issue #7394：install-worker.sh systemd 分支「重启后注册验证」三查回归。

背景：健康注册（注册完成 <2s）的 worker 被判定 `registration timed out` 并回滚。三查
（journal 锚定 / pgrep 兜底 / worker.log 水位）各自失效一半，而回滚只留一行 timeout，
排障时看不出是哪一查失效。

覆盖（Spec Acceptance Criteria）：
1. 模块正则对真实 ExecStart 形态（无尾随参数）命中，同前缀模块不命中；
2. check1：`ExecMainStartTimestamp` 晚于注册行 1-2s 时，回拨 2s 后仍能命中注册行；
3. check2：锚定窗口切掉注册行时，宽窗 + 本实例进程存活仍能独立命中；
   进程活着但从无注册行 → 不算成功（宽窗需要叠加存活条件的原因）；
4. check3：systemd 部署没有 worker.log 时不参与判定，文件存在时仍按水位判据生效；
5. 回滚前三查原始证据（start_ts / journal 命中数 / pgrep 模式与 pid / worker.log 状态）
   落到安装输出与安装目录；
6. `WORKER_MODULE_PAT` 的复用点（stop_own_worker / own_agent_pids）在无尾随参数
   cmdline 下命中，回滚成功后能打印 `Rollback OK`。

被测代码从脚本原样抽取（行区间标记 + 函数抽取），不复制实现；journalctl / systemctl /
pgrep 用 PATH 内的同名 stub 驱动，不启动真实 systemd。
"""
import os
import shlex
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import install_worker_harness as harness  # noqa: E402

AGENT_MODULE = "src.domains.runtime.engine.agent"
REGION_START = "# #7394 register-verify begin"
REGION_END = "# #7394 register-verify end"

# 真实 cmdline 形态：systemd ExecStart=$VENV/bin/python -m ${WORKER_MODULE}，无尾随参数。
REAL_CMDLINE = "/opt/grape/.venv/bin/python -m " + AGENT_MODULE
SAME_PREFIX_CMDLINES = (
    "/opt/grape/.venv/bin/python -m " + AGENT_MODULE + "_pool",
    "/opt/grape/.venv/bin/python -m src.domains.runtime.engine.cloud_worker_x",
)


def _escaped_module(module=AGENT_MODULE):
    """脚本里 WORKER_MODULE_ESC 的形态（. 被转义），用于断言模式文本。"""
    return module.replace(".", "\\.")


def _cmdline(install_dir, module):
    """被测实例的真实 cmdline 形态（venv 绝对路径 + 无尾随参数）。"""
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

# pgrep -f 用真实 ERE 语义匹配夹具 cmdline：被验证的是脚本里那串模式本身。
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
    """脚本里 WORKER_MODULE_ESC / WORKER_MODULE_PAT 的原文（测试不另写一份模式）。"""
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


# ── 1. 模块正则 ─────────────────────────────────────────────────────────
def test_pattern_matches_real_exec_start_and_excludes_same_prefix(tmp_path):
    """`$VENV/bin/python -m <module>`（无尾随参数）命中；同前缀模块不命中。"""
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


# ── 2. check1：锚点回拨 ─────────────────────────────────────────────────
def test_anchored_check_hits_when_start_ts_lags_registration_by_two_seconds(tmp_path):
    """注册行 22:30:00，ExecMainStartTimestamp 报 22:30:02（回填晚 2s）→ 回拨后命中。"""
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
    """同一夹具下不回拨 2s 就切掉注册行——证明回拨是必要条件，而非夹具自身命中。"""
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


# ── 3. check2：宽窗 + 本实例存活 ────────────────────────────────────────
def test_fallback_check_hits_when_anchored_window_misses(tmp_path):
    """锚定窗切掉注册行（start_ts 晚 90s），宽窗 + 本实例 venv 进程存活仍命中。"""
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
    """进程活着但从无注册行 → 不算注册成功（宽窗必须叠加存活条件的原因）。"""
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
    """同上，但换成真实 pgrep 与真实进程：模式在 /proc cmdline 上的语义被实测。"""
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


# ── 4. check3：worker.log 与水位 ────────────────────────────────────────
def test_worker_log_check_is_used_only_when_the_file_exists(tmp_path):
    """systemd 部署无 worker.log → 不参与判定；文件存在 → 按水位独立命中。"""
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


# ── 5. 回滚前的三查证据 ─────────────────────────────────────────────────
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


# ── 6. 常量复用点 ──────────────────────────────────────────────────────
def _reuse_harness(tmp_path, *, modules=(), extra=""):
    """stop_own_worker / own_agent_pids / restore_upgrade_backup 的独立 harness。"""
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


def test_stop_own_worker_and_own_agent_pids_match_no_trailing_arg_cmdline(tmp_path):
    extra = "\n".join(harness.extract_function(fn) for fn in ("stop_own_worker", "own_agent_pids"))
    prelude, calls, _ = _reuse_harness(tmp_path, modules=(AGENT_MODULE,), extra=extra)
    body = prelude + r"""
_pids="$(own_agent_pids)"
printf 'OWN_PIDS=%s\n' "$_pids" >> "$CALLS"
stop_own_worker
"""
    _run(body)
    log = _calls(calls)
    assert "OWN_PIDS=9002" in log, f"无尾随参数的真实 cmdline 必须被判活命中: {log}"

    match = [ln for ln in log.splitlines() if ln.startswith("KILLMATCH ")]
    assert match, f"停旧必须走到 venv 前缀 + 模块右边界兜底: {log}"
    assert "-m " + _escaped_module() + "( |$)" in match[0], match[0]


def test_stop_own_worker_pattern_does_not_match_same_prefix_module(tmp_path):
    extra = "\n".join(harness.extract_function(fn) for fn in ("stop_own_worker", "own_agent_pids"))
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
    """nohup 回滚成功后必须打印 Rollback OK（判活靠同一常量，模式坏时恒报 offline）。"""
    extra = "\n".join(harness.extract_function(fn)
                      for fn in ("stop_own_worker", "own_agent_pids", "restore_upgrade_backup"))
    prelude, calls, _ = _reuse_harness(tmp_path, modules=(AGENT_MODULE,), extra=extra)
    body = prelude + "\nrestore_upgrade_backup nohup\n"
    _run(body)
    log = _calls(calls)
    assert "Rollback OK: old agent restored and running" in log, f"回滚确认失败: {log}"
    assert "manual intervention" not in log, log