"""Issue #7013 回归：heredoc 正文与引号内文本里的 `&` 不判后台执行。

复现（用户反馈后台 41605）：`python - <<'EOF' … a & b … EOF` 的命令在脚本体内使用
集合交集运算符，终端命令前置校验把它判成「使用了 & 后台执行」而拒绝执行。判定入口
改为在独立掩码（mask_non_shell_text）后的真实 shell 层文本上判定，不复用
command_for_process_scan()——后者对解释器刻意保留 heredoc 正文供长驻进程扫描。
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src")))

import src.domains.runtime.engine  # noqa: F401  # 先初始化 runtime，规避 src.domains.runtime.agents 包循环导入顺序
import src.domains.runtime.agents.command_paths as _cp
from src.domains.runtime.agents.command_paths import (
    is_background_command,
    mask_non_shell_text,
)

#: 用户反馈的原始命令：脚本体内 `a & b` 是集合交集，命令本身前台执行。
REPRO_COMMAND = (
    "python3 - <<'EOF'\n"
    "a = {1, 2, 3}\n"
    "b = {2, 3, 4}\n"
    "print(a & b)\n"
    "EOF\n"
)


def test_repro_heredoc_intersection_runs_in_foreground():
    """验收 ①：含 heredoc 的命令前台执行并返回 stdout，不被判后台执行。"""
    assert is_background_command(REPRO_COMMAND) is False
    proc = subprocess.run(
        ["bash", "-c", REPRO_COMMAND], capture_output=True, text=True, timeout=60,
        check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "{2, 3}"


@pytest.mark.parametrize("body, command", [
    ("<<EOF", "python3 - <<EOF\nprint(1 & 2)\nEOF\n"),
    ("<<'EOF'", "python3 - <<'EOF'\nprint(1 & 2)\nEOF\n"),
    ("<<\"EOF\"", 'python3 - <<"EOF"\nprint(1 & 2)\nEOF\n'),
    ("<<-EOF", "python3 - <<-EOF\n\tprint(1 & 2)\n\tEOF\n"),
])
def test_heredoc_forms_are_not_background(body, command):
    """验收 ③：三种 heredoc 写法（含引号定界符与 - 缩进）体内 `&` 都不判后台。"""
    assert body in command
    assert is_background_command(command) is False
    # 正文被剥离，定界符作为 shell 语法保留。
    masked = mask_non_shell_text(command)
    assert "print(1" not in masked
    assert command.count("\n") == masked.count("\n")


def test_unclosed_heredoc_tail_is_not_background():
    """未闭合的 heredoc：正文到文末都属数据，其中的 `&` 不判后台。"""
    assert is_background_command("python3 - <<'EOF'\nprint(a & b)\n") is False


@pytest.mark.parametrize("command", [
    'echo "a & b"',
    "python3 -c 'x = a & b'",
    "python3 -c \"x = a & b\"",
    "grep -rn 'nohup OR setsid' docs/",
])
def test_quoted_ampersand_is_not_background(command):
    """验收 ③：引号内文本里的 `&` / 启动器词不判后台。"""
    assert is_background_command(command) is False


@pytest.mark.parametrize("command", [
    "sleep 30 &",
    "nohup python3 worker.py &",
    "setsid python3 worker.py",
    "nohup python3 worker.py > /tmp/worker.log 2>&1 &",
    "sudo nohup python3 worker.py",
    "timeout 300 setsid python3 worker.py",
    "sudo -u app nohup ./run.sh",
    "busybox nohup sleep 9",
    "nice -n 10 nohup python3 worker.py",
    "cat <<EOF > /tmp/f\na & b\nEOF\nsleep 30 &",
])
def test_real_background_is_still_detected(command):
    """验收 ②：真实后台写法（行尾 `&`、nohup、setsid）识别不回退。"""
    assert is_background_command(command) is True


@pytest.mark.parametrize("command", [
    "sudo -u app python3 worker.py",
    "sudo -u nohup python3 worker.py",
    "busybox grep -rn pattern docs/",
])
def test_valued_launcher_option_does_not_promote_operand(command):
    """带值选项的取值不处命令位置：`-u app` / `-u nohup` / busybox 的 applet 名
    都不是后台启动器，不得据此判后台。"""
    assert is_background_command(command) is False


def test_heredoc_body_background_marks_are_not_detected():
    """正文里的 `nohup` / `setsid` / `&` 只是脚本文本，命令本身仍前台执行。"""
    command = (
        "python3 - <<'EOF'\n"
        "import subprocess\n"
        "cmd = 'nohup sleep 30 &'\n"
        "setsid = None\n"
        "print(cmd, setsid)\n"
        "EOF\n"
    )
    assert is_background_command(command) is False
    assert "nohup" not in mask_non_shell_text(command)


@pytest.mark.parametrize("command", [
    "a && b",
    "a || b",
    "a; b",
    "a | b",
    "cmd 2>&1",
    "cmd &> /tmp/log",
    "echo done",
    "echo nohup",
])
def test_connectors_and_arguments_are_not_background(command):
    """验收 ③：`&&` 连接符、管道、fd 复制与作为参数的 `nohup` 都不判后台。"""
    assert is_background_command(command) is False


def test_empty_command_is_not_background():
    assert is_background_command("") is False
    assert mask_non_shell_text("") == ""

# ── 启动器包装下的命令位置：首命令词与后台判定同源（PR #3998 复审 F1）──────


@pytest.mark.parametrize("command, first, background", [
    ("timeout 300 python3 -c 'print(1)'", "python3", False),
    ("timeout 5s python3 run.py", "python3", False),
    ("timeout -k 10 30 nohup ./run.sh", "run.sh", True),
    ("sudo -u app nohup ./run.sh", "run.sh", True),
    ("env A=1 timeout 300 setsid ./run.sh", "run.sh", True),
    ("setsid -f ./run.sh", "run.sh", True),
    ("nohup ./run.sh", "run.sh", True),
    ("echo nohup", "echo", False),
])
def test_launcher_wrappers_share_one_command_position(command, first, background):
    """`sudo` / `env` / `timeout` / `nohup` / `setsid` 包装后的命令词只有一个答案。

    两份穿透实现曾在此分叉：首命令词把 ``timeout`` 当命令词，后台判定却认它后面
    的 ``nohup``——``timeout 300 nohup ./run.sh`` 于是被读成「前台，跑的是 timeout」。
    """
    assert _cp._first_command_word(command) == first
    assert is_background_command(command) is background


def test_timeout_wrapped_heredoc_consumer_is_recognized():
    """命令词穿过 timeout 才落在 cat：heredoc 正文按写入数据处理，不是被执行脚本。"""
    command = "timeout 30 cat > /tmp/out.md <<'EOF'\nbody\nEOF\n"
    assert _cp._first_command_word(command.splitlines()[0]) == "cat"
    assert _cp.command_for_process_scan(command).count("body") == 0
