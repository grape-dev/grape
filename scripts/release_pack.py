#!/usr/bin/env python3
"""发布打包脚本。

发布门禁子进程超时统一使用环境变量 GRAPE_PACK_RELEASE_GATE_TIMEOUT（默认 300 秒），
覆盖 Python 解释器探测、验证 venv 创建、离线 wheel 安装与 worker venv-entry doctor 自检；
目标发布机尚无实测 p95/p99，保留既有默认值并支持部署侧按环境覆盖。
"""
import hashlib, os, re, subprocess, sys, tarfile, io, shutil, datetime, gzip, json, tempfile

ROOT = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.contracts.registry_files import (
    CONTRACTS_REQUIRED_FILES,
    REQUIRED_RELEASED_GLOB,
)
from scripts.check_shell_inline_handlers import collect_missing as _collect_inline_missing

RELEASE_GATE_SUBPROCESS_TIMEOUT = int(
    os.environ.get("GRAPE_PACK_RELEASE_GATE_TIMEOUT", "300"))


def collect_inline_handler_missing(root=ROOT):
    """出包断言入口：返回壳页 onclick app.* 与 app.js 导出表的缺失符号清单。"""
    return _collect_inline_missing(root)


def _normalized_dist_name(name):
    return re.sub(r"[-_.]+", "-", name or "").strip().lower()


def _venv_site_package_dirs(venv_dir):
    dirs = []
    seen = set()
    for base in ("lib", "lib64"):
        root = os.path.join(venv_dir, base)
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            m = re.match(r"^python(\d+\.\d+)$", entry)
            if not m:
                continue
            sp = os.path.join(root, entry, "site-packages")
            if not os.path.isdir(sp):
                continue
            real = os.path.realpath(sp)
            if real in seen:
                continue
            seen.add(real)
            dirs.append((m.group(1), sp))
    return dirs


def _grape_dist_inventory(venv_dir):
    dists = []
    entry_owners = []
    for py_ver, sp in _venv_site_package_dirs(venv_dir):
        for name in sorted(os.listdir(sp)):
            if not name.endswith(".dist-info"):
                continue
            dist_dir = os.path.join(sp, name)
            meta = os.path.join(dist_dir, "METADATA")
            dist_name = ""
            dist_version = ""
            if os.path.isfile(meta):
                with open(meta, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        low = line.lower()
                        if low.startswith("name:") and not dist_name:
                            dist_name = line.split(":", 1)[1].strip()
                        elif low.startswith("version:") and not dist_version:
                            dist_version = line.split(":", 1)[1].strip()
                        if dist_name and dist_version:
                            break
            norm = _normalized_dist_name(dist_name)
            owns = False
            ep = os.path.join(dist_dir, "entry_points.txt")
            if os.path.isfile(ep):
                section = ""
                with open(ep, encoding="utf-8", errors="replace") as f:
                    for raw in f:
                        line = raw.strip()
                        if line.startswith("[") and line.endswith("]"):
                            section = line[1:-1].strip().lower()
                            continue
                        if section == "console_scripts" and "=" in line:
                            key = _normalized_dist_name(line.split("=", 1)[0].strip())
                            if key == "grape":
                                owns = True
            if norm in ("grape", "grape-cli") or owns:
                dists.append({
                    "name": dist_name,
                    "normalized": norm,
                    "version": dist_version,
                    "python": py_ver,
                    "path": dist_dir,
                    "owns_grape_entry": owns,
                })
            if owns:
                entry_owners.append((dist_name, dist_version, py_ver))
    return dists, entry_owners


def check_worker_venv_entry(venv_dir, timeout=None):
    failures = []
    if timeout is None:
        timeout = RELEASE_GATE_SUBPROCESS_TIMEOUT
    if not venv_dir or not os.path.isdir(venv_dir):
        return [f"venv 目录不存在: {venv_dir}"]
    dists, owners = _grape_dist_inventory(venv_dir)
    grape_dists = [d for d in dists if d["normalized"] in ("grape", "grape-cli")]
    if len(grape_dists) != 1:
        found = ", ".join(
            f"{d['name'] or '?'} {d['version'] or '?'} (python{d['python']})" for d in grape_dists
        ) or "无"
        failures.append(f"grape 发行版数量异常（应为 1 个 grape-cli）: {found}")
    elif grape_dists[0]["normalized"] != "grape-cli":
        failures.append(
            f"仅存在非 grape-cli 发行版: {grape_dists[0]['name']} {grape_dists[0]['version']}"
        )
    if len(owners) != 1:
        found = ", ".join(f"{n} {v} (python{p})" for n, v, p in owners) or "无"
        failures.append(f"grape 入口 console script 归属数量异常（应为 1）: {found}")
    elif _normalized_dist_name(owners[0][0]) != "grape-cli":
        failures.append(f"grape 入口归属非 grape-cli 发行版: {owners[0][0]} {owners[0][1]}")
    grape = os.path.join(venv_dir, "bin", "grape")
    if not os.path.isfile(grape) or not os.access(grape, os.X_OK):
        failures.append(f"grape 入口不可执行: {grape}")
    else:
        env = dict(os.environ)
        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        env["PATH"] = os.path.join(venv_dir, "bin") + os.pathsep + env.get("PATH", "")
        proc = None
        try:
            proc = subprocess.run(
                [grape, "doctor", "--json-out"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except Exception as e:
            failures.append(f"grape doctor 执行失败: {e}")
        if proc is not None:
            obj = None
            try:
                obj = json.loads(proc.stdout or "")
            except Exception:
                obj = None
            if not isinstance(obj, dict) or not isinstance(obj.get("data"), list):
                excerpt = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()[:240]
                failures.append(
                    f"grape doctor --json-out 输出不符合 0.4.x 信封契约（rc={proc.returncode}）: {excerpt}"
                )
            else:
                entry = next(
                    (x for x in obj["data"] if isinstance(x, dict) and x.get("name") == "venv-entry"),
                    None,
                )
                if entry is None:
                    failures.append("grape doctor 输出缺少 venv-entry 项")
                else:
                    status = str(entry.get("status", ""))
                    detail = str(entry.get("detail", ""))
                    hint = str(entry.get("hint", ""))
                    if status != "OK":
                        msg = f"grape doctor venv-entry status={status}: {detail}"
                        if hint:
                            msg += f" | hint: {hint}"
                        failures.append(msg)
    return failures


def assert_worker_venv_entry(venv_dir, timeout=None):
    failures = check_worker_venv_entry(venv_dir, timeout=timeout)
    if failures:
        print(f"[pack] FAIL 发布门禁 worker venv-entry 断言未通过: {venv_dir}")
        for msg in failures:
            print(f"  - {msg}")
        print("  hint: 重建干净 venv 仅安装 grape-cli，卸载 legacy grape 并清理非当前 pythonX.Y 树后重试")
        raise SystemExit(1)
    print(f"[pack] OK 发布门禁 worker venv-entry 断言通过: {venv_dir}")
    return True


def _resolve_release_python():
    override = os.environ.get("GRAPE_RELEASE_PYTHON", "").strip()
    candidates = [override] if override else ["python3.12", sys.executable]
    for cand in candidates:
        if not cand:
            continue
        path = cand if os.path.sep in cand else (shutil.which(cand) or "")
        if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
            continue
        try:
            r = subprocess.run(
                [path, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                capture_output=True,
                text=True,
                timeout=RELEASE_GATE_SUBPROCESS_TIMEOUT,
            )
        except Exception:
            continue
        if r.returncode == 0 and r.stdout.strip() == "3.12":
            return path
        if override and r.returncode == 0:
            print(f"[pack] FAIL 发布门禁：GRAPE_RELEASE_PYTHON={path} 版本为 {r.stdout.strip()}，要求 3.12")
            print("  hint: 将 GRAPE_RELEASE_PYTHON 指向 Python 3.12 解释器路径后重试")
            raise SystemExit(1)
    print("[pack] FAIL 发布门禁：未找到 Python 3.12 解释器构建 worker 验证 venv")
    print("  hint: 安装 python3.12（含 python3.12-venv），或设置 GRAPE_RELEASE_PYTHON=/path/to/python3.12")
    raise SystemExit(1)


def _prepare_release_grape_wheel():
    from src.kernel import worker_package as wp
    from src.kernel.cli_version import GRAPE_CLI_MIN_VERSION, version_below
    whl_dir = wp.ensure_wheels("3.12")
    wp.ensure_grape_cli_wheel(whl_dir)
    grape_wheels = sorted(wp.grape_wheel_files(whl_dir))
    legacy = [f for f in grape_wheels if f.split("-", 1)[0].lower() == "grape"]
    if legacy:
        print(f"[pack] FAIL 发布门禁：wheels 集合含 legacy grape 发行包轮子: {', '.join(legacy)}")
        print(f"  hint: 删除 {whl_dir} 下 legacy grape-*.whl，仅保留 grape_cli-*.whl 后重试")
        raise SystemExit(1)
    cli = [f for f in grape_wheels if f.split("-", 1)[0].lower() == "grape_cli"]
    if not cli:
        print(f"[pack] FAIL 发布门禁：wheels 集合缺少 grape_cli 轮子（{whl_dir}）")
        print("  hint: 重新构建 worker 包以生成 grape_cli wheel（检查 grape-cli 仓库可达）后重试")
        raise SystemExit(1)
    eligible = []
    for f in cli:
        ver = wp.wheel_version(f)
        if ver is None or version_below(ver, GRAPE_CLI_MIN_VERSION):
            continue
        eligible.append((ver, f))
    if not eligible:
        floor = ".".join(str(x) for x in GRAPE_CLI_MIN_VERSION)
        print(f"[pack] FAIL 发布门禁：grape_cli 轮子版本低于下限 {floor}: {', '.join(cli)}")
        print(f"  hint: 升级 grape-cli 并重新生成 >= {floor} 的 grape_cli wheel 后重试")
        raise SystemExit(1)
    eligible.sort()
    return whl_dir, eligible[-1][1]


def run_release_worker_venv_gate():
    py = _resolve_release_python()
    whl_dir, wheel = _prepare_release_grape_wheel()
    tmp = tempfile.mkdtemp(prefix="grape-release-venv-")
    venv_dir = os.path.join(tmp, "venv")
    try:
        r = subprocess.run(
            [py, "-m", "venv", venv_dir],
            capture_output=True,
            text=True,
            timeout=RELEASE_GATE_SUBPROCESS_TIMEOUT,
        )
        if r.returncode != 0:
            print(f"[pack] FAIL 发布门禁：Python 3.12 验证 venv 构建失败: {r.stderr.strip()[-300:]}")
            print("  hint: 安装 python3.12-venv（ensurepip/venv 模块）后重试")
            raise SystemExit(1)
        pip = os.path.join(venv_dir, "bin", "pip")
        r = subprocess.run(
            [pip, "install", "--quiet", "--no-index", "--find-links", whl_dir, os.path.join(whl_dir, wheel)],
            capture_output=True,
            text=True,
            timeout=RELEASE_GATE_SUBPROCESS_TIMEOUT,
        )
        if r.returncode != 0:
            print(f"[pack] FAIL 发布门禁：grape_cli 轮子离线安装失败: {r.stderr.strip()[-400:]}")
            print(f"  hint: 检查 wheels 集合 ({whl_dir}) 是否包含 grape_cli 及完整依赖轮子")
            raise SystemExit(1)
        assert_worker_venv_entry(venv_dir)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


OUT_DIR = os.environ.get(
    "GRAPE_RELEASE_OUT_DIR",
    os.path.abspath(os.path.join(ROOT, os.pardir, "grape-release-out")),
)
BUCKET = "obs-grape-release"
PREFIX = "release"

SKILLS_REPO = os.environ.get("GRAPE_SKILLS_ROOT", "/opt/grape-skills")
TEMPLATE_REPO = os.environ.get("GRAPE_TEMPLATE_ROOT", "/opt/grape-template")


def _sql_escape_str(v):
    return str(v).replace("\\", "\\\\").replace("'", "\\'")

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def add_to_tar(tar, src_path, arcname):
    tar.add(src_path, arcname=arcname, filter=_tar_filter)

def _tar_filter(ti):
    if "__pycache__" in ti.name or ti.name.endswith(".pyc"):
        return None
    if ".git" in ti.name:
        return None
    if ".venv" in ti.name:
        return None
    if "/node_modules/" in ti.name or ti.name.endswith("/node_modules"):
        return None
    if ti.name.endswith("help/api/openapi.json"):
        return None
    return ti

def make_subtar_gz(src_dir_or_files, out_path, base_dir=""):
    with tarfile.open(out_path, "w:gz") as tar:
        if isinstance(src_dir_or_files, str):
            for item in os.listdir(src_dir_or_files):
                s = os.path.join(src_dir_or_files, item)
                a = os.path.join(base_dir, item) if base_dir else item
                tar.add(s, arcname=a, filter=_tar_filter)
        elif isinstance(src_dir_or_files, list):
            for s, a in src_dir_or_files:
                tar.add(s, arcname=a, filter=_tar_filter)




def assert_contracts_ready(root=ROOT):
    missing = [rel for rel in CONTRACTS_REQUIRED_FILES
               if not os.path.isfile(os.path.join(root, rel))]
    released_dir = os.path.join(root, "contracts", "released")
    released = ([n for n in os.listdir(released_dir) if n.endswith(".json")]
                if os.path.isdir(released_dir) else [])
    if not released:
        missing.append(REQUIRED_RELEASED_GLOB)
    if missing:
        print("[FATAL] 缺少契约登记表产物（后端将无法渲染 /openapi.json）：")
        for rel in missing:
            print(f"        {rel}")
        print("        请确认发布基线携带完整 contracts/（如 arch-weekly-11-ljt），"
              "或从代码仓同步 contracts/ 后重新打包。")
        sys.exit(1)


def _backend_file_items():
    items = []
    packaging_dir = os.path.join(ROOT, "packaging")
    if os.path.isdir(packaging_dir):
        items.append((packaging_dir, "packaging"))
    for rf in ("requirements.txt", "requirements-worker.txt"):
        p = os.path.join(ROOT, rf)
        if os.path.isfile(p):
            items.append((p, rf))
    items.append((os.path.join(ROOT, "src"), "src"))
    scripts_dir = os.path.join(ROOT, "scripts")
    if os.path.isdir(scripts_dir):
        items.append((scripts_dir, "scripts"))
    help_dir = os.path.join(ROOT, "help")
    if os.path.isdir(help_dir):
        items.append((help_dir, "help"))
    contracts_dir = os.path.join(ROOT, "contracts")
    if os.path.isdir(contracts_dir):
        items.append((contracts_dir, "contracts"))
    for rf in ["pyproject.toml", "Makefile",
               "README.md", "README.zh.md", ".gitignore"]:
        p = os.path.join(ROOT, rf)
        if os.path.isfile(p):
            items.append((p, rf))
    deploy_dir = os.path.join(ROOT, "deploy")
    if os.path.isdir(deploy_dir):
        items.append((deploy_dir, "deploy"))
    config_keep = [
        "agent-description.json", "agent-skill-mapping.json",
        "skill-description.json", "project-templates.json", "pipelines.json",
        "db-backend.example.json", "global-bot-token.example.json",
        "login-whitelist.example.json", "engine-selection.example.json",
        "server-config.example.json",
        "security.example.json", "oauth-providers.example.json", "email.example.json",
    ]
    for cf in config_keep:
        p = os.path.join(ROOT, "configs", cf)
        if os.path.isfile(p):
            items.append((p, f"configs/{cf}"))
    pt = os.path.join(ROOT, "pyproject.toml")
    if os.path.isfile(pt):
        items.append((pt, "pyproject.toml"))
    df = os.path.join(ROOT, "deploy", "Dockerfile")
    if os.path.isfile(df):
        items.append((df, "Dockerfile"))
    return items


def pack_backend(ts):
    out = os.path.join(OUT_DIR, f"staging/backend/grape-backend-{ts}.tar.gz")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    packaging_dir = os.path.join(ROOT, "packaging")
    _legacy_required = [
        "legacy-entry-src/runtime/__init__.py",
        "legacy-entry-src/runtime/agent.py",
        "legacy-entry-src/runtime/cloud_worker.py",
        "legacy-entry-src/lock.py",
    ]
    if not os.path.isdir(packaging_dir):
        print(f"[FATAL] 缺少 packaging/ 目录：{packaging_dir}")
        print("        该目录承载 worker 安装包的 legacy 入口 shim，缺它 GET /api/runtime/grape-worker.tar.gz 会 500")
        sys.exit(1)
    _missing = [f for f in _legacy_required if not os.path.isfile(os.path.join(packaging_dir, f))]
    if _missing:
        print(f"[FATAL] packaging/ 缺 {len(_missing)} 个 legacy 入口 shim 源：")
        for f in _missing:
            print(f"        packaging/{f}")
        sys.exit(1)
    dist_index = os.path.join(ROOT, "src", "api", "frontend", "static-dist", "index.html")
    if not os.path.isfile(dist_index):
        print("[FATAL] 缺少 Vue 前端构建产物: src/api/frontend/static-dist/index.html")
        print("        打包前请先构建：cd src/api/frontend/app && npm ci && npm run build")
        sys.exit(1)
    dist_root = os.path.join(ROOT, "src", "api", "frontend", "static-dist")
    shell_index = os.path.join(ROOT, "src", "api", "frontend", "shell", "index.html")
    if os.path.isfile(shell_index):
        with open(shell_index, encoding="utf-8") as fh:
            refs = set(re.findall(r'(?:src|href)="(/static-vue/[^"?]+)', fh.read()))
        missing = sorted(r for r in refs
                         if not os.path.isfile(os.path.join(dist_root, r[len("/static-vue/"):])))
        if missing:
            print(f"[FATAL] static-dist 缺 {len(missing)} 个被 shell 引用的产物（构建过期）：")
            for r in missing[:10]:
                print(f"        {r}")
            print("        请重新构建：cd src/api/frontend/app && npm ci && npm run build")
            sys.exit(1)
    shell_dist_api = os.path.join(ROOT, "src", "api", "frontend", "shell-dist", "js", "api.js")
    if not os.path.isfile(shell_dist_api):
        print("[FATAL] 缺少 legacy shell js 转译产物: src/api/frontend/shell-dist/js/api.js")
        print("        打包前请先构建：cd src/api/frontend/app && npm ci && npm run build")
        sys.exit(1)
    gate = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "verify_frontend_release.py")],
        cwd=ROOT, capture_output=True, text=True,
        timeout=RELEASE_GATE_SUBPROCESS_TIMEOUT)
    if gate.returncode != 0:
        print(f"[FATAL] 前端发布门禁未通过（exit={gate.returncode}）：")
        print(gate.stdout.strip())
        if gate.stderr.strip():
            print(gate.stderr.strip())
    shell_dist_app = os.path.join(ROOT, "src", "api", "frontend", "shell-dist", "js", "app.js")
    if not os.path.isfile(shell_dist_app):
        print("[FATAL] 缺少 legacy shell js 转译产物: src/api/frontend/shell-dist/js/app.js")
        print("        （api.js 哨兵在场但 app.js 缺件 = 半套产物，禁止出包；请同源重建）")
        sys.exit(1)
    _inline_missing = collect_inline_handler_missing(ROOT)
    if _inline_missing:
        print(f"[FATAL] 壳页内联 handler 引用的 app.* 不在 app.js 导出表（{len(_inline_missing)} 项，发布产物错配）：")
        for item in _inline_missing[:10]:
            print(f"        {item}")
        print("        html 与 app.js 产物非同批构建（Issue #5404 形态）：请同源重建"
              "（cd src/api/frontend/app && npm ci && npm run build）后重试，禁止只发 html。")
        sys.exit(1)
    assert_contracts_ready(ROOT)
    make_subtar_gz(_backend_file_items(), out)
    return out

SEED_TABLES = [
    "admin_users", "admin_roles", "admin_permission_menus", "admin_role_menu_rel",
    "agent_type", "skill", "event_route_config", "global_im_bot_config",
    "flyway_schema_history",
    "scene_category", "skill_category", "agent_type_runtime_pool",
    "featured_templates",
]

def _parse_dsn(dsn):
    from urllib.parse import unquote
    m = re.match(r"^mysql(?:\+pymysql)?://([^:/@]+)(?::([^@]*))?@([^:/]+)(?::(\d+))?/([^?/]+)", dsn or "")
    if not m:
        raise ValueError(f"无法解析 DSN（期望 mysql+pymysql://user:pass@host:3306/db）：{dsn!r}")
    user, password, host, port, database = m.groups()
    return {
        "host": host,
        "port": int(port or 3306),
        "user": unquote(user),
        "password": unquote(password or ""),
        "database": database,
    }

DB_CONNECT_TIMEOUT = int(os.environ.get("GRAPE_PACK_DB_CONNECT_TIMEOUT", "10"))

def _ownership_map():
    p = os.path.join(ROOT, "configs", "table_ownership.json")
    if not os.path.isfile(p):
        return {}
    try:
        return json.load(open(p)).get("tables", {}) or {}
    except Exception as e:
        print(f"[WARN] table_ownership.json 解析失败（按 mgmt 归属处理）：{e}")
        return {}

def _seed_tables_for(dom, ownership):
    return [t for t in SEED_TABLES if ownership.get(t, "mgmt") == dom]

def _mask_host(h):
    parts = str(h).split(".")
    return parts[0] + ".x.x.x" if len(parts) == 4 else "***"

def _three_db_cfgs():
    cfgs = {}
    for dom in ("mgmt", "runtime", "insight"):
        dsn = os.environ.get(f"GRAPE_DSN_{dom.upper()}", "").strip()
        if dsn:
            cfg = _parse_dsn(dsn)
            cfg["domain"] = dom
            cfg["database"] = os.environ.get(f"GRAPE_DB_NAME_{dom.upper()}", cfg["database"]) or cfg["database"]
            cfgs[dom] = cfg
    return cfgs

def _export_domain(cfg, out, ts, seed_tables, meta_seed=False, views_out=None):
    os.makedirs(os.path.dirname(out), exist_ok=True)
    host, port = cfg.get("host", "127.0.0.1"), int(cfg.get("port", 3306))
    user, password = cfg.get("user", "root"), cfg.get("password", "")
    database = cfg.get("database") or cfg.get("name") or "grape-dev-db"
    domain = cfg.get("domain", "mgmt")

    import pymysql
    try:
        conn = pymysql.connect(host=host, port=port, user=user, password=password,
                               database=database, charset="utf8mb4", connect_timeout=DB_CONNECT_TIMEOUT)
    except Exception as e:
        print(f"[FATAL] {domain} 域连不上 MySQL: {user}@{host}:{port}/{database} -> {e}")
        sys.exit(1)
    cur = conn.cursor()

    if seed_tables is None:
        seed_tables = []
    schema_only_tables = [
        "user_accounts", "user_credentials", "runtime_credentials", "managed_repos",
        "oauth_states", "repo_platform_tokens", "user_vms", "user_vm_repos",
        "unified_user_mapping", "repo_im_group_binding",
        "grape_accounts", "external_identities",
        "api_tokens", "session_api_tokens", "grape_t_task_proxy_tokens",
        "verification_codes", "login_failures", "exchange_codes",
        "grape_t_user_llm_credentials", "user_repos",
    ]
    runtime_tables = [
        "events", "event_thread", "event_skipped", "agent_tasks", "agent_runtimes",
        "task_messages", "issue_state", "devops_agent_runtime_binding",
        "devops_agent_session", "issue_agent_session", "chat_conversations",
        "chat_messages", "chat_agent_session", "agent_shared_knowledge",
        "bot_seen_messages", "backup_agent_runtimes_revoked_20260817",
        "backup_devops_agent_runtime_binding_20260817",
        "backup_devops_agent_runtime_binding_20260827_234600",
        "backup_devops_agent_session_20260817",
        "backup_runtime_credentials_revoked_20260817",
        "vod_conversations", "feishu_onboard_task",
        "admin_agent_alert", "admin_ai_chat_message", "admin_ai_chat_session",
        "admin_ai_history", "admin_ai_template", "admin_audit_log",
    ]
    schema_only_tables.append("engine_capabilities")
    schema_only_tables.append("agent_type_runtime_pool")


    lines = []
    lines.append(f"-- Grape Database Export {ts} (domain: {domain}, schema: {database})")
    lines.append(f"-- Generated: {datetime.datetime.now().isoformat()}")
    lines.append("SET FOREIGN_KEY_CHECKS=0;")
    lines.append("SET NAMES utf8mb4;")
    lines.append("")

    cur.execute("SHOW FULL TABLES WHERE Table_type='BASE TABLE'")
    db_tables = [r[0] for r in cur.fetchall()]
    cur.execute("SHOW FULL TABLES WHERE Table_type='VIEW'")
    db_views = [r[0] for r in cur.fetchall()]
    _known = list(seed_tables) + schema_only_tables + runtime_tables
    seen = set()
    all_tables = []
    for t in [t for t in _known if t in db_tables] + db_tables:
        if t not in seen:
            seen.add(t)
            all_tables.append(t)

    for t in all_tables:
        cur.execute(f"SHOW CREATE TABLE `{t}`")
        row = cur.fetchone()
        if row and row[1]:
            lines.append(f"-- Table: {t}")
            lines.append(f"DROP TABLE IF EXISTS `{t}`;")
            lines.append(row[1] + ";")
            lines.append("")
        if t in seed_tables:
            cur.execute(f"SELECT * FROM `{t}`")
            rows = cur.fetchall()
            if rows:
                cols = [d[0] for d in cur.description]
                col_str = ", ".join(f"`{c}`" for c in cols)
                for r in rows:
                    vals = []
                    for v in r:
                        if v is None:
                            vals.append("NULL")
                        elif isinstance(v, (int, float)):
                            vals.append(str(v))
                        elif isinstance(v, bytes):
                            vals.append(f"0x{v.hex()}")
                        else:
                            escaped = _sql_escape_str(v)
                            vals.append(f"'{escaped}'")
                    lines.append(f"INSERT INTO `{t}` ({col_str}) VALUES ({', '.join(vals)});")
                lines.append("")

    if meta_seed:
        try:
            _mode_defaults = {"execution_mode": "auto", "pipeline_mode": "plugin"}
            for _mk, _default in _mode_defaults.items():
                cur.execute("SELECT `value` FROM meta WHERE `key`=%s", (_mk,))
                _mr = cur.fetchone()
                _mv = (_mr[0] if _mr and _mr[0] else _default)
                _mv_escaped = _sql_escape_str(_mv)
                lines.append(f"INSERT INTO `meta` (`key`, `value`) VALUES ('{_mk}', '{_mv_escaped}');")
            lines.append("")
        except Exception as _me:
            pass

    lines.append("SET FOREIGN_KEY_CHECKS=1;")

    v_sql = None
    if views_out and db_views:
        vlines = [f"-- Grape View Export {ts} (domain: {domain}, schema: {database})",
                  "-- 导入建议：mysql -f（遇错继续）+ 重跑一次（幂等）；跨域视图互引时以 scripts/sync_domain_views.py 为准。",
                  "SET FOREIGN_KEY_CHECKS=0;",
                  "SET NAMES utf8mb4;", ""]
        for v in db_views:
            cur.execute(f"SHOW CREATE VIEW `{v}`")
            row = cur.fetchone()
            if row and row[1]:
                stmt = re.sub(r"DEFINER=`[^`]*`@`[^`]*`", "", row[1]).lstrip()
                vlines.append(f"DROP VIEW IF EXISTS `{v}`;")
                vlines.append(stmt + ";")
                vlines.append("")
        vlines.append("SET FOREIGN_KEY_CHECKS=1;")
        v_sql = "\n".join(vlines)
    conn.close()

    with gzip.open(out, "wb") as f:
        f.write("\n".join(lines).encode("utf-8"))
    if v_sql is not None:
        os.makedirs(os.path.dirname(views_out), exist_ok=True)
        with gzip.open(views_out, "wb") as f:
            f.write(v_sql.encode("utf-8"))
    return out, (views_out if v_sql is not None else None)

def pack_database(ts):
    os.makedirs(os.path.join(OUT_DIR, "staging/database"), exist_ok=True)
    three = _three_db_cfgs()
    if three:
        outs = []
        ownership = _ownership_map()
        for dom in ("mgmt", "runtime", "insight"):
            cfg = three.get(dom)
            if not cfg:
                print(f"[FATAL] 三库模式缺 {dom} 域 DSN（GRAPE_DSN_{dom.upper()}）——"
                      f"拒绝打出只带部分库的包；请 source /etc/grape/grape-3db.env")
                sys.exit(1)
            out = os.path.join(OUT_DIR, f"staging/database/grape-db-{ts}-{dom}.sql.gz")
            views_out = os.path.join(OUT_DIR, f"staging/database/grape-db-{ts}-{dom}-views.sql.gz")
            seeds = _seed_tables_for(dom, ownership)
            _, vfile = _export_domain(cfg, out, ts, seeds, meta_seed=(ownership.get("meta", "mgmt") == dom),
                                      views_out=views_out)
            outs.append(out)
            if vfile:
                outs.append(vfile)
            print(f"     {dom}: {cfg['user']}@{_mask_host(cfg['host'])}/{cfg['database']} "
                  f"-> {os.path.basename(out)} ({os.path.getsize(out) // 1024}KB)"
                  + (f" + views ({os.path.getsize(vfile) // 1024}KB)" if vfile else "")
                  + f"  种子表 {len(seeds)}")
        alias = os.path.join(OUT_DIR, f"staging/database/grape-db-{ts}.sql.gz")
        mgmt_dump = os.path.join(OUT_DIR, f"staging/database/grape-db-{ts}-mgmt.sql.gz")
        shutil.copyfile(mgmt_dump, alias)
        return [alias] + outs

    cfg_path = os.path.join(ROOT, "configs/db-backend.json")
    if not os.path.isfile(cfg_path):
        print(f"[FATAL] 既没有 GRAPE_DSN_* 三库 DSN，也没有 {cfg_path}")
        sys.exit(1)
    mysql = json.load(open(cfg_path)).get("mysql", {})
    cfg = {
        "host": mysql.get("host", "127.0.0.1"),
        "port": mysql.get("port", 3306),
        "user": mysql.get("user", "root"),
        "password": mysql.get("password", ""),
        "database": mysql.get("database", "grape-dev-db"),
        "domain": "mgmt",
    }
    out = os.path.join(OUT_DIR, f"staging/database/grape-db-{ts}.sql.gz")
    print("[WARN] 单库模式（未设置 GRAPE_DSN_MGMT/RUNTIME/INSIGHT）：只导出主库；"
          "2.3.x 三库部署请先 source /etc/grape/grape-3db.env 再打包")
    views_out = os.path.join(OUT_DIR, f"staging/database/grape-db-{ts}-views.sql.gz")
    _, vfile = _export_domain(cfg, out, ts, SEED_TABLES, meta_seed=True, views_out=views_out)
    return [out] + ([vfile] if vfile else [])

LOCAL_SKILL_DIRS = ("org",)


def _local_skill_items():
    items = []
    skills_root = os.path.join(ROOT, ".grape", "skills")
    for group in LOCAL_SKILL_DIRS:
        gdir = os.path.join(skills_root, group)
        if not os.path.isdir(gdir):
            continue
        for item in sorted(os.listdir(gdir)):
            s = os.path.join(gdir, item)
            if not os.path.isdir(s):
                continue
            items.append((s, os.path.join(".grape", "skills", group, item)))
    return items


def _skill_pack_items():
    skills_dir = os.path.join(SKILLS_REPO, "skills")
    scenes_dir = os.path.join(SKILLS_REPO, "scenes")
    items = []
    if os.path.isdir(skills_dir):
        for item in os.listdir(skills_dir):
            s = os.path.join(skills_dir, item)
            a = os.path.join(".grape", "skills", item)
            items.append((s, a))
    else:
        print(f"[WARN] skills 目录不存在 ({SKILLS_REPO}/skills)，仍打包仓库本地技能")
    if os.path.isdir(scenes_dir):
        for item in os.listdir(scenes_dir):
            s = os.path.join(scenes_dir, item)
            a = os.path.join("configs", "scenes", item)
            items.append((s, a))
    else:
        print(f"[WARN] scenes 目录不存在 ({SKILLS_REPO}/scenes)，仅打包 skills")
    items.extend(_local_skill_items())
    return items


def pack_skills(ts):
    out = os.path.join(OUT_DIR, f"staging/skills/grape-skills-{ts}.tar.gz")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    items = _skill_pack_items()
    if not items:
        print(f"[WARN] 无任何技能可打包（{SKILLS_REPO}/skills 与本地技能目录均缺失）")
        return None
    make_subtar_gz(items, out)
    return out

def pack_templates(ts):
    out = os.path.join(OUT_DIR, f"staging/templates/grape-templates-{ts}.tar.gz")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if not os.path.isdir(TEMPLATE_REPO):
        print(f"[WARN] template 目录不存在 ({TEMPLATE_REPO})，跳过")
        return None
    make_subtar_gz(TEMPLATE_REPO, out, base_dir="templates")
    return out

def pack_tools(ts):
    out = os.path.join(OUT_DIR, f"staging/tools/grape-toolkit-{ts}.tar.gz")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    items = []
    for f in tools_manifest_files():
        p = os.path.join(ROOT, f)
        if os.path.isfile(p):
            items.append((p, f))
        elif os.path.isdir(p):
            items.append((p, f))
    for d in ["src/kernel", "src/domains/runtime/agents", "src/domains/runtime/engine"]:
        p = os.path.join(ROOT, d)
        if os.path.isdir(p):
            items.append((p, d))
    pt = os.path.join(ROOT, "pyproject.toml")
    if os.path.isfile(pt):
        items.append((pt, "pyproject.toml"))
    iw = os.path.join(ROOT, "scripts/install-worker.sh")
    if os.path.isfile(iw):
        items.append((iw, "install-worker.sh"))
    make_subtar_gz(items, out)
    return out

def gen_install_md(ts, sub_pkgs):
    git_ver = ""
    try:
        r = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            git_ver = r.stdout.strip()
    except Exception:
        pass

    pkg_name = f"grape-system-{ts}.tar"
    obs_base = f"obs://obs-grape-release/{PREFIX}"

    md = f"""# Grape 系统安装指南 (agent 可读)

> 包版本: {ts} (git: {git_ver})
> 包名: {pkg_name}
> OBS 下载: {obs_base}/{pkg_name}

## 0. 前端产物纪律 (Issue #7036)

- 本包的壳页缓存键（`viewjs/*.js?v=`、注入 CSS `?v=`）为产物内容摘要（sha256 前 8 位），
  出包时已由 scripts/verify_frontend_release.py 门禁校验：键与产物绑定、产物 build_commit
  不旧于源码、产物目录无 `.bak-*` 残留。
- 发版机部署时禁止单文件替换 `static-dist/viewjs` 下发（同号两份 bundle 的根因）；
  任何手工备份必须移出 `static-dist/viewjs`（移到产物目录外），目录内残留 `.bak-*`
  会被下次门禁拦下。

## 1. 部署拓扑

Grape 是 Server-Worker 架构:

```
Grape Server (1 台, 部署全部服务端组件)
  ├── grape-main      (uvicorn src.api.main:app, :8000)
  ├── grape-webhook   (uvicorn src.api.run_webhook:app, :8080)
  ├── MySQL            (RDS 或本地, :3306)
  └── nginx            (:80/:443 TLS, 反代 main+webhook)

Remote Workers (N 台, 仅装 worker 运行时)
  └── runtime-agent   (python -m src.domains.runtime.engine.agent)

注: grape-admin 运营管理台为独立项目，单独部署
```

## 2. 前置条件

- OS: Linux aarch64/x86_64 (推荐 Huawei Cloud EulerOS/openEuler)
- Python: >= 3.10 (推荐 3.12, 用 uv 安装)
- MySQL: >= 8.0
- nginx (可选, 生产推荐)
- 工具: curl, git, uv (Python 包管理)
- Hermes Agent: `pip install hermes-agent[acp]` (含 ACP 支持, 装完 `hermes acp --check` 验证)

## 3. 安装步骤 (服务端)

### 3.1 下载解压

```bash
# 用 obsutil 下载 (桶私有, 需凭据)
obsutil cp {obs_base}/{pkg_name} .
# 或 wget (如果前缀已开放公网读)
# wget https://obs-grape-release.obs.cn-north-4.myhuaweicloud.com/{PREFIX}/{pkg_name}

tar xf {pkg_name}
cd grape-system-{ts}/
```

### 3.2 安装后端 (grape-main + grape-webhook)

```bash
# 解压后端子包
mkdir -p /opt/grape && cd /opt/grape
tar xzf /path/to/backend/grape-backend-{ts}.tar.gz

# Python 环境
curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.12
uv venv --python 3.12 --clear .venv
uv pip install --python .venv/bin/python3 -e ".[all]"

# 数据目录
mkdir -p data

# 配置 (复制 example, 填入真实凭据)
cp configs/db-backend.example.json configs/db-backend.json
cp configs/global-bot-token.example.json configs/global-bot-token.json
cp configs/login-whitelist.example.json configs/login-whitelist.json
# 账号体系（2026-10 重构后必须配置，缺省=开发模式默认密钥，生产不安全）:
cp configs/security.example.json configs/security.json
cp configs/oauth-providers.example.json configs/oauth-providers.json
cp configs/email.example.json configs/email.json
# 编辑以上文件:
#   - db-backend.json: MySQL 连接
#   - global-bot-token.json: GitCode/GitHub bot token + OAuth client 凭据
#   - security.json: env=production + JWT 密钥池 + 凭据加密密钥（生产必改，否则启动安全检查告警）
#   - oauth-providers.json: GitCode/GitHub OAuth client_id/secret（账号登录依赖）
#   - email.json: SMTP/Resend（注册邮箱验证码发送）
#   - login-whitelist.json: 登录白名单（按需）
```

### 3.3 导入数据库

```bash
# 解压数据库包
gunzip -k /path/to/database/grape-db-{ts}.sql.gz

# 建库
mysql -h<HOST> -u<USER> -p -e "CREATE DATABASE IF NOT EXISTS <DB> CHARACTER SET utf8mb4;"

# 导入
mysql -h<HOST> -u<USER> -p <DB> < grape-db-{ts}.sql
```

> **2.3.x 三库（mgmt/runtime/insight 分实例）**：包内可能另带
> `database/grape-db-{ts}-runtime.sql.gz` 与 `database/grape-db-{ts}-insight.sql.gz`，
> 分别导入 runtime 实例的 runtime 库、insight 实例的 insight 库；`grape-db-{ts}.sql.gz` 恒等于 mgmt 域。
> 各域种子数据按 `configs/table_ownership.json` 落到 owner 库（`skill`/`agent_type`/`scene_category`/
> `global_im_bot_config`/`agent_type_runtime_pool` 属 runtime，`meta` 运行模式键也在 runtime）。
> 三库 DSN 写进 `/etc/grape/grape-3db.env`。
>
> **含视图的域**（生产三库共 100+ 个跨域视图）另出一份 `database/grape-db-{ts}-<domain>-views.sql.gz`：
> 视图引用他域基表，**必须三份基表库全部导完之后再导对应的 views 文件**，建议用 `mysql -f`（遇错继续）
> 并重跑一遍（文件自身 `DROP VIEW IF EXISTS`，幂等），最终以 `information_schema.views` 计数核对；
> 跨域视图互相引用时以 `scripts/sync_domain_views.py` 重建为准。基表 dump 里不会出现 `DROP TABLE` 打在视图上的情况。

### 3.4 安装 Skills

```bash
# 解压 skills + scenes 到 grape 仓库根目录
cd /opt/grape
tar xzf /path/to/skills/grape-skills-{ts}.tar.gz
# .grape/skills/ 目录覆盖到 /opt/grape/.grape/skills/
# configs/scenes/ 目录覆盖到 /opt/grape/configs/scenes/
```

### 3.5 systemd 服务

```bash
# grape-main.service
cat > /etc/systemd/system/grape-main.service << 'EOF'
[Unit]
Description=Grape Main API
After=network.target

[Service]
User=root
WorkingDirectory=/opt/grape
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/etc/grape/grape.env
ExecStart=/opt/grape/.venv/bin/uvicorn src.api.main:app --host 0.0.0.0 --port 8000 --no-proxy-headers
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# grape-webhook.service
cat > /etc/systemd/system/grape-webhook.service << 'EOF'
[Unit]
Description=Grape Webhook
After=network.target

[Service]
User=root
WorkingDirectory=/opt/grape
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/etc/grape/grape.env
ExecStart=/opt/grape/.venv/bin/uvicorn src.api.run_webhook:app --host 0.0.0.0 --port 8080 --no-proxy-headers
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now grape-main grape-webhook
```

### 3.6 验证

```bash
curl -s http://127.0.0.1:8000/health    # {{"status":"ok"}}
curl -s http://127.0.0.1:8080/health    # {{"status":"ok","service":"webhook"}}
systemctl is-active grape-main grape-webhook
```

## 4. Worker 安装 (远程机器)

Worker 机只需安装运行时子包:

```bash
# 从主控一键安装 (推荐)
curl -fsSL https://<grape主控域名>/api/runtime/install | bash -s -- --token <rta_...> --server https://<grape主控域名>

# 或手动安装 tools 子包
tar xzf /path/to/tools/grape-toolkit-{ts}.tar.gz -C /opt/grape
cd /opt/grape
python3.12 -m venv .venv
.venv/bin/pip install aiohttp bcrypt click httpx
bash install-worker.sh --token <rta_...> --server https://<grape主控域名>
```

## 5. 包内容清单

| 子包 | 说明 | 部署位置 |
|------|------|----------|
| backend/grape-backend-{ts}.tar.gz | 后端代码(src/api + static) + contracts(契约登记表) + configs | /opt/grape/ |
| database/grape-db-{ts}.sql.gz | MySQL DDL + 种子数据（= mgmt 域） | MySQL |
| database/grape-db-{ts}-runtime.sql.gz / grape-db-{ts}-insight.sql.gz | 三库模式下的另两域（只导 DDL） | 各自实例 |
| skills/grape-skills-{ts}.tar.gz | 官方技能 (60+ skills) + 官方场景 (8 scenes，独立仓库) | /opt/grape/.grape/skills/ + /opt/grape/configs/scenes/ |
| templates/grape-templates-{ts}.tar.gz | 项目模板 (独立仓库) | /opt/grape/examples/ |
| tools/grape-toolkit-{ts}.tar.gz | worker 运行时 + 注册脚本 | /opt/grape/ (worker 机) |

注: admin 运营管理台 (grape-admin) 为独立项目，单独打包部署

## 6. 配置文件 (需现场填写, 不在包内)

| 文件 | 位置 | 说明 |
|------|------|------|
| db-backend.json | /opt/grape/configs/ | MySQL 连接信息 |
| global-bot-token.json | /opt/grape/configs/ | GitCode API token + webhook 配置 |
| login-whitelist.json | /opt/grape/configs/ | 登录白名单 |
| grape.env | /etc/grape/ | 环境变量 (模型 API key 等) |
| admin.env | /etc/grape/ | admin 后端配置 |
"""
    return md


def main():
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M")
    if len(sys.argv) > 1 and sys.argv[1] == "--ts":
        ts = sys.argv[2]

    skip_upload = "--skip-upload" in sys.argv
    prefix = "release"
    if "--prefix" in sys.argv:
        prefix = sys.argv[sys.argv.index("--prefix") + 1]

    print(f"[pack] 时间戳: {ts}")
    print(f"[pack] 前缀: {prefix}")
    print("[pack] 发布门禁：worker venv-entry 断言...")
    run_release_worker_venv_gate()
    os.makedirs(os.path.join(OUT_DIR, "staging"), exist_ok=True)

    print("[pack] 1/5 构建后端子包...")
    backend_pkg = pack_backend(ts)
    print(f"  -> {backend_pkg} ({os.path.getsize(backend_pkg) // 1024}KB)")

    print("[pack] 2/5 构建数据库子包...")
    db_pkg = pack_database(ts)
    for _db in (db_pkg if isinstance(db_pkg, (list, tuple)) else [db_pkg]):
        print(f"  -> {_db} ({os.path.getsize(_db) // 1024}KB)")

    print("[pack] 3/5 构建 skills 子包...")
    skills_pkg = pack_skills(ts)
    if skills_pkg:
        print(f"  -> {skills_pkg} ({os.path.getsize(skills_pkg) // 1024}KB)")

    print("[pack] 4/5 构建 templates 子包...")
    templates_pkg = pack_templates(ts)
    if templates_pkg:
        print(f"  -> {templates_pkg} ({os.path.getsize(templates_pkg) // 1024}KB)")

    print("[pack] 5/5 构建 worker toolkit 子包...")
    tools_pkg = pack_tools(ts)
    print(f"  -> {tools_pkg} ({os.path.getsize(tools_pkg) // 1024}KB)")

    sub_pkgs = {
        "backend": backend_pkg,
        "database": db_pkg,
        "skills": skills_pkg,
        "templates": templates_pkg,
        "tools": tools_pkg,
    }

    install_md = gen_install_md(ts, sub_pkgs)
    install_md_path = os.path.join(OUT_DIR, "staging", "INSTALL.md")
    with open(install_md_path, "w") as f:
        f.write(install_md)
    print(f"[pack] INSTALL.md -> {install_md_path}")

    pkg_name = f"grape-system-{ts}.tar"
    pkg_path = os.path.join(OUT_DIR, pkg_name)
    pkg_dir = f"grape-system-{ts}"

    print(f"[pack] 打包 {pkg_name}...")
    sha_lines = []
    with tarfile.open(pkg_path, "w") as tar:
        tar.add(install_md_path, arcname=f"{pkg_dir}/INSTALL.md")
        sha_lines.append(f"{sha256_file(install_md_path)}  {pkg_dir}/INSTALL.md")
        for subdir, pkg_file in sub_pkgs.items():
            pkg_files = pkg_file if isinstance(pkg_file, (list, tuple)) else [pkg_file]
            for _pf in pkg_files:
                if not (_pf and os.path.isfile(_pf)):
                    continue
                arcname = f"{pkg_dir}/{subdir}/{os.path.basename(_pf)}"
                tar.add(_pf, arcname=arcname)
                rel = f"{pkg_dir}/{subdir}/{os.path.basename(_pf)}"
                sha_lines.append(f"{sha256_file(_pf)}  {rel}")
        sha_content = "\n".join(sorted(sha_lines)) + "\n"
        sha_path = os.path.join(OUT_DIR, "staging", "SHA256SUMS")
        with open(sha_path, "w") as f:
            f.write(sha_content)
        tar.add(sha_path, arcname=f"{pkg_dir}/SHA256SUMS")

    pkg_size = os.path.getsize(pkg_path) // 1024 // 1024
    print(f"[pack] 产物: {pkg_path} ({pkg_size}MB)")

    print("[pack] 自检...")
    with tarfile.open(pkg_path) as tar:
        names = tar.getnames()
    _db_files = [p for p in (db_pkg if isinstance(db_pkg, (list, tuple)) else [db_pkg]) if p]
    _db_in_tar = [n for n in names if "/database/grape-db-" in n]
    _views_leak = []
    for _f in _db_files:
        if _f.endswith("-views.sql.gz"):
            continue
        try:
            with gzip.open(_f, "rb") as fh:
                if b" VIEW `" in fh.read():
                    _views_leak.append(os.path.basename(_f))
        except Exception:
            pass
    checks = {
        "INSTALL.md": any("INSTALL.md" in n for n in names),
        "database(files=%d/%d)" % (len(_db_in_tar), len(_db_files)): len(_db_in_tar) == len(_db_files) and len(_db_files) > 0,
        "db-base-only(no views mixed in)": not _views_leak,
        "SHA256SUMS": any("SHA256SUMS" in n for n in names),
        "backend": any("backend/" in n for n in names),
        "database": any("database/" in n for n in names),
        "skills": any("skills/" in n for n in names),
        "templates": any("templates/" in n for n in names),
        "tools": any("tools/" in n for n in names),
    }
    for k, v in checks.items():
        status = "OK" if v else "MISSING"
        print(f"  {k}: {status}")
    if not all(checks.values()):
        print("[pack] 自检失败! 缺少子包")
        sys.exit(1)
    print("[pack] 自检通过 ✓")

    if skip_upload:
        print("[pack] --skip-upload, 跳过上传")
        return

    print(f"[pack] 上传到 obs://obs-grape-release/{prefix}/{pkg_name}...")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from obs_credentials import release_obs_credentials
        _ak, _sk = release_obs_credentials()
    except RuntimeError as e:
        print(f"[pack] 上传凭据缺失，终止：\n{e}")
        sys.exit(1)
    r = subprocess.run([
        "obsutil", "cp", pkg_path,
        f"obs://obs-grape-release/{prefix}/{pkg_name}", "-f",
        f"-i={_ak}",
        f"-k={_sk}",
        "-e=obs.cn-north-4.myhuaweicloud.com",
    ], capture_output=True, text=True, timeout=300)
    if r.returncode == 0:
        print(f"[pack] 上传成功 ✓")
        print(f"[pack] 验证: obsutil ls obs://obs-grape-release/{prefix}/ -s")
    else:
        print(f"[pack] 上传失败: {r.stderr}")
        sys.exit(1)

def tools_manifest_files():
    _ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from src.kernel.worker_package import MANIFEST
    return [x for x in MANIFEST if x != "requirements-worker.txt"]


if __name__ == "__main__":
    main()
