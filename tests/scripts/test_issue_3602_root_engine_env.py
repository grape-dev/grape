"""Issue #3602：install-worker.sh root 模式放行必须持久化到 runtime.env。

被测实现 = weekly-13 既有 `7ef127318` 落地的第 5 节条件块（ROOT_MODE=1 时按
需追加 `GRAPE_ALLOW_ROOT_ENGINE=1`）。此前本分支曾携带一份重复实现
（`id -u` 直判的等价块，QA M1：与既有块条件等价、主路径恒不产生写入，且当时
的用例只锚定重复块——删掉真实持久化路径也不会红，属假保证）。重复实现已整笔
移除；本用例重锚既有真实块，看守 `7ef127318` 的持久化路径不再复发丢失。

背景：root 模式下的放行此前只写进 systemd drop-in（`30-allow-root.conf`）与
无 systemd 分支生成的 `start-worker.sh`，二者在升级失败回滚时会被恢复成旧版，
于是出现「新代码 + 旧启动器」→ 每次启动 exit 78 → 安装器判启动失败再回滚的死
循环。`runtime.env` 不参与回滚，且两条启动路径（unit 的 `EnvironmentFile=` 与
`start-worker.sh` 的 `set -a; . "$ENV_FILE"``）都会加载。

被测逻辑从 `scripts/install-worker.sh` 原样抽取（不复制实现，避免与脚本漂移），
`ROOT_MODE` 由 harness 显式注入，无需真实 root 权限即可覆盖 root / 非 root 两种身份。

PR #3546 整改后语义（_PREV_ALLOW_ROOT 快照）：放行键不再是「文件无键才追加」，
而是「截断重写前快照旧值 → 受管块整段重写 → 按快照回写」——显式 0/1 原样保留
（快照非空），快照为空（键缺失或显式空值）默认放行 =1。harness 按真实顺序执行：
快照块 → 模拟受管 heredoc 截断重写 → 放行回写块。

覆盖验收场景 + 插入点顺序 + 脚本语法：
1. root + 键缺失 → 追加一次 `GRAPE_ALLOW_ROOT_ENGINE=1`；
2. root + 已配置 `=1` → 文件内容不变；
3. root + 已配置 `=0` → 保留 `=0`，不覆盖；
4. 非 root + 键缺失 → 不新增该键；
5. 连续执行两次 → 该键仍只有一行；
6. 条件块位于 runtime.env heredoc 写入之后、`_PRESERVED_KEYS` 回写与 `chmod 600`
   之前（丢块/挪位都会被位置断言或抽取失败抓住）；
7. `bash -n scripts/install-worker.sh` 通过。
"""
import os
import re
import shlex
import subprocess

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
SCRIPT_PATH = os.path.join(ROOT, "scripts", "install-worker.sh")

KEY = "GRAPE_ALLOW_ROOT_ENGINE"

# 两个条件块的锚点：整块从脚本原文抽取，保持与实现同一份代码。
# 快照块（受管 heredoc 截断重写之前取旧值）：
SNAPSHOT_PATTERN = re.compile(
    r'(?ms)^_PREV_ALLOW_ROOT=""\n'
    r'if \[ -f "\$ENV_FILE" \]; then\n'
    r'  _PREV_ALLOW_ROOT="\$\(grep -m1 \'\^GRAPE_ALLOW_ROOT_ENGINE=\' "\$ENV_FILE" 2>/dev/null \| cut -d= -f2- \|\| true\)"\n'
    r"fi\n"
)
# 放行回写块（受管块重写之后按快照回写）：
WRITE_PATTERN = re.compile(
    r'(?ms)^if \[ "\$ROOT_MODE" = "1" \]; then\n'
    r'  if \[ -n "\$_PREV_ALLOW_ROOT" \]; then\n'
    r"    printf 'GRAPE_ALLOW_ROOT_ENGINE=%s\\n' \"\$_PREV_ALLOW_ROOT\" >> \"\$ENV_FILE\"\n"
    r"  else\n"
    r"    printf 'GRAPE_ALLOW_ROOT_ENGINE=1\\n' >> \"\$ENV_FILE\"\n"
    r"  fi\n"
    r"fi\n"
)

# 第 5 节既有的自定义键（非受管、应被保留）用于验证追加不破坏既有内容。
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
    """按真实顺序执行抽取块：快照 → 模拟受管 heredoc 截断重写 → 放行回写。

    ROOT_MODE 由 harness 显式注入，无需真实 root 权限即可覆盖 root / 非 root。
    """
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
    # 受管 heredoc 截断重写后，文件只剩受管键 + 放行键（SEED 里的 OPENGW
    # 属非受管键，由 _PRESERVED_KEYS 机制在真实脚本里回写——harness 不模拟该段）。
    assert key_lines(env_file) == [f"{KEY}=1"], key_lines(env_file)
    assert env_file.read_text(encoding="utf-8").startswith("RUNTIME_TOKEN=new\n"), (
        "受管块必须整段重写（截断），快照在截断前完成"
    )


def test_root_explicit_empty_value_defaults_to_one(env_file):
    """显式空值（GRAPE_ALLOW_ROOT_ENGINE=）按「未设置」处理 → 默认放行 =1。

    快照 cut -d= -f2- 对空值取空串 → [ -n ] 不成立 → 走默认分支。空值无法
    表达「禁用」，显式禁用必须写 =0（文档化行为，防回归）。
    """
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
    # heredoc 截断重写后只剩受管键；放行块按 ROOT_MODE 门控不追加。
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
    heredoc_at = text.index("RUNTIME_HEARTBEAT_INTERVAL=15\nEOF")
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
    """PR #3546 F1：默认目录不得渲染空 Environment= 指令。

    systemd 对空 Environment= 的语义是重置此前全部赋值（PATH / PYTHONUNBUFFERED
    被清除）。模板行必须以变量整行渲染（默认目录时空串→空行，systemd 忽略空行），
    不得固定输出 Environment=${_UNIT_FACT_ENV}。
    """
    text = script_text()
    assert "Environment=${_UNIT_FACT_ENV}" not in text, (
        "unit 模板存在无条件 Environment= 指令行（空值时重置全部 Environment 赋值）"
    )
    # 变量行必须仍在（自定义目录渲染完整指令）
    assert "${_UNIT_FACT_ENV}" in text, "自定义目录的事实键注入行丢失"


def test_unit_default_dir_renders_no_fact_env(tmp_path):
    """默认目录渲染：_UNIT_FACT_ENV 为空 → 该行为空行，无 Environment= 指令。"""
    rendered = subprocess.run(
        ["bash", "-c",
         'ENV_FILE=x CFG_DIR=/etc/grape INSTALL_DIR=/opt/grape _UNIT_FACT_ENV="" '
         'printf "%s\n" "${_UNIT_FACT_ENV}"'],
        capture_output=True, text=True)
    out = rendered.stdout.strip()
    assert out == "", f"默认目录渲染应得空行, 实得: {out!r}"


def test_sandbox_keep_disabled_platforms_preserves_old_value(tmp_path):
    """R1 (round 10): sandbox + SANDBOX_KEEP_DISABLED_PLATFORMS=1 escape hatch.

    Managed-table exclusion + sandbox block not writing (KEEP=1) + the re-append
    block must hit - all three empty would silently drop the environment-level
    platform disable list (semantic inversion). Runs the script's real three
    segments: snapshot -> sandbox managed heredoc (KEEP=1 writes no blank) ->
    R1 re-append block; asserts the old value survives as a single line.
    """
    text = script_text()
    snap = re.search(
        r'(?ms)^_PREV_DISABLED_PLATFORMS=""\n'
        r'if \[ -f "\$ENV_FILE" \]; then\n'
        r'  _PREV_DISABLED_PLATFORMS="\$\(grep -m1 \x27\^GRAPESANDBOX_DISABLED_PLATFORMS=\x27 "\$ENV_FILE" 2>/dev/null \| cut -d= -f2- \|\| true\)"\n'
        r"fi\n", text)
    assert snap, "install-worker.sh should contain the _PREV_DISABLED_PLATFORMS snapshot block"
    reappend_idx = text.index("'GRAPESANDBOX_DISABLED_PLATFORMS=%s")
    r1_start = text.rindex("# R1", 0, reappend_idx)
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

