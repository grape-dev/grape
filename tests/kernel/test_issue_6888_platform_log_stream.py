"""Issue #6888：平台日志不得注入宿主进程的命令结果流（stdout）。

seam：进程级导入 `src.kernel.config`（handler 装配只发生一次，进程内无法重复配置）。
宿主进程（grape CLI 加载 `.grape` 插件、本地服务入口）常先给 root 配好 handler；
此时 `logging.basicConfig(handlers=...)` 是不生效的空操作，平台 `devops-bot` 记录会沿
propagate 落到宿主的 root handler —— CLI 的 stdout，命令结果被 INFO/WARNING 行淹没。
"""
import os
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _run_py(code: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("LOG_LEVEL", None)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True,
                          capture_output=True, timeout=120, env=env)


_HOST_ROOT_TO_STDOUT = (
    "import logging, sys\n"
    "logging.getLogger().addHandler(logging.StreamHandler(sys.stdout))\n"
    "logging.getLogger().setLevel(logging.INFO)\n"
    "import src.kernel.config as config\n"
    "config.log.warning('platform-warning-probe')\n"
    "print('RESULT: push ok')\n"
)


def test_platform_logs_stay_off_stdout_when_host_root_configured():
    """宿主已把 root 配到 stdout：平台日志只落 stderr，stdout 只有命令结果。"""
    r = _run_py(_HOST_ROOT_TO_STDOUT)
    assert r.returncode == 0, r.stderr
    assert "platform-warning-probe" not in r.stdout
    assert "RESULT: push ok" in r.stdout
    assert "platform-warning-probe" in r.stderr


def test_platform_logs_stay_off_stdout_without_host_handler():
    """无宿主配置时同样只落 stderr（默认路径不得回退到 stdout）。"""
    r = _run_py(
        "import src.kernel.config as config\n"
        "config.log.warning('standalone-warning-probe')\n"
        "print('RESULT: status ok')\n"
    )
    assert r.returncode == 0, r.stderr
    assert "standalone-warning-probe" not in r.stdout
    assert "standalone-warning-probe" in r.stderr


def test_platform_logger_propagates_to_root_when_root_unconfigured():
    """root 未被宿主配置时平台 logger 保持传播，root 上的捕获 handler 能收到记录。"""
    r = _run_py(
        "import logging\n"
        "class _Capture(logging.Handler):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.messages = []\n"
        "    def emit(self, record):\n"
        "        self.messages.append(record.getMessage())\n"
        "import src.kernel.config as config\n"
        "capture = _Capture()\n"
        "logging.getLogger().addHandler(capture)\n"
        "config.log.warning('propagate-probe')\n"
        "print('SEEN:' + ','.join(capture.messages))\n"
    )
    assert r.returncode == 0, r.stderr
    assert "SEEN:propagate-probe" in r.stdout


def test_log_level_error_silences_warning():
    """`LOG_LEVEL=error` 可降级/静默平台日志（运维面已存在的开关）。"""
    r = _run_py(
        "import src.kernel.config as config\n"
        "config.log.warning('quiet-warning-probe')\n"
        "config.log.error('kept-error-probe')\n",
        {"LOG_LEVEL": "error"},
    )
    assert r.returncode == 0, r.stderr
    assert "quiet-warning-probe" not in r.stderr
    assert "kept-error-probe" in r.stderr