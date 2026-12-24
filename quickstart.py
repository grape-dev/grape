#!/usr/bin/env python3
"""Grape 一键安装与启动 —— 跨平台单脚本（Windows / macOS / Linux）。

    python quickstart.py              # 探测环境 → 安装 → 后台启动 → 等 /api/health
    python quickstart.py --check      # 只探测与选路，不安装
    python quickstart.py --foreground # 前台运行（Ctrl-C 停止）
    python quickstart.py --docker     # 强制 Docker compose 路径
    python quickstart.py --production # 生产形态（3000 + 8080），默认开发模式单端口
    python quickstart.py --mirror     # 依赖走 PyPI 阿里云镜像
    python quickstart.py --skip-doctor / --no-install / --strict

纪律：不 sudo、不改系统环境；失败即停并打印确切命令与错误；幂等，不覆盖已有 .venv/.env/data。
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import platform
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
IS_WIN = sys.platform.startswith("win")
MIRROR = "https://mirrors.aliyun.com/pypi/simple/"


# 旧版 Windows 控制台可能不解析 ANSI 颜色，非 TTY / Windows 时退化为纯文本
USE_COLOR = (not IS_WIN) and sys.stdout.isatty()


def _c(code: str) -> str:
    return f"\033[{code}m" if USE_COLOR else ""


RESET = _c("0")


def step(msg: str) -> None: print(f"\n{_c('1;34')}▶ {msg}{RESET}", flush=True)
def ok(msg: str) -> None:   print(f"{_c('1;32')}  ✓ {msg}{RESET}", flush=True)
def warn(msg: str) -> None: print(f"{_c('1;33')}  ! {msg}{RESET}", flush=True)
def die(msg: str) -> "NoReturn":  # type: ignore[valid-type]
    print(f"{_c('1;31')}  ✗ {msg}{RESET}", file=sys.stderr, flush=True)
    sys.exit(1)


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")


def docker_cmd() -> list[str] | None:
    if shutil.which("docker") is None:
        return None
    for cand in (["docker", "compose"], ["docker-compose"]):
        try:
            r = subprocess.run(cand + ["version"], capture_output=True, text=True)
            if r.returncode == 0:
                return cand
        except OSError:
            continue
    return None


def compose_file() -> Path | None:
    """定位 compose 文件：仓库根目录或 deploy/ 下（两种布局都支持）。"""
    for cand in (HERE / "docker-compose.yml", HERE / "docker-compose.yaml",
                 HERE / "deploy" / "docker-compose.yml", HERE / "deploy" / "docker-compose.yaml",
                 HERE / "compose.yaml", HERE / "compose.yml", HERE / "compose.dev.yaml"):
        if cand.is_file():
            return cand
    return None


def gateway_service(cf: Path | None) -> str | None:
    if cf and cf.parent == HERE / "deploy":
        return "nginx"
    if cf and cf.name.startswith("compose."):
        return "gateway"
    return None


def layout_label(cf: Path | None) -> str:
    if gateway_service(cf):
        return "四进程 compose 布局（nginx 入口）"
    return "单服务 compose 布局"


def docker_entry(dc: list[str], cf: Path | None) -> str:
    service = gateway_service(cf)
    if not service:
        # 单服务布局直接发布应用端口，没有独立网关。
        return "http://localhost:8080"

    command = dc + ["port", service, "80"]
    try:
        result = subprocess.run(command, cwd=str(HERE), capture_output=True, text=True)
    except OSError as exc:
        die(f"无法查询网关端口：{' '.join(command)} — {exc}")
    mapping = result.stdout.strip()
    if result.returncode or not mapping:
        reason = result.stderr.strip() or ("未返回端口映射" if not mapping else mapping)
        die(f"网关端口查询失败（退出码 {result.returncode}）：{' '.join(command)} — {reason}")
    host, _, port = mapping.splitlines()[0].rpartition(":")
    if not host or not port.isdecimal() or not 0 < int(port) <= 65535:
        die(f"网关端口映射无效：{' '.join(command)} — {mapping}")
    if host in ("0.0.0.0", "[::]", "::"):
        host = "localhost"
    return f"http://{host}" if port == "80" else f"http://{host}:{port}"


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def healthy(url: str, timeout: float) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            data = json.load(response)
            if response.status != 200 or not isinstance(data, dict):
                return False
            if url.endswith("/api/health"):
                return data.get("server") == "ok"
            return data.get("service") == "webhook" and data.get("status") == "ok"
    except (OSError, ValueError, http.client.HTTPException):
        return False


def probe() -> dict:
    step("环境探测")
    os_name = platform.system() or "unknown"
    ok(f"平台：{os_name} · {platform.machine()}")

    ver = sys.version_info
    py_ok = ver >= (3, 10)
    (ok if py_ok else warn)(f"Python：{sys.executable} {ver.major}.{ver.minor}（{'满足' if py_ok else '低于'} >= 3.10）")
    alt = None
    if not py_ok:
        alt = find_newer_python()
        if alt:
            ok(f"发现可用解释器：{alt[0]}（Python {alt[1]}）→ 将用它重新执行本脚本")
        else:
            warn("本机没有 Python >= 3.10（Grape 的虚拟环境需要 3.10+；本脚本自身 3.8+ 即可运行）")

    node = shutil.which("node")
    if node:
        v = subprocess.run([node, "-v"], capture_output=True, text=True).stdout.strip()
        ok(f"Node.js：{v}")
    else:
        warn("Node.js：未找到，本地构建前端时需要 Node.js 和 npm")

    dc = docker_cmd()
    if dc:
        v = subprocess.run(["docker", "--version"], capture_output=True, text=True).stdout.strip()
        ok(f"Docker：{v}（{' '.join(dc)} 可用）")
    else:
        warn("Docker：未安装或 compose 不可用")

    busy = [p for p in (3000, 8080, 80) if port_busy(p)]
    (warn if busy else ok)(f"端口：{'被占用 ' + ', '.join(map(str, busy)) if busy else '3000 / 8080 / 80 空闲'}")
    return {"os": os_name, "py_ok": py_ok, "alt": alt, "docker": dc, "busy": busy}


NEWER_PY_HELP = (
    "    可选路径：\n"
    "    ① 用 uv 装一个新解释器（不 sudo、不动系统 Python）：\n"
    "       curl -LsSf https://astral.sh/uv/install.sh | sh\n"
    "       ~/.local/bin/uv python install 3.12\n"
    "       ~/.local/bin/uv venv --python 3.12 /tmp/py312\n"
    "       /tmp/py312/bin/python quickstart.py\n"
    "    ② 或用包管理器装一个（如 dnf install -y python3.11），再 python3.11 quickstart.py\n"
    "    ③ 或安装 Docker 后重跑"
)


PY_CANDIDATES = ("python3.14", "python3.13", "python3.12", "python3.11", "python3.10", "python3")


def find_newer_python() -> tuple[str, str] | None:
    """在 PATH 里找一个 >= 3.10 的解释器（本机系统 Python 太旧时用它重新执行本脚本）。"""
    for name in PY_CANDIDATES:
        cand = shutil.which(name)
        if not cand or Path(cand).resolve() == Path(sys.executable).resolve():
            continue
        r = subprocess.run([cand, "-c", "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)"],
                           capture_output=True)
        if r.returncode != 0:
            continue
        v = subprocess.run([cand, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True).stdout.strip()
        return (cand, v)
    return None


def python_ok_marker(path: Path) -> bool:
    if not path.exists():
        return False
    r = subprocess.run([str(path), "-c", "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)"],
                       capture_output=True)
    return r.returncode == 0


def ensure_venv() -> Path:
    step("虚拟环境 .venv")
    vp = venv_python()
    if vp.exists() and not python_ok_marker(vp):
        die(f".venv 已存在，但其 Python 低于 3.10（{vp}）。\n"
            "    删掉旧环境后重跑即可按当前解释器重建：rm -rf .venv && python quickstart.py")
    if vp.exists():
        ok(f".venv 已存在：{vp}")
        return vp
    r = subprocess.run([sys.executable, "-m", "venv", str(VENV)])
    if r.returncode != 0 or not venv_python().exists():
        die(f"创建 venv 失败：{sys.executable} -m venv {VENV}")
    ok("已创建 .venv")
    return venv_python()


def metadata_digest(base: Path, paths: list[Path]) -> str:
    # 目录时间无法反映已有文件的原地修改。
    digest = hashlib.sha256()
    for path in sorted(paths):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            digest.update(path.relative_to(base).as_posix().encode() + b"\0")
            digest.update(f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}\n".encode())
    return digest.hexdigest()


def package_metadata() -> str:
    roots = [VENV / "Lib/site-packages"] if IS_WIN else (VENV / "lib").glob("python*/site-packages")
    paths = [VENV / "pyvenv.cfg"]
    for root in roots:
        paths.extend(root.glob("*.dist-info/METADATA"))
        paths.extend(root.glob("*.egg-info/PKG-INFO"))
    return metadata_digest(VENV, paths)


def validate_cache_and_refresh_stamp(stamp: Path, metadata: str, content: Callable[[], str]) -> bool:
    if not stamp.exists():
        return False
    previous, _, digest = stamp.read_text().partition(":")
    if not digest:
        return False
    if metadata == previous:
        return True
    if content() != digest:
        return False
    stamp.write_text(f"{metadata}:{digest}")
    return True


def install_deps(vp: Path, mirror: bool) -> None:
    step("安装依赖")
    req = HERE / "requirements.txt"
    if not req.exists():
        die("当前目录不是 grape 仓库根目录（缺 requirements.txt）。请把 quickstart.py 放到已 clone 的 grape 仓库根目录后再执行。")
    stamp = VENV / ".grape-requirements"

    requirements = hashlib.sha256(req.read_bytes()).hexdigest()

    def environment_state() -> str:
        packages = subprocess.check_output([
            str(vp), "-c",
            "from importlib.metadata import distributions; "
            "print(sorted((d.name, d.version) for d in distributions() if d.name))",
        ], cwd=HERE)
        return requirements + hashlib.sha256(packages).hexdigest()

    if validate_cache_and_refresh_stamp(stamp, requirements + package_metadata(), environment_state):
        ok("Python 依赖已就绪")
        return
    args = [str(vp), "-m", "pip", "install", "-r", str(req)]
    if mirror:
        args += ["-i", MIRROR]
    stamp.unlink(missing_ok=True)
    r = subprocess.run(args, cwd=HERE)
    if r.returncode != 0:
        die(f"依赖安装失败。手动排障：{' '.join(args)}（国内网络可加 --mirror）")
    stamp.write_text(f"{requirements}{package_metadata()}:{environment_state()}")
    ok("requirements.txt 安装完成")


def fingerprint_files(base: Path, paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        if path.is_file():
            digest.update(path.relative_to(base).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def frontend_inputs(frontend: Path) -> list[Path]:
    app = frontend / "app"
    inputs = [app / "vite.config.js", app / "index.html", app / "browser-baseline.json"]
    for root in (app / "src", app / "public", app / "scripts", frontend / "shell/js"):
        inputs.extend(root.rglob("*"))
    return inputs


def frontend_outputs(frontend: Path) -> list[Path]:
    # Vite 拆出的共享模块也会影响登录页，入口文件存在不足以证明构建完整。
    return [p for folder in ("static-dist", "shell-dist") for p in (frontend / folder).rglob("*")]


def ensure_npm_toolchain() -> str:
    npm = shutil.which("npm.cmd" if IS_WIN else "npm")
    node = shutil.which("node")
    if not npm or not node:
        die("请安装 Node.js（含 npm，推荐 22.12 或更高版本）后重新启动。")
    version = subprocess.check_output([node, "-p", "process.versions.node"], text=True).strip()
    major, minor = map(int, version.split(".")[:2])
    if not (major == 20 and minor >= 19 or (major, minor) >= (22, 12)):
        die(f"Node.js {version} 不满足前端构建要求（^20.19.0 或 >=22.12.0）。")
    return npm


def ensure_frontend_deps(app: Path, npm: str, manifests: list[Path], lock: str, no_install: bool) -> None:
    vite = app / "node_modules" / ".bin" / ("vite.cmd" if IS_WIN else "vite")
    deps = VENV / ".grape-npm"
    installed = vite.is_file()
    if installed and deps.exists():
        installed = deps.read_text() == lock
    elif installed:
        installed = all(p.stat().st_mtime_ns <= vite.stat().st_mtime_ns for p in manifests)
    if not installed:
        if no_install:
            die("前端依赖缺失或已变更，请去掉 --no-install 重新启动。")
        if subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=app).returncode:
            die(f"前端依赖安装失败：在 {app} 执行 npm ci")
    deps.write_text(lock)


def verify_build_outputs(frontend: Path) -> None:
    outputs = (
        frontend / "static-dist/bundle-manifest.json",
        frontend / "static-dist/viewjs/login-view.js",
        frontend / "static-dist/assets/css/app.css",
        frontend / "shell-dist/js/api.js",
    )
    missing = [str(p) for p in outputs if not p.is_file()]
    if missing:
        die("构建后缺少前端资源：" + ", ".join(missing))


def prepare_frontend(no_install: bool) -> None:
    frontend = HERE / "src/api/frontend"
    app = frontend / "app"
    manifests = [app / "package.json", app / "package-lock.json"]
    lock = fingerprint_files(app, manifests)
    inputs = frontend_inputs(frontend)
    key = lock + metadata_digest(frontend, inputs)
    stamp = VENV / ".grape-frontend"
    outputs = frontend_outputs(frontend)

    def build_content() -> str:
        return lock + fingerprint_files(frontend, inputs) + fingerprint_files(frontend, outputs)

    if validate_cache_and_refresh_stamp(stamp, key + metadata_digest(frontend, outputs), build_content):
        ok("前端资源已就绪")
        return

    step("构建前端")
    npm = ensure_npm_toolchain()
    stamp.unlink(missing_ok=True)
    ensure_frontend_deps(app, npm, manifests, lock, no_install)
    if subprocess.run([npm, "run", "build"], cwd=app).returncode:
        die(f"前端构建失败：在 {app} 执行 npm run build")
    verify_build_outputs(frontend)
    outputs = frontend_outputs(frontend)
    stamp.write_text(f"{key}{metadata_digest(frontend, outputs)}:{build_content()}")


def prepare_files() -> None:
    step("配置文件与数据目录")
    env, envx = HERE / ".env", HERE / ".env.example"
    if env.exists():
        ok(".env 已存在")
    elif envx.exists():
        shutil.copyfile(envx, env)
        ok("已从 .env.example 复制 .env（默认 SQLite + OBS 关闭）")
    else:
        warn(".env.example 不存在，请手动创建 .env")
    (HERE / "data").mkdir(exist_ok=True)
    ok("data/ 就绪（默认 SQLite：data/sessions.db）")


def run_doctor(vp: Path, skip: bool, strict: bool) -> None:
    step("环境自检")
    doc = HERE / "scripts" / "doctor.py"
    if skip:
        warn("已按 --skip-doctor 跳过")
        return
    if not doc.exists():
        warn("未找到 scripts/doctor.py，跳过")
        return
    r = subprocess.run([str(vp), str(doc)], cwd=HERE)
    if r.returncode == 0:
        ok("自检通过")
    elif strict:
        die("自检未通过（--strict）")
    else:
        warn("自检有告警，继续启动（--strict 可令其失败即停）")


def positive_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        die(f"{name} 必须为正数（秒）")
    if not math.isfinite(value) or value <= 0:
        die(f"{name} 必须为正数（秒）")
    return value


def health_timing() -> tuple[float, float]:
    return (
        positive_seconds("GRAPE_QUICKSTART_POLL_INTERVAL", 1),
        positive_seconds("GRAPE_QUICKSTART_PROBE_TIMEOUT", 5),
    )


def wait_health(urls: list[str], seconds: int, proc: subprocess.Popen | None = None,
                *, timing: tuple[float, float] | None = None) -> bool:
    poll_interval, probe_timeout = timing or health_timing()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for url in urls:
            if proc is not None and proc.poll() is not None:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not healthy(url, min(probe_timeout, remaining)):
                break
        else:
            return proc is None or proc.poll() is None
        time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
    return False


def stop_native(proc: subprocess.Popen, timeout: float) -> None:
    if proc.poll() is not None:
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"])
    else:
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def start_native(vp: Path, production: bool, foreground: bool) -> None:
    # 配置错误会退出启动器，必须在创建子进程前完成校验。
    timing = health_timing()
    stop_timeout = positive_seconds("GRAPE_QUICKSTART_STOP_TIMEOUT", 45)
    step("启动服务")
    args = [str(vp), "-m", "src.api.run"] + ([] if production else ["--dev"])
    urls = ["http://127.0.0.1:3000/api/health"]
    if production:
        urls.append("http://127.0.0.1:8080/health")
    log = HERE / "logs/start.log"
    if foreground:
        print("前台运行，按 Ctrl-C 停止服务。", flush=True)
        proc = subprocess.Popen(args, cwd=HERE)
        if not IS_WIN:
            signal.signal(signal.SIGTERM, lambda *_: proc.terminate())
    else:
        log.parent.mkdir(exist_ok=True)
        flags = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
                 if IS_WIN else {"start_new_session": True})
        with log.open("ab") as out:
            proc = subprocess.Popen(args, cwd=HERE, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, **flags)
        stop = f"taskkill /PID {proc.pid} /T /F" if IS_WIN else f"kill {proc.pid}"
        print(f"后台进程 {proc.pid}，日志：{log}，停止：{stop}", flush=True)
    if not wait_health(urls, 90, proc, timing=timing):
        if proc.returncode is not None:
            warn(f"服务提前退出，退出码 {proc.returncode}")
            sys.exit(proc.returncode or 1)
        stop_native(proc, stop_timeout)
        die("90 秒内未就绪，已停止本次启动。" + ("" if foreground else f"日志：{log}"))
    ok("健康检查通过：" + "、".join(urls))
    print("访问 http://localhost:3000", flush=True)
    if foreground:
        sys.exit(proc.wait())


def ensure_jwt(env: Path) -> str:
    """确保 .env 里有可用的 JWT_SECRET：占位值/空值/过短视为缺失并就地替换。

    返回 "generated" 或 "existing"。
    """
    PLACEHOLDERS = {"your-jwt-secret-change-in-production", "your-jwt-secret", "change-me", "changeme"}
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    cur = ""
    for ln in text.splitlines():
        if ln.strip().startswith("JWT_SECRET="):
            cur = ln.split("=", 1)[1].strip()
            break
    if len(cur) >= 8 and cur.lower() not in PLACEHOLDERS:
        return "existing"
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("JWT_SECRET=")]
    lines.append(f"JWT_SECRET={secrets.token_hex(32)}")
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return "generated"


def start_docker(dc: list[str]) -> None:
    timing = health_timing()
    cf = compose_file()
    if cf:
        dc = dc + ["-f", str(cf)]
    step("Docker：配置文件与密钥" + (f"（{cf.relative_to(HERE) if cf else 'docker-compose.yml'}）" if cf else ""))
    env = HERE / ".env"
    if not env.exists() and (HERE / ".env.example").exists():
        shutil.copyfile(HERE / ".env.example", env)
        ok("已从 .env.example 复制 .env")
    if ensure_jwt(env) == "generated":
        ok("已生成并写入 JWT_SECRET（compose 文件缺它会立刻退出；.env.example 的占位值视为缺失）")
    else:
        ok("JWT_SECRET 已存在")

    step("Docker：构建并启动")
    # compose 的 .env 插值按 compose 文件所在目录解析，必须显式指向仓库根的 .env
    dc = dc + ["--env-file", str(env)]
    up = dc + ["up", "-d", "--build"]
    r = subprocess.run(up, cwd=str(HERE))
    if r.returncode != 0:
        die(f"compose 启动失败。排障：{' '.join(dc)} logs --tail=50")
    ok(f"容器已启动（{' '.join(dc)}）")

    step("Docker：等待 /api/health")
    entry = docker_entry(dc, cf)
    if not wait_health([entry + "/api/health"], 180, timing=timing):
        die(f"180 秒内未就绪。排障：{' '.join(dc)} logs --tail=50")
    label = layout_label(cf)
    print(f"\n入口 {entry}（{label}）   ·   停止：{' '.join(dc)} down   ·   清库：{' '.join(dc)} down -v（会删 grape-data 卷）")


def main() -> None:
    ap = argparse.ArgumentParser(add_help=True, description="Grape 一键安装与启动（跨平台）")
    ap.add_argument("--check", action="store_true", help="只探测环境与选路，不安装")
    mode_args = ap.add_mutually_exclusive_group()
    mode_args.add_argument("--docker", action="store_true", help="强制 Docker 路径")
    mode_args.add_argument("--native", action="store_true", help="强制原生路径")
    ap.add_argument("--foreground", action="store_true", help="前台运行")
    ap.add_argument("--production", action="store_true", help="生产形态（3000 + 8080）")
    ap.add_argument("--mirror", action="store_true", help="依赖走 PyPI 阿里云镜像")
    ap.add_argument("--skip-doctor", action="store_true", help="跳过 doctor.py 自检")
    ap.add_argument("--no-install", action="store_true", help="跳过依赖安装")
    ap.add_argument("--strict", action="store_true", help="doctor.py 非 0 时直接失败")
    a = ap.parse_args()

    if not (HERE / "requirements.txt").exists() or not (HERE / "src").is_dir():
        die("当前目录不是 grape 仓库根目录（缺 requirements.txt 或 src/）。\n"
            "    请把 quickstart.py 放到已 clone 的 grape 仓库根目录后再执行。")

    info = probe()
    if not info["py_ok"] and info.get("alt") and not a.docker:
        cand, ver = info["alt"]
        step(f"用 Python {ver} 重新执行本脚本（{cand}）")
        sys.exit(subprocess.call([cand, str(Path(__file__).resolve()), *sys.argv[1:]], cwd=HERE))
    if a.docker:
        mode = "docker"
    elif a.native:
        mode = "native"
    else:
        mode = "native" if info["py_ok"] else "docker"
    step(f"选择的安装路径：{mode}")

    if mode == "native" and not info["py_ok"]:
        die("指定了 --native，但本机 Python 低于 3.10，且 PATH 里没有可用的新解释器。\n" + NEWER_PY_HELP)
    if mode == "docker" and not info["docker"]:
        die("Docker 路径不可用：未检测到 docker compose，且本机没有 Python >= 3.10。\n" + NEWER_PY_HELP)
    if a.check:
        print("\n  --check：仅探测，不执行安装。去掉该参数即可开始。\n")
        return

    if mode == "docker":
        assert info["docker"] is not None
        start_docker(info["docker"])
        return

    ports = (3000, 8080) if a.production else (3000,)
    busy = [str(p) for p in ports if p in info["busy"]]
    if busy:
        die(f"端口 {', '.join(busy)} 已被占用，请先停止已有服务。")
    vp = ensure_venv()
    if a.no_install:
        warn("已按 --no-install 跳过依赖安装")
    else:
        install_deps(vp, a.mirror)
    prepare_frontend(a.no_install)
    prepare_files()
    run_doctor(vp, a.skip_doctor, a.strict)
    start_native(vp, a.production, a.foreground)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断。")
        sys.exit(130)
