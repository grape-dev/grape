import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .errors import VenvError

FINGERPRINT_NAME = ".grape-venv-fingerprint"
_VCS_OR_URL_RE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://|(?:git|hg|svn|bzr)\+|@\s*\S*(?:://|/|\.\.?/|~))",
    re.IGNORECASE,
)


def plugin_venv_dir(plugin_dir) -> Path:
    return Path(plugin_dir).resolve() / ".venv"


def _requirements_path(plugin_dir, requirements) -> Path | None:
    if requirements is not None:
        return Path(requirements)
    default = Path(plugin_dir) / "requirements.txt"
    return default if default.is_file() else None


def _fingerprint(base_python: str, requirements_file: Path | None) -> str:
    h = hashlib.sha256()
    h.update(base_python.encode("utf-8", "replace"))
    h.update(b"\0")
    if requirements_file is not None:
        h.update(requirements_file.read_bytes())
    return h.hexdigest()


def _validate_requirements(requirements_file: Path) -> None:
    try:
        text = requirements_file.read_text(encoding="utf-8")
    except OSError as e:
        raise VenvError(f"读取插件依赖文件失败: {e}") from e
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            raise VenvError(
                f"requirements 不允许 pip 选项/额外索引: {raw.strip()} (line {lineno})")
        if _VCS_OR_URL_RE.search(line) or line.startswith(("/", "./", "../", "~", "\\")):
            raise VenvError(
                f"requirements 不允许 VCS/URL/本地路径依赖: {raw.strip()} (line {lineno})")


def _isolated_env(plugin_dir) -> dict:
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    if not env.get("PATH"):
        env["PATH"] = os.defpath
    digest = hashlib.sha256(str(plugin_dir).encode("utf-8", "replace")).hexdigest()[:16]
    base = Path(tempfile.gettempdir()) / "grape-plugin-pip" / digest
    home = base / "home"
    tmp = base / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmp)
    env["PIP_CONFIG_FILE"] = os.devnull
    env["PIP_NO_INPUT"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def _pip_install_argv(py: str, requirements_file: Path) -> list[str]:
    return [
        py, "-m", "pip", "install", "--isolated", "--disable-pip-version-check",
        "--no-input", "--no-cache-dir", "--retries", "0", "--timeout", "30",
        "--only-binary=:all:", "-r", str(requirements_file.resolve()),
    ]


def _run_checked(argv, *, timeout_seconds, what, env=None, cwd=None):
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=env,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as e:
        raise VenvError(f"{what} 超时终止（>{timeout_seconds}s）") from e
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")[-2000:]
        raise VenvError(f"{what} 失败（exit={proc.returncode}）: {tail}")
    return proc


def ensure_plugin_venv(plugin_dir, *, base_python: str | None = None,
                       requirements=None, timeout_seconds: float = 300.0) -> Path:
    base = base_python or shutil.which("python3") or "python3"
    vdir = plugin_venv_dir(plugin_dir)
    requirements_file = _requirements_path(plugin_dir, requirements)
    if requirements_file is not None:
        _validate_requirements(requirements_file)
    expected = _fingerprint(base, requirements_file)
    fingerprint_file = vdir / FINGERPRINT_NAME
    plugin_root = str(Path(plugin_dir).resolve())
    isolated_env = _isolated_env(plugin_dir)

    def create(clear: bool) -> None:
        argv = [base, "-m", "venv", "--symlinks"]
        if clear:
            argv.append("--clear")
        argv.append(str(vdir))
        _run_checked(argv, timeout_seconds=timeout_seconds, what="插件 venv 创建",
                     env=isolated_env)

    py = venv_python(plugin_dir)
    if py is not None and (fingerprint_file.is_file() and fingerprint_file.read_text() == expected):
        return py
    create(clear=py is not None)
    py = venv_python(plugin_dir)
    if py is None:
        raise VenvError(f"插件 venv 创建失败（缺 python 可执行）: {vdir}")
    if requirements_file is not None:
        _run_checked(
            _pip_install_argv(py, requirements_file),
            timeout_seconds=timeout_seconds,
            what=f"插件依赖装配（{requirements_file}）",
            env=isolated_env,
            cwd=plugin_root,
        )
    fingerprint_file.write_text(expected)
    return py


def venv_bin_dir(plugin_dir):
    vdir = plugin_venv_dir(plugin_dir)
    for sub in ("bin", "Scripts"):
        d = vdir / sub
        if d.is_dir():
            return d
    return None


def venv_python(plugin_dir) -> str | None:
    vdir = plugin_venv_dir(plugin_dir)
    for sub in ("bin", "Scripts"):
        py = vdir / sub / ("python.exe" if sub == "Scripts" else "python")
        if py.is_file():
            return str(py)
    return None


def venv_bin_command(plugin_dir, command: str) -> str | None:
    vdir = plugin_venv_dir(plugin_dir)
    for sub in ("bin", "Scripts"):
        cand = vdir / sub / command
        if cand.is_file():
            return str(cand)
    return None
