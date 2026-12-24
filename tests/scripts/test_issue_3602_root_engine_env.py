import os
import re
import shlex
import subprocess

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
SCRIPT_PATH = os.path.join(ROOT, "scripts", "install-worker.sh")

KEY = "GRAPE_ALLOW_ROOT_ENGINE"

SNAPSHOT_PATTERN = re.compile(
    r'(?ms)^_PREV_ALLOW_ROOT=""\n'
    r'if \[ -f "\$ENV_FILE" \]; then\n'
    r'  _PREV_ALLOW_ROOT="\$\(grep -m1 \'\^GRAPE_ALLOW_ROOT_ENGINE=\' "\$ENV_FILE" 2>/dev/null \| cut -d= -f2- \|\| true\)"\n'
    r"fi\n"
)
WRITE_PATTERN = re.compile(
    r'(?ms)^if \[ "\$ROOT_MODE" = "1" \]; then\n'
    r'  if \[ -n "\$_PREV_ALLOW_ROOT" \]; then\n'
    r"    printf 'GRAPE_ALLOW_ROOT_ENGINE=%s\\n' \"\$_PREV_ALLOW_ROOT\" >> \"\$ENV_FILE\"\n"
    r"  else\n"
    r"    printf 'GRAPE_ALLOW_ROOT_ENGINE=1\\n' >> \"\$ENV_FILE\"\n"
    r"  fi\n"
    r"fi\n"
)

SEED = "RUNTIME_TOKEN=rta-x\nRUNTIME_SERVER_URL=http://controller\nOPENGW_API_KEY=keep-me\n"


def script_text():
    with open(SCRIPT_PATH, encoding="utf-8") as f:
        return f.read()


def snapshot_block():
    m = SNAPSHOT_PATTERN.search(script_text())
    assert m, "install-worker.sh 应包含 _PREV_ALLOW_ROOT 快照块（PR #3546 整改语义）"
    return m.group(0)


def write_block():
    m = WRITE_PATTERN.search(script_text())
    assert m, "install-worker.sh 应包含按快照回写的 root 放行块（Issue #3602）"
    return m.group(0)


def run_block(env_path, root_mode, times=1):
    cycle = snapshot_block() + "printf 'RUNTIME_TOKEN=new\\n' > \"$ENV_FILE\"\n" + write_block()
    harness = "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"ENV_FILE={shlex.quote(str(env_path))}",
        f"ROOT_MODE={shlex.quote(str(root_mode))}",
        "",
    ]) + cycle * times
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True)


def key_lines(env_path):
    with open(env_path, encoding="utf-8") as f:
        return [ln for ln in f.read().splitlines() if ln.startswith(KEY + "=")]


@pytest.fixture()
def env_file(tmp_path):
    p = tmp_path / "runtime.env"
    p.write_text(SEED, encoding="utf-8")
    return p


def test_root_missing_key_appends_once(env_file):
    r = run_block(env_file, root_mode=1)
    assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == [f"{KEY}=1"], key_lines(env_file)
    assert env_file.read_text(encoding="utf-8").startswith("RUNTIME_TOKEN=new\n"), (
        "受管块必须整段重写（截断），快照在截断前完成"
    )


def test_root_explicit_empty_value_defaults_to_one(env_file):
    env_file.write_text(SEED + f"{KEY}=\n", encoding="utf-8")
    r = run_block(env_file, root_mode=1)
    assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == [f"{KEY}=1"]


def test_root_explicit_one_is_left_untouched(env_file):
    env_file.write_text(SEED + f"{KEY}=1\n", encoding="utf-8")
    r = run_block(env_file, root_mode=1)
    assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == [f"{KEY}=1"], "显式 1 经快照回写保留"


def test_root_explicit_zero_is_preserved(env_file):
    env_file.write_text(SEED + f"{KEY}=0\n", encoding="utf-8")
    r = run_block(env_file, root_mode=1)
    assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == [f"{KEY}=0"], "显式 0 不得被覆盖为 1"


@pytest.mark.parametrize("root_mode", ["", "0"])
def test_non_root_does_not_add_key(env_file, root_mode):
    r = run_block(env_file, root_mode=root_mode)
    assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == []
    assert env_file.read_text(encoding="utf-8") == "RUNTIME_TOKEN=new\n"


def test_root_twice_keeps_single_line(env_file):
    for _ in range(2):
        r = run_block(env_file, root_mode=1)
        assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == [f"{KEY}=1"], "重复执行必须幂等，只保留一行"


def test_blocks_sit_snapshot_before_heredoc_write_after():
    text = script_text()
    snapshot_at = text.index(snapshot_block())
    heredoc_at = text.index('cat > "$ENV_FILE" <<EOF')
    write_at = text.index(write_block())
    preserved_at = text.index('printf \'%s\\n\' "$_PRESERVED_KEYS" >> "$ENV_FILE"')
    chmod_at = text.index('chmod 600 "$ENV_FILE"')
    assert snapshot_at < heredoc_at < write_at < preserved_at < chmod_at, (
        "快照块必须在 heredoc 截断重写之前、放行回写块在其后、二者先于 _PRESERVED_KEYS 回写与 chmod 600"
    )


def test_install_worker_script_syntax_ok():
    r = subprocess.run(["bash", "-n", SCRIPT_PATH], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_unit_template_has_no_unconditional_fact_env_line():
    text = script_text()
    assert "Environment=${_UNIT_FACT_ENV}" not in text, (
        "unit 模板存在无条件 Environment= 指令行（空值时重置全部 Environment 赋值）"
    )
    assert "${_UNIT_FACT_ENV}" in text, "自定义目录的事实键注入行丢失"


def test_unit_default_dir_renders_no_fact_env(tmp_path):
    rendered = subprocess.run(
        ["bash", "-c",
         'ENV_FILE=x CFG_DIR=/etc/grape INSTALL_DIR=/opt/grape _UNIT_FACT_ENV="" '
         'printf "%s\n" "${_UNIT_FACT_ENV}"'],
        capture_output=True, text=True)
    out = rendered.stdout.strip()
    assert out == "", f"默认目录渲染应得空行, 实得: {out!r}"


def test_sandbox_keep_disabled_platforms_preserves_old_value(tmp_path):
    text = script_text()
    snap = re.search(
        r'(?ms)^_PREV_DISABLED_PLATFORMS=""\n'
        r'if \[ -f "\$ENV_FILE" \]; then\n'
        r'  _PREV_DISABLED_PLATFORMS="\$\(grep -m1 \x27\^GRAPESANDBOX_DISABLED_PLATFORMS=\x27 "\$ENV_FILE" 2>/dev/null \| cut -d= -f2- \|\| true\)"\n'
        r"fi\n", text)
    assert snap, "install-worker.sh should contain the _PREV_DISABLED_PLATFORMS snapshot block"
    reappend_idx = text.index("'GRAPESANDBOX_DISABLED_PLATFORMS=%s")
    r1_start = text.rindex('if [ -n "${_PREV_DISABLED_PLATFORMS:-}" ]', 0, reappend_idx)
    r1_end = text.index("fi\n", reappend_idx) + 3
    r1_block = text[r1_start:r1_end]

    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        "CLOUD_WORKER_TOKEN=old\nGRAPESANDBOX_DISABLED_PLATFORMS=e2b,devbox\n",
        encoding="utf-8")
    script_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"ENV_FILE={shlex.quote(str(env_file))}",
        "CRED_TYPE=sandbox",
        "SANDBOX_KEEP_DISABLED_PLATFORMS=1",
        "",
        snap.group(0),
        "cat > \"$ENV_FILE\" <<'EOH'",
        "CLOUD_WORKER_PROVIDER=e2b",
        "EOH",
        r1_block,
    ]
    harness = "\n".join(script_lines)
    r = subprocess.run(["bash", "-c", harness], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in env_file.read_text().splitlines()
             if ln.startswith("GRAPESANDBOX_DISABLED_PLATFORMS=")]
    assert lines == ["GRAPESANDBOX_DISABLED_PLATFORMS=e2b,devbox"], lines

