import os
import re
import shlex
import shutil
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import install_worker_harness as harness

AGENT_MODULE = "src.domains.runtime.engine.agent"
SANDBOX_MODULE = "src.domains.runtime.engine.cloud_worker"


def _spawn_with_argv0(argv0, cwd=None):
    """起一个 cmdline 由 argv0 决定的假进程（worker 的进程形态只取决于命令行）。

    真实 agent 全程在 INSTALL_DIR 下运行（start-worker.sh 的 cd、systemd 的
    WorkingDirectory），共享解释器的命中就是按这个工作目录收窄的，故可指定 cwd。
    """
    script = f"exec -a {shlex.quote(argv0)} sleep 120"
    if cwd:
        script = f"cd {shlex.quote(cwd)} && {script}"
    proc = subprocess.Popen(["bash", "-c", script])
    time.sleep(0.3)
    assert proc.poll() is None, "假 worker 进程未起来"
    return proc


def _spawn_fake_worker(venv_dir, module):
    """起一个假 worker：cmdline 形如 `<venv>/bin/python -m <module> ...`（真实 worker 形态）。"""
    os.makedirs(os.path.join(venv_dir, "bin"), exist_ok=True)
    return _spawn_with_argv0(f"{venv_dir}/bin/python -m {module}")


def _fake_venv_python(venv_py, reported_argv0, kind="shared"):
    """假 venv 解释器：只应答 own_agent_patterns 的自报协议（`<inside|shared>\\t<路径>`）。"""
    os.makedirs(os.path.dirname(venv_py), exist_ok=True)
    with open(venv_py, "w") as f:
        f.write("#!/usr/bin/env bash\ncat >/dev/null\n"
                f"printf '%s\\t%s\\n' {shlex.quote(kind)} {shlex.quote(reported_argv0)}\n")
    os.chmod(venv_py, 0o755)


def _died_within(proc, timeout=8):
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def _kill_quietly(proc):
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def _kill_by_pattern(venv_dir, module):
    subprocess.run(["pkill", "-f", f"{re.escape(venv_dir + '/bin/python')}.*-m {module}"],
                   capture_output=True)
    subprocess.run(["pkill", "-f", re.escape(venv_dir + "/start-worker.sh")],
                   capture_output=True)


def _sandbox(tmp_path):
    dir_a = os.path.join(str(tmp_path), "grape-a")
    dir_b = os.path.join(str(tmp_path), "grape-b")
    for d in (dir_a, dir_b):
        os.makedirs(os.path.join(d, "data"), exist_ok=True)
    registry = os.path.join(str(tmp_path), "registry")
    os.makedirs(registry, exist_ok=True)
    return dir_a, dir_b, registry, os.path.join(str(tmp_path), "registry.lock")


def _calls(install_dir):
    return open(os.path.join(install_dir, "_calls.log")).read()



@pytest.mark.parametrize("a_module,b_module", [
    (AGENT_MODULE, SANDBOX_MODULE),
    (SANDBOX_MODULE, AGENT_MODULE),
    (AGENT_MODULE, "src.domains.runtime.engine.agent_pool"),
])
def test_stop_own_worker_isolates_heterogeneous_instances(tmp_path, a_module, b_module):
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    proc_a = _spawn_fake_worker(os.path.join(dir_a, ".venv"), a_module)
    proc_b = _spawn_fake_worker(os.path.join(dir_b, ".venv"), b_module)
    try:
        h = harness.build_harness(
            "stop_own_worker\necho done\n",
            install_dir=dir_a, module=a_module,
            registry_dir=registry, registry_lock=lock)
        r = harness.run(h)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"
        assert _died_within(proc_a), "本实例进程应被停掉"
        assert proc_b.poll() is None, f"同机异构实例（module={b_module}）不得被误杀"
    finally:
        _kill_quietly(proc_a)
        _kill_quietly(proc_b)


# --------------------------------------------------------------------------
# 路径 2：解释器 re-exec —— 活进程的 argv[0] 不再是 venv 路径（Issue #6503）
# --------------------------------------------------------------------------

def test_own_agent_pids_matches_interpreter_reexec_argv0(tmp_path):
    """re-exec 后 argv[0] 是共享 app bundle 时，判活仍须认出本实例 agent、且不认他实例。"""
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    bundle = os.path.join(str(tmp_path), "Python.framework", "Versions", "3.11",
                          "Resources", "Python.app", "Contents", "MacOS", "Python")
    os.makedirs(os.path.dirname(bundle), exist_ok=True)
    open(bundle, "w").close()          # 自报候选要有实体，解释器才不会丢它
    _fake_venv_python(os.path.join(dir_a, ".venv", "bin", "python"), bundle)
    reexeced = _spawn_with_argv0(f"{bundle} -m {AGENT_MODULE}", cwd=dir_a)
    # 同机另一实例用同一个 framework Python：re-exec 后命令行逐字相同，只有工作目录不同
    foreign = _spawn_with_argv0(f"{bundle} -m {AGENT_MODULE}", cwd=dir_b)
    try:
        h = harness.build_harness(
            'echo "OWN=$(own_agent_pids | tr "\\n" ",")" >> "$CALLS"\n',
            install_dir=dir_a, module=AGENT_MODULE,
            registry_dir=registry, registry_lock=lock)
        r = harness.run(h)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"
        own = [ln for ln in _calls(dir_a).splitlines() if ln.startswith("OWN=")][0]
        assert f"{reexeced.pid}," in own, f"re-exec 后的本实例 agent 必须被认作存活: {own}"
        assert f"{foreign.pid}," not in own, f"共用同一 framework 解释器的他实例不得被命中: {own}"
    finally:
        _kill_quietly(reexeced)
        _kill_quietly(foreign)


def _self_report(src, root, executable, base_executable):
    """用受控的 sys.executable / _base_executable 执行脚本里的内联自报逻辑。"""
    driver = ("import sys\n"
              f"sys.executable = {executable!r}\n"
              f"sys._base_executable = {base_executable!r}\n" + src)
    out = subprocess.run([sys.executable, "-c", driver, root],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return [tuple(ln.split("\t", 1)) for ln in out.stdout.splitlines() if ln]


def test_interpreter_self_report_confines_and_classifies_candidates(tmp_path):
    """内联自报逻辑：实例目录内的路径保留，目录外的普通解释器路径丢弃，app bundle 归共享段。"""
    src = harness.extract_inline_python("_interpreter_argv0_paths")
    inst = tmp_path / "grape-inst"
    venv_py = inst / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("")
    version = tmp_path / "Python.framework" / "Versions" / "3.11"
    bundle = version / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    bundle.parent.mkdir(parents=True)
    bundle.write_text("")
    (version / "bin").mkdir()
    base_py = version / "bin" / "python3.11"
    base_py.write_text("")

    inside = _self_report(src, str(inst), str(venv_py), "")
    assert ("inside", str(venv_py)) in inside, f"实例目录内的解释器路径必须保留: {inside}"
    assert all(kind == "inside" for kind, _ in inside), f"目录内的候选不得进共享段: {inside}"

    outside = _self_report(src, str(tmp_path / "grape-inst-other"), str(venv_py), "")
    assert outside == [], f"目录外的普通解释器路径不得成为候选（它不会成为 argv[0]）: {outside}"

    shared = _self_report(src, str(inst), str(base_py), str(base_py))
    assert ("shared", str(bundle)) in shared, f"framework app bundle 应归入共享段: {shared}"
    assert not [c for k, c in shared if k == "inside"], f"目录外的 bundle 不得进实例段: {shared}"

    # 负例（F1）：自报路径本身即 app bundle（不是 framework bin 推导目标）时，
    # 它是我方 re-exec 后的 argv[0]，必须仍进共享段；旧推导会多退一层 Contents 而出空集。
    self_bundle = _self_report(src, str(inst), str(bundle), "")
    assert ("shared", str(bundle)) in self_bundle, \
        f"自报路径本身即 app bundle 时必须归入共享段: {self_bundle}"
    assert not [c for k, c in self_bundle if k == "inside"], \
        f"目录外的自报 bundle 不得进实例段: {self_bundle}"
    base_bundle = _self_report(src, str(inst), str(venv_py), str(bundle))
    assert ("shared", str(bundle)) in base_bundle, \
        f"仅 _base_executable 自报 app bundle 时也必须归入共享段: {base_bundle}"

    link = tmp_path / "grape-inst-link"
    link.symlink_to(inst)
    via_link = _self_report(src, str(link), str(venv_py), "")
    assert ("inside", str(venv_py)) in via_link, \
        f"INSTALL_DIR 为软链时实例内候选不得被丢弃: {via_link}"


def test_self_report_failure_keeps_venv_pattern_and_warns(tmp_path):
    """解释器自报失败必须留痕（含退出码）再降级为 venv 单候选，不再静默空匹配。"""
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    venv_py = os.path.join(dir_a, ".venv", "bin", "python")
    os.makedirs(os.path.dirname(venv_py), exist_ok=True)
    with open(venv_py, "w") as f:
        f.write("#!/usr/bin/env bash\ncat >/dev/null\n"
                "echo 'broken interpreter: no module named encodings' >&2\nexit 3\n")
    os.chmod(venv_py, 0o755)
    h = harness.build_harness(
        'echo "PATS=$(own_agent_patterns | tr "\\n" ";")" >> "$CALLS"\n'
        'echo "OWN=$(own_agent_pids | tr "\\n" ",")" >> "$CALLS"\n'
        'echo done\n',
        install_dir=dir_a, module=AGENT_MODULE,
        registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    log = _calls(dir_a)
    pats = [ln for ln in log.splitlines() if ln.startswith("PATS=")][0][len("PATS="):]
    inside, shared = pats.split(";")[0], pats.split(";")[1]
    assert ".venv/bin/python" in inside, f"降级后仍须以 venv 路径为准: {inside}"
    assert "|" not in inside, f"自报失败时不应拼出额外候选: {inside}"
    assert shared == "", f"自报失败时共享段必须为空: {pats}"
    assert "OWN=" in log, f"自报失败不得中断判活调用: {log}"
    # harness 的 log() 自带 `>> "$CALLS"`，告警落在 calls 日志；脚本实跑时同一行经 >&2 到 stderr
    msgs = ([ln for ln in log.splitlines() if "interpreter self-report failed" in ln]
            + [ln for ln in r.stderr.splitlines() if "interpreter self-report failed" in ln])
    assert msgs, f"自报失败必须留痕，不得静默降级: {log!r} / {r.stderr!r}"
    assert "exit 3" in msgs[0], f"告警须带退出码: {msgs[0]}"
    assert "broken interpreter" in msgs[0], f"告警须带解释器 stderr 首行: {msgs[0]}"


def _preheat_block():
    text = harness.script_text()
    start = text.index("VENV_REUSED=0")
    marker = "\n_own_agent_patterns_init\n"
    end = text.index(marker, start) + len(marker)
    return text[start:end]


def test_own_agent_patterns_self_report_runs_once_per_process(tmp_path):
    """候选表在父 shell 预热：生产脚本 venv 就绪段执行后，多次 $(own_agent_pids) 只自报一次。"""
    dir_a, _, registry, lock = _sandbox(tmp_path)
    venv_bin = os.path.join(dir_a, ".venv", "bin")
    venv_py = os.path.join(venv_bin, "python")
    os.makedirs(venv_bin, exist_ok=True)
    counter = os.path.join(dir_a, "self_report_count")
    with open(venv_py, "w") as f:
        f.write("#!/usr/bin/env bash\ncat >/dev/null\n"
                f"echo x >> {shlex.quote(counter)}\n"
                f"printf 'inside\\t%s\\n' {shlex.quote(venv_py)}\n")
    os.chmod(venv_py, 0o755)
    pip_cmd = os.path.join(venv_bin, "pip")
    with open(pip_cmd, "w") as f:
        f.write("#!/usr/bin/env bash\nexit 0\n")
    os.chmod(pip_cmd, 0o755)
    h = harness.build_harness(
        "_venv_python_ok() { return 0; }\n"
        "_venv_pip_ok() { return 0; }\n"
        "_cleanup_stale_venv_trees() { :; }\n"
        "_remove_legacy_grape() { :; }\n"
        f"PY={shlex.quote(sys.executable)}\n"
        "_PY_MM=3.12\n"
        f"VERSION_FILE={shlex.quote(os.path.join(dir_a, '.venv', 'worker.version'))}\n"
        f"{_preheat_block()}\n"
        'echo "OWN1=$(own_agent_pids | tr "\\n" ",")" >> "$CALLS"\n'
        'echo "OWN2=$(own_agent_pids | tr "\\n" ",")" >> "$CALLS"\n'
        'echo "PATS=$(own_agent_patterns | tr "\\n" ";")" >> "$CALLS"\n'
        'echo "REPORTS=$(wc -l < ' + shlex.quote(counter) + ' | tr -d \" \")" >> "$CALLS"\n'
        'echo done\n',
        install_dir=dir_a, module=AGENT_MODULE,
        registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    log = _calls(dir_a)
    assert "REPORTS=1" in log, \
        f"父 shell 预热后命令替换多次判活只应自报一次: {log}"
    assert "OWN1=" in log and "OWN2=" in log, f"命令替换判活路径须被执行: {log}"


def test_pat_add_dedups_by_exact_candidate_not_substring(tmp_path):
    """候选去重按整项等值：子串候选不得被当作已存在而吞掉，重复项不重复追加。"""
    dir_a, _, registry, lock = _sandbox(tmp_path)
    h = harness.build_harness(
        'a="$(regex_escape_path /x/bin/python)"\n'
        'b="$(_pat_add "$a" /x/bin/python3)"\n'
        'echo "ADD1=$b" >> "$CALLS"\n'
        'echo "DUP_BASE=$(_pat_add "$b" /x/bin/python)" >> "$CALLS"\n'
        'echo "DUP_NEW=$(_pat_add "$b" /x/bin/python3)" >> "$CALLS"\n'
        'echo done\n',
        install_dir=dir_a, module=AGENT_MODULE,
        registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    lines = _calls(dir_a).splitlines()
    add1 = [ln for ln in lines if ln.startswith("ADD1=")][0][len("ADD1="):]
    dup_base = [ln for ln in lines if ln.startswith("DUP_BASE=")][0][len("DUP_BASE="):]
    dup_new = [ln for ln in lines if ln.startswith("DUP_NEW=")][0][len("DUP_NEW="):]
    assert add1 == "(/x/bin/python|/x/bin/python3)", \
        f"子串候选不得被误判为已存在: {add1}"
    assert dup_base == add1, f"已存在候选不应重复追加: {dup_base}"
    assert dup_new == add1, f"已存在候选不应重复追加: {dup_new}"


def test_own_agent_patterns_initialized_after_venv_creation(tmp_path):
    """venv 在解释器块执行时不存在，创建后首次判活仍须自报并带出共享 app bundle（F3）。"""
    dir_a, _, registry, lock = _sandbox(tmp_path)
    bundle = os.path.join(str(tmp_path), "Python.framework", "Versions", "3.11",
                          "Resources", "Python.app", "Contents", "MacOS", "Python")
    os.makedirs(os.path.dirname(bundle), exist_ok=True)
    open(bundle, "w").close()
    venv_py = os.path.join(dir_a, ".venv", "bin", "python")
    h = harness.build_harness(
        f"mkdir -p {shlex.quote(os.path.dirname(venv_py))}\n"
        f"printf '%s\\n' '#!/usr/bin/env bash' 'cat >/dev/null' "
        f"'printf \"shared\\t%s\\n\" {shlex.quote(bundle)}' > {shlex.quote(venv_py)}\n"
        f"chmod +x {shlex.quote(venv_py)}\n"
        'echo "PATS=$(own_agent_patterns | tr "\\n" ";")" >> "$CALLS"\n'
        'echo done\n',
        install_dir=dir_a, module=AGENT_MODULE,
        registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    pats = [ln for ln in _calls(dir_a).splitlines() if ln.startswith("PATS=")][0][len("PATS="):]
    inside, shared = pats.split(";")[0], pats.split(";")[1]
    assert ".venv/bin/python" in inside, f"实例段须含 venv 路径: {inside}"
    assert "Python\\.framework" in shared and "Python\\.app" in shared, \
        f"venv 创建后首次判活必须带出共享 app bundle: {pats}"


def test_own_agent_pids_traces_unknown_cwd_instead_of_silent_foreign(tmp_path):
    """共享解释器命中但工作目录取不到：按未知跳过并留痕，不静默当非本实例（F2）。"""
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    bundle = os.path.join(str(tmp_path), "Python.framework", "Versions", "3.11",
                          "Resources", "Python.app", "Contents", "MacOS", "Python")
    os.makedirs(os.path.dirname(bundle), exist_ok=True)
    open(bundle, "w").close()
    _fake_venv_python(os.path.join(dir_a, ".venv", "bin", "python"), bundle)
    proc = _spawn_with_argv0(f"{bundle} -m {AGENT_MODULE}", cwd=dir_a)
    try:
        h = harness.build_harness(
            'if proc_cwd 999999 >/dev/null 2>&1; then echo "PROC_CWD_RC=0" >> "$CALLS"; '
            'else echo "PROC_CWD_RC=1" >> "$CALLS"; fi\n'
            'proc_cwd() { return 1; }\n'
            'echo "OWN=$(own_agent_pids | tr "\\n" ",")" >> "$CALLS"\n'
            'echo done\n',
            install_dir=dir_a, module=AGENT_MODULE,
            registry_dir=registry, registry_lock=lock)
        r = harness.run(h)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"
        log = _calls(dir_a)
        assert "PROC_CWD_RC=1" in log, f"proc_cwd 取不到工作目录必须返回非 0（三态）: {log}"
        own = [ln for ln in log.splitlines() if ln.startswith("OWN=")][0]
        assert f"{proc.pid}," not in own, f"工作目录未知时不得当作本实例命中: {own}"
        assert "cannot read working directory" in log, f"工作目录未知必须留痕: {log}"
        assert str(proc.pid) in log, f"留痕须带未知 PID: {log}"
        assert not [f for f in os.listdir(os.path.join(dir_a, "data"))
                    if f.startswith(".own-cwd-unknown")], \
            "未知工作目录标记不得残留在实例 data/ 目录"
    finally:
        _kill_quietly(proc)


def test_sandbox_and_worker_instances_use_distinct_units(tmp_path):
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    body = 'echo "SERVICE=$SERVICE_NAME KEY=$WORKER_INSTANCE_KEY" >> "$CALLS"\necho done\n'
    h_worker = harness.build_harness(body, install_dir=dir_a, module=AGENT_MODULE,
                                     registry_dir=registry, registry_lock=lock)
    h_sandbox = harness.build_harness(body, install_dir=dir_b, module=SANDBOX_MODULE,
                                      cred_type="sandbox", cred_key="deadbeef",
                                      registry_dir=registry, registry_lock=lock)
    assert harness.run(h_worker).returncode == 0
    assert harness.run(h_sandbox).returncode == 0

    worker_line = [ln for ln in _calls(dir_a).splitlines() if ln.startswith("SERVICE=")][0]
    sandbox_line = [ln for ln in _calls(dir_b).splitlines() if ln.startswith("SERVICE=")][0]
    assert "SERVICE=runtime-agent-" in worker_line, worker_line
    assert "SERVICE=sandbox-worker-deadbeef" in sandbox_line, sandbox_line
    assert worker_line != sandbox_line


def test_no_bare_module_match_and_all_patterns_are_scoped():
    text = harness.script_text()
    assert "-m src\\\\.domains\\\\.runtime\\\\.engine\\\\.agent\"" not in text, \
        "install-worker.sh 不得再出现写死模块名的匹配模式"
    scoped = ("_venv_pat", "_start_pat", "WORKER_MODULE_PAT", "_pat", "_mod", "_kpat")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(("pkill ", "pkill -9 ", "pgrep ")) and \
           "_kill_pids_matching \"" not in stripped:
            continue
        assert any(m in stripped for m in scoped), \
            f"杀进程/判活模式必须限域到本实例: {stripped}"
    assert "[ \"$_kp\" = \"$$\" ]" in text, \
        "限域兜底必须跳过自身 PID，避免发起安装的 shell 被自身模式命中"
    assert 'regex_escape_path() {' in text, "应统一走 regex_escape_path 转义模式"


def test_regex_escape_path_covers_all_metacharacters(tmp_path):
    tricky = f"{tmp_path}/grape (a)/{{b}}+c?[d].*^$|"
    install_dir = os.path.join(str(tmp_path), "grape-esc")
    os.makedirs(os.path.join(install_dir, "data"), exist_ok=True)
    body = (
        f'target={shlex.quote(tricky)}\n'
        'pat="$(regex_escape_path "$target")"\n'
        'printf "%s\\n" "$target" | grep -qE "^${pat}$" && echo SELF_MATCH >> "$CALLS"\n'
        'printf "%s\\n" "${target}X" | grep -qE "^${pat}$" && echo OVERMATCH >> "$CALLS"\n'
        'echo done\n'
    )
    r = harness.run(harness.build_harness(body, install_dir=install_dir))
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    log = _calls(install_dir)
    assert "SELF_MATCH" in log, f"转义后应能匹配自身: {log}"
    assert "OVERMATCH" not in log, f"转义后不得越界匹配: {log}"



def test_same_dir_reinstall_reuses_identity_and_overwrites_registry(tmp_path):
    dir_a, _, registry, lock = _sandbox(tmp_path)
    h = harness.build_harness(
        'echo "UNIT=$SERVICE_NAME KEY=$WORKER_INSTANCE_KEY" >> "$CALLS"\n'
        'registry_guard && echo "GUARD_OK" >> "$CALLS"\n'
        'registry_register 4242\n'
        'echo "REG=$(tr "\\n" ";" < "$REGISTRY_DIR/worker-$WORKER_INSTANCE_KEY.registry")" >> "$CALLS"\n'
        'echo done\n',
        install_dir=dir_a, module=AGENT_MODULE,
        registry_dir=registry, registry_lock=lock)
    r1 = harness.run(h)
    assert r1.returncode == 0, f"首次安装 harness 失败: {r1.stderr}"
    first = _calls(dir_a)
    unit_line = [ln for ln in first.splitlines() if ln.startswith("UNIT=")][0]
    key = unit_line.split("KEY=")[1]
    assert "GUARD_OK" in first

    r2 = harness.run(h)
    assert r2.returncode == 0, f"同目录重装 harness 失败: {r2.stderr}"
    second = _calls(dir_a)
    assert "GUARD_OK" in second, f"同目录重装不应被判冲突: {second}"
    assert f"UNIT=runtime-agent-{key} KEY={key}" in second, \
        f"同目录重装必须复用同一实例身份: {second}"
    assert "pid=4242" in second, f"本实例登记应被重写覆盖: {second}"
    entries = sorted(f for f in os.listdir(registry) if f.endswith(".registry"))
    assert entries == [f"worker-{key}.registry"], f"只应有一条本实例登记: {entries}"


def test_live_instance_conflict_fails_fast_without_touching_other_worker(tmp_path):
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    proc_b = _spawn_fake_worker(os.path.join(dir_b, ".venv"), SANDBOX_MODULE)
    try:
        h_b = harness.build_harness(
            f"registry_register {proc_b.pid}\necho done\n",
            install_dir=dir_b, module=AGENT_MODULE,
            registry_dir=registry, registry_lock=lock)
        r_b = harness.run(h_b)
        assert r_b.returncode == 0, f"B 登记失败: {r_b.stderr}"
        b_entry = [f for f in os.listdir(registry) if f.endswith(".registry")]
        assert len(b_entry) == 1
        b_unit = [ln.split("=", 1)[1] for ln in
                  open(os.path.join(registry, b_entry[0])).read().splitlines()
                  if ln.startswith("unit=")][0]

        h_a = harness.build_harness(
            'registry_guard\necho "SHOULD_NOT_REACH" >> "$CALLS"\n',
            install_dir=dir_a, module=AGENT_MODULE, service_name_arg=b_unit,
            registry_dir=registry, registry_lock=lock)
        r_a = harness.run(h_a)
        assert r_a.returncode != 0, "目标 unit 已被其他存活实例占用时必须中止"
        assert "Instance conflict" in r_a.stderr, f"应给出明确冲突原因: {r_a.stderr}"
        assert "SHOULD_NOT_REACH" not in _calls(dir_a)
        assert proc_b.poll() is None, "冲突中止不得影响另一个实例"
    finally:
        _kill_quietly(proc_b)


def test_systemd_unit_owned_by_other_dir_fails_fast():
    text = harness.script_text()
    assert 'grep -qxF "WorkingDirectory=$INSTALL_DIR"' in text, \
        "写 unit 前必须校验既有 unit 的归属"
    assert "is owned by another worker instance" in text, \
        "归属冲突应 fail-fast 并给出明确提示"



def test_stop_pidfile_spares_foreign_pid_and_clears_file(tmp_path):
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    proc_b = _spawn_fake_worker(os.path.join(dir_b, ".venv"), SANDBOX_MODULE)
    try:
        agent_pf = os.path.join(dir_a, "data", "worker.agent.pid")
        daemon_pf = os.path.join(dir_a, "data", "worker.pid")
        with open(agent_pf, "w") as f:
            f.write(f"{proc_b.pid}\n")
        with open(daemon_pf, "w") as f:
            f.write(f"{proc_b.pid}\n")
        body = (
            '_stop_pidfile "$AGENT_PIDFILE"\n'
            '_stop_pidfile "$DAEMON_PIDFILE"\n'
            f'if _pid_is_own "{proc_b.pid}"; then echo "OWN" >> "$CALLS"; '
            'else echo "FOREIGN" >> "$CALLS"; fi\n'
            'echo done\n'
        )
        h = harness.build_harness(body, install_dir=dir_a, module=AGENT_MODULE,
                                  registry_dir=registry, registry_lock=lock)
        r = harness.run(h)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"
        assert proc_b.poll() is None, "PIDFile 记录他实例 PID 时不得误杀他实例进程"
        assert not os.path.exists(agent_pf), "指向他实例 PID 的 pidfile 应被清理"
        assert not os.path.exists(daemon_pf), "指向他实例 PID 的 pidfile 应被清理"
        assert "FOREIGN" in _calls(dir_a), \
            "_pid_is_own 应判定他实例 PID（cmdline 不含本实例 venv/启动脚本）为非本实例"
    finally:
        _kill_quietly(proc_b)


def test_stop_pidfile_kills_own_residual_pid(tmp_path):
    dir_a, _, registry, lock = _sandbox(tmp_path)
    venv_a = os.path.join(dir_a, ".venv")
    proc_a = _spawn_fake_worker(venv_a, AGENT_MODULE)
    try:
        agent_pf = os.path.join(dir_a, "data", "worker.agent.pid")
        with open(agent_pf, "w") as f:
            f.write(f"{proc_a.pid}\n")
        body = (
            f'if _pid_is_own "{proc_a.pid}"; then echo "OWN" >> "$CALLS"; else echo "FOREIGN" >> "$CALLS"; fi\n'
            '_stop_pidfile "$AGENT_PIDFILE"\n'
            'echo done\n'
        )
        h = harness.build_harness(body, install_dir=dir_a, module=AGENT_MODULE,
                                  registry_dir=registry, registry_lock=lock)
        r = harness.run(h)
        assert r.returncode == 0, f"harness 失败: {r.stderr}"
        assert "OWN" in _calls(dir_a), "cmdline 指向本实例 venv 的 PID 应判定为本实例"
        assert _died_within(proc_a), "PIDFile 指向的本实例残留进程应被限域停止"
        assert not os.path.exists(agent_pf), "停止后 pidfile 应被清理"
    finally:
        _kill_quietly(proc_a)


def test_stop_pidfile_missing_or_garbage_is_noop(tmp_path):
    dir_a, _, registry, lock = _sandbox(tmp_path)
    garbage_pf = os.path.join(dir_a, "data", "worker.pid")
    with open(garbage_pf, "w") as f:
        f.write("not-a-pid\n")
    body = (
        '_stop_pidfile "$INSTALL_DIR/data/worker.agent.pid"\n'
        '_stop_pidfile "$DAEMON_PIDFILE"\n'
        'echo "done" >> "$CALLS"\n'
    )
    h = harness.build_harness(body, install_dir=dir_a, module=AGENT_MODULE,
                              registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    assert "done" in _calls(dir_a)
    assert not os.path.exists(garbage_pf), "垃圾 pidfile 应被清理"



@pytest.mark.parametrize("bad_name", [
    "../escape", "a b", "a;b", "a|b", "a(b)", "a/b", "a`id`b", "a$b",
])
def test_service_name_validation_rejects_unsafe_names(tmp_path, bad_name):
    dir_a, _, registry, lock = _sandbox(tmp_path)
    h = harness.build_harness(
        'echo "UNIT=$SERVICE_NAME" >> "$CALLS"\n',
        install_dir=dir_a, module=AGENT_MODULE, service_name_arg=bad_name,
        registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode != 0, f"非法 --service-name({bad_name!r}) 必须 fail-fast"
    assert "invalid --service-name" in r.stderr, f"应给出明确的非法提示: {r.stderr}"
    calls_path = os.path.join(dir_a, "_calls.log")
    assert not os.path.exists(calls_path) or "UNIT=" not in open(calls_path).read(), \
        "校验失败后不得继续执行"


def test_service_name_validation_accepts_allowed_charset(tmp_path):
    dir_a, _, registry, lock = _sandbox(tmp_path)
    h = harness.build_harness(
        'echo "UNIT=$SERVICE_NAME" >> "$CALLS"\necho done\n',
        install_dir=dir_a, module=AGENT_MODULE, service_name_arg="runtime-agent.custom_1-x",
        registry_dir=registry, registry_lock=lock)
    r = harness.run(h)
    assert r.returncode == 0, f"合法 --service-name 不应失败: {r.stderr}"
    assert "UNIT=runtime-agent.custom_1-x" in _calls(dir_a)



def test_upgrade_failure_rollback_is_scoped_to_own_instance(tmp_path):
    dir_a, dir_b, registry, lock = _sandbox(tmp_path)
    os.makedirs(os.path.join(dir_a, ".upgrade-backup", "src"), exist_ok=True)
    os.makedirs(os.path.join(dir_a, "src"), exist_ok=True)
    with open(os.path.join(dir_a, ".upgrade-backup", "VERSION"), "w") as f:
        f.write("v-old\n")
    venv_a = os.path.join(dir_a, ".venv")
    argv0 = f"{venv_a}/bin/python -m {AGENT_MODULE}"
    start_script = os.path.join(dir_a, "start-worker.sh")
    with open(start_script, "w") as f:
        f.write(f"#!/usr/bin/env bash\nexec -a {shlex.quote(argv0)} sleep 120\n")
    os.chmod(start_script, 0o755)

    residual = _spawn_fake_worker(venv_a, AGENT_MODULE)
    proc_b = _spawn_fake_worker(os.path.join(dir_b, ".venv"), SANDBOX_MODULE)
    try:
        with open(os.path.join(registry, "stale.registry"), "w") as f:
            f.write(f"unit=runtime-agent-stale\ninstall_dir={dir_b}\n"
                    f"module={SANDBOX_MODULE}\ncred_type=worker\npid=999999\nupdated_at=0\n")

        h = harness.build_harness(
            "restore_upgrade_backup nohup\n"
            'echo "RB=$?" >> "$CALLS"\n'
            'echo "OWN=$(own_agent_pids | tr "\\n" ",")" >> "$CALLS"\n'
            'echo "REG=$(tr "\\n" ";" < "$REGISTRY_DIR/worker-$WORKER_INSTANCE_KEY.registry" 2>/dev/null || true)" >> "$CALLS"\n'
            'echo done\n',
            install_dir=dir_a, module=AGENT_MODULE, start_script=start_script,
            registry_dir=registry, registry_lock=lock, stub_sleep=False,
            extra_functions=["restore_upgrade_backup"])
        r = harness.run(h, timeout=120)
        assert r.returncode == 0, f"回滚 harness 失败: {r.stderr}"

        log = _calls(dir_a)
        assert "RB=0" in log, f"回滚应判定旧版已恢复: {log}"
        assert residual.poll() is not None, "回滚必须先停掉本实例残留的新进程"
        assert proc_b.poll() is None, "回滚不得动同机异构实例"
        assert f"install_dir={dir_a}" in log, f"回滚成功后应重写本实例登记: {log}"
        assert not os.path.exists(os.path.join(registry, "stale.registry")), \
            "陈旧登记应在启动时自愈清理"
    finally:
        _kill_by_pattern(venv_a, AGENT_MODULE)
        _kill_quietly(residual)
        _kill_quietly(proc_b)


def test_pat_add_keeps_path_with_pipe_intact(tmp_path):
    dir_a, _, registry, lock = _sandbox(tmp_path)
    pipe = "/x/a|b/bin/python"
    other = "/x/c/bin/python"
    body = (
        f"pipe={shlex.quote(pipe)}\n"
        f"other={shlex.quote(other)}\n"
        'a="$(regex_escape_path "$pipe")"\n'
        'b="$(_pat_add "$a" "$other")"\n'
        'echo "ADD=$b" >> "$CALLS"\n'
        'echo "DUP1=$(_pat_add "$b" "$pipe")" >> "$CALLS"\n'
        'echo "DUP2=$(_pat_add "$b" "$other")" >> "$CALLS"\n'
        'echo done\n'
    )
    r = harness.run(harness.build_harness(
        body, install_dir=dir_a, module=AGENT_MODULE,
        registry_dir=registry, registry_lock=lock))
    assert r.returncode == 0, f"harness 失败: {r.stderr}"
    lines = _calls(dir_a).splitlines()
    add = [ln for ln in lines if ln.startswith("ADD=")][0][len("ADD="):]
    dup1 = [ln for ln in lines if ln.startswith("DUP1=")][0][len("DUP1="):]
    dup2 = [ln for ln in lines if ln.startswith("DUP2=")][0][len("DUP2="):]
    assert "a\\|b" in add, f"含 | 的路径必须整体保留为转义候选: {add}"
    assert dup1 == add and dup2 == add, f"含 | 路径的候选去重不得切碎: {dup1} / {dup2}"


def _run_extracted(names, body):
    text = harness.script_text()
    funcs = "\n".join(harness.extract_function(n, text) for n in names)
    return subprocess.run([shutil.which("bash") or "/bin/bash", "-c",
                           "set -u\n" + funcs + "\n" + body],
                          capture_output=True, text=True, timeout=30)


def test_proc_sid_prefers_bsd_and_falls_back_to_gnu():
    r = _run_extracted(["proc_sid"], r'''
ps() {
  case "$*" in
    "-o sess= -p 42") printf " 6501 \n" ;;
    "-o sess= -p 43") printf "ps: keyword not found\n"; return 1 ;;
    "-o sid= -p 43") printf "6502\n" ;;
    "-o sess= -p 44") printf "bogus-bsd\n" ;;
    "-o sid= -p 44") printf "bogus-gnu\n" ;;
    *) return 1 ;;
  esac
}
printf "BSD=%s\n" "$(proc_sid 42)"
printf "GNU=%s\n" "$(proc_sid 43)"
printf "BAD=%s\n" "$(proc_sid 44)"
''')
    assert r.returncode == 0, r.stderr
    assert "BSD=6501" in r.stdout, r.stdout
    assert "GNU=6502" in r.stdout, r.stdout
    assert "BAD=\n" in r.stdout, f"非数字报错文本必须丢弃: {r.stdout}"


def test_proc_cwd_uses_lsof_when_proc_is_unavailable():
    r = _run_extracted(["proc_cwd"], r'''
lsof() { printf "p123\nn/tmp/sample-cwd\n"; }
printf "LSOF=%s\n" "$(proc_cwd 2147483647)"
lsof() { return 1; }
if proc_cwd 2147483647 >/dev/null 2>&1; then echo EMPTY_RC0; else echo EMPTY_RC1; fi
''')
    assert r.returncode == 0, r.stderr
    assert "LSOF=/tmp/sample-cwd" in r.stdout, r.stdout
    assert "EMPTY_RC1" in r.stdout, f"lsof 无输出必须返回非 0: {r.stdout}"


def test_package_checksum_supports_shasum_and_reports_missing_tool(tmp_path):
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / "SHA256SUMS").write_text(
        "a" * 64 + "  grape-worker/src/a.py\n", encoding="utf-8")
    sed = shutil.which("sed")
    bash = shutil.which("bash") or "/bin/bash"

    def stub(path, body):
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run(bin_dir, log_file):
        script = (
            "set -e\n"
            f"INSTALL_DIR={shlex.quote(str(inst))}\n"
            + harness.extract_function("_package_checksum")
            + "\nrc=0\n_package_checksum || rc=$?\necho RC=$rc\n"
        )
        env = dict(os.environ)
        env["PATH"] = str(bin_dir)
        env["STUB_LOG"] = str(log_file)
        return subprocess.run([bash, "-c", script], capture_output=True,
                              text=True, timeout=30, env=env)

    gnu_bin = tmp_path / "gnu_bin"
    gnu_bin.mkdir()
    os.symlink(sed, gnu_bin / "sed")
    stub(gnu_bin / "sha256sum",
         'printf "ARGS %s\\n" "$*" >> "$STUB_LOG"\n/bin/cat >> "$STUB_LOG"\n')
    gnu_log = tmp_path / "gnu.log"
    r = run(gnu_bin, gnu_log)
    assert r.returncode == 0 and "RC=0" in r.stdout, r.stdout + r.stderr
    gnu_out = gnu_log.read_text(encoding="utf-8")
    assert "ARGS -c" in gnu_out, gnu_out
    assert "  src/a.py" in gnu_out and "grape-worker/" not in gnu_out, gnu_out

    bsd_bin = tmp_path / "bsd_bin"
    bsd_bin.mkdir()
    os.symlink(sed, bsd_bin / "sed")
    stub(bsd_bin / "shasum",
         'printf "ARGS %s\\n" "$*" >> "$STUB_LOG"\n/bin/cat >> "$STUB_LOG"\n')
    bsd_log = tmp_path / "bsd.log"
    r = run(bsd_bin, bsd_log)
    assert r.returncode == 0 and "RC=0" in r.stdout, r.stdout + r.stderr
    bsd_out = bsd_log.read_text(encoding="utf-8")
    assert "ARGS -a 256 -c" in bsd_out, bsd_out
    assert "  src/a.py" in bsd_out and "grape-worker/" not in bsd_out, bsd_out

    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    r = run(empty_bin, tmp_path / "none.log")
    assert "RC=2" in r.stdout, f"缺少校验工具必须返回 2: {r.stdout + r.stderr}"


def test_bwrap_non_linux_reports_platform_hint_without_linux_packages(tmp_path):
    text = harness.script_text()
    start = text.index("# ===== 5.5 安装 bwrap")
    end = text.index("# ===== 5.6 安装 sshpass", start)
    block = text[start:end]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uname = bin_dir / "uname"
    uname.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
    uname.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        'log() { printf "[install-worker] %s\\n" "$*"; }\n'
        'ROOT_MODE="0"\n'
        'CRED_TYPE="worker"\n' + block
    )
    env = dict(os.environ)
    env["PATH"] = str(bin_dir)
    r = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script],
                       capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout + r.stderr
    assert "bwrap is Linux-only" in out, out
    assert "apt-get" not in out and "Hint: no usable bwrap detected" not in out, out


def test_rollback_without_setsid_falls_back_to_nohup_bash(tmp_path):
    inst = tmp_path / "inst"
    (inst / "data").mkdir(parents=True)
    (inst / "src").mkdir()
    backup = inst / ".upgrade-backup"
    (backup / "src").mkdir(parents=True)
    (backup / "VERSION").write_text("v-old\n", encoding="utf-8")
    start = inst / "start-worker.sh"
    start.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    start.chmod(0o755)
    calls = tmp_path / "calls.log"
    script = f'''set -u
INSTALL_DIR={shlex.quote(str(inst))}
_upgrade_backup_dir={shlex.quote(str(backup))}
START_SCRIPT={shlex.quote(str(start))}
SERVICE_NAME=runtime-agent
log() {{ echo "$*" >> {shlex.quote(str(calls))}; }}
{harness.extract_function("rollback_reason_label")}
{harness.extract_function("restore_upgrade_backup")}
stop_own_worker() {{ :; }}
own_agent_pids() {{ echo 7777; }}
registry_register() {{ :; }}
nohup() {{ echo "NOHUP $*" >> {shlex.quote(str(calls))}; }}
setsid() {{ echo "SETSID $*" >> {shlex.quote(str(calls))}; }}
disown() {{ :; }}
sleep() {{ :; }}
command() {{ if [ "$1" = "-v" ] && [ "$2" = "setsid" ]; then return 1; fi; builtin command "$@"; }}
rb=0
restore_upgrade_backup nohup || rb=$?
wait
echo "RB=$rb" >> {shlex.quote(str(calls))}
'''
    r = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    log = calls.read_text(encoding="utf-8")
    assert f"NOHUP bash {start}" in log, f"无 setsid 回滚必须走 nohup bash: {log}"
    assert "SETSID" not in log, f"无 setsid 时不得调用 setsid: {log}"
    assert "RB=0" in log, f"回滚应成功: {log}"
