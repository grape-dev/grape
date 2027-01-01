#!/usr/bin/env python3
import os
import sys
import json
import socket
import platform
import shutil
import subprocess

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from src.api.frontend_assets import BUILD_COMMAND, VUE_DIST_RELPATH


class CheckResult:

    def __init__(self, name, status, detail="", fix=""):
        self.name = name
        self.status = status
        self.detail = detail
        self.fix = fix

    def __str__(self):
        icon = {"ok": "✅", "warn": "⚠️", "error": "❌", "skip": "⏭️"}[self.status]
        line = f"  {icon} {self.name}"
        if self.detail:
            line += f": {self.detail}"
        if self.fix and self.status != "ok":
            line += f"\n     → 修复建议: {self.fix}"
        return line


def _try_import(module_name):
    try:
        __import__(module_name)
        return True, ""
    except ImportError as e:
        return False, str(e)
    except Exception as e:
        return False, f"导入异常: {e}"


def check_python_version():
    ver = sys.version_info
    ver_str = f"{ver.major}.{ver.minor}.{ver.micro}"

    if ver < (3, 10):
        return CheckResult(
            "Python 版本", "error",
            f"当前 {ver_str}，主服务需要 >= 3.10",
            "升级 Python 到 3.10+（推荐 3.12）；README 环境要求见 docs/0-to-1-checklist.md"
        )
    return CheckResult("Python 版本", "ok", f"{ver_str} ({platform.python_implementation()})")


def check_core_deps():
    core_modules = [
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("aiohttp", "aiohttp"),
        ("pyyaml", "yaml"),
        ("bcrypt", "bcrypt"),
        ("python-jose", "jose"),
    ]
    missing = []
    for pkg, mod in core_modules:
        ok, err = _try_import(mod)
        if not ok:
            missing.append(pkg)

    if missing:
        return CheckResult(
            "核心依赖", "error",
            f"缺失: {', '.join(missing)}",
            f"pip install {' '.join(missing)}（或 pip install -e . 装最小集）"
        )
    return CheckResult("核心依赖", "ok", "全部已安装")


def check_optional_deps():
    optional = [
        ("esdk-obs-python", "obs", "OBS 对象存储"),
        ("pymysql", "pymysql", "MySQL 数据库"),
        ("DBUtils", "dbutils", "MySQL 连接池"),
        ("lark-oapi", "lark_oapi", "飞书 Bot"),
        ("paramiko", "paramiko", "SSH 远程执行"),
    ]
    results = []
    for pkg, mod, desc in optional:
        ok, _ = _try_import(mod)
        status = "ok" if ok else "warn"
        results.append(f"{pkg} ({desc}): {'已安装' if ok else '未安装（可选）'}")

    return CheckResult("可选依赖", "ok" if all(
        _try_import(m)[0] for _, m, _ in optional
    ) else "warn", "; ".join(results),
        "本地开发可安装 pip install -e .（最小集，不含 OBS/MySQL/飞书）")


def check_agent_cli():
    clis = ["opencode", "codearts", "atomcode"]
    found = []
    missing = []
    for cli in clis:
        path = shutil.which(cli)
        if path:
            found.append(f"{cli} ({path})")
        else:
            missing.append(cli)

    if found:
        return CheckResult("Agent CLI", "ok", f"已安装: {', '.join(found)}")
    return CheckResult(
        "Agent CLI", "warn",
        f"未安装任何 Agent CLI ({', '.join(missing)})",
        "npm install -g opencode 或 pip install codearts-cli 或 npm install -g @atomgit.com/atomcode（基于 Rust）"
    )


def check_port(host, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            result = s.connect_ex((host, port))
            return result == 0
    except Exception:
        return False


def check_ports():
    ports_to_check = [
        (3000, "主 API"),
        (8080, "Webhook (生产模式)"),
    ]
    occupied = []
    for port, desc in ports_to_check:
        if check_port("127.0.0.1", port):
            occupied.append(f"{port} ({desc})")

    if occupied:
        return CheckResult(
            "端口占用", "warn",
            f"端口已占用: {', '.join(occupied)}",
            "停止占用进程或修改 GRAPE_PORT 环境变量"
        )
    return CheckResult("端口占用", "ok", "3000/8080 均空闲")


def check_config_files():
    config_dir = os.path.join(_PROJECT_ROOT, "configs")
    env_path = os.path.join(_PROJECT_ROOT, ".env")

    issues = []

    if not os.path.exists(env_path):
        env_example = os.path.join(_PROJECT_ROOT, ".env.example")
        if os.path.exists(env_example):
            issues.append(".env 不存在（可从 .env.example 复制）")
        else:
            issues.append(".env 和 .env.example 均不存在")
    else:
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                f.read()
        except UnicodeDecodeError:
            issues.append(".env 文件包含非 UTF-8 字符（可能导致 GBK 环境崩溃）")

    required_configs = ["global-bot-token.json"]
    for cfg in required_configs:
        cfg_path = os.path.join(config_dir, cfg)
        example_path = os.path.join(config_dir, cfg.replace(".json", ".example.json"))
        if not os.path.exists(cfg_path):
            if os.path.exists(example_path):
                issues.append(f"configs/{cfg} 不存在（可从 {cfg.replace('.json', '.example.json')} 复制）")
            else:
                issues.append(f"configs/{cfg} 不存在")

    db_backend = os.path.join(config_dir, "db-backend.json")
    if not os.path.exists(db_backend):
        db_example = os.path.join(config_dir, "db-backend.example.json")
        if os.path.exists(db_example):
            issues.append("configs/db-backend.json 不存在（可从 db-backend.example.json 复制，默认 SQLite）")

    if issues:
        return CheckResult(
            "配置文件", "warn",
            "; ".join(issues),
            "按提示复制 .example 配置文件并填写实际值"
        )
    return CheckResult("配置文件", "ok", ".env 和关键配置文件就绪")


def check_database():
    backend = "sqlite"
    env_path = os.path.join(_PROJECT_ROOT, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("DEVOPS_DB_BACKEND="):
                        backend = line.split("=", 1)[1].strip()
                        break
        except Exception:
            pass

    db_cfg_path = os.path.join(_PROJECT_ROOT, "configs", "db-backend.json")
    if os.path.exists(db_cfg_path):
        try:
            with open(db_cfg_path, "r", encoding="utf-8") as f:
                db_cfg = json.load(f)
                backend = db_cfg.get("backend", backend)
        except Exception:
            pass

    if backend == "sqlite":
        db_path = os.path.join(_PROJECT_ROOT, "data", "sessions.db")
        if os.path.exists(db_path):
            return CheckResult("数据库", "ok", f"SQLite ({db_path})")
        return CheckResult("数据库", "ok", "SQLite (首次启动自动创建)")

    if backend == "mysql":
        ok, err = _try_import("pymysql")
        if not ok:
            return CheckResult(
                "数据库", "error",
                "MySQL 后端但 pymysql 未安装",
                "pip install pymysql DBUtils"
            )
        return CheckResult("数据库", "warn", "MySQL 后端，连通性需启动后验证")

    return CheckResult("数据库", "skip", f"未知后端: {backend}")


def check_env_encoding():
    env_path = os.path.join(_PROJECT_ROOT, ".env")
    if not os.path.exists(env_path):
        return CheckResult(".env 编码安全", "skip", ".env 不存在")

    try:
        with open(env_path, "r", encoding="utf-8") as f:
            content = f.read()
        if content.startswith("\ufeff"):
            return CheckResult(
                ".env 编码安全", "warn",
                "文件含 BOM 头",
                "用 UTF-8 无 BOM 重新保存"
            )
        return CheckResult(".env 编码安全", "ok", "UTF-8 编码正常")
    except UnicodeDecodeError:
        return CheckResult(
            ".env 编码安全", "error",
            "文件不是有效 UTF-8（Windows GBK 环境会崩溃）",
            "用文本编辑器以 UTF-8 编码重新保存 .env 文件"
        )


def check_data_dir():
    data_dir = os.path.join(_PROJECT_ROOT, "data")
    try:
        os.makedirs(data_dir, exist_ok=True)
        test_file = os.path.join(data_dir, ".doctor_test")
        with open(test_file, "w", encoding="utf-8") as f:
            f.write("test")
        os.remove(test_file)
        return CheckResult("data 目录", "ok", f"可读写 ({data_dir})")
    except PermissionError:
        return CheckResult(
            "data 目录", "error",
            f"无写入权限 ({data_dir})",
            "chmod 755 data 或检查目录属主"
        )
    except Exception as e:
        return CheckResult("data 目录", "error", f"异常: {e}")


def check_auto_detect_url():
    env_path = os.path.join(_PROJECT_ROOT, ".env")
    auto_detect = "true"

    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("GRAPE_AUTO_DETECT_URL="):
                        auto_detect = line.split("=", 1)[1].strip().lower()
                        break
        except Exception:
            pass

    auto_detect = os.environ.get("GRAPE_AUTO_DETECT_URL", auto_detect).lower()

    if auto_detect in ("0", "false", "no", "off"):
        return CheckResult("公网 IP 探测", "ok", "已关闭 (GRAPE_AUTO_DETECT_URL=false)，内网启动无等待")
    return CheckResult(
        "公网 IP 探测", "warn",
        "已开启（内网环境可能等待约 40s）",
        "内网环境在 .env 中设置 GRAPE_AUTO_DETECT_URL=false"
    )


FRONTEND_DIST_RELPATH = ("src", "api", *VUE_DIST_RELPATH)
FRONTEND_CONTENT_TYPES = (
    ("assets/css/app.css", ("text/css",)),
    ("viewjs/login-view.js", ("application/javascript", "text/javascript")),
)
FRONTEND_BUILD_FIX = f"{BUILD_COMMAND}（Node.js >= 18），然后重启服务"


def _probe_static_content_type(base_url, relpath, timeout=2.0):
    import urllib.error
    import urllib.request

    url = f"{base_url.rstrip('/')}/static-vue/{relpath}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return True, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return True, f"HTTP {e.code}"
    except Exception:
        return False, ""


def check_frontend_assets(project_root=None, base_url=None):
    root = project_root or _PROJECT_ROOT
    dist_dir = os.path.join(root, *FRONTEND_DIST_RELPATH)

    if not os.path.isdir(dist_dir):
        return CheckResult(
            "前端静态产物", "warn",
            "src/api/frontend/static-dist 缺失，/static-vue 不会挂载（CSS/JS 回落为 text/html）",
            FRONTEND_BUILD_FIX
        )

    missing = [rel for rel, _ in FRONTEND_CONTENT_TYPES
               if not os.path.isfile(os.path.join(dist_dir, rel))]
    if missing:
        return CheckResult(
            "前端静态产物", "error",
            f"构建产物缺件: {', '.join(missing)}",
            "重新构建：" + FRONTEND_BUILD_FIX
        )

    base = (base_url or os.environ.get("GRAPE_DOCTOR_BASE_URL")
            or f"http://127.0.0.1:{os.environ.get('GRAPE_PORT', '3000')}")
    mismatches = []
    reachable = False
    for rel, allowed in FRONTEND_CONTENT_TYPES:
        ok, content_type = _probe_static_content_type(base, rel)
        reachable = reachable or ok
        if ok and content_type.split(";")[0].strip().lower() not in allowed:
            mismatches.append(f"{rel} -> {content_type or '<empty>'}（期望 {' / '.join(allowed)}）")

    if mismatches:
        return CheckResult(
            "前端静态产物", "error",
            "Content-Type 不符: " + "; ".join(mismatches),
            "确认构建产物已生成并重启服务：" + FRONTEND_BUILD_FIX
        )
    if not reachable:
        return CheckResult(
            "前端静态产物", "skip",
            "构建产物完整；服务未运行，启动后可用本项复检 Content-Type"
        )
    return CheckResult(
        "前端静态产物", "ok",
        "Content-Type 正确: " + ", ".join(rel for rel, _ in FRONTEND_CONTENT_TYPES)
    )


def _pre_push_hook_path(root):
    try:
        r = subprocess.run(
            ["git", "-C", root, "rev-parse", "--git-path", "hooks"],
            check=False, capture_output=True, text=True, timeout=5)
    except Exception as e:
        return (os.path.join(root, ".git", "hooks", "pre-push"),
                f"解析 hooks 目录失败: {e.__class__.__name__}: {e}")
    if r.returncode == 0 and r.stdout.strip():
        hooks_dir = r.stdout.strip()
        if not os.path.isabs(hooks_dir):
            hooks_dir = os.path.join(root, hooks_dir)
        return os.path.join(hooks_dir, "pre-push"), ""
    detail = (r.stderr or r.stdout or "").strip()
    return (os.path.join(root, ".git", "hooks", "pre-push"),
            f"解析 hooks 目录失败（git rev-parse rc={r.returncode}）"
            + (f": {detail}" if detail else ""))


def _hook_template_version(hook_content):
    prefix = "# hook-template-version:"
    for line in hook_content.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def check_pre_push_hook(root=None):
    root = root or _PROJECT_ROOT
    try:
        from src.domains.runtime.engine.branch_guard import (
            HOOK_MARKER, HOOK_TEMPLATE_VERSION)
        from src.kernel.hook_deps import HOOK_RUNTIME_MODULES
    except Exception as e:
        return CheckResult(
            "pre-push 钩子", "warn",
            f"守卫模块不可导入: src.domains.runtime.engine.branch_guard "
            f"({e.__class__.__name__}: {e})",
            "请重装/升级 worker 发行包（scripts/install-worker.sh）补齐守卫模块后重试"
        )
    hook_path, path_error = _pre_push_hook_path(root)
    issues = []
    if path_error:
        issues.append(path_error)
    if not os.path.exists(hook_path):
        issues.append("未安装 grape 分支守卫钩子（首次建 issue worktree 时自动安装）")
    else:
        try:
            if not os.access(hook_path, os.X_OK):
                issues.append("钩子存在但不可执行（缺 +x）")
            with open(hook_path, "r", encoding="utf-8", errors="replace") as f:
                hook_content = f.read()
            if HOOK_MARKER not in hook_content:
                issues.append("pre-push 非 grape 分支守卫钩子（存在其它钩子）")
            else:
                version = _hook_template_version(hook_content)
                if not version:
                    issues.append(
                        f"钩子缺少模板版本标记（期望 {HOOK_TEMPLATE_VERSION}）")
                elif version != HOOK_TEMPLATE_VERSION:
                    issues.append(
                        f"钩子模板版本落后（当前 {version}，期望 {HOOK_TEMPLATE_VERSION}）")
        except OSError as e:
            issues.append(f"钩子读取失败 ({e.__class__.__name__}: {e})")
    missing = []
    for name in HOOK_RUNTIME_MODULES:
        ok, err = _try_import(name)
        if not ok:
            missing.append(f"{name} ({err})" if err else name)
    ok, alias_err = _try_import("src.lock")
    if not ok:
        missing.append("src.lock (旧钩子别名)"
                       + (f" ({alias_err})" if alias_err else ""))
    if missing:
        return CheckResult(
            "pre-push 钩子", "warn",
            f"守卫依赖缺失: {', '.join(missing)}",
            "请重装/升级 worker 发行包（scripts/install-worker.sh）补齐上述模块后重试"
        )
    if issues:
        return CheckResult("pre-push 钩子", "warn", "; ".join(issues),
                            "在任意 issue worktree 内执行一次 grape git push 触发钩子自愈安装")
    return CheckResult(
        "pre-push 钩子", "ok",
        f"钩子可执行，模板版本 {HOOK_TEMPLATE_VERSION}，守卫依赖闭包完整")


def run_all_checks():
    checks = [
        check_python_version(),
        check_core_deps(),
        check_optional_deps(),
        check_agent_cli(),
        check_ports(),
        check_config_files(),
        check_database(),
        check_env_encoding(),
        check_data_dir(),
        check_auto_detect_url(),
        check_frontend_assets(),
        check_pre_push_hook(),
    ]

    has_error = any(c.status == "error" for c in checks)
    has_warn = any(c.status == "warn" for c in checks)

    exit_code = 2 if has_error else (1 if has_warn else 0)
    return checks, exit_code


def main():
    print("=" * 60)
    print("  Grape 安装环境自检 (doctor.py)")
    print(f"  平台: {platform.system()} {platform.machine()}")
    print(f"  Python: {sys.version.split()[0]}")
    print(f"  项目根: {_PROJECT_ROOT}")
    print("=" * 60)
    print()

    checks, exit_code = run_all_checks()

    for c in checks:
        print(c)
    print()

    ok_count = sum(1 for c in checks if c.status == "ok")
    warn_count = sum(1 for c in checks if c.status == "warn")
    error_count = sum(1 for c in checks if c.status == "error")
    skip_count = sum(1 for c in checks if c.status == "skip")

    print("-" * 60)
    print(f"  汇总: {ok_count} 通过, {warn_count} 警告, {error_count} 错误, {skip_count} 跳过")

    if exit_code == 0:
        print("  ✅ 环境检查全部通过，可以启动 Grape！")
    elif exit_code == 1:
        print("  ⚠️  有警告项，建议修复后启动（不影响基本运行）。")
    else:
        print("  ❌ 有错误项，必须修复后才能正常启动。")

    print()
    print("  启动命令:")
    print("    python -m src.api.run --dev    # 开发模式")
    print("    python -m src.api.run          # 生产模式")
    print()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
