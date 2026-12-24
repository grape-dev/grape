import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SCRIPT = os.path.join(ROOT, "deploy", "systemd", "grape-worker-watchdog.sh")
UNIT_FILE = os.path.join(ROOT, "deploy", "systemd", "grape-worker-watchdog.service")
INSTALLER = os.path.join(ROOT, "scripts", "install-grape-systemd.sh")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")


def _read(path):
    with open(path) as f:
        return f.read()




class TestShellcheck:
    def test_script_clean(self):
        exe = shutil.which("shellcheck")
        if not exe:
            if os.environ.get("CI"):
                pytest.fail(
                    "shellcheck not installed in CI: install it in the CI image "
                    "(apt-get install shellcheck) so this guard actually runs"
                )
            pytest.skip("shellcheck not installed in this environment")
        proc = subprocess.run(
            [exe, "-S", "warning", SCRIPT], capture_output=True, text=True
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr




class TestStaticContract:
    def test_script_carries_incident_phrases(self):
        text = _read(SCRIPT)
        assert "starting (grace" in text
        assert "restart did NOT restore service" in text
        assert "consecutive=" in text
        assert "worker wedged for" in text

    def test_script_defaults_match_spec(self):
        text = _read(SCRIPT)
        assert "GRAPE_WATCHDOG_GRACE:-90" in text, "90s 启动宽限"
        assert "GRAPE_WATCHDOG_THRESHOLD:-3" in text, "连续失败阈值 3"
        assert "GRAPE_WATCHDOG_READY_TIMEOUT:-120" in text, "就绪轮询上限 120s"
        assert "GRAPE_WATCHDOG_GIVEUP_ROUNDS:-4" in text, "4 轮熔断"
        assert "GRAPE_WATCHDOG_BACKOFF:-5 30 120 600" in text, "指数退避 5/30/120/600"
        assert "GRAPE_WATCHDOG_PING_PATH:-/api/ping" in text, "就绪探活路径 /api/ping"

    def test_fail_count_reset_right_after_restart(self):
        text = _read(SCRIPT)
        restart_at = text.index("systemctl restart \"$UNIT\"")
        reset_at = text.index("write_num \"$CNT_FILE\" 0", restart_at)
        ready_at = text.index("if wait_ready")
        assert restart_at < reset_at < ready_at

    def test_prom_metrics_exposition(self):
        text = _read(SCRIPT)
        assert "restarts_total" in text
        assert "grape_watchdog_giveup_total" in text
        assert "# TYPE restarts_total counter" in text
        assert "systemctl show \"$UNIT\" -p NRestarts" in text
        assert "grape_worker_unit_nrestarts_total" in text
        assert "# TYPE grape_worker_unit_nrestarts_total counter" in text
        assert "grape_watchdog_probe_timestamp_seconds" in text

    def test_unit_file_contract(self):
        unit = _read(UNIT_FILE)
        assert "ExecStart=/usr/local/bin/grape-worker-watchdog.sh" in unit
        assert "Restart=on-failure" in unit
        assert "Restart=always" not in unit
        assert "EnvironmentFile=-/etc/grape/grape.env" in unit
        for directive in ("NoNewPrivileges=yes", "ProtectSystem=strict",
                          "PrivateTmp=yes", "ProtectHome=read-only"):
            assert directive in unit, directive
        assert "StateDirectory=grape/watchdog" in unit

    def test_installer_ships_watchdog_from_repo(self):
        ins = _read(INSTALLER)
        assert "deploy/systemd/grape-worker-watchdog.sh" in ins
        assert "/usr/local/bin/grape-worker-watchdog.sh" in ins
        assert "deploy/systemd/grape-worker-watchdog.service" in ins
        assert "install -m 755" in ins, "脚本以可执行权限安装"
        assert "systemctl enable grape-worker-watchdog.service" in ins
        assert "systemctl restart grape-worker-watchdog.service" in ins

    def test_installer_installs_watchdog_after_worker_health(self):
        ins = _read(INSTALLER)
        enable_at = ins.index("systemctl enable --now $units")
        health_at = ins.index("health_path() {", enable_at)
        call_at = ins.index("install_worker_watchdog", health_at)
        assert enable_at < health_at < call_at, "看门狗安装不能早于 worker enable/健康核对"

    def test_installer_port_guard_uses_worker_fact_source(self):
        ins = _read(INSTALLER)
        assert "worker_port_fact_source" in ins
        assert "grape-systemd-run.sh" in ins
        assert "GRAPE_WATCHDOG_PORT" in ins
        assert "exit 1" in ins
        assert "不一致" in ins

    def test_worker_port_fact_source_parses_runner(self):
        ins = _read(INSTALLER)
        start = ins.index("worker_port_fact_source() {")
        end = ins.index("\n}", start) + 2
        func = ins[start:end]
        code = "REPO=%r\n%s\nworker_port_fact_source\n" % (ROOT, func)
        proc = subprocess.run(
            ["bash", "-c", code], capture_output=True, text=True, timeout=30
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "38083"

    def test_installer_seeds_last_restart_ts(self):
        ins = _read(INSTALLER)
        assert "last_restart_ts" in ins
        assert "date +%s" in ins

    def test_script_fails_closed_on_unwritable_state_dir(self):
        text = _read(SCRIPT)
        assert "ensure_state_dir" in text
        assert "refusing to run fail-open" in text
        assert "STATE_DIR not writable" in text

    def test_alert_rules(self):
        pytest.importorskip("yaml")
        import yaml

        with open(ALERTS) as f:
            rules = {r["alert"]: r for g in yaml.safe_load(f)["groups"] for r in g["rules"]}
        giveup = rules["GrapeWorkerWatchdogGiveup"]
        assert giveup["labels"]["severity"] == "critical"
        assert "increase(grape_watchdog_giveup_total[1h]) > 0" in giveup["expr"]
        assert "STOPPED INTERVENING" in giveup["annotations"]["description"], "giveup 文案应为「看门狗停止介入」"
        storm = rules["GrapeWorkerWatchdogRestartStorm"]
        assert storm["labels"]["severity"] == "warning"
        assert "grape_worker_unit_nrestarts_total" in storm["expr"]
        assert 'unit="grape@worker.service"' in storm["expr"]
        assert "> 2" in storm["expr"]
        stale = rules["GrapeWorkerWatchdogStale"]
        assert stale["labels"]["severity"] == "warning"
        assert "grape_watchdog_probe_timestamp_seconds" in stale["expr"]



_SYSTEMCTL_SHIM = r"""#!/usr/bin/env bash
echo "systemctl $*" >> "$CALLS"
case "$*" in
    *"ActiveEnterTimestamp"*)
        if [ -s "$UNIT_TS" ]; then cat "$UNIT_TS"; else echo 0; fi
        ;;
    *"NRestarts"*)
        echo "${NRESTARTS:-0}"
        ;;
    restart\ *)
        if [ "${RESTART_FAIL:-0}" = "1" ]; then exit 1; fi
        exit 0
        ;;
    *) exit 0 ;;
esac
"""

_CURL_SHIM = r"""#!/usr/bin/env bash
echo "curl $*" >> "$CALLS"
line="$(head -n 1 "$CURL_Q" 2>/dev/null || true)"
if [ -n "$line" ]; then sed -i '1d' "$CURL_Q" 2>/dev/null || true; else line="000:0"; fi
code="${line%%:*}"
rc="${line##*:}"
echo "$code"
exit "${rc:-0}"
"""

_SLEEP_SHIM = r"""#!/usr/bin/env bash
echo "sleep $*" >> "$CALLS"
exit 0
"""

_CYCLE_DRIVER = r"""#!/usr/bin/env bash
set -uo pipefail
export GRAPE_WATCHDOG_STATE_DIR="$STATE_DIR"
export GRAPE_WATCHDOG_PROM_FILE="$STATE_DIR/watchdog.prom"
source "$SCRIPT_PATH"
probe() {
    PROBE_STATUS="$(cat "$PROBE_STATUS_FILE" 2>/dev/null || echo tcp-fail)"
    [ "$PROBE_STATUS" = "ok" ] && return 0
    return 1
}
i=0
while [ "$i" -lt "$CYCLES" ]; do
    i=$((i + 1))
    cycle
    # 模拟时间流逝：把 watchdog 自己写的 last_restart_ts 老化，越过 90s grace
    if [ "${AGE_RST:-0}" = "1" ] && [ -f "$STATE_DIR/last_restart_ts" ]; then
        echo 0 > "$STATE_DIR/last_restart_ts"
    fi
done
"""

_PROBE_DRIVER = r"""#!/usr/bin/env bash
set -uo pipefail
source "$SCRIPT_PATH"
if probe; then
    echo "PROBE_RC=0 STATUS=$PROBE_STATUS"
else
    echo "PROBE_RC=1 STATUS=$PROBE_STATUS"
fi
"""


def _write_exec(dirpath, name, content):
    path = os.path.join(str(dirpath), name)
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, 0o755)
    return path


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _run_cycles(
    tmp_path,
    cycles,
    probe_status="tcp-fail",
    unit_ts_age=300,
    age_rst=True,
    env=None,
    curl_queue=None,
    pre_state=None,
):
    if tmp_path is None:
        tmp_path = _TmpDir.new()
    tmp_path = pathlib.Path(tmp_path)
    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    bin_dir.mkdir(exist_ok=True)
    state_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    unit_ts = tmp_path / "unit_ts"
    curl_q = tmp_path / "curl_q"
    probe_f = tmp_path / "probe_status"
    driver = _write_exec(tmp_path, "driver.sh", _CYCLE_DRIVER)

    for name, content in (
        ("systemctl", _SYSTEMCTL_SHIM),
        ("curl", _CURL_SHIM),
        ("sleep", _SLEEP_SHIM),
    ):
        _write_exec(bin_dir, name, content)

    unit_ts.write_text("now" if unit_ts_age == 0 else "%d seconds ago" % unit_ts_age)
    probe_f.write_text(probe_status)
    calls.touch()
    if curl_queue:
        curl_q.write_text("\n".join(curl_queue) + "\n")
    else:
        curl_q.write_text("")
    for name, value in (pre_state or {}).items():
        (state_dir / name).write_text("%s\n" % value)

    full_env = dict(os.environ)
    full_env["PATH"] = "%s:%s" % (bin_dir, full_env.get("PATH", ""))
    full_env.update(
        {
            "CALLS": str(calls),
            "UNIT_TS": str(unit_ts),
            "CURL_Q": str(curl_q),
            "PROBE_STATUS_FILE": str(probe_f),
            "STATE_DIR": str(state_dir),
            "SCRIPT_PATH": SCRIPT,
            "CYCLES": str(cycles),
        }
    )
    if age_rst:
        full_env["AGE_RST"] = "1"
    full_env.update(env or {})
    full_env.setdefault("GRAPE_WATCHDOG_HOST", "127.0.0.1")
    full_env.setdefault("GRAPE_WATCHDOG_PORT", str(_free_port()))

    proc = subprocess.run(
        ["bash", driver], capture_output=True, text=True, env=full_env, timeout=60
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with open(calls) as f:
        calls_text = f.read()
    return proc.stdout, calls_text, state_dir


def _state(state_dir, name):
    path = os.path.join(str(state_dir), name)
    if not os.path.exists(path):
        return "0"
    with open(path) as f:
        return f.read().strip()


class TestGraceWindow:
    def test_within_grace_skips_restart_and_counting(self):
        out, calls, state = _run_cycles(None, cycles=5, unit_ts_age=0)
        assert "starting (grace" in out
        assert "consecutive=" not in out
        assert "systemctl restart" not in calls
        assert _state(state, "fail_count") == "0"

    def test_unit_grace_rearms_after_watchdog_restart(self):
        tmp = _TmpDir.new()
        out, calls, state = _run_cycles(
            tmp, cycles=3, unit_ts_age=300, age_rst=False,
            pre_state={"last_restart_ts": int(time.time())},
        )
        assert "starting (grace" in out
        assert "systemctl restart" not in calls


class TestThresholdAndReset:
    def test_accumulates_then_restarts_and_resets_fail_count(self):
        out, calls, state = _run_cycles(None, cycles=3)
        assert "consecutive=1/3" in out
        assert "consecutive=2/3" in out
        assert "consecutive=3/3" in out
        assert "worker wedged for 3 probes (tcp-fail)" in out
        assert calls.count("systemctl restart grape@worker.service") == 1
        assert _state(state, "fail_count") == "0", "restart 后必须立即归零"

    def test_below_threshold_only_counts(self):
        out, calls, state = _run_cycles(None, cycles=2)
        assert "consecutive=1/3" in out
        assert "consecutive=2/3" in out
        assert "restarting" not in out
        assert "systemctl restart" not in calls
        assert _state(state, "fail_count") == "2"

    def test_probe_ok_resets_counters(self):
        out, calls, state = _run_cycles(
            None, cycles=1, probe_status="ok", pre_state={"fail_count": 2}
        )
        assert _state(state, "fail_count") == "0"
        assert "systemctl restart" not in calls

    def test_restart_failure_is_logged(self):
        out, calls, state = _run_cycles(
            None, cycles=1, env={"GRAPE_WATCHDOG_THRESHOLD": "1", "RESTART_FAIL": "1"}
        )
        assert "systemctl restart grape@worker.service failed" in out
        assert _state(state, "restarts_total") == "1"


class TestReadyPollAndBackoff:
    def test_ready_poll_restores_and_resets_rounds(self):
        out, calls, state = _run_cycles(
            None, cycles=1, env={"GRAPE_WATCHDOG_THRESHOLD": "1"},
            curl_queue=["200:0"],
        )
        assert "restart restored service (/api/ping ok" in out
        assert _state(state, "rounds") == "0"
        assert _state(state, "restarts_total") == "1"
        with open(os.path.join(str(state), "watchdog.prom")) as f:
            prom = f.read()
        assert 'restarts_total{unit="grape@worker.service"} 1' in prom

    def test_not_restored_records_once_and_backs_off(self):
        out, calls, state = _run_cycles(
            None, cycles=1, env={"GRAPE_WATCHDOG_THRESHOLD": "1"}
        )
        assert out.count("restart did NOT restore service") == 1
        assert _state(state, "rounds") == "1"
        assert "exponential backoff 5s before next restart round" in out
        assert "sleep 5" in calls, "第 1 轮失败后退避 5s"

    def test_prom_exports_systemd_nrestarts_and_heartbeat(self):
        out, calls, state = _run_cycles(
            None, cycles=1, probe_status="ok", env={"NRESTARTS": "7"}
        )
        with open(os.path.join(str(state), "watchdog.prom")) as f:
            prom = f.read()
        assert 'grape_worker_unit_nrestarts_total{unit="grape@worker.service"} 7' in prom
        assert "grape_watchdog_probe_timestamp_seconds{unit=\"grape@worker.service\"}" in prom
        assert "systemctl show grape@worker.service -p NRestarts --value" in calls

    def test_backoff_sequence_is_exponential(self):
        out, calls, state = _run_cycles(
            None, cycles=3, env={"GRAPE_WATCHDOG_THRESHOLD": "1"}
        )
        assert "sleep 5" in calls
        assert "sleep 30" in calls
        assert "sleep 120" in calls
        assert _state(state, "rounds") == "3"

    def test_backoff_600_is_the_cap(self, tmp_path):
        driver = _write_exec(
            tmp_path,
            "backoff_driver.sh",
            "#!/usr/bin/env bash\nset -uo pipefail\nsource \"$SCRIPT_PATH\"\n"
            "for r in 1 2 3 4 5 9; do echo \"$r=$(backoff_for \"$r\")\"; done\n",
        )
        env = dict(os.environ, SCRIPT_PATH=SCRIPT)
        proc = subprocess.run(
            ["bash", driver], capture_output=True, text=True, env=env, timeout=30
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "1=5" in proc.stdout
        assert "2=30" in proc.stdout
        assert "3=120" in proc.stdout
        assert "4=600" in proc.stdout
        assert "5=600" in proc.stdout
        assert "9=600" in proc.stdout


class TestGiveupBreaker:
    def test_gives_up_after_four_rounds_and_stops_restarting(self):
        out, calls, state = _run_cycles(
            None, cycles=8, env={"GRAPE_WATCHDOG_THRESHOLD": "1"}
        )
        assert calls.count("systemctl restart grape@worker.service") == 4
        assert "GAVE UP after 4 restart rounds" in out
        assert out.count("restart did NOT restore service") == 4
        assert _state(state, "rounds") == "4"
        assert _state(state, "giveup_total") == "1"
        assert _state(state, "restarts_total") == "4"
        assert out.count("manual attention required") >= 1
        with open(os.path.join(str(state), "watchdog.prom")) as f:
            prom = f.read()
        assert 'grape_watchdog_giveup_total{unit="grape@worker.service"} 1' in prom

    def test_recovery_after_giveup_resumes_protection(self):
        tmp = _TmpDir.new()
        pre = {"rounds": 4, "restarts_total": 4, "giveup_total": 1}
        out, calls, state = _run_cycles(
            tmp, cycles=1, probe_status="ok", pre_state=pre
        )
        assert "service recovered (probe ok)" in out
        assert "protection resumed (was 4 restart round(s))" in out
        assert _state(state, "rounds") == "0"

        out, calls, state = _run_cycles(
            tmp, cycles=1, env={"GRAPE_WATCHDOG_THRESHOLD": "1"},
            pre_state={"rounds": 0},
        )
        assert calls.count("systemctl restart grape@worker.service") == 1
        assert _state(state, "rounds") == "1"

    def test_giveup_log_is_throttled(self):
        out, calls, state = _run_cycles(
            None, cycles=8, env={"GRAPE_WATCHDOG_THRESHOLD": "1"}
        )
        assert out.count("manual attention required") == 1
        assert _state(state, "giveup_total") == "1"


class TestProbeRealSockets:

    def _run_probe(self, tmp_path, port, env=None):
        driver = _write_exec(tmp_path, "probe_driver.sh", _PROBE_DRIVER)
        full_env = dict(os.environ)
        full_env.update(
            {
                "SCRIPT_PATH": SCRIPT,
                "GRAPE_WATCHDOG_HOST": "127.0.0.1",
                "GRAPE_WATCHDOG_PORT": str(port),
            }
        )
        full_env.update(env or {})
        proc = subprocess.run(
            ["bash", driver], capture_output=True, text=True, env=full_env, timeout=30
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    def test_tcp_fail_on_closed_port(self, tmp_path):
        out = self._run_probe(tmp_path, _free_port())
        assert "PROBE_RC=1 STATUS=tcp-fail" in out

    def test_ok_on_ping_200(self, tmp_path):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"pong")

            def log_message(self, format, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            out = self._run_probe(tmp_path, port)
            assert "PROBE_RC=0 STATUS=ok" in out
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_timeout_on_unresponsive_socket(self, tmp_path):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        accepted = []

        def _hold():
            while True:
                try:
                    conn, _ = srv.accept()
                    accepted.append(conn)
                except OSError:
                    return

        th = threading.Thread(target=_hold, daemon=True)
        th.start()
        try:
            out = self._run_probe(
                tmp_path, port, env={"GRAPE_WATCHDOG_HTTP_TIMEOUT": "1"}
            )
            assert "PROBE_RC=1 STATUS=http-timeout" in out
        finally:
            srv.close()
            for conn in accepted:
                conn.close()

    def test_http_error_5xx(self, tmp_path):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"unavailable")

            def log_message(self, format, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            out = self._run_probe(tmp_path, port)
            assert "PROBE_RC=1 STATUS=http-error:503" in out
        finally:
            srv.shutdown()
            srv.server_close()


class TestStateDirFailClosed:

    def test_unwritable_state_dir_exits_nonzero(self, tmp_path):
        blocker = tmp_path / "state-is-a-file"
        blocker.write_text("not a directory")
        env = dict(os.environ)
        env["GRAPE_WATCHDOG_STATE_DIR"] = str(blocker)
        env["GRAPE_WATCHDOG_PROM_FILE"] = str(blocker / "watchdog.prom")
        proc = subprocess.run(
            ["bash", SCRIPT], capture_output=True, text=True, env=env, timeout=15
        )
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "not creatable/writable" in (proc.stdout + proc.stderr)

    def test_first_boot_seeds_last_restart_ts(self, tmp_path):
        state_dir = tmp_path / "state"
        prom = tmp_path / "watchdog.prom"
        env = dict(os.environ)
        env.update({
            "GRAPE_WATCHDOG_STATE_DIR": str(state_dir),
            "GRAPE_WATCHDOG_PROM_FILE": str(prom),
            "GRAPE_WATCHDOG_PORT": str(_free_port()),
            "GRAPE_WATCHDOG_INTERVAL": "60",
        })
        before = int(time.time())
        try:
            subprocess.run(
                ["bash", SCRIPT], capture_output=True, text=True, env=env, timeout=3
            )
        except subprocess.TimeoutExpired:
            pass
        seeded = (state_dir / "last_restart_ts").read_text().strip()
        assert seeded.isdigit()
        assert int(seeded) >= before


class _TmpDir:

    @classmethod
    def new(cls):
        import tempfile

        path = tempfile.mkdtemp(prefix="issue4438-")
        os.makedirs(os.path.join(path, "bin"), exist_ok=True)
        os.makedirs(os.path.join(path, "state"), exist_ok=True)
        return path
