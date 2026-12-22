"""Shared fixtures for all tests."""
from __future__ import annotations

import pytest
import os
import sys
import base64

# Ensure src/ is in path（唯一权威路径引导；pytest.ini pythonpath=src 兜底）
ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
# 测试目录自身入 path：tests/ 被按 domain 分目录后，共享 helper（mock_db 等）
# 仍以裸模块名 import；pytest prepend 模式只加用例所在子目录。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 测试库隔离：所有本地测试使用独立测试库，绝不触碰生产库 data/sessions.db
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")
# 测试强制 SQLite 后端：即使 configs/db-backend.json 或 .env 配了 mysql，测试也绝不连 RDS
# 使用 os.environ[...] = ... 强制覆盖（不使用 setdefault，防止 .env 已设置 mysql 时失效）
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
# 清除可能被 .env 设置的 MySQL 连接参数，防止 mysql_compat 误连生产库
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)
# 测试隔离工作区（config.WORKSPACE_DIR 解析优先级 env > 家目录 > 代码目录）
os.environ["DEVOPS_WORKSPACE_DIR"] = os.path.join(ROOT, "data", "test_workspaces")
# S112（obs-log-writer SIGSEGV 根治，S67 同族）：关掉主控日志落库的后台写线程。
# 根因链（faulthandler 两次实锤，基线 43%/分支 35% 同点崩）：多个测试以
# `with TestClient(app)` 触发 lifespan → install_master_logging() 启动
# obs-log-writer daemon 线程（每秒批量 ingest 写 session_manager.db）→ 后续
# 测试的换库 fixture close/重绑连接 → 在飞 DB 语句与 close 并发 → sqlite C 层
# UAF → SIGSEGV。测试直接同步调 lg.ingest() 的用例（test_obs_logs 全部）不依赖
# 该线程——OBS_LOG_DB=0 后 install_master_logging no-op，线程不启动，断言零影响。
os.environ["OBS_LOG_DB"] = "0"
# Issue #3750 同族：webhook 拒绝台账（grape_t_obs_webhook_rejects）的后台 writer 线程与上面的
# obs-log-writer 是同一失效形态——daemon 线程在测试进程里跨「换库 fixture close/重绑连接」
# 落库会在 sqlite C 层撞 UAF。测试统一走 sync 模式（同一 `_write_rows` SQL 出口同步落库，
# 断言零影响、行为等价），生产默认仍是有界队列 + 后台线程。
os.environ["OBS_WEBHOOK_REJECTS"] = "sync"
# Issue #3751 同族：runtime 凭据拒绝台账（grape_t_obs_runtime_credential_rejects）共用同一种写线程，
# 同一失效形态 → 测试同样走 sync 模式（同一 `write_rows` SQL 出口同步落库，行为等价）。
os.environ["OBS_RUNTIME_CRED_REJECTS"] = "sync"
# 单元测试沿用旧 log_audit 白名单路径，避免全量写接口测试额外落审计行；
# 生产默认开启由 audit_boot 负责，测试显式关闭。
os.environ["GRAPE_AUDIT_ENABLED"] = "0"
if not os.environ.get("GRAPE_DB_ENCRYPTION_KEY"):
    os.environ["GRAPE_DB_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()

# S106（孤儿 inode 根因修复）：删除残留测试库必须发生在"任何模块建立 db 连接之前"。
# 旧实现把删除放在 session fixture（_ensure_test_db）里——pytest 先收集/导入测试
# 模块（73 个模块 module-level `from src.kernel.session_manager import db` 已绑连接），
# 再删文件 → 已绑定连接写进被删文件的孤儿 inode；凡开新连接的代码（fresh
# sqlite3.connect / 新引擎）看到的是重建后的空库 → "no such table: skill" 型
# E 残留。conftest 导入期先于所有测试模块导入，在此删除即无孤儿窗口。
#
# D100 混跑序污染修复（2026-11-08 audit-hook 实锤）：pytest.main() 内嵌套启动
# （uc40_6 缝迁移用例）会创建新 Session 并**重新 exec 本模块**（assertion rewrite
# 层独立 loader，不受 sys.modules 缓存影响）→ 本删除段在内层再执行一次 →
# 删掉外层正在使用的测试库文件 → 外层后续新开连接的用例（n4 usage_log flush
# 的 fresh sqlite3.connect）拿到空库 → "no such table" 三连挂。守卫：嵌套
# 执行（GRAPE_PYTEST_NESTED=1）跳过删除——内层建库交给外层已初始化的库文件。
if not os.environ.get("GRAPE_PYTEST_NESTED"):
    for _suffix in ("", "-wal", "-shm"):
        try:
            os.remove(os.environ["DEVOPS_DB_PATH"] + _suffix)
        except OSError:
            pass

# 测试库重建必须在**任何模块 import src.kernel.session_manager 之前**完成。
# 反例（踩过）：把删除放在 session 级 fixture 里 → 收集阶段 test 模块已 module-level
# `from src.kernel.session_manager import db` 打开并持有旧 inode，随后删文件 → 之后所有
# init_database 建表都写进「已 unlink 的旧文件」，磁盘路径上是一个零表的空库。
# 结果：engine_wiring（自己 _connect(default_db_path()) 新开连接）看不到任何表，
# 表现为 `no such table: chat_agent_session / grape_t_channel_installation`。
# conftest.py 先于测试模块被 import，故此处删除是安全且唯一正确的时机。
# （QA 复审 C-2：此处曾有一段**无守卫**的重复删库——嵌套 pytest
# （GRAPE_PYTEST_NESTED=1，见 test_uc40）重新 exec conftest 时会把外层
# 正在使用的库文件 unlink，D100 混跑序污染复发；上方带守卫版本已覆盖
# 外层场景，重复段删除。）

# tests/api/playwright/*.py 是手工 E2E 脚本，不是 pytest 用例。
# 这些脚本在 import 期就启动浏览器并访问 localhost:3000，pytest 收集会直接执行。
# 手工运行方式：python tests/api/playwright/test_r12_fullscreen_zindex.py
collect_ignore_glob = ["api/playwright/*.py"]


@pytest.fixture(scope="session", autouse=True)
def _bind_kernel_ports(_ensure_test_db):
    """把 kernel 端口绑定到真实域实现（生产在进程启动时做同一件事）。

    src/kernel 只经 `src.kernel.ports.*` 触达域；未绑定即 PortNotBound。测试直接
    驱动 kernel 函数、不走应用启动，故在测试库就绪后统一绑定一次。端口按属性惰性
    解析，`patch("src.domains...")` 仍然生效。
    """
    from src.api.contracts_wiring import ensure_bound

    ensure_bound()
    yield


@pytest.fixture(scope="session", autouse=True)
def _ensure_test_db():
    """确保测试库存在且已初始化（创建表）。

    库文件的重建（删除历史残留）已上移到本文件模块级、import 期执行——必须早于任何
    测试模块 module-level 打开 src.kernel.session_manager.db，否则建表会落进被 unlink 的旧
    inode，磁盘路径上留下零表空库（详见模块顶部注释）。此处只负责建表。
    """
    # S106：文件删除已上移到 conftest 导入期（见上），此处只做建表初始化
    from src.api.db_setup import init_database
    init_database()
    # Issue #4224：测试库代表「已初始化完成的部署」——把 admin_pwd_initial 置 0，
    # 否则默认口令态会让所有 admin 接口 403 PASSWORD_CHANGE_REQUIRED，非本议题用例全红。
    # 受限态用例（tests/test_issue_4224_admin_pwd_initial_scope.py）自己显式置 1 并还原。
    from src.domains.mgmt.user.db import set_meta_value as _set_meta
    _set_meta("admin_pwd_initial", "0")  # set_meta_value 内部自带 db_lock
    yield


@pytest.fixture(scope="session", autouse=True)
def _ensure_help_page_generated(tmp_path_factory):
    """把 help/ markdown 渲染到临时目录，测试期绝不写回受控的 help.html。

    src/api/frontend/shell/help.html 是随仓库分发的生成物（已入仓、部署即用），
    test_help_directory.py / test_help_page_generation.py 直接读入仓文件作为确定输入。
    旧实现在测试前把渲染结果覆写回受控路径 —— 一旦 help/ 源与入仓产物有差异（或
    运行环境不同），就会把 coding/qa worktree 弄脏（`git status` 出现 M，Issue #5179）。
    这里改为生成到临时目录，仅验证生成器可运行，受控文件保持不变。
    """
    from src.kernel.help_page_gen import generate as _gen_help_page

    _tmp_out = tmp_path_factory.mktemp("help_page") / "help.html"
    _gen_help_page(out_path=_tmp_out)
    yield


@pytest.fixture(scope="function", autouse=True)
def _reset_db_path():
    """每个测试前重置 DEVOPS_DB_PATH。

    防止其他测试模块 import 时改 env 导致后续测试拿到错误路径。
    注意：不重绑 session_manager.db 连接——73 个模块在 module level 导入了 db，
    重绑 session_manager.db 不会更新它们的引用，反而导致写读不一致。
    依赖 _ensure_test_db session fixture 在 session 开始时用正确 env 初始化表。
    """
    _test_db = os.path.join(ROOT, "data", "test_sessions.db")
    os.environ["DEVOPS_DB_PATH"] = _test_db
    yield


@pytest.fixture(scope="function", autouse=True)
def _reset_schema_probe_cache():
    """清空 schema_probe 进程级列缓存的测试隔离（Issue #7715）。

    同一 pytest 进程内不同用例会各自建临时库/改表结构；缓存跨用例残留会让
    column_exists 读到上一用例的表结构。生产靠迁移/ALTER 入口失效，测试用
    例前后统一清空，避免顺序污染。
    """
    try:
        from src.domains.runtime import schema_probe
        schema_probe.clear_schema_cache()
    except Exception:
        yield
        return
    schema_probe.clear_schema_cache()
    yield
    schema_probe.clear_schema_cache()


@pytest.fixture(scope="function", autouse=True)
def _reset_user_attribution_cache():
    """每个测试前后清空归属解析的进程内正/负缓存（Issue #6125）。

    `issues_center._get_user_id_by_gitcode` 自带 TTL 缓存（负 60s / 正 300s）。同一
    pytest 进程里不同用例会对同一 (provider, login) 先 miss 后命中（或反之），
    缓存不复位会让「种子写入后应命中」的用例读到上一个用例的 miss —— 表现为随机红。
    """
    try:
        from src.domains.runtime.issues_center import clear_attribution_cache
    except Exception:  # noqa: BLE001 - import 失败的用例不需要缓存隔离
        yield
        return
    clear_attribution_cache()
    yield
    clear_attribution_cache()


@pytest.fixture(scope="function", autouse=True)
def _reset_pr_subscription_cache():
    """每个测试前后清空 PR 订阅伪卡片的进程内 TTL 缓存（30s）。

    `issues._query_pr_subscription_events` 结果按入参缓存 30s（列表页每次打开都调它，
    未缓存时整仓扫 #pr_% 事件是单点最大 CPU 消耗）。同一 pytest 进程里前一个用例
    已经缓存了某仓的卡片，后一个用例改了库里的 PR 轮次再断言就仍读到旧卡片 ——
    表现为「单跑绿、文件里跑红」。缓存不复位会让这类用例随机红。
    """
    try:
        from src.domains.runtime.routes.issues import _pr_sub_cache_clear
    except Exception:  # noqa: BLE001 - import 失败的用例不需要缓存隔离
        yield
        return
    _pr_sub_cache_clear()
    yield
    _pr_sub_cache_clear()


@pytest.fixture(scope="function", autouse=True)
def _reset_scene_cache():
    """每个测试前后清空场景节点进程内 TTL 缓存（Issue #7100 R1，60s）。

    缓存是进程级的，前一用例把某 (repo_key, scene_id) 的 nodes_json 缓存后，后一
    用例改了场景表/monkeypatch 访问器再断言就会读到旧节点。只清本模块，不改其它
    缓存口径；import 失败的用例不需要隔离。
    """
    try:
        from src.domains.runtime.pipeline import scene_cache
    except Exception:  # noqa: BLE001 - import 失败的用例不需要缓存隔离
        yield
        return
    scene_cache.invalidate_scene_cache()
    yield
    scene_cache.invalidate_scene_cache()


@pytest.fixture(autouse=True)
def _isolate_src_modules_and_env():
    """逐用例隔离 sys.modules 中的 src.* 与数据库环境变量。

    背景：部分用例直接改写 sys.modules["src"] / 注入 stub 模块（如 autopilot 通知、
    ACP 探测），或把 DEVOPS_DB_PATH 指向临时库；旧布局（tests 平铺）靠执行顺序侥幸通过。
    tests/ 按 domain 分目录后收集顺序变化，污染会外溢成后续用例的
    "No module named 'src.domains...'" / sqlite unable to open 采集错误。
    这里在每个用例前后快照并恢复，保证用例间互不影响。
    """
    import sys as _sys

    keys = ("DEVOPS_DB_PATH", "DEVOPS_DB_BACKEND")
    saved_mods = {k: v for k, v in list(_sys.modules.items())
                  if k == "src" or k.startswith("src.")}
    saved_env = {k: os.environ.get(k) for k in keys}
    yield
    for k in [k for k in list(_sys.modules) if k == "src" or k.startswith("src.")]:
        if k not in saved_mods:
            _gone = _sys.modules.pop(k, None)
            # Issue #1739 复跑：弹出用例内新建的模块后，父包上的同名属性必须
            # 一并清掉。否则 `from src.api import git_repo_api` 仍命中指向已弹出
            # 模块的旧属性（不在 sys.modules 里），随后 `from src.api.git_repo_api
            # import x` 又新建一个模块对象——patch.object 打在旧对象、被测函数
            # 来自新对象，monkeypatch 静默失效，用例会真的打到上游 API。
            _parent, _, _child = k.rpartition(".")
            _pkg = _sys.modules.get(_parent) if _parent else None
            if _pkg is not None and getattr(_pkg, _child, None) is _gone:
                try:
                    delattr(_pkg, _child)
                except Exception:  # noqa: BLE001 - 只读包/属性别名时忽略
                    pass
    # 根因补偿（#1811/#1745 实测）：上面逐键清 attr 只覆盖「本用例新建且父包仍是同一
    # 对象」的情形；若父包自身也被重建，残留属性仍会指向不在 sys.modules 的模块对象，
    # 导致下一个用例的字符串式 monkeypatch 打在陈旧副本上（补丁对被重导入的函数无效）。
    # 收尾时对全部 src.* 包做一次同口径清扫：属性指向的模块名不在 sys.modules 或
    # 已非同一对象 → 清属性。只清属性，不动 sys.modules 与断言口径。
    import types as _types
    for _pname, _pkg in list(_sys.modules.items()):
        if not (_pname == "src" or _pname.startswith("src.")):
            continue
        _ns = getattr(_pkg, "__dict__", None)
        if not isinstance(_ns, dict):
            continue
        for _attr, _val in list(_ns.items()):
            if _attr.startswith("__") or not isinstance(_val, _types.ModuleType):
                continue
            _modname = getattr(_val, "__name__", "") or ""
            if _modname and _modname != _pname and _sys.modules.get(_modname) is not _val:
                try:
                    delattr(_pkg, _attr)
                except Exception:  # noqa: BLE001 - 只读包/属性别名时忽略
                    pass
    _sys.modules.update(saved_mods)
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def _reset_gsb_lb_state():
    """GSB 负载均衡的进程级缓存/轮询游标在用例之间必须重置（否则用例互相污染）。"""
    try:
        from src.kernel.gsb import client as _gsb_client
        from src.kernel.gsb.client import reset_instance_cache

        _gsb_client._RR_CURSOR.clear()
        reset_instance_cache()
    except Exception:  # noqa: BLE001 - 指标/注册表未初始化时不影响用例
        pass
    # Issue #2479：路由配置表的进程级缓存同样逐用例重置
    try:
        from src.kernel.gsb import route_config as _route_config

        _route_config.reset_cache()
    except Exception:  # noqa: BLE001
        pass
    yield

# ============================== redispatch 路由测试共享件（Issue #2547 QA 复审收敛，port 到 arch11） ==============================
# 原 test_issue_521 / test_issue_2547 两文件 setup_db 脚手架大段同款，收敛到这里单一来源。
# schema 取两文件并集（2547 版含 event_active_guard 与 events 全列），互相兼容。

@pytest.fixture()
def redispatch_mem_db(monkeypatch):
    """重派路由测试共享内存库：agent_tasks / agent_runtimes / runtime_credentials /
    engine_capabilities / events / devops_agent_session / event_active_guard。

    防污染预导入：org_db / event_pipeline / session_store / user.db 均在模块级
    `from src.kernel.session_manager import db` 捕获连接——必须赶在 sm.db 被 patch 成
    内存库之前完成首次导入，否则其模块级 db 会捕获本 fixture 的临时连接，
    teardown close 后污染同会话后续用例（append_event 审计链路实测踩坑）。
    """
    import sqlite3
    import threading
    from src.domains.runtime.engine import service as svc

    import src.domains.mgmt.user.org_db  # noqa: F401
    from src.domains.runtime.pipeline import event_pipeline  # noqa: F401
    import src.api.session_store  # noqa: F401
    from src.domains.mgmt.user import db as _udb  # noqa: F401

    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active',
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT 'local', runtime_info TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4, enabled INTEGER DEFAULT 1
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT '',
        scene_id TEXT DEFAULT '', org_id INTEGER DEFAULT 0, idempotency_key TEXT DEFAULT ''
    );
    CREATE TABLE devops_agent_session (
        repo_key TEXT, agent_type TEXT, runtime_id INTEGER DEFAULT 0
    );
    CREATE TABLE event_active_guard (
        repo_key TEXT, issue_id TEXT, agent_type TEXT, seq INTEGER, created_at TEXT
    );
    """)
    _lock = threading.RLock()
    # redispatch_event 内部均为函数级 import：patch 模块属性即可全部生效
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db, raising=False)
    monkeypatch.setattr(_sm, "db_lock", _lock, raising=False)
    monkeypatch.setattr(_es, "db", test_db, raising=False)
    monkeypatch.setattr(_es, "db_lock", _lock, raising=False)
    monkeypatch.setattr(svc, "db", test_db, raising=False)
    monkeypatch.setattr(svc, "db_lock", _lock, raising=False)
    yield test_db
    test_db.close()


# ===== 插件市场测试 fixtures（#1079/#1084 移植自 weekly conftest）=====
from src.domains.mgmt.plugin_market.schema import PLATFORM_ENGINES as _PLUGIN_SIX_ENGINES  # noqa: E402
from src.domains.mgmt.plugin_market.validator import ProbeResult  # noqa: E402


def build_cli_manifest():
    """最小合法 plugin.json 清单工厂（cli 适配器 + exec 白名单）；每次调用返回新 dict。"""
    return {
        "name": "demo-weather-cli",
        "version": "1.0.0",
        "adapters": [
            {
                "id": "default",
                "transport": "cli",
                "command": "demo-weather",
                "compat": {"engines": list(_PLUGIN_SIX_ENGINES)},
            }
        ],
        "commands": [
            {
                "name": "weather.query",
                "adapters": ["default"],
                "params": [{"name": "city", "type": "string", "required": True}],
            }
        ],
        "permissions": {"exec": ["demo-weather"]},
    }


@pytest.fixture
def cli_manifest_factory():
    """最小合法清单工厂 fixture（可重复调用，每次生成独立 dict 供用例改写）。"""
    return build_cli_manifest


def _probe_stub(status, evidence="stub"):
    def _prober(command, adapter):
        return ProbeResult(status=status, evidence=evidence)
    return _prober


@pytest.fixture
def probe_ok():
    """探测成功桩（check_commands prober seam）。"""
    return _probe_stub("ok")


@pytest.fixture
def probe_auth_required():
    """401 分层桩：命令存在仅缺凭据。"""
    return _probe_stub("auth_required", evidence="HTTP 401")


@pytest.fixture
def probe_invalid():
    """探测失败桩（404/连接失败）。"""
    return _probe_stub("invalid")


@pytest.fixture(autouse=False)
def plugin_market_stubs(request, cli_manifest_factory, probe_ok, probe_auth_required, probe_invalid):
    """把共享工厂/桩绑定为用例实例属性，供插件市场测试文件以 self._* 引用。"""
    inst = request.instance
    if inst is not None:
        inst._manifest_factory = cli_manifest_factory
        inst._probe_ok = probe_ok
        inst._probe_auth_required = probe_auth_required
        inst._probe_invalid = probe_invalid


@pytest.fixture(autouse=True)
def _reset_repo_bot_token_cache():
    """RepoBotToken 的进程级解析缓存/日志限频状态在用例之间必须清空。

    Issue #3740：`token_resolver` 为消除同一请求内的重复解析引入了
    `(repo_key, field)` 短 TTL 缓存（默认 60s）；legacy 回落日志的
    「每 `(repo, field)` 每小时 1 条 WARNING」限频状态（Issue #3897）同为进程级。
    测试用例大量使用固定 repo_key + 逐用例清库的写法，缓存/限频不让位就会读到
    「上一个用例已删除的行」或吞掉本用例的 WARNING——表现为假绿/假红随机漂移。
    与 `_reset_gsb_lb_state` 同口径：进程级 memo 由用例边界统一复位。
    """
    try:
        from src.kernel.token_resolver import _fallback_warn_at, invalidate_repo_bot_token_cache

        invalidate_repo_bot_token_cache()
        _fallback_warn_at.clear()
    except Exception:  # noqa: BLE001 - 实现未就位/指标未初始化时不阻塞用例
        pass
    yield
    try:
        from src.kernel.token_resolver import _fallback_warn_at, invalidate_repo_bot_token_cache

        invalidate_repo_bot_token_cache()
        _fallback_warn_at.clear()
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _reset_git_credential_cache():
    """git-credential 会话级凭据缓存（Issue #6331，reland #3504）在用例间必须复位。

    缓存条目/失败短缓存/在飞 single-flight 都是进程级状态；用例共用固定
    repo_key + 逐用例重播种的写法，不复位会让后续用例命中上一用例的凭据
    （假绿）或在飞线程跨用例回填（假红随机漂移）。reset 递增 epoch，晚到的
    在飞写入按 epoch 失配丢弃。
    """
    try:
        from src.domains.mgmt import git_credential_cache

        git_credential_cache.reset()
    except Exception:  # noqa: BLE001 - 模块未就位时不阻塞用例
        pass
    yield
    try:
        from src.domains.mgmt import git_credential_cache

        git_credential_cache.reset()
    except Exception:  # noqa: BLE001
        pass
