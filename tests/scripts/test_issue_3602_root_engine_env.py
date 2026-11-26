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

# 既有条件块的锚点：整块从脚本原文抽取，保持与实现同一份代码（QA M1 整改：
# 此前锚的是重复实现块；现锚 7ef127318 的真实持久化路径）。
BLOCK_PATTERN = re.compile(
    r'(?ms)^if \[ "\$ROOT_MODE" = "1" \]; then\n'
    r"  if ! grep -q '\^GRAPE_ALLOW_ROOT_ENGINE=' \"\$ENV_FILE\" 2>/dev/null; then\n"
    r"    printf 'GRAPE_ALLOW_ROOT_ENGINE=1\\n' >> \"\$ENV_FILE\"\n"
    r"  fi\n"
    r"fi\n"
)

# 第 5 节既有的自定义键（非受管、应被保留）用于验证追加不破坏既有内容。
SEED = "RUNTIME_TOKEN=rta-x\nRUNTIME_SERVER_URL=http://controller\nOPENGW_API_KEY=keep-me\n"


def script_text():
    with open(SCRIPT_PATH, encoding="utf-8") as f:
        return f.read()


def root_engine_block():
    m = BLOCK_PATTERN.search(script_text())
    assert m, "install-worker.sh 第 5 节应包含 ROOT_MODE root 放行持久化块（7ef127318，Issue #3602）"
    return m.group(0)


def run_block(env_path, root_mode, times=1):
    """在独立 bash 中执行抽取到的条件块；ROOT_MODE 由 harness 显式注入。"""
    harness = "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        f"ENV_FILE={shlex.quote(str(env_path))}",
        f"ROOT_MODE={shlex.quote(str(root_mode))}",
        "",
    ]) + root_engine_block() * times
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
    # 既有受管/自定义键必须原样保留
    content = env_file.read_text(encoding="utf-8")
    assert content.startswith(SEED), content
    assert "OPENGW_API_KEY=keep-me" in content


def test_root_explicit_one_is_left_untouched(env_file):
    original = SEED + f"{KEY}=1\n"
    env_file.write_text(original, encoding="utf-8")
    r = run_block(env_file, root_mode=1)
    assert r.returncode == 0, r.stderr
    assert env_file.read_text(encoding="utf-8") == original
    assert key_lines(env_file) == [f"{KEY}=1"]


def test_root_explicit_zero_is_preserved(env_file):
    original = SEED + f"{KEY}=0\n"
    env_file.write_text(original, encoding="utf-8")
    r = run_block(env_file, root_mode=1)
    assert r.returncode == 0, r.stderr
    assert env_file.read_text(encoding="utf-8") == original
    assert key_lines(env_file) == [f"{KEY}=0"], "显式 0 不得被覆盖为 1"


@pytest.mark.parametrize("root_mode", ["", "0"])
def test_non_root_does_not_add_key(env_file, root_mode):
    r = run_block(env_file, root_mode=root_mode)
    assert r.returncode == 0, r.stderr
    assert env_file.read_text(encoding="utf-8") == SEED
    assert key_lines(env_file) == []


def test_root_twice_keeps_single_line(env_file):
    for _ in range(2):
        r = run_block(env_file, root_mode=1)
        assert r.returncode == 0, r.stderr
    assert key_lines(env_file) == [f"{KEY}=1"], "重复执行必须幂等，只保留一行"


def test_block_sits_between_heredoc_and_preserved_keys():
    text = script_text()
    block_at = text.index(root_engine_block())
    heredoc_at = text.index("RUNTIME_HEARTBEAT_INTERVAL=15\nEOF")
    preserved_at = text.index('printf \'%s\\n\' "$_PRESERVED_KEYS" >> "$ENV_FILE"')
    chmod_at = text.index('chmod 600 "$ENV_FILE"')
    assert heredoc_at < block_at < preserved_at < chmod_at, (
        "条件块必须在 runtime.env heredoc 写入之后、_PRESERVED_KEYS 回写与 chmod 600 之前"
    )


def test_install_worker_script_syntax_ok():
    r = subprocess.run(["bash", "-n", SCRIPT_PATH], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
